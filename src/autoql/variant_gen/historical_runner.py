"""Historical autoql_runs replay, audit, and per-case Markdown/JSON reporting."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from autoql.query_agent.codeql import CodeQL
from autoql.query_agent.evaluator import Evaluator
from autoql.runtime import Limits, compute_deadline, write_json, write_text

from .schemas import (
    STATUS_ANCHOR_ALIGNED,
    STATUS_ANCHOR_UNALIGNED_UNDETERMINED,
    STATUS_ORIGINAL_NOT_VERIFIED,
    STATUS_SEED_BUILD_FAILED,
    STATUS_SEED_INPUTS_MISSING,
    STATUS_SEED_QUERY_EXEC_FAILED,
    make_not_evaluated_four_dim,
)
from .seed_alignment import SeedAlignmentVerifier, summarize_original_evaluation
from .seed_inputs import (
    load_historical_run_inputs,
    load_structure_csv,
    sha256_file,
)
from .variant_gate import VariantGenerationGate


def _slugify(value: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]+', '_', value).strip('_') or 'case'


_SKIP_WALK_DIRS = frozenset({
    'workspace',
    'attempts',
    'ql',
    'codeql_logs',
    'evidence_ast',
    'calls',
    'variants',
    'logs',
    '__pycache__',
    '.git',
})


def discover_historical_run_dirs(runs_root: Path | str) -> list[Path]:
    """Find all historical run directories containing result.json or manifest.json."""
    root = Path(runs_root).resolve()
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        if 'result.json' in filenames or 'manifest.json' in filenames:
            found.append(current.resolve())
            # Do not descend into a run directory's subtrees
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS)
    return sorted(found, key=lambda p: str(p.relative_to(root)))


def _stage_query_in_pack(query_path: Path, pack_dir: Path, staged_name: str) -> Path:
    """Copy a query byte-identically into a CodeQL pack so `import java` resolves."""
    orig_bytes = query_path.read_bytes()
    orig_sha = sha256_file(query_path)
    staged = pack_dir / staged_name
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(orig_bytes)
    if sha256_file(staged) != orig_sha:
        raise RuntimeError('Staged query SHA-256 mismatch')
    return staged


def _build_original_evaluator(inputs: dict[str, Any], codeql: CodeQL | None = None) -> Evaluator | None:
    task = inputs.get('task')
    if task is None:
        return None
    run_path = Path(inputs['run_dir'])
    buggy_csv = run_path / 'buggy-structure.csv'
    fixed_csv = run_path / 'fixed-structure.csv'
    try:
        if buggy_csv.is_file() and fixed_csv.is_file():
            buggy_methods = load_structure_csv(buggy_csv)
            fixed_methods = load_structure_csv(fixed_csv)
        elif codeql is not None and inputs['original_buggy_db'] and inputs['original_fixed_db']:
            buggy_methods = codeql.structure(task.buggy_db_path, 'buggy')
            fixed_methods = codeql.structure(task.fixed_db_path, 'fixed')
        else:
            return None
        return Evaluator(task, buggy_methods, fixed_methods)
    except Exception:
        return None


def audit_historical_run(
    run_dir: Path | str,
    *,
    output_dir: Path | str,
    case_label: str | None = None,
    query_override: Path | str | None = None,
    extra_query: Path | str | None = None,
    seed_buggy_db: Path | str | None = None,
    seed_fixed_db: Path | str | None = None,
    seed_buggy_src: Path | str | None = None,
    seed_fixed_src: Path | str | None = None,
    seed_verification_path: Path | str | None = None,
    seed_target_mapping_path: Path | str | None = None,
    rerun_original: bool = False,
    limits: Limits | None = None,
    codeql_factory=None,
) -> dict[str, Any]:
    """Audit and (when inputs exist) sequentially verify one historical run."""
    run_path = Path(run_dir).resolve()
    out_root = Path(output_dir).resolve()
    label = case_label or run_path.name
    case_out = out_root / 'cases' / _slugify(label)
    case_out.mkdir(parents=True, exist_ok=True)
    limits = limits or Limits()

    inputs = load_historical_run_inputs(
        run_path,
        query_override=query_override,
        seed_buggy_db=seed_buggy_db,
        seed_fixed_db=seed_fixed_db,
        seed_buggy_src=seed_buggy_src,
        seed_fixed_src=seed_fixed_src,
        seed_verification_path=seed_verification_path,
        seed_target_mapping_path=seed_target_mapping_path,
    )

    seed_bundle = inputs['seed_bundle']
    selected = inputs['selected_candidate']
    orig_eval = selected['original_evaluation']
    orig_summary = summarize_original_evaluation(orig_eval)
    query_path = selected['query_path']
    query_sha256 = selected['query_sha256']

    needs_codeql = bool(
        (seed_bundle.databases_ready and seed_bundle.build_status != STATUS_SEED_BUILD_FAILED)
        or rerun_original
        or extra_query is not None
    )

    codeql = None
    if needs_codeql:
        deadline = compute_deadline(limits.task_wall_timeout_seconds)
        if codeql_factory is not None:
            codeql = codeql_factory(case_out, limits, deadline)
        else:
            codeql = CodeQL(case_out, limits, deadline)

    evaluator = _build_original_evaluator(inputs, codeql=codeql)
    original_targets = evaluator if evaluator is not None else inputs['original_targets']

    def _run_one_query(qpath_str: str, q_orig_eval: dict[str, Any] | None, attempt_tag: int, force_orig: bool, gate: VariantGenerationGate | None) -> dict[str, Any]:
        qpath = Path(qpath_str).resolve()
        staged_path = qpath
        if codeql is not None and hasattr(codeql, 'pack'):
            staged_path = _stage_query_in_pack(qpath, Path(codeql.pack), f'historical-{attempt_tag}.ql')

        # Step 1: Ensure original verification conclusion exists (or rerun on original DBs)
        effective_orig_eval = q_orig_eval
        orig_exec_error = None
        if force_orig or effective_orig_eval is None:
            if codeql is not None and inputs.get('task') is not None and evaluator is not None:
                verifier = SeedAlignmentVerifier(
                    codeql=codeql,
                    output_dir=case_out,
                    original_targets=evaluator,
                    evaluator=evaluator,
                    task=inputs['task'],
                )
                effective_orig_eval, orig_exec_error = verifier._run_original_verification(
                    str(staged_path), str(attempt_tag))
                if effective_orig_eval is not None:
                    write_json(
                        case_out / 'attempts' / str(attempt_tag) / 'original_evaluation.json',
                        effective_orig_eval,
                    )

        if effective_orig_eval is None:
            return {
                'status': STATUS_ORIGINAL_NOT_VERIFIED if orig_exec_error else STATUS_SEED_INPUTS_MISSING,
                'anchor_aligned': False,
                'original_verified': False,
                'original_evaluation_summary': None,
                'original_exec_error': orig_exec_error,
                'query_path': str(qpath),
                'query_sha256': sha256_file(qpath),
                'seed_alignment': {
                    'status': STATUS_ORIGINAL_NOT_VERIFIED if orig_exec_error else STATUS_SEED_INPUTS_MISSING,
                    'anchor_aligned': False,
                    'original_verified': False,
                    'seed_executed': False,
                    'missing_items': list(inputs['missing_items']),
                },
                'seed_lock': None,
                'variant_generation': {
                    'entered': False,
                    'status': 'blocked',
                    'reason': STATUS_ORIGINAL_NOT_VERIFIED if orig_exec_error else STATUS_SEED_INPUTS_MISSING,
                    'locked_seed_version': None,
                    'reused_locked_seed': False,
                },
                'four_dim_evaluation': make_not_evaluated_four_dim(
                    STATUS_ORIGINAL_NOT_VERIFIED if orig_exec_error else STATUS_SEED_INPUTS_MISSING
                ),
            }

        if not effective_orig_eval.get('verified'):
            return {
                'status': STATUS_ORIGINAL_NOT_VERIFIED,
                'anchor_aligned': False,
                'original_verified': False,
                'original_evaluation_summary': summarize_original_evaluation(effective_orig_eval),
                'original_exec_error': orig_exec_error,
                'query_path': str(qpath),
                'query_sha256': sha256_file(qpath),
                'seed_alignment': {
                    'status': STATUS_ORIGINAL_NOT_VERIFIED,
                    'anchor_aligned': False,
                    'original_verified': False,
                    'seed_executed': False,
                    'missing_items': list(inputs['missing_items']),
                },
                'seed_lock': None,
                'variant_generation': {
                    'entered': False,
                    'status': 'blocked',
                    'reason': STATUS_ORIGINAL_NOT_VERIFIED,
                    'locked_seed_version': None,
                    'reused_locked_seed': False,
                },
                'four_dim_evaluation': make_not_evaluated_four_dim(STATUS_ORIGINAL_NOT_VERIFIED),
            }

        # Step 2: Original verified == True -> evaluate through VariantGenerationGate
        if gate is None:
            status = (
                STATUS_SEED_BUILD_FAILED
                if seed_bundle.build_status == STATUS_SEED_BUILD_FAILED
                else STATUS_SEED_INPUTS_MISSING
            )
            return {
                'status': status,
                'anchor_aligned': False,
                'original_verified': True,
                'original_evaluation_summary': summarize_original_evaluation(effective_orig_eval),
                'original_exec_error': None,
                'query_path': str(qpath),
                'query_sha256': sha256_file(qpath),
                'seed_alignment': {
                    'status': status,
                    'anchor_aligned': False,
                    'original_verified': True,
                    'query_path': str(qpath),
                    'query_sha256': sha256_file(qpath),
                    'seed_version': seed_bundle.seed_version,
                    'seed_buggy_db': seed_bundle.seed_buggy_db,
                    'seed_fixed_db': seed_bundle.seed_fixed_db,
                    'seed_executed': False,
                    'target_mapping': None,
                    'seed_buggy': None,
                    'seed_fixed': None,
                    'non_target_alerts': None,
                    'missing_items': list(inputs['missing_items']),
                },
                'seed_lock': None,
                'variant_generation': {
                    'entered': False,
                    'status': 'skipped',
                    'reason': status,
                    'locked_seed_version': None,
                    'reused_locked_seed': False,
                },
                'four_dim_evaluation': make_not_evaluated_four_dim(status),
            }

        gate_outcome = gate.evaluate_candidate(
            candidate=attempt_tag,
            query_path=str(staged_path),
            query_code=qpath.read_text(encoding='utf-8'),
            original_evaluation=effective_orig_eval,
        )
        # Preserve original user-visible query_path alongside staged path
        if isinstance(gate_outcome.get('seed_alignment'), dict):
            gate_outcome['seed_alignment']['source_query_path'] = str(qpath)
        return {
            'status': gate_outcome['status'],
            'anchor_aligned': gate_outcome['anchor_aligned'],
            'original_verified': True,
            'original_evaluation_summary': summarize_original_evaluation(effective_orig_eval),
            'original_exec_error': None,
            'query_path': str(qpath),
            'query_sha256': sha256_file(qpath),
            'seed_alignment': gate_outcome['seed_alignment'],
            'seed_lock': gate_outcome['seed_lock'],
            'variant_generation': gate_outcome['variant_generation'],
            'four_dim_evaluation': gate_outcome['four_dim_evaluation'],
        }

    gate: VariantGenerationGate | None = None
    if codeql is not None and seed_bundle.databases_ready:
        gate = VariantGenerationGate(
            output_dir=case_out,
            codeql=codeql,
            evaluator=original_targets,
            limits=limits,
            task=inputs.get('task'),
            seed_buggy_db=seed_bundle.seed_buggy_db,
            seed_fixed_db=seed_bundle.seed_fixed_db,
            seed_buggy_src=seed_bundle.seed_buggy_src,
            seed_fixed_src=seed_bundle.seed_fixed_src,
            seed_verification_path=seed_bundle.seed_verification_path,
            seed_target_mapping_path=seed_bundle.seed_target_mapping_path,
        )

    if query_path is None:
        primary_outcome = {
            'status': STATUS_SEED_INPUTS_MISSING,
            'anchor_aligned': False,
            'original_verified': False,
            'original_evaluation_summary': orig_summary,
            'original_exec_error': None,
            'query_path': None,
            'query_sha256': None,
            'seed_alignment': {
                'status': STATUS_SEED_INPUTS_MISSING,
                'anchor_aligned': False,
                'original_verified': False,
                'seed_executed': False,
                'missing_items': list(inputs['missing_items']),
            },
            'seed_lock': None,
            'variant_generation': {
                'entered': False,
                'status': 'skipped',
                'reason': STATUS_SEED_INPUTS_MISSING,
                'locked_seed_version': None,
                'reused_locked_seed': False,
            },
            'four_dim_evaluation': make_not_evaluated_four_dim(STATUS_SEED_INPUTS_MISSING),
        }
    else:
        primary_outcome = _run_one_query(
            query_path,
            orig_eval,
            attempt_tag=selected['attempt'] or 1,
            force_orig=rerun_original,
            gate=gate,
        )

    supplemental_outcome = None
    if extra_query is not None and not primary_outcome['anchor_aligned']:
        extra_path = Path(extra_query).resolve()
        if extra_path.is_file():
            supplemental_outcome = _run_one_query(
                str(extra_path),
                None,
                attempt_tag=99,
                force_orig=True,
                gate=gate,
            )

    active_outcome = (
        supplemental_outcome
        if supplemental_outcome is not None and supplemental_outcome['anchor_aligned']
        else primary_outcome
    )

    # Merge missing_items from input discovery and alignment execution (deduplicated by code+message)
    all_missing: list[dict[str, Any]] = []
    seen_missing = set()
    for src_list in (
        inputs['missing_items'],
        (active_outcome.get('seed_alignment') or {}).get('missing_items') or [],
    ):
        for item in src_list:
            key = (item.get('code'), item.get('message'))
            if key in seen_missing:
                continue
            seen_missing.add(key)
            all_missing.append(item)

    case_report = {
        'case_label': label,
        'run_dir': str(run_path),
        'cve_id': inputs['cve_id'],
        'historical_run_status': inputs['result_final_status'],
        'inputs': {
            'vuln_spec_present': inputs['vuln_spec_present'],
            'vuln_spec_path': inputs['vuln_spec_path'],
            'evidence_count': len((inputs['vuln_spec'] or {}).get('evidence', [])),
            'original_buggy_db_ready': inputs['original_buggy_db'] is not None,
            'original_fixed_db_ready': inputs['original_fixed_db'] is not None,
            'original_targets_available': inputs['original_targets']['available'],
            'original_targets_granularity': inputs['original_targets']['granularity'],
            'original_fixed_mapping_unresolved': inputs['original_targets']['mapping_unknown'],
            'original_buggy_target_count': len(inputs['original_targets']['buggy_targets']),
            'original_fixed_target_count': len(inputs['original_targets']['fixed_targets']),
            'original_deleted_target_count': len(inputs['original_targets']['deleted_targets']),
            'original_buggy_targets': [
                {
                    'file': t['file'],
                    'class_name': t['class_name'],
                    'signature': t['signature'],
                }
                for t in inputs['original_targets']['buggy_targets']
            ],
            'original_deleted_targets': [
                {
                    'file': t['file'],
                    'class_name': t['class_name'],
                    'signature': t['signature'],
                }
                for t in inputs['original_targets']['deleted_targets']
            ],
            'candidate_source': selected['source'],
            'candidate_query_path': query_path,
            'candidate_query_sha256': query_sha256,
            'candidate_attempt_count': len(inputs['candidates']),
            'original_evaluation_path': selected['original_evaluation_path'],
            'seed_buggy_db': seed_bundle.seed_buggy_db,
            'seed_fixed_db': seed_bundle.seed_fixed_db,
            'seed_buggy_db_ready': seed_bundle.buggy_db_meta is not None,
            'seed_fixed_db_ready': seed_bundle.fixed_db_meta is not None,
            'seed_version': seed_bundle.seed_version,
            'seed_version_basis': seed_bundle.seed_version_basis,
            'seed_build_status': seed_bundle.build_status,
        },
        'missing_items': all_missing,
        'primary_result': primary_outcome,
        'supplemental_query_result': supplemental_outcome,
        'final_status': active_outcome['status'],
        'anchor_aligned': active_outcome['anchor_aligned'],
        'original_verified': active_outcome['original_verified'],
        'original_evaluation_summary': active_outcome['original_evaluation_summary'],
        'seed_alignment': active_outcome['seed_alignment'],
        'seed_lock': active_outcome['seed_lock'],
        'variant_generation': active_outcome['variant_generation'],
        'four_dim_evaluation': active_outcome['four_dim_evaluation'],
        'case_output_dir': str(case_out),
    }
    write_json(case_out / 'case_report.json', case_report)
    return case_report


def render_historical_markdown_report(summary: dict[str, Any]) -> str:
    """Render a concise, evidence-backed Markdown report for all audited cases."""
    lines = [
        '# Seed Dual-DB Verification & Variant Generation Gate Report',
        '',
        f"- **Generated at**: `{summary['generated_at']}`",
        f"- **Output directory**: `{summary['output_dir']}`",
        f"- **Rerun command**: `{summary['rerun_command']}`",
        f"- **Total audited cases**: {summary['counts']['total_cases']}",
        f"- **End-to-end acceptance (existing seeds)**: `{summary['acceptance']['status']}`",
        '',
        '## Summary Counts',
        '',
        '| Metric | Count |',
        '| :--- | ---: |',
    ]
    for key, value in summary['counts'].items():
        if isinstance(value, dict):
            continue
        lines.append(f'| `{key}` | {value} |')

    lines.extend(['', '### Final Status Distribution', '', '| Final Status | Count |', '| :--- | ---: |'])
    for status, count in sorted(summary['counts']['by_final_status'].items()):
        lines.append(f'| `{status}` | {count} |')

    lines.extend(['', '## Acceptance Check', ''])
    acc = summary['acceptance']
    lines.append(f"- Reproducible 4-DB aligned case (existing seed): `{acc['has_reproducible_4db_aligned_case']}` ({acc['aligned_cases']})")
    lines.append(f"- Original-pass but seed-unaligned gated case (existing seed): `{acc['has_original_pass_seed_unaligned_case']}` ({acc['original_pass_seed_unaligned_cases']})")
    if acc['missing_reasons']:
        lines.append('- Missing acceptance items:')
        for reason in acc['missing_reasons']:
            lines.append(f'  - {reason}')

    lines.extend([
        '',
        '## Per-Case Results',
        '',
        '| Case | CVE | vuln_spec | Candidate | Orig Verified | Seed DBs | Seed Buggy Hit / Non-Target | Seed Fixed Hit / Non-Target | Final Status | Variant Gate | 4-Dim Status | Missing Items |',
        '| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- | :---: | :--- | :--- |',
    ])
    for case in summary['cases']:
        inp = case['inputs']
        align = case.get('seed_alignment') or {}
        sb = align.get('seed_buggy')
        sf = align.get('seed_fixed')
        sb_str = f"{sb['target_hit']} / {sb['non_target_alert_count']}" if isinstance(sb, dict) else 'N/A'
        sf_str = f"{sf['target_hit']} / {sf['non_target_alert_count']}" if isinstance(sf, dict) else 'N/A'
        seed_dbs = f"{'Y' if inp['seed_buggy_db_ready'] else 'N'}/{'Y' if inp['seed_fixed_db_ready'] else 'N'}"
        miss_codes = ', '.join(sorted({m['code'] for m in case['missing_items']})) or '-'
        vg = 'ENTER' if (case.get('variant_generation') or {}).get('entered') else 'BLOCKED'
        four_dim = (case.get('four_dim_evaluation') or {}).get('status', 'not_evaluated')
        lines.append(
            f"| `{case['case_label']}` | `{case['cve_id'] or '?'}` | "
            f"{'Y' if inp['vuln_spec_present'] else 'N'} | `{inp['candidate_source']}` | "
            f"{case['original_verified']} | `{seed_dbs}` | `{sb_str}` | `{sf_str}` | "
            f"`{case['final_status']}` | `{vg}` | `{four_dim}` | `{miss_codes}` |"
        )

    lines.extend(['', '## Detailed Missing Items & Target Mappings', ''])
    for case in summary['cases']:
        lines.append(f"### {case['case_label']} (`{case['cve_id'] or 'unknown'}`)")
        lines.append(f"- Run dir: `{case['run_dir']}`")
        lines.append(f"- Historical status: `{case['historical_run_status']}`")
        lines.append(f"- Candidate query: `{case['inputs']['candidate_query_path']}` (sha256: `{case['inputs']['candidate_query_sha256']}`)")
        orig_sum = case.get('original_evaluation_summary')
        if orig_sum:
            lines.append(
                f"- Original differential verdict: `verified={orig_sum['verified']}`, "
                f"`fixed_target_status={orig_sum['fixed_target_status']}`, "
                f"`buggy_target_hit={orig_sum['buggy_target_hit']}` (`num_results={orig_sum['buggy_num_results']}`), "
                f"`fixed_target_hit={orig_sum['fixed_target_hit']}` (`num_results={orig_sum['fixed_num_results']}`)"
            )
        else:
            lines.append('- Original differential verdict: `missing`')
        orig_targets = case['inputs'].get('original_buggy_targets') or []
        if orig_targets:
            rendered_targets = ', '.join(
                f"`{t['class_name']}.{t['signature']}` (`{t['file']}`)"
                for t in orig_targets
            )
            lines.append(f'- Original ground-truth targets: {rendered_targets}')
        align = case.get('seed_alignment') or {}
        if align.get('target_mapping'):
            tm = align['target_mapping']
            lines.append(
                f"- Seed target mapping: `complete={tm['complete']}`, "
                f"`buggy={tm['buggy']['status']}` ({len(tm['buggy']['matched_targets'])} mapped), "
                f"`fixed={tm['fixed']['status']}` ({len(tm['fixed']['matched_targets'])} mapped, {len(tm['fixed']['deleted_targets'])} deleted)"
            )
        if isinstance(align.get('seed_buggy'), dict) and isinstance(align.get('seed_fixed'), dict):
            sb, sf = align['seed_buggy'], align['seed_fixed']
            lines.append(
                f"- Seed dual-DB results: "
                f"`seed_buggy`: target_hit=`{sb['target_hit']}` (target={sb['target_alert_count']}, non_target={sb['non_target_alert_count']}, total={sb['total_alerts']}); "
                f"`seed_fixed`: target_hit=`{sf['target_hit']}` (`{sf['target_status']}`, target={sf['target_alert_count']}, non_target={sf['non_target_alert_count']}, total={sf['total_alerts']})"
            )
        lines.append(f"- Final status: `{case['final_status']}` | Variant gate entered: `{(case.get('variant_generation') or {}).get('entered')}` | 4-dim: `{(case.get('four_dim_evaluation') or {}).get('status')}`")
        if case['missing_items']:
            lines.append('- Missing items:')
            for m in case['missing_items']:
                lines.append(f"  - `{m['code']}`: {m['message']}")
        if case.get('supplemental_query_result'):
            sup = case['supplemental_query_result']
            lines.append(
                f"- Supplemental query: `{sup['query_path']}` -> `original_verified={sup['original_verified']}`, "
                f"`status={sup['status']}`, `anchor_aligned={sup['anchor_aligned']}`"
            )
        lines.append('')
    return '\n'.join(lines) + '\n'


def audit_historical_runs(
    run_dirs: list[Path | str],
    *,
    output_dir: Path | str,
    runs_root: Path | str | None = None,
    rerun_command: str = '',
    query_override: Path | str | None = None,
    extra_query: Path | str | None = None,
    seed_buggy_db: Path | str | None = None,
    seed_fixed_db: Path | str | None = None,
    seed_buggy_src: Path | str | None = None,
    seed_fixed_src: Path | str | None = None,
    seed_verification_path: Path | str | None = None,
    seed_target_mapping_path: Path | str | None = None,
    rerun_original: bool = False,
    limits: Limits | None = None,
    codeql_factory=None,
) -> dict[str, Any]:
    """Audit a batch of historical runs and write JSON + Markdown summary reports."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    root_path = Path(runs_root).resolve() if runs_root else None

    cases = []
    for raw_dir in run_dirs:
        run_path = Path(raw_dir).resolve()
        if root_path is not None:
            try:
                label = str(run_path.relative_to(root_path))
            except ValueError:
                label = run_path.name
        else:
            label = run_path.name
        case_report = audit_historical_run(
            run_path,
            output_dir=out_root,
            case_label=label,
            query_override=query_override,
            extra_query=extra_query,
            seed_buggy_db=seed_buggy_db,
            seed_fixed_db=seed_fixed_db,
            seed_buggy_src=seed_buggy_src,
            seed_fixed_src=seed_fixed_src,
            seed_verification_path=seed_verification_path,
            seed_target_mapping_path=seed_target_mapping_path,
            rerun_original=rerun_original,
            limits=limits,
            codeql_factory=codeql_factory,
        )
        cases.append(case_report)

    by_status: dict[str, int] = {}
    for c in cases:
        st = c['final_status']
        by_status[st] = by_status.get(st, 0) + 1

    aligned_cases = [c['case_label'] for c in cases if c['final_status'] == STATUS_ANCHOR_ALIGNED]
    unaligned_after_orig_pass = [
        c['case_label']
        for c in cases
        if c['original_verified']
        and c['final_status'] in (STATUS_ANCHOR_UNALIGNED_UNDETERMINED, STATUS_SEED_QUERY_EXEC_FAILED)
        and not (c.get('variant_generation') or {}).get('entered')
    ]

    missing_reasons = []
    if not aligned_cases:
        missing_reasons.append(
            'No historical case with existing seed_buggy_db and seed_fixed_db achieved 4-DB anchor_aligned.'
        )
    if not unaligned_after_orig_pass:
        missing_reasons.append(
            'No historical case with existing seed_buggy_db and seed_fixed_db passed original 2-DB verification and failed seed alignment (anchor_unaligned_undetermined / seed_query_exec_failed).'
        )

    counts = {
        'total_cases': len(cases),
        'with_vuln_spec': sum(1 for c in cases if c['inputs']['vuln_spec_present']),
        'with_candidate_query': sum(1 for c in cases if c['inputs']['candidate_query_path']),
        'with_original_evaluation_report': sum(1 for c in cases if c['original_evaluation_summary'] is not None),
        'original_verified_cases': sum(1 for c in cases if c['original_verified']),
        'with_existing_seed_dbs': sum(
            1 for c in cases if c['inputs']['seed_buggy_db_ready'] and c['inputs']['seed_fixed_db_ready']
        ),
        'with_complete_seed_target_mapping': sum(
            1 for c in cases if ((c.get('seed_alignment') or {}).get('target_mapping') or {}).get('complete')
        ),
        'anchor_aligned_cases': len(aligned_cases),
        'original_pass_seed_unaligned_cases': len(unaligned_after_orig_pass),
        'by_final_status': by_status,
    }

    summary = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'output_dir': str(out_root),
        'rerun_command': rerun_command,
        'counts': counts,
        'acceptance': {
            'status': 'complete' if not missing_reasons else 'incomplete',
            'has_reproducible_4db_aligned_case': bool(aligned_cases),
            'has_original_pass_seed_unaligned_case': bool(unaligned_after_orig_pass),
            'aligned_cases': aligned_cases,
            'original_pass_seed_unaligned_cases': unaligned_after_orig_pass,
            'missing_reasons': missing_reasons,
        },
        'cases': cases,
    }
    write_json(out_root / 'seed_alignment_summary.json', summary)
    write_text(out_root / 'seed_alignment_report.md', render_historical_markdown_report(summary))
    return summary
