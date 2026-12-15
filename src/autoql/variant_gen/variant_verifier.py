"""Multi-dimension build, DB creation, and deterministic fidelity/ground-truth verifier for VariantAgent."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from pydantic import ValidationError

from autoql.runtime import remaining, write_json, write_text

from .seed_extractor import parse_javac_missing_refs, resolve_classpath_for_sources
from .seed_inputs import _normalize_signature, compute_seed_version
from .seed_verifier import (
    QL_DIR,
    VERIFY_SEED_QL,
    _compile_side,
    _create_seed_db,
    _list_java_files,
    _normalized_tree_text,
)
from .variant_prompts import VariantGroundTruth, VariantTarget, get_dimension_spec

VERIFY_CALL_EDGES_QL = QL_DIR / 'verify_call_edges.ql'

_PACKAGE_DECL_RE = re.compile(r'^\s*package\s+([A-Za-z_][\w.]*)\s*;', re.MULTILINE)
_STUB_BODY_STATUSES = {'empty', 'null_or_empty_return'}


def _extract_packages(src_root: Path) -> dict[str, str]:
    pkgs: dict[str, str] = {}
    for path in _list_java_files(src_root):
        rel = path.relative_to(src_root).as_posix()
        text = path.read_text(encoding='utf-8', errors='replace')
        m = _PACKAGE_DECL_RE.search(text)
        pkgs[rel] = m.group(1) if m else ''
    return pkgs


def _combined_source_text(src_root: Path) -> str:
    return '\n'.join(
        p.read_text(encoding='utf-8', errors='replace')
        for p in _list_java_files(src_root)
    )


def _normalize_variant_rel_path(raw: str, side: str, prefix: str = 'v1') -> str:
    path = raw.replace('\\', '/').strip()
    for pfx in (
        f'/work/variants/{prefix}_{side}_src/',
        f'work/variants/{prefix}_{side}_src/',
        f'/{prefix}_{side}_src/',
        f'{prefix}_{side}_src/',
        '/',
    ):
        if path.startswith(pfx):
            path = path[len(pfx):]
    return path


def _query_db_callables(
    *,
    codeql: Any,
    db_dir: Path,
    out_dir: Path,
    tag: str,
) -> list[dict[str, Any]]:
    staged = Path(codeql.pack) / f'verify_variant_{tag}.ql'
    write_text(staged, VERIFY_SEED_QL.read_text(encoding='utf-8'))
    bqrs = out_dir / f'verify_variant_{tag}.bqrs'
    csv_out = out_dir / f'verify_variant_{tag}.csv'
    codeql.run(
        [
            'codeql', 'query', 'run', str(staged),
            '--database=' + str(db_dir),
            '--output=' + str(bqrs),
            '--threads=2', '--ram=2048',
        ],
        f'verify-variant-{tag}',
        min(120, codeql.limits.database_run_timeout_seconds),
        strict=True,
    )
    codeql.run(
        ['codeql', 'bqrs', 'decode', str(bqrs), '--format=csv', '--output=' + str(csv_out)],
        f'verify-variant-decode-{tag}',
        30,
        strict=True,
    )
    callables: list[dict[str, Any]] = []
    with csv_out.open(encoding='utf-8') as handle:
        for row in csv.DictReader(handle):
            callables.append({
                'file': row['file'],
                'class_name': row['class_name'],
                'method': row['method'],
                'signature': row['signature'],
                'start_line': int(row['start_line']),
                'end_line': int(row['end_line']),
                'body_status': row['body_status'],
            })
    return callables


def _query_db_call_edges(
    *,
    codeql: Any,
    db_dir: Path,
    out_dir: Path,
    tag: str,
) -> list[dict[str, str]]:
    staged = Path(codeql.pack) / f'verify_call_edges_{tag}.ql'
    write_text(staged, VERIFY_CALL_EDGES_QL.read_text(encoding='utf-8'))
    bqrs = out_dir / f'verify_call_edges_{tag}.bqrs'
    csv_out = out_dir / f'verify_call_edges_{tag}.csv'
    codeql.run(
        [
            'codeql', 'query', 'run', str(staged),
            '--database=' + str(db_dir),
            '--output=' + str(bqrs),
            '--threads=2', '--ram=2048',
        ],
        f'verify-call-edges-{tag}',
        min(120, codeql.limits.database_run_timeout_seconds),
        strict=True,
    )
    codeql.run(
        ['codeql', 'bqrs', 'decode', str(bqrs), '--format=csv', '--output=' + str(csv_out)],
        f'verify-call-edges-decode-{tag}',
        30,
        strict=True,
    )
    edges: list[dict[str, str]] = []
    with csv_out.open(encoding='utf-8') as handle:
        for row in csv.DictReader(handle):
            edges.append({
                'caller_class': row['caller_class'],
                'caller_method': row['caller_method'],
                'callee_class': row['callee_class'],
                'callee_method': row['callee_method'],
            })
    return edges


def resolve_variant_target(
    target: VariantTarget,
    callables: list[dict[str, Any]],
    side: str,
    prefix: str = 'v1',
) -> dict[str, Any]:
    """Resolve one declared VariantTarget against compiled DB callables.

    Resolution order aligns with original Evaluator semantics:
    1. If signature is provided: exact (file, class_name, signature)
    2. If signature is provided: normalized (file, class_name, normalized_signature)
    3. (file, class_name, method) — including all same-name overloads in the class
    4. cross-file (class_name, method) — allowed when all matches belong to one file
    """
    norm_file = _normalize_variant_rel_path(target.file, side, prefix=prefix)
    want_cls = target.class_name.strip()
    want_method = target.method.strip()
    want_sig = (target.signature or '').strip()
    want_norm_sig = _normalize_signature(want_sig) if want_sig else ''

    file_cands = [
        c for c in callables
        if c['file'] == norm_file or c['file'].endswith('/' + norm_file) or norm_file.endswith('/' + c['file'])
    ]

    if want_sig and file_cands:
        exact = [c for c in file_cands if c['class_name'] == want_cls and c['signature'] == want_sig]
        if len(exact) == 1:
            return {
                'status': 'matched',
                'match_kind': 'exact_signature',
                'callable': exact[0],
                'callables': exact,
            }
        norm_matches = [
            c for c in file_cands
            if c['class_name'] == want_cls and _normalize_signature(c['signature']) == want_norm_sig
        ]
        if len(norm_matches) == 1:
            return {
                'status': 'matched',
                'match_kind': 'normalized_signature',
                'callable': norm_matches[0],
                'callables': norm_matches,
            }

    if file_cands:
        by_name = [c for c in file_cands if c['class_name'] == want_cls and c['method'] == want_method]
        if len(by_name) == 1:
            return {
                'status': 'matched',
                'match_kind': 'class_and_method',
                'callable': by_name[0],
                'callables': by_name,
            }
        if len(by_name) > 1:
            return {
                'status': 'matched',
                'match_kind': 'class_and_method_overloads',
                'callable': by_name[0],
                'callables': by_name,
            }

    cross_file = [c for c in callables if c['class_name'] == want_cls and c['method'] == want_method]
    if len(cross_file) == 1:
        return {
            'status': 'matched',
            'match_kind': 'cross_file_class_and_method',
            'callable': cross_file[0],
            'callables': cross_file,
        }
    if len(cross_file) > 1:
        distinct_files = {c['file'] for c in cross_file}
        if len(distinct_files) == 1:
            return {
                'status': 'matched',
                'match_kind': 'cross_file_class_and_method_overloads',
                'callable': cross_file[0],
                'callables': cross_file,
            }
        return {
            'status': 'ambiguous',
            'reason': f'Multiple cross-file matches for {want_cls}.{want_method}; specify file',
            'candidates': [f"{c['file']}::{c['signature']}" for c in cross_file],
        }

    return {
        'status': 'unresolved',
        'reason': f'Target {want_cls}.{want_method} in {norm_file} not found in {prefix}_{side}_db',
    }


def _check_common_pair_checks(
    *,
    prefix: str,
    ground_truth: VariantGroundTruth,
    buggy_callables: list[dict[str, Any]],
    fixed_callables: list[dict[str, Any]],
    var_buggy_src: Path,
    var_fixed_src: Path,
    seed_buggy_src: Path,
    seed_fixed_src: Path,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    issues: list[str] = []

    if ground_truth.buggy.expected_alert is not True:
        issues.append(f'ground_truth.buggy.expected_alert must be true for {prefix}_buggy')
    if ground_truth.fixed.expected_alert is not False:
        issues.append(f'ground_truth.fixed.expected_alert must be false for {prefix}_fixed')
    if not ground_truth.buggy.targets:
        issues.append('ground_truth.buggy.targets must contain at least one target')
    if not ground_truth.fixed.target_deleted and not ground_truth.fixed.targets:
        issues.append('ground_truth.fixed.targets must be non-empty when target_deleted is false')

    buggy_norm = _normalized_tree_text(var_buggy_src)
    fixed_norm = _normalized_tree_text(var_fixed_src)
    seed_buggy_norm = _normalized_tree_text(seed_buggy_src)

    if buggy_norm == fixed_norm:
        issues.append(f'{prefix}_buggy_src and {prefix}_fixed_src are identical after whitespace normalization')
    if buggy_norm == seed_buggy_norm:
        issues.append(f'{prefix}_buggy_src is identical to seed_buggy_src; variant must apply actual transformations')

    seed_pkgs = set(_extract_packages(seed_buggy_src).values()) | set(_extract_packages(seed_fixed_src).values())
    seed_pkgs.discard('')
    if seed_pkgs:
        for side_label, root in (('buggy', var_buggy_src), ('fixed', var_fixed_src)):
            for rel, pkg in _extract_packages(root).items():
                if pkg not in seed_pkgs:
                    issues.append(
                        f'Plan A requires preserving original package(s) {sorted(seed_pkgs)}, '
                        f'but {prefix}_{side_label}_src/{rel} declared package "{pkg}"'
                    )

    buggy_rels = sorted(buggy_norm.keys())
    fixed_rels = sorted(fixed_norm.keys())
    if not ground_truth.fixed.target_deleted and buggy_rels != fixed_rels:
        issues.append(
            f'{prefix}_buggy_src files {buggy_rels} and {prefix}_fixed_src files {fixed_rels} should match symmetrically'
        )

    resolved_buggy: list[dict[str, Any]] = []
    seen_buggy_keys: set[tuple[str, str, str]] = set()
    for target in ground_truth.buggy.targets:
        res = resolve_variant_target(target, buggy_callables, 'buggy', prefix=prefix)
        if res['status'] != 'matched':
            issues.append(f"buggy ground_truth invalid: {res['reason']}")
            continue
        matched_callables = res.get('callables') or [res['callable']]
        usable = [c for c in matched_callables if c.get('body_status') not in _STUB_BODY_STATUSES]
        if not usable:
            stub_desc = ', '.join(
                f"{c['class_name']}.{c['signature']} ({c.get('body_status')})"
                for c in matched_callables
            )
            issues.append(f'Target method {stub_desc} in {prefix}_buggy_db has stub body')
            usable = matched_callables
        for c in usable:
            tkey = (c['file'], c['class_name'], c['signature'])
            if tkey in seen_buggy_keys:
                continue
            seen_buggy_keys.add(tkey)
            resolved_buggy.append({
                'file': c['file'],
                'seed_file': c['file'],
                'class_name': c['class_name'],
                'method': c['method'],
                'signature': c['signature'],
                'start_line': c['start_line'],
                'end_line': c['end_line'],
                'body_status': c.get('body_status'),
                'match_kind': res['match_kind'],
            })

    resolved_fixed: list[dict[str, Any]] = []
    seen_fixed_keys: set[tuple[str, str, str]] = set()
    if ground_truth.fixed.target_deleted:
        for b in resolved_buggy:
            still_present = [
                c for c in fixed_callables
                if c['class_name'] == b['class_name'] and c['method'] == b['method']
            ]
            if still_present:
                issues.append(
                    f"fixed.target_deleted=true, but {b['class_name']}.{b['method']} still exists in {prefix}_fixed_db"
                )
    else:
        for target in ground_truth.fixed.targets:
            res = resolve_variant_target(target, fixed_callables, 'fixed', prefix=prefix)
            if res['status'] != 'matched':
                issues.append(f"fixed ground_truth invalid: {res['reason']}")
                continue
            matched_callables = res.get('callables') or [res['callable']]
            for c in matched_callables:
                tkey = (c['file'], c['class_name'], c['signature'])
                if tkey in seen_fixed_keys:
                    continue
                seen_fixed_keys.add(tkey)
                resolved_fixed.append({
                    'file': c['file'],
                    'seed_file': c['file'],
                    'class_name': c['class_name'],
                    'method': c['method'],
                    'signature': c['signature'],
                    'start_line': c['start_line'],
                    'end_line': c['end_line'],
                    'body_status': c.get('body_status'),
                    'match_kind': res['match_kind'],
                })

    return issues, resolved_buggy, resolved_fixed


def check_dim1_fidelity(
    *,
    ground_truth: VariantGroundTruth,
    buggy_callables: list[dict[str, Any]],
    fixed_callables: list[dict[str, Any]],
    v1_buggy_src: Path,
    v1_fixed_src: Path,
    seed_buggy_src: Path,
    seed_fixed_src: Path,
    orig_target_classes: set[str],
) -> dict[str, Any]:
    """Deterministic checks for Dimension 1 (Plan A renaming + local syntax)."""
    issues, resolved_buggy, resolved_fixed = _check_common_pair_checks(
        prefix='v1',
        ground_truth=ground_truth,
        buggy_callables=buggy_callables,
        fixed_callables=fixed_callables,
        var_buggy_src=v1_buggy_src,
        var_fixed_src=v1_fixed_src,
        seed_buggy_src=seed_buggy_src,
        seed_fixed_src=seed_fixed_src,
    )

    for c in resolved_buggy:
        if c['class_name'] in orig_target_classes:
            issues.append(
                f"Target class '{c['class_name']}' was not renamed from original seed target class(es) "
                f'{sorted(orig_target_classes)}'
            )
    for c in resolved_fixed:
        if c['class_name'] in orig_target_classes:
            issues.append(
                f"Fixed target class '{c['class_name']}' was not renamed from original seed target class(es) "
                f'{sorted(orig_target_classes)}'
            )

    return {
        'passed': not issues,
        'issues': issues,
        'resolved_ground_truth': {
            'dimension': ground_truth.dimension,
            'variant_id': ground_truth.variant_id,
            'granularity': ground_truth.granularity,
            'applicable': True,
            'skip_reason': None,
            'buggy': {
                'expected_alert': True,
                'target_deleted': False,
                'targets': resolved_buggy,
            },
            'fixed': {
                'expected_alert': False,
                'target_deleted': ground_truth.fixed.target_deleted,
                'targets': resolved_fixed,
            },
        },
        'summary': {
            'buggy_callables': len(buggy_callables),
            'fixed_callables': len(fixed_callables),
            'buggy_targets_resolved': len(resolved_buggy),
            'fixed_targets_resolved': len(resolved_fixed),
            'fixed_target_deleted': ground_truth.fixed.target_deleted,
        },
    }


def check_dim2_fidelity(
    *,
    ground_truth: VariantGroundTruth,
    buggy_callables: list[dict[str, Any]],
    fixed_callables: list[dict[str, Any]],
    buggy_call_edges: list[dict[str, str]],
    v2_buggy_src: Path,
    v2_fixed_src: Path,
    seed_buggy_src: Path,
    seed_fixed_src: Path,
    orig_target_classes: set[str],
) -> dict[str, Any]:
    """Deterministic checks for Dimension 2 (interprocedural cross-function split, Rule A)."""
    issues, resolved_buggy, resolved_fixed = _check_common_pair_checks(
        prefix='v2',
        ground_truth=ground_truth,
        buggy_callables=buggy_callables,
        fixed_callables=fixed_callables,
        var_buggy_src=v2_buggy_src,
        var_fixed_src=v2_fixed_src,
        seed_buggy_src=seed_buggy_src,
        seed_fixed_src=seed_fixed_src,
    )

    # Single-variable orthogonality: preserve original outer class name(s) in Dim 2
    if orig_target_classes and resolved_buggy:
        if not any(c['class_name'] in orig_target_classes for c in resolved_buggy):
            issues.append(
                f'Dimension 2 must preserve original outer class name(s) {sorted(orig_target_classes)} '
                '(do not rename classes — keep Dim 2 orthogonal to Dim 1)'
            )

    # Verify at least one real source-internal interprocedural call edge involving a newly introduced helper
    seed_text = _combined_source_text(seed_buggy_src)
    target_pairs = {(c['class_name'], c['method']) for c in resolved_buggy}
    target_classes = {c['class_name'] for c in resolved_buggy} | orig_target_classes

    relevant_edges = [
        e for e in buggy_call_edges
        if (
            (e['caller_class'], e['caller_method']) in target_pairs
            or (e['callee_class'], e['callee_method']) in target_pairs
            or e['caller_class'] in target_classes
        )
    ]

    def _is_new_method(method_name: str) -> bool:
        return not bool(re.search(rf'\b{re.escape(method_name)}\s*\(', seed_text))

    new_helper_edges = [
        e for e in relevant_edges
        if _is_new_method(e['callee_method']) or _is_new_method(e['caller_method'])
    ]

    if not new_helper_edges:
        issues.append(
            'Dimension 2 requires introducing at least one new source-internal helper method and calling it '
            'along the vulnerability path in v2_buggy_db (no new interprocedural call edge detected vs seed_buggy_src)'
        )

    return {
        'passed': not issues,
        'issues': issues,
        'resolved_ground_truth': {
            'dimension': ground_truth.dimension,
            'variant_id': ground_truth.variant_id,
            'granularity': ground_truth.granularity,
            'applicable': True,
            'skip_reason': None,
            'buggy': {
                'expected_alert': True,
                'target_deleted': False,
                'targets': resolved_buggy,
            },
            'fixed': {
                'expected_alert': False,
                'target_deleted': ground_truth.fixed.target_deleted,
                'targets': resolved_fixed,
            },
        },
        'summary': {
            'buggy_callables': len(buggy_callables),
            'fixed_callables': len(fixed_callables),
            'buggy_targets_resolved': len(resolved_buggy),
            'fixed_targets_resolved': len(resolved_fixed),
            'fixed_target_deleted': ground_truth.fixed.target_deleted,
            'new_interproc_edges': [
                f"{e['caller_class']}.{e['caller_method']} -> {e['callee_class']}.{e['callee_method']}"
                for e in new_helper_edges
            ],
        },
    }


class VariantBuildVerifier:
    """Backend for VariantAgent `verify_variant_build` tool across dimensions."""

    def __init__(
        self,
        *,
        output_dir: Path | str,
        workspace_dir: Path | str,
        seed_buggy_src: Path | str,
        seed_fixed_src: Path | str,
        codeql: Any,
        seed_env: dict[str, Any],
        orig_target_classes: set[str],
        deadline: float,
        dimension: str = 'dim1_context_syntax',
        prefix: str | None = None,
    ):
        spec = get_dimension_spec(dimension)
        self.dimension = spec['dimension']
        self.variant_id = spec['variant_id']
        self.prefix = prefix or spec['prefix']

        self.output_dir = Path(output_dir).resolve()
        self.workspace_dir = Path(workspace_dir).resolve()
        self.variants_dir = self.output_dir / 'variants'
        self.variants_dir.mkdir(parents=True, exist_ok=True)
        self.var_buggy_src = self.workspace_dir / 'work' / 'variants' / f'{self.prefix}_buggy_src'
        self.var_fixed_src = self.workspace_dir / 'work' / 'variants' / f'{self.prefix}_fixed_src'
        self.var_buggy_src.mkdir(parents=True, exist_ok=True)
        self.var_fixed_src.mkdir(parents=True, exist_ok=True)
        # Backward-compatible aliases for Dim 1 callers
        self.v1_buggy_src = self.var_buggy_src
        self.v1_fixed_src = self.var_fixed_src

        self.seed_buggy_src = Path(seed_buggy_src).resolve()
        self.seed_fixed_src = Path(seed_fixed_src).resolve()
        self.codeql = codeql
        self.seed_env = seed_env
        self.orig_target_classes = set(orig_target_classes)
        self.deadline = deadline
        self.last_passed_sha256: str | None = None
        self.last_skipped: bool = False
        self.last_resolved_ground_truth: dict[str, Any] | None = None
        self.build_attempts: list[dict[str, Any]] = []

    def current_source_sha256(self) -> str | None:
        return compute_seed_version(
            None, None,
            seed_buggy_src=self.var_buggy_src,
            seed_fixed_src=self.var_fixed_src,
        ).get('seed_version')

    def is_current_passing(self) -> bool:
        if self.last_skipped:
            return True
        cur = self.current_source_sha256()
        return bool(cur and self.last_passed_sha256 == cur)

    def _compile_with_ondemand_cp(
        self,
        *,
        side: str,
        src_root: Path,
        classes_dir: Path,
        argfile: Path,
        timeout: float,
    ) -> dict[str, Any]:
        javac_path = self.seed_env['sides'][side]['javac_path']
        cp_str, _ = resolve_classpath_for_sources(
            env=self.seed_env,
            side=side,
            src_root=src_root,
        )
        comp = _compile_side(
            side=side,
            src_root=src_root,
            classes_dir=classes_dir,
            argfile=argfile,
            classpath=cp_str,
            javac_path=javac_path,
            timeout=timeout,
        )
        extra_types: set[str] = set()
        extra_pkgs: set[str] = set()
        for _ in range(3):
            if comp['ok'] or not comp.get('stderr'):
                break
            miss_pkgs, miss_fqns, _ = parse_javac_missing_refs(comp['stderr'])
            new_types = set(miss_fqns) - extra_types
            new_pkgs = set(miss_pkgs) - extra_pkgs
            if not new_types and not new_pkgs:
                break
            extra_types.update(new_types)
            extra_pkgs.update(new_pkgs)
            cp_retry, _ = resolve_classpath_for_sources(
                env=self.seed_env,
                side=side,
                src_root=src_root,
                extra_types=sorted(extra_types),
                extra_packages=sorted(extra_pkgs),
            )
            if cp_retry == cp_str:
                break
            cp_str = cp_retry
            comp = _compile_side(
                side=side,
                src_root=src_root,
                classes_dir=classes_dir,
                argfile=argfile,
                classpath=cp_str,
                javac_path=javac_path,
                timeout=timeout,
            )
        return comp

    def verify_build(self, ground_truth_payload: dict[str, Any]) -> dict[str, Any]:
        attempt_idx = len(self.build_attempts) + 1
        pfx = self.prefix
        ver_path = self.variants_dir / f'{pfx}_verification.json'
        gt_path = self.variants_dir / f'{pfx}_ground_truth.json'

        # Stage 0: validate ground_truth schema & dimension match
        try:
            gt = VariantGroundTruth.model_validate(ground_truth_payload)
        except ValidationError as exc:
            self.last_passed_sha256 = None
            self.last_skipped = False
            record = {
                'attempt': attempt_idx,
                'result': 'SCHEMA_FAILED',
                'errors': exc.errors(),
            }
            self.build_attempts.append(record)
            write_json(ver_path, {
                'status': 'schema_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        if gt.dimension != self.dimension:
            self.last_passed_sha256 = None
            self.last_skipped = False
            record = {
                'attempt': attempt_idx,
                'result': 'SCHEMA_FAILED',
                'errors': [f'Expected dimension={self.dimension}, got {gt.dimension}'],
            }
            self.build_attempts.append(record)
            write_json(ver_path, {
                'status': 'schema_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        # Clean skip path (e.g. Rule A inapplicable case)
        if not gt.applicable:
            self.last_skipped = True
            self.last_passed_sha256 = '__SKIPPED__'
            self.last_resolved_ground_truth = {
                'dimension': self.dimension,
                'variant_id': gt.variant_id,
                'granularity': gt.granularity,
                'applicable': False,
                'skip_reason': gt.skip_reason,
                'buggy': {'expected_alert': True, 'target_deleted': False, 'targets': []},
                'fixed': {'expected_alert': False, 'target_deleted': False, 'targets': []},
            }
            write_json(gt_path, self.last_resolved_ground_truth)
            record = {
                'attempt': attempt_idx,
                'result': 'SKIPPED',
                'applicable': False,
                'skip_reason': gt.skip_reason,
                'resolved_ground_truth': self.last_resolved_ground_truth,
            }
            self.build_attempts.append(record)
            write_json(ver_path, {
                'status': 'SKIPPED',
                'build_passed': True,
                'applicable': False,
                'skip_reason': gt.skip_reason,
                f'{pfx}_ground_truth_path': str(gt_path),
                'resolved_ground_truth': self.last_resolved_ground_truth,
                'build_attempts': self.build_attempts,
            })
            return record

        self.last_skipped = False
        javac_buggy = self.seed_env['sides']['buggy']['javac_path']
        javac_fixed = self.seed_env['sides']['fixed']['javac_path']

        # Stage 1: isolated on-demand javac compilation
        buggy_argfile = self.variants_dir / f'javac_{pfx}_buggy.args'
        fixed_argfile = self.variants_dir / f'javac_{pfx}_fixed.args'
        buggy_cls = self.variants_dir / f'{pfx}_buggy_classes'
        fixed_cls = self.variants_dir / f'{pfx}_fixed_classes'

        compile_timeout = remaining(self.deadline, 60)
        buggy_comp = self._compile_with_ondemand_cp(
            side='buggy', src_root=self.var_buggy_src, classes_dir=buggy_cls,
            argfile=buggy_argfile, timeout=compile_timeout,
        )
        fixed_comp = self._compile_with_ondemand_cp(
            side='fixed', src_root=self.var_fixed_src, classes_dir=fixed_cls,
            argfile=fixed_argfile, timeout=compile_timeout,
        )

        if not buggy_comp['ok'] or not fixed_comp['ok']:
            self.last_passed_sha256 = None
            record = {
                'attempt': attempt_idx,
                'result': 'COMPILE_FAILED',
                'buggy_compile': buggy_comp,
                'fixed_compile': fixed_comp,
            }
            self.build_attempts.append(record)
            write_json(ver_path, {
                'status': 'compile_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        # Stage 2: parallel CodeQL DB creation
        db_timeout = remaining(self.deadline, 180)
        buggy_db_dir = self.variants_dir / f'{pfx}_buggy_db'
        fixed_db_dir = self.variants_dir / f'{pfx}_fixed_db'
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_buggy = pool.submit(
                _create_seed_db,
                side='buggy', src_root=self.var_buggy_src, db_dir=buggy_db_dir,
                classes_dir=buggy_cls, argfile=buggy_argfile, javac_path=javac_buggy, timeout=db_timeout,
            )
            f_fixed = pool.submit(
                _create_seed_db,
                side='fixed', src_root=self.var_fixed_src, db_dir=fixed_db_dir,
                classes_dir=fixed_cls, argfile=fixed_argfile, javac_path=javac_fixed, timeout=db_timeout,
            )
            buggy_db_res = f_buggy.result()
            fixed_db_res = f_fixed.result()

        if not buggy_db_res['ok'] or not fixed_db_res['ok']:
            self.last_passed_sha256 = None
            record = {
                'attempt': attempt_idx,
                'result': 'DB_CREATE_FAILED',
                'buggy_db': buggy_db_res,
                'fixed_db': fixed_db_res,
            }
            self.build_attempts.append(record)
            write_json(ver_path, {
                'status': 'db_create_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        # Stage 3: extract callables (and call edges for Dim 2) and run dimension fidelity check
        buggy_callables = _query_db_callables(
            codeql=self.codeql, db_dir=buggy_db_dir, out_dir=self.variants_dir, tag=f'{pfx}_buggy',
        )
        fixed_callables = _query_db_callables(
            codeql=self.codeql, db_dir=fixed_db_dir, out_dir=self.variants_dir, tag=f'{pfx}_fixed',
        )

        if self.dimension == 'dim1_context_syntax':
            fidelity = check_dim1_fidelity(
                ground_truth=gt,
                buggy_callables=buggy_callables,
                fixed_callables=fixed_callables,
                v1_buggy_src=self.var_buggy_src,
                v1_fixed_src=self.var_fixed_src,
                seed_buggy_src=self.seed_buggy_src,
                seed_fixed_src=self.seed_fixed_src,
                orig_target_classes=self.orig_target_classes,
            )
        elif self.dimension == 'dim2_interproc_dependency':
            buggy_edges = _query_db_call_edges(
                codeql=self.codeql, db_dir=buggy_db_dir, out_dir=self.variants_dir, tag=f'{pfx}_buggy',
            )
            fidelity = check_dim2_fidelity(
                ground_truth=gt,
                buggy_callables=buggy_callables,
                fixed_callables=fixed_callables,
                buggy_call_edges=buggy_edges,
                v2_buggy_src=self.var_buggy_src,
                v2_fixed_src=self.var_fixed_src,
                seed_buggy_src=self.seed_buggy_src,
                seed_fixed_src=self.seed_fixed_src,
                orig_target_classes=self.orig_target_classes,
            )
        else:
            raise ValueError(f'No fidelity checker implemented for dimension: {self.dimension}')

        if not fidelity['passed']:
            self.last_passed_sha256 = None
            record = {
                'attempt': attempt_idx,
                'result': 'FIDELITY_FAILED',
                'fidelity': fidelity,
                'buggy_files': buggy_comp['files'],
                'fixed_files': fixed_comp['files'],
            }
            self.build_attempts.append(record)
            write_json(ver_path, {
                'status': 'fidelity_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        version = compute_seed_version(
            buggy_db_dir, fixed_db_dir,
            seed_buggy_src=self.var_buggy_src,
            seed_fixed_src=self.var_fixed_src,
        )
        self.last_passed_sha256 = version['seed_version']
        self.last_resolved_ground_truth = fidelity['resolved_ground_truth']
        gt_hash = hashlib.sha256(
            json.dumps(self.last_resolved_ground_truth, sort_keys=True).encode('utf-8')
        ).hexdigest()

        write_json(gt_path, self.last_resolved_ground_truth)
        record = {
            'attempt': attempt_idx,
            'result': 'PASS',
            'applicable': True,
            'variant_sha256': version['seed_version'],
            'ground_truth_sha256': gt_hash,
            'buggy_files': buggy_comp['files'],
            'fixed_files': fixed_comp['files'],
            'resolved_ground_truth': self.last_resolved_ground_truth,
            'fidelity_summary': fidelity['summary'],
        }
        self.build_attempts.append(record)
        write_json(ver_path, {
            'status': 'PASS',
            'build_passed': True,
            'applicable': True,
            'dimension': self.dimension,
            'variant_id': self.variant_id,
            'variant_sha256': version['seed_version'],
            f'{pfx}_buggy_db': str(buggy_db_dir),
            f'{pfx}_fixed_db': str(fixed_db_dir),
            f'{pfx}_buggy_src': str(self.var_buggy_src),
            f'{pfx}_fixed_src': str(self.var_fixed_src),
            f'{pfx}_ground_truth_path': str(gt_path),
            'buggy_files': buggy_comp['files'],
            'fixed_files': fixed_comp['files'],
            'resolved_ground_truth': self.last_resolved_ground_truth,
            'fidelity_summary': fidelity['summary'],
            'build_attempts': self.build_attempts,
        })
        return record

    def mark_build_failed(self, reason: str) -> None:
        write_json(self.variants_dir / f'{self.prefix}_verification.json', {
            'status': 'variant_build_failed',
            'build_passed': False,
            'dimension': self.dimension,
            'reason': reason,
            'build_attempts': self.build_attempts,
        })


__all__ = [
    'VERIFY_CALL_EDGES_QL',
    'VariantBuildVerifier',
    'check_dim1_fidelity',
    'check_dim2_fidelity',
    'resolve_variant_target',
]
