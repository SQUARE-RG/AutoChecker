"""Sequential 4-DB verification and seed dual-DB target alignment evaluation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import threading
from typing import Any

from autoql.query_agent.evaluator import enclosing, method_key, normalize_uri
from autoql.runtime import BudgetExceeded, write_json
from autoql.timing import submit_with_context

from .schemas import (
    STATUS_ANCHOR_ALIGNED,
    STATUS_ANCHOR_UNALIGNED_UNDETERMINED,
    STATUS_ORIGINAL_NOT_VERIFIED,
    STATUS_SEED_BUILD_FAILED,
    STATUS_SEED_INPUTS_MISSING,
    STATUS_SEED_QUERY_EXEC_FAILED,
    SeedBundle,
    missing_item,
)
from .seed_inputs import map_seed_targets, sha256_file


def _result_points(result: dict[str, Any], run: dict[str, Any], run_index: int, result_index: int, source_root: str) -> list[dict[str, Any]]:
    """Extract normalized location points for a single SARIF result, matching evaluator.py."""
    bases = run.get('originalUriBaseIds', {})
    artifacts = run.get('artifacts', [])
    main = result.get('locations', [])
    paths = result.get('codeFlows') or []
    groups = []
    if paths:
        for pi, flow in enumerate(paths):
            locations = [
                loc.get('location', {})
                for thread in flow.get('threadFlows', [])
                for loc in thread.get('locations', [])
            ]
            groups.append((pi, 'path', locations))
    else:
        groups.append((None, 'primary', main))

    points = []
    for pi, basis, locations in groups + ([(None, 'primary_auxiliary', main)] if paths else []):
        for loc in locations:
            physical = loc.get('physicalLocation', {})
            art = physical.get('artifactLocation', {})
            if not art.get('uri') and 'index' in art:
                index = art['index']
                if not isinstance(index, int) or index < 0 or index >= len(artifacts):
                    raise ValueError('Invalid SARIF artifact index')
                art = artifacts[index].get('location', {})
            if not art.get('uri'):
                continue
            points.append({
                'result_id': [run_index, result_index],
                'path_id': pi,
                'basis': basis,
                'file': normalize_uri(art['uri'], source_root, bases, art.get('uriBaseId')),
                'line': physical.get('region', {}).get('startLine'),
            })
    return points


def evaluate_seed_side_sarif(
    sarif: dict[str, Any],
    *,
    source_root: str,
    methods: list[dict[str, Any]],
    mapped_targets: list[dict[str, Any]],
    granularity: str,
    side: str,
    target_deleted: bool = False,
) -> dict[str, Any]:
    """Evaluate one seed database's SARIF output with target vs non-target separation."""
    if not isinstance(sarif, dict) or not isinstance(sarif.get('runs'), list):
        raise ValueError('Invalid SARIF payload: missing runs list')

    target_files = {t['seed_file'] for t in mapped_targets if t.get('seed_file')}
    target_keys = {
        (t['seed_file'], t['class_name'], t['signature'])
        for t in mapped_targets
        if t.get('seed_file') and t.get('class_name') and t.get('signature')
    }
    hit_key = 'function_hit' if granularity == 'function' else 'file_hit'

    total_alerts = 0
    any_file_hit = False
    any_function_hit = False
    target_alerts: list[dict[str, Any]] = []
    non_target_alerts: list[dict[str, Any]] = []

    for run_index, run in enumerate(sarif['runs']):
        if not isinstance(run, dict) or not isinstance(run.get('results', []), list):
            raise ValueError('Invalid SARIF run entry')
        for result_index, result in enumerate(run.get('results', [])):
            if not isinstance(result, dict):
                raise ValueError('Invalid SARIF result entry')
            total_alerts += 1
            points = _result_points(result, run, run_index, result_index, source_root)
            annotated_points = []
            for pt in points:
                file_hit = pt['file'] in target_files
                enclosing_callable = None
                function_hit = False
                if granularity == 'function':
                    if file_hit:
                        enclosing_callable = enclosing(pt, methods)
                        function_hit = (
                            enclosing_callable is not None
                            and method_key(enclosing_callable) in target_keys
                        )
                    elif pt['line'] is not None:
                        try:
                            enclosing_callable = enclosing(pt, methods)
                        except ValueError:
                            enclosing_callable = None
                annotated_points.append({
                    **pt,
                    'file_hit': file_hit,
                    'function_hit': function_hit,
                    'enclosing_method': (
                        {
                            'class_name': enclosing_callable['class_name'],
                            'method': enclosing_callable['method'],
                            'signature': enclosing_callable['signature'],
                        }
                        if enclosing_callable is not None else None
                    ),
                })

            counted = [p for p in annotated_points if p['basis'] != 'primary_auxiliary']
            result_file_hit = any(p['file_hit'] for p in counted)
            result_function_hit = any(p['function_hit'] for p in counted)
            is_target_alert = any(p[hit_key] for p in counted)

            any_file_hit = any_file_hit or result_file_hit
            any_function_hit = any_function_hit or result_function_hit

            record = {
                'result_id': [run_index, result_index],
                'message': (result.get('message') or {}).get('text') or '',
                'is_target_alert': is_target_alert,
                'file_hit': result_file_hit,
                'function_hit': result_function_hit,
                'locations': [
                    {
                        'basis': p['basis'],
                        'path_id': p['path_id'],
                        'file': p['file'],
                        'line': p['line'],
                        'file_hit': p['file_hit'],
                        'function_hit': p['function_hit'],
                        'enclosing_method': p['enclosing_method'],
                    }
                    for p in counted
                ],
            }
            if is_target_alert:
                target_alerts.append(record)
            else:
                non_target_alerts.append(record)

    target_hit = len(target_alerts) > 0
    if side == 'fixed':
        if target_hit:
            target_status = 'still_present'
        elif target_deleted and not mapped_targets:
            target_status = 'target_deleted'
        else:
            target_status = 'disappeared'
    else:
        target_status = 'hit' if target_hit else 'missed'

    return {
        'side': side,
        'granularity': granularity,
        'total_alerts': total_alerts,
        'target_hit': target_hit,
        'hit_file': any_file_hit,
        'hit_function': any_function_hit,
        'target_alert_count': len(target_alerts),
        'non_target_alert_count': len(non_target_alerts),
        'target_status': target_status,
        'target_alerts': target_alerts,
        'non_target_alerts': non_target_alerts,
    }


def evaluate_seed_pair_sarif(
    buggy_eval: dict[str, Any],
    fixed_eval: dict[str, Any],
) -> dict[str, Any]:
    """Combine seed_buggy and seed_fixed evaluations into a seed alignment verdict."""
    buggy_hit = bool(buggy_eval['target_hit'])
    fixed_hit = bool(fixed_eval['target_hit'])
    aligned = buggy_hit and not fixed_hit

    if aligned:
        misalignment_reason = None
        status = STATUS_ANCHOR_ALIGNED
    else:
        status = STATUS_ANCHOR_UNALIGNED_UNDETERMINED
        if not buggy_hit and not fixed_hit:
            misalignment_reason = 'seed_buggy_target_missed'
        elif buggy_hit and fixed_hit:
            misalignment_reason = 'seed_fixed_target_still_present'
        else:
            misalignment_reason = 'seed_buggy_missed_and_fixed_still_present'

    return {
        'status': status,
        'anchor_aligned': aligned,
        'misalignment_reason': misalignment_reason,
        'buggy_target_hit': buggy_hit,
        'fixed_target_hit': fixed_hit,
        'non_target_alerts': {
            'buggy_non_target_alert_count': buggy_eval['non_target_alert_count'],
            'fixed_non_target_alert_count': fixed_eval['non_target_alert_count'],
            'total_non_target_alerts': (
                buggy_eval['non_target_alert_count'] + fixed_eval['non_target_alert_count']
            ),
            'has_non_target_alerts': (
                buggy_eval['non_target_alert_count'] > 0
                or fixed_eval['non_target_alert_count'] > 0
            ),
        },
        'seed_buggy': buggy_eval,
        'seed_fixed': fixed_eval,
    }


def summarize_original_evaluation(evaluation: dict[str, Any] | None) -> dict[str, Any] | None:
    """Produce a concise, stable summary of the original 2-DB differential report."""
    if not isinstance(evaluation, dict):
        return None
    granularity = evaluation.get('evaluation_granularity', 'function')
    hit_key = 'hit_function' if granularity == 'function' else 'hit_file'
    buggy = evaluation.get('buggy') or {}
    fixed = evaluation.get('fixed') or {}
    return {
        'verified': bool(evaluation.get('verified')),
        'evaluation_granularity': granularity,
        'fixed_target_status': evaluation.get('fixed_target_status'),
        'buggy_target_hit': bool(buggy.get(hit_key)),
        'buggy_hit_file': bool(buggy.get('hit_file')),
        'buggy_hit_function': bool(buggy.get('hit_function')),
        'buggy_num_results': buggy.get('num_results'),
        'fixed_target_hit': bool(fixed.get(hit_key)),
        'fixed_hit_file': bool(fixed.get('hit_file')),
        'fixed_hit_function': bool(fixed.get('hit_function')),
        'fixed_num_results': fixed.get('num_results'),
    }


def _extract_targets_from_evaluator(evaluator: Any) -> dict[str, Any]:
    if isinstance(evaluator, dict):
        return evaluator
    return {
        'available': True,
        'granularity': getattr(evaluator, 'granularity', 'function'),
        'mapping_unknown': getattr(evaluator, 'mapping_unknown', False),
        'buggy_targets': list(getattr(evaluator, 'targets', [])),
        'fixed_targets': list(getattr(evaluator, 'fixed_targets', [])),
        'deleted_targets': list(getattr(evaluator, 'deleted', [])),
        'files': sorted(getattr(evaluator, 'files', set())),
    }


class SeedAlignmentVerifier:
    """Sequentially verify one query on original DBs first, then on existing seed DBs."""

    def __init__(
        self,
        *,
        codeql: Any,
        output_dir: Path | str,
        original_targets: Any,
        evaluator: Any = None,
        task: Any = None,
    ):
        self.codeql = codeql
        self.output_dir = Path(output_dir)
        self.original_targets = _extract_targets_from_evaluator(original_targets)
        self.evaluator = evaluator
        self.task = task
        self._structure_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._structure_lock = threading.Lock()

    def _extract_seed_structure(self, db_path: str, side: str, seed_version: str | None) -> list[dict[str, Any]]:
        cache_key = (str(Path(db_path).resolve()), seed_version or '')
        with self._structure_lock:
            if cache_key in self._structure_cache:
                return self._structure_cache[cache_key]
        variants_dir = self.output_dir / 'variants'
        variants_dir.mkdir(parents=True, exist_ok=True)
        suffix = f'-{seed_version[:12]}' if seed_version else ''
        bqrs_path = variants_dir / f'seed-{side}{suffix}-structure.bqrs'
        csv_path = variants_dir / f'seed-{side}{suffix}-structure.csv'
        if hasattr(self.codeql, 'structure_to'):
            rows = self.codeql.structure_to(
                db_path, f'seed-{side}', bqrs_path=bqrs_path, csv_path=csv_path)
        else:
            rows = self.codeql.structure(db_path, f'seed-{side}')
        with self._structure_lock:
            self._structure_cache[cache_key] = rows
        return rows

    def _run_seed_analyze(self, db_path: str, query_path: str, side: str, attempt_label: str) -> tuple[dict[str, Any], dict[str, Any]]:
        sarif_path = self.output_dir / 'attempts' / str(attempt_label) / f'seed_{side}.sarif'
        sarif_path.parent.mkdir(parents=True, exist_ok=True)
        label = f'analyze-{attempt_label}-seed-{side}'
        if hasattr(self.codeql, 'analyze_to'):
            return self.codeql.analyze_to(db_path, query_path, sarif_path, label)
        return self.codeql.analyze(db_path, query_path, f'seed_{side}', attempt_label)

    def _run_original_verification(self, query_path: str, attempt_label: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Run compile + original (buggy_db, fixed_db) verification for the exact query."""
        if self.task is None or self.evaluator is None or self.codeql is None:
            return None, {
                'stage': 'original_verification',
                'error_type': 'MissingDependencies',
                'message': 'Original task, evaluator, and CodeQL runner are required to rerun original verification',
            }
        try:
            comp = self.codeql.compile(query_path, f'orig-{attempt_label}')
            if comp.get('returncode', 1) != 0:
                return None, {
                    'stage': 'original_compile',
                    'returncode': comp.get('returncode'),
                    'stderr_tail': (comp.get('stderr') or '')[-2000:],
                    'stdout_tail': (comp.get('stdout') or '')[-2000:],
                }
            old_sarif, old_run = self._analyze_original_side(
                self.task.buggy_db_path, query_path, 'buggy', f'orig-{attempt_label}')
            new_sarif, new_run = self._analyze_original_side(
                self.task.fixed_db_path, query_path, 'fixed', f'orig-{attempt_label}')
            orig_eval = self.evaluator.evaluate(old_sarif, new_sarif)
            orig_eval['runs'] = {'buggy': old_run, 'fixed': new_run}
            return orig_eval, None
        except BudgetExceeded:
            raise
        except (RuntimeError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError, OSError) as exc:
            return None, {
                'stage': 'original_analyze',
                'error_type': type(exc).__name__,
                'message': str(exc)[-4000:],
            }

    def _analyze_original_side(self, db_path: str, query_path: str, side: str, attempt_label: str) -> tuple[dict[str, Any], dict[str, Any]]:
        sarif_path = self.output_dir / 'attempts' / str(attempt_label) / f'{side}.sarif'
        sarif_path.parent.mkdir(parents=True, exist_ok=True)
        label = f'analyze-{attempt_label}-{side}'
        if hasattr(self.codeql, 'analyze_to'):
            return self.codeql.analyze_to(db_path, query_path, sarif_path, label)
        return self.codeql.analyze(db_path, query_path, side, attempt_label)

    def verify(
        self,
        *,
        query_path: Path | str,
        seed_bundle: SeedBundle,
        original_evaluation: dict[str, Any] | None = None,
        attempt_label: str | int = 1,
        rerun_original: bool = False,
        seed_missing_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Verify the exact same query sequentially on original DBs, then seed DBs."""
        qpath = Path(query_path).resolve()
        if not qpath.is_file():
            return {
                'status': STATUS_SEED_INPUTS_MISSING,
                'anchor_aligned': False,
                'original_verified': False,
                'original_evaluation_summary': summarize_original_evaluation(original_evaluation),
                'query_path': str(qpath),
                'query_sha256': None,
                'seed_version': seed_bundle.seed_version,
                'seed_version_basis': seed_bundle.seed_version_basis,
                'seed_buggy_db': seed_bundle.seed_buggy_db,
                'seed_fixed_db': seed_bundle.seed_fixed_db,
                'seed_executed': False,
                'target_mapping': None,
                'seed_buggy': None,
                'seed_fixed': None,
                'misalignment_reason': None,
                'exec_error': None,
                'missing_items': [missing_item('missing_candidate_query', f'Candidate query file not found: {qpath}', path=str(qpath))],
            }

        query_sha = sha256_file(qpath)
        orig_exec_error = None
        if rerun_original or original_evaluation is None:
            if self.task is not None and self.evaluator is not None and self.codeql is not None:
                original_evaluation, orig_exec_error = self._run_original_verification(str(qpath), str(attempt_label))

        orig_summary = summarize_original_evaluation(original_evaluation)
        base_report: dict[str, Any] = {
            'query_path': str(qpath),
            'query_sha256': query_sha,
            'original_verified': bool(original_evaluation and original_evaluation.get('verified')),
            'original_evaluation_summary': orig_summary,
            'original_exec_error': orig_exec_error,
            'seed_version': seed_bundle.seed_version,
            'seed_version_basis': seed_bundle.seed_version_basis,
            'seed_buggy_db': seed_bundle.seed_buggy_db,
            'seed_fixed_db': seed_bundle.seed_fixed_db,
            'seed_buggy_src': seed_bundle.seed_buggy_src,
            'seed_fixed_src': seed_bundle.seed_fixed_src,
            'seed_executed': False,
            'target_mapping': None,
            'seed_buggy': None,
            'seed_fixed': None,
            'non_target_alerts': None,
            'misalignment_reason': None,
            'exec_error': None,
            'missing_items': list(seed_missing_items or []),
        }

        # Step 1: Strictly require original (buggy_db, fixed_db) verification pass FIRST
        if original_evaluation is None:
            miss = list(base_report['missing_items'])
            miss.append(missing_item(
                'missing_original_evaluation_report',
                'Original differential verification report missing or failed to execute',
                original_exec_error=orig_exec_error,
            ))
            return {
                **base_report,
                'status': STATUS_ORIGINAL_NOT_VERIFIED if orig_exec_error else STATUS_SEED_INPUTS_MISSING,
                'anchor_aligned': False,
                'missing_items': miss,
            }

        if not original_evaluation.get('verified'):
            return {
                **base_report,
                'status': STATUS_ORIGINAL_NOT_VERIFIED,
                'anchor_aligned': False,
            }

        # Step 2: Check seed build status & DB availability before running seed queries
        if seed_bundle.build_status == STATUS_SEED_BUILD_FAILED:
            return {
                **base_report,
                'status': STATUS_SEED_BUILD_FAILED,
                'anchor_aligned': False,
            }

        if not seed_bundle.databases_ready:
            miss = list(base_report['missing_items'])
            codes = {m['code'] for m in miss}
            if seed_bundle.buggy_db_meta is None and 'missing_seed_buggy_db' not in codes and 'invalid_seed_buggy_db' not in codes:
                miss.append(missing_item('missing_seed_buggy_db', 'Missing or invalid seed_buggy_db'))
            if seed_bundle.fixed_db_meta is None and 'missing_seed_fixed_db' not in codes and 'invalid_seed_fixed_db' not in codes:
                miss.append(missing_item('missing_seed_fixed_db', 'Missing or invalid seed_fixed_db'))
            return {
                **base_report,
                'status': STATUS_SEED_INPUTS_MISSING,
                'anchor_aligned': False,
                'missing_items': miss,
            }

        if not self.original_targets.get('available', False):
            miss = list(base_report['missing_items'])
            miss.append(missing_item(
                'missing_original_target_mapping',
                'Original target metadata is unavailable for mapping seed targets',
                error=self.original_targets.get('error'),
            ))
            return {
                **base_report,
                'status': STATUS_SEED_INPUTS_MISSING,
                'anchor_aligned': False,
                'missing_items': miss,
            }

        # Step 3: Extract callable structure from seed_buggy_db & seed_fixed_db (in parallel when uncached) and map targets
        def _extract_side(side: str, db_path: str) -> tuple[list[dict[str, Any]] | None, BaseException | None]:
            try:
                return self._extract_seed_structure(db_path, side, seed_bundle.seed_version), None
            except BaseException as exc:  # noqa: BLE001
                return None, exc

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_buggy_struct = submit_with_context(pool, _extract_side, 'buggy', seed_bundle.buggy_db_meta['path'])
            f_fixed_struct = submit_with_context(pool, _extract_side, 'fixed', seed_bundle.fixed_db_meta['path'])
            seed_buggy_methods, buggy_struct_exc = f_buggy_struct.result()
            seed_fixed_methods, fixed_struct_exc = f_fixed_struct.result()

        for side_name, exc in (('buggy', buggy_struct_exc), ('fixed', fixed_struct_exc)):
            if exc is None:
                continue
            if isinstance(exc, BudgetExceeded):
                raise exc
            if isinstance(exc, (RuntimeError, subprocess.TimeoutExpired, ValueError, OSError)):
                return {
                    **base_report,
                    'status': STATUS_SEED_QUERY_EXEC_FAILED,
                    'anchor_aligned': False,
                    'exec_error': {
                        'stage': 'seed_structure_extract',
                        'side': side_name,
                        'error_type': type(exc).__name__,
                        'message': str(exc)[-4000:],
                    },
                }
            raise exc

        target_mapping, mapping_missing = map_seed_targets(
            granularity=self.original_targets.get('granularity') or 'function',
            orig_buggy_targets=self.original_targets.get('buggy_targets') or [],
            orig_fixed_targets=self.original_targets.get('fixed_targets') or [],
            orig_deleted_targets=self.original_targets.get('deleted_targets') or [],
            seed_buggy_methods=seed_buggy_methods,
            seed_fixed_methods=seed_fixed_methods,
            orig_files=self.original_targets.get('files'),
            explicit_mapping=seed_bundle.explicit_target_mapping,
        )

        if not target_mapping['complete']:
            return {
                **base_report,
                'status': STATUS_SEED_INPUTS_MISSING,
                'anchor_aligned': False,
                'target_mapping': target_mapping,
                'missing_items': list(base_report['missing_items']) + mapping_missing,
            }

        # Step 4: Execute the exact same query on seed_buggy_db and seed_fixed_db
        # Re-verify query file hash did not change before executing on seed DBs
        if sha256_file(qpath) != query_sha:
            return {
                **base_report,
                'status': STATUS_SEED_QUERY_EXEC_FAILED,
                'anchor_aligned': False,
                'target_mapping': target_mapping,
                'exec_error': {
                    'stage': 'query_identity_check',
                    'side': 'both',
                    'error_type': 'QueryContentChanged',
                    'message': 'Candidate query content changed between original and seed execution',
                },
            }

        # Run lightweight seed_buggy_db and seed_fixed_db analyses concurrently (matching packed variant eval).
        def _analyze_seed_side(side: str, db_path: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, BaseException | None]:
            try:
                sarif, run_meta = self._run_seed_analyze(db_path, str(qpath), side, str(attempt_label))
                return sarif, run_meta, None
            except BaseException as exc:  # noqa: BLE001
                return None, None, exc

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_buggy = submit_with_context(pool, _analyze_seed_side, 'buggy', seed_bundle.buggy_db_meta['path'])
            f_fixed = submit_with_context(pool, _analyze_seed_side, 'fixed', seed_bundle.fixed_db_meta['path'])
            buggy_sarif, buggy_run, buggy_exc = f_buggy.result()
            fixed_sarif, fixed_run, fixed_exc = f_fixed.result()

        seed_runs: dict[str, Any] = {}
        if buggy_exc is not None:
            if isinstance(buggy_exc, BudgetExceeded):
                raise buggy_exc
            if isinstance(buggy_exc, (RuntimeError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError, OSError)):
                return {
                    **base_report,
                    'status': STATUS_SEED_QUERY_EXEC_FAILED,
                    'anchor_aligned': False,
                    'seed_executed': True,
                    'target_mapping': target_mapping,
                    'exec_error': {
                        'stage': 'seed_analyze',
                        'side': 'buggy',
                        'error_type': type(buggy_exc).__name__,
                        'message': str(buggy_exc)[-4000:],
                    },
                }
            raise buggy_exc

        seed_runs['buggy'] = buggy_run
        buggy_eval = evaluate_seed_side_sarif(
            buggy_sarif,
            source_root=seed_bundle.buggy_db_meta['source_location_prefix'],
            methods=seed_buggy_methods,
            mapped_targets=target_mapping['buggy']['matched_targets'],
            granularity=target_mapping['granularity'],
            side='buggy',
        )
        buggy_eval['sarif'] = (buggy_run or {}).get('sarif')

        if fixed_exc is not None:
            if isinstance(fixed_exc, BudgetExceeded):
                raise fixed_exc
            if isinstance(fixed_exc, (RuntimeError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError, OSError)):
                return {
                    **base_report,
                    'status': STATUS_SEED_QUERY_EXEC_FAILED,
                    'anchor_aligned': False,
                    'seed_executed': True,
                    'target_mapping': target_mapping,
                    'seed_buggy': buggy_eval,
                    'exec_error': {
                        'stage': 'seed_analyze',
                        'side': 'fixed',
                        'error_type': type(fixed_exc).__name__,
                        'message': str(fixed_exc)[-4000:],
                    },
                }
            raise fixed_exc

        seed_runs['fixed'] = fixed_run
        fixed_eval = evaluate_seed_side_sarif(
            fixed_sarif,
            source_root=seed_bundle.fixed_db_meta['source_location_prefix'],
            methods=seed_fixed_methods,
            mapped_targets=target_mapping['fixed']['matched_targets'],
            granularity=target_mapping['granularity'],
            side='fixed',
            target_deleted=(target_mapping['fixed']['status'] == 'target_deleted'),
        )
        fixed_eval['sarif'] = (fixed_run or {}).get('sarif')

        verdict = evaluate_seed_pair_sarif(buggy_eval, fixed_eval)
        report = {
            **base_report,
            'status': verdict['status'],
            'anchor_aligned': verdict['anchor_aligned'],
            'seed_executed': True,
            'target_mapping': target_mapping,
            'seed_buggy': verdict['seed_buggy'],
            'seed_fixed': verdict['seed_fixed'],
            'non_target_alerts': verdict['non_target_alerts'],
            'misalignment_reason': verdict['misalignment_reason'],
            'seed_runs': seed_runs,
        }
        write_json(self.output_dir / 'attempts' / str(attempt_label) / 'seed_alignment.json', report)
        return report
