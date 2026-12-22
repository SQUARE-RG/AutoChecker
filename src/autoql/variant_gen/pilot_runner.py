"""Run the end-to-end (AnalysisAgent -> simplified SeedAgent -> 4-DB alignment) pilot on selected CVEs."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import traceback
from typing import Any

from autoql.analysis_agent.agent import AnalysisAgent
from autoql.analysis_agent.evidence_registry import EvidenceRegistry
from autoql.analysis_agent.vulnerability_metadata import load_vulnerability_metadata
from autoql.llm import StreamingLLM
from autoql.query_agent.codeql import CodeQL
from autoql.query_agent.evaluator import Evaluator
from autoql.runtime import Limits, compute_deadline, write_json, write_text

from .historical_runner import _stage_query_in_pack
from .schemas import STATUS_SEED_BUILD_FAILED, make_not_evaluated_four_dim
from .seed_agent import SeedAgent
from .seed_extractor import prepare_seed_environment
from .seed_inputs import load_historical_run_inputs, load_structure_csv
from .seed_verifier import SeedBuildVerifier
from .variant_gate import VariantGenerationGate

DEFAULT_PILOT_RUNS = [
    '/root/code_check/autoql_runs/batch-20261126-032004/runs/001-CVE-2022-25842',
    '/root/code_check/autoql_runs/batch-20261126-032004/runs/005-CVE-2025-52520',
    '/root/code_check/autoql_runs/batch-20261126-032004/runs/011-CVE-2025-48734',
    '/root/code_check/autoql_runs/batch-20261126-032004/runs/003-CVE-2025-30177',
]


def _collect_source_stats(src_root: Path, orig_root: Path) -> list[dict[str, Any]]:
    stats = []
    if not src_root.is_dir():
        return stats
    for path in sorted(src_root.rglob('*.java')):
        rel = path.relative_to(src_root).as_posix()
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        orig_lines = None
        if orig_root.is_dir():
            matches = [p for p in orig_root.rglob(path.name) if p.as_posix().endswith('/' + rel)]
            if len(matches) == 1:
                orig_lines = len(matches[0].read_text(encoding='utf-8', errors='replace').splitlines())
        stats.append({
            'relative_path': rel,
            'abs_path': str(path),
            'seed_lines': len(lines),
            'orig_lines': orig_lines,
        })
    return stats


def _load_or_build_metadata(run_dir: Path, task: Any) -> dict[str, Any] | None:
    ctx_path = run_dir / 'analysis_context.json'
    if ctx_path.is_file():
        try:
            data = json.loads(ctx_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    try:
        return load_vulnerability_metadata(task)
    except Exception:
        return None


def run_pilot_case(
    *,
    run_dir: Path,
    pilot_root: Path,
    repo_root: Path,
    limits: Limits,
    spec_override_path: Path | None = None,
    run_analysis: bool = False,
    reuse_analysis: bool = False,
) -> dict[str, Any]:
    run_dir = run_dir.resolve()
    case_out = (pilot_root / run_dir.name).resolve()
    case_out.mkdir(parents=True, exist_ok=True)
    writable_ws = case_out / 'workspace'
    (writable_ws / 'work' / 'variants' / 'seed_buggy_src').mkdir(parents=True, exist_ok=True)
    (writable_ws / 'work' / 'variants' / 'seed_fixed_src').mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    inputs = load_historical_run_inputs(run_dir)
    task = inputs['task']
    selected = inputs['selected_candidate']
    orig_eval = selected['original_evaluation']
    query_path = selected['query_path']

    record: dict[str, Any] = {
        'case': run_dir.name,
        'cve_id': inputs['cve_id'],
        'historical_run_dir': str(run_dir),
        'pilot_output_dir': str(case_out),
        'run_analysis': run_analysis,
        'candidate_query_path': query_path,
        'original_verified': bool(orig_eval and orig_eval.get('verified')),
        'error': None,
    }
    if task is None or query_path is None or not record['original_verified']:
        record['error'] = 'Historical run missing required task or verified query'
        write_json(case_out / 'pilot_case_report.json', record)
        return record

    deadline = compute_deadline(limits.task_wall_timeout_seconds)
    llm = None
    try:
        llm = StreamingLLM(repo_root, case_out, limits, deadline)
        analysis_sec = 0.0
        analysis_stats: dict[str, Any] | None = None

        if reuse_analysis and (case_out / 'vuln_spec.json').is_file():
            spec = json.loads((case_out / 'vuln_spec.json').read_text(encoding='utf-8'))
            spec_source = str(case_out / 'vuln_spec.json')
            buggy_ev = [e for e in spec.get('evidence', []) if e.get('revision') == 'buggy']
            fix_ev = [e for e in spec.get('evidence', []) if e.get('revision') == 'fix']
            prior_rep = (
                json.loads((case_out / 'pilot_case_report.json').read_text(encoding='utf-8'))
                if (case_out / 'pilot_case_report.json').is_file() else {}
            )
            analysis_stats = prior_rep.get('analysis') or {
                'buggy_evidence_count': len(buggy_ev),
                'fix_evidence_count': len(fix_ev),
                'buggy_files': sorted({e['file'] for e in buggy_ev}),
                'fix_files': sorted({e['file'] for e in fix_ev}),
            }
        elif run_analysis:
            t_an = time.monotonic()
            isolated_task = replace(
                task,
                output_dir=str(case_out),
                workspace=str(writable_ws),
            )
            vuln_meta = _load_or_build_metadata(run_dir, isolated_task)
            if vuln_meta is not None:
                write_json(case_out / 'analysis_context.json', vuln_meta)
            registry = EvidenceRegistry(isolated_task)
            analysis_agent = AnalysisAgent(
                isolated_task,
                registry,
                llm,
                limits,
                vulnerability_metadata=vuln_meta,
                source_workspace_dir=Path(task.workspace),
            )
            spec = analysis_agent.run()
            analysis_sec = round(time.monotonic() - t_an, 2)
            spec_source = str(case_out / 'vuln_spec.json')
            buggy_ev = [e for e in spec.get('evidence', []) if e.get('revision') == 'buggy']
            fix_ev = [e for e in spec.get('evidence', []) if e.get('revision') == 'fix']
            analysis_stats = {
                'model_calls': llm.counts.get('analysis', 0),
                'tool_calls': analysis_agent.policy.calls,
                'buggy_evidence_count': len(buggy_ev),
                'fix_evidence_count': len(fix_ev),
                'buggy_files': sorted({e['file'] for e in buggy_ev}),
                'fix_files': sorted({e['file'] for e in fix_ev}),
            }
        elif spec_override_path is not None:
            spec_override_path = spec_override_path.resolve()
            spec = json.loads(spec_override_path.read_text(encoding='utf-8'))
            spec_source = str(spec_override_path)
        else:
            spec = inputs['vuln_spec']
            spec_source = str(run_dir / 'vuln_spec.json')

        if spec is None:
            record['error'] = 'Missing vuln_spec'
            write_json(case_out / 'pilot_case_report.json', record)
            return record

        write_json(case_out / 'used_vuln_spec.json', spec)
        record['vuln_spec_source'] = spec_source
        record['vuln_spec_evidence_count'] = len(spec.get('evidence', []))
        if analysis_stats is not None:
            record['analysis'] = analysis_stats

        codeql = CodeQL(case_out, limits, deadline)
        buggy_methods = load_structure_csv(run_dir / 'buggy-structure.csv')
        fixed_methods = load_structure_csv(run_dir / 'fixed-structure.csv')
        evaluator = Evaluator(task, buggy_methods, fixed_methods)

        # Step 1: Lightweight JDK + isolated worktree classpath setup (0 CodeQL, 0 LLM)
        t0 = time.monotonic()
        seed_env = prepare_seed_environment(
            task=task,
            output_dir=case_out,
        )
        env_sec = round(time.monotonic() - t0, 2)

        # Step 2 & 3: Direct SeedAgent (from vuln_spec) + simplified verify_seed_build
        t1 = time.monotonic()
        ground_truth = {
            'granularity': evaluator.granularity,
            'orig_buggy_targets': evaluator.targets,
            'orig_files': sorted(evaluator.files),
        }
        verifier = SeedBuildVerifier(
            output_dir=case_out,
            workspace_dir=writable_ws,
            codeql=codeql,
            seed_env=seed_env,
            ground_truth=ground_truth,
            deadline=deadline,
        )
        seed_deps_init = seed_env['seed_dependencies']
        env_summary = {
            side: {
                'jdk': seed_deps_init[side]['jdk'],
                'worktree_class_root_count': seed_deps_init[side]['worktree_class_root_count'],
                'worktree_jar_count': seed_deps_init[side]['worktree_jar_count'],
                'precompiled_repo_classes_mounted': bool(
                    seed_deps_init[side]['worktree_class_root_count'] or seed_deps_init[side]['worktree_jar_count']
                ),
            }
            for side in ('buggy', 'fixed')
        }
        agent = SeedAgent(
            workspace_dir=writable_ws,
            source_workspace_dir=Path(task.workspace),
            output_dir=case_out,
            spec=spec,
            env_summary=env_summary,
            verifier=verifier,
            llm=llm,
            limits=limits,
        )
        agent_res = agent.run()
        agent_sec = round(time.monotonic() - t1, 2)
        seed_deps = seed_env['seed_dependencies']

        # Step 4: Dual-DB seed alignment + optional bounded semantic regeneration
        t2 = time.monotonic()
        staged_query = _stage_query_in_pack(Path(query_path), Path(codeql.pack), 'historical-final.ql')
        gate = VariantGenerationGate(
            output_dir=case_out,
            codeql=codeql,
            evaluator=evaluator,
            limits=limits,
            task=task,
            seed_buggy_db=case_out / 'variants' / 'seed_buggy_db',
            seed_fixed_db=case_out / 'variants' / 'seed_fixed_db',
            seed_buggy_src=writable_ws / 'work' / 'variants' / 'seed_buggy_src',
            seed_fixed_src=writable_ws / 'work' / 'variants' / 'seed_fixed_src',
            seed_verification_path=case_out / 'variants' / 'seed_verification.json',
            seed_regenerator=agent.regenerate if agent_res['build_passed'] else None,
        )
        gate_outcome = gate.evaluate_candidate(
            candidate=1,
            query_path=staged_query,
            query_code=Path(query_path).read_text(encoding='utf-8'),
            original_evaluation=orig_eval,
        )
        align_sec = round(time.monotonic() - t2, 2)

        supplements_path = case_out / 'variants' / 'context_supplements.json'
        supplements = (
            json.loads(supplements_path.read_text(encoding='utf-8'))
            if supplements_path.is_file() else []
        )
        usage_path = case_out / 'usage_summary.json'
        usage_summary = (
            json.loads(usage_path.read_text(encoding='utf-8'))
            if usage_path.is_file() else {}
        )

        record.update({
            'timings_seconds': {
                'analysis': analysis_sec,
                'env_setup': env_sec,
                'seed_agent_initial': agent_sec,
                'alignment_and_regen': align_sec,
                'total': round(time.monotonic() - started, 2),
            },
            'dependencies': {
                'buggy_jdk': seed_deps['buggy']['jdk'],
                'fixed_jdk': seed_deps['fixed']['jdk'],
                'buggy_exact_worktree': len(seed_deps['buggy']['exact_worktree']),
                'buggy_heuristic_jar': len(seed_deps['buggy']['heuristic_cache_jar']),
                'buggy_heuristic_jar_names': sorted({Path(x['jar']).name for x in seed_deps['buggy']['heuristic_cache_jar']}),
                'buggy_missing_deps': seed_deps['buggy']['missing_dependency'],
                'fixed_exact_worktree': len(seed_deps['fixed']['exact_worktree']),
                'fixed_heuristic_jar': len(seed_deps['fixed']['heuristic_cache_jar']),
                'fixed_heuristic_jar_names': sorted({Path(x['jar']).name for x in seed_deps['fixed']['heuristic_cache_jar']}),
                'fixed_missing_deps': seed_deps['fixed']['missing_dependency'],
            },
            'agent': {
                'build_passed': agent_res['build_passed'],
                'agent_error': agent_res['error'],
                'summary': agent_res['summary'],
                'model_calls': llm.counts.get('seed', 0),
                'tool_calls': agent.policy.tool_calls,
                'context_supplements_count': len(supplements),
                'build_attempt_count': len(verifier.build_attempts),
                'build_attempt_results': [a['result'] for a in verifier.build_attempts],
                'usage_analysis': usage_summary.get('analysis', {}),
                'usage_seed': usage_summary.get('seed', {}),
            },
            'generated_files': {
                'buggy': _collect_source_stats(
                    writable_ws / 'work' / 'variants' / 'seed_buggy_src',
                    Path(task.workspace) / 'buggy',
                ),
                'fixed': _collect_source_stats(
                    writable_ws / 'work' / 'variants' / 'seed_fixed_src',
                    Path(task.workspace) / 'fixed',
                ),
            },
            'alignment_status': gate_outcome['status'],
            'anchor_aligned': gate_outcome['anchor_aligned'],
            'regen_count': gate_outcome['regen_count'],
            'seed_lock': gate_outcome['seed_lock'],
            'variant_generation': gate_outcome['variant_generation'],
            'four_dim_evaluation': gate_outcome['four_dim_evaluation'],
            'seed_alignment': gate_outcome['seed_alignment'],
        })
    except Exception as exc:
        record['error'] = f'{type(exc).__name__}: {exc}'
        record['traceback'] = traceback.format_exc()[-4000:]
        record['alignment_status'] = STATUS_SEED_BUILD_FAILED
        record['anchor_aligned'] = False
        record['four_dim_evaluation'] = make_not_evaluated_four_dim(STATUS_SEED_BUILD_FAILED)
    finally:
        if llm is not None:
            try:
                llm.close()
            except Exception:
                pass
    write_json(case_out / 'pilot_case_report.json', record)
    return record


def render_pilot_markdown(results: list[dict[str, Any]], output_dir: Path) -> str:
    lines = [
        '# 4-CVE End-to-End Seed Generation & Dual-DB Alignment Pilot Report',
        '',
        f'- **Generated at**: `{datetime.now(timezone.utc).isoformat()}`',
        f'- **Output directory**: `{output_dir}`',
        '',
        '## Overview Table',
        '',
        '| CVE | Analysis Ev (B/F) | JDK | Build Attempts | Seed Model / Tool | Seed Files (B/F) | Seed Lines (B/F) | Seed Buggy Hit / NT | Seed Fixed Hit / NT | Regens | Final Status | Gate |',
        '| :--- | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |',
    ]
    for r in results:
        an = r.get('analysis') or {}
        an_s = f"{an.get('buggy_evidence_count', '?')} / {an.get('fix_evidence_count', '?')}" if an else f"pre({r.get('vuln_spec_evidence_count', '?')})"
        ag = r.get('agent') or {}
        deps = r.get('dependencies') or {}
        gfiles = r.get('generated_files') or {}
        b_files = len(gfiles.get('buggy', []))
        f_files = len(gfiles.get('fixed', []))
        b_lines = sum(f['seed_lines'] for f in gfiles.get('buggy', []))
        f_lines = sum(f['seed_lines'] for f in gfiles.get('fixed', []))
        align = r.get('seed_alignment') or {}
        sb = align.get('seed_buggy')
        sf = align.get('seed_fixed')
        sb_s = f"{sb['target_hit']} / {sb['non_target_alert_count']}" if isinstance(sb, dict) else 'N/A'
        sf_s = f"{sf['target_hit']} / {sf['non_target_alert_count']}" if isinstance(sf, dict) else 'N/A'
        vg = 'ENTER' if (r.get('variant_generation') or {}).get('entered') else 'BLOCKED'
        attempts_s = ' -> '.join(ag.get('build_attempt_results') or []) or 'NONE'
        lines.append(
            f"| `{r['cve_id']}` | `{an_s}` | `{deps.get('buggy_jdk', '?')}` | `{attempts_s}` | "
            f"`{ag.get('model_calls', 0)} / {ag.get('tool_calls', 0)}` | `{b_files} / {f_files}` | `{b_lines} / {f_lines}` | "
            f"`{sb_s}` | `{sf_s}` | `{r.get('regen_count', 0)}` | `{r.get('alignment_status')}` | `{vg}` |"
        )
    lines.append('')
    for r in results:
        lines.append(f"## {r['case']} (`{r['cve_id']}`)")
        lines.append(f"- Output dir: `{r['pilot_output_dir']}`")
        if r.get('error'):
            lines.append(f"- Error: `{r['error']}`")
        if r.get('analysis'):
            lines.append(f"- AnalysisAgent: `{r['analysis']}`")
        if r.get('timings_seconds'):
            lines.append(f"- Timings (s): `{r['timings_seconds']}`")
        if r.get('dependencies'):
            lines.append(f"- Dependencies: `{r['dependencies']}`")
        if r.get('generated_files'):
            lines.append(f"- Generated files: `{r['generated_files']}`")
        lines.append(f"- Final alignment status: `{r.get('alignment_status')}` (anchor_aligned=`{r.get('anchor_aligned')}`, regens=`{r.get('regen_count', 0)}`)")
        lines.append('')
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', type=Path, action='append')
    parser.add_argument(
        '--output',
        type=Path,
        default=Path('/root/code_check/doc/reports/seed_e2e_4cves_v2'),
    )
    parser.add_argument(
        '--root',
        type=Path,
        default=Path('/root/code_check'),
    )
    parser.add_argument(
        '--spec-dir',
        type=Path,
        default=None,
        help='Optional directory containing <case_name>.json vuln_spec overrides.',
    )
    parser.add_argument(
        '--run-analysis',
        action='store_true',
        help='Run fresh AnalysisAgent (with updated prompts) before SeedAgent for full E2E evaluation.',
    )
    parser.add_argument(
        '--reuse-analysis',
        action='store_true',
        help='Reuse an already-generated vuln_spec.json inside <output>/<case>/ if present.',
    )
    args = parser.parse_args(argv)
    run_dirs = [Path(p) for p in (args.run_dir or DEFAULT_PILOT_RUNS)]
    spec_dir = args.spec_dir.resolve() if args.spec_dir is not None else None
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    limits = Limits()

    results = []
    for rd in run_dirs:
        spec_override = None
        if spec_dir is not None and not args.run_analysis and not args.reuse_analysis:
            cand = spec_dir / f'{rd.name}.json'
            if not cand.is_file():
                cand = spec_dir / rd.name / 'vuln_spec.json'
            if not cand.is_file():
                raise FileNotFoundError(f'Missing override spec for {rd.name} under {spec_dir}')
            spec_override = cand
        print(f'\n========== PILOT START: {rd.name} (run_analysis={args.run_analysis}, reuse_analysis={args.reuse_analysis}) ==========', flush=True)
        res = run_pilot_case(
            run_dir=rd,
            pilot_root=out,
            repo_root=args.root.resolve(),
            limits=limits,
            spec_override_path=spec_override,
            run_analysis=args.run_analysis,
            reuse_analysis=args.reuse_analysis,
        )
        results.append(res)
        print(
            f'========== PILOT DONE: {rd.name} | status={res.get("alignment_status")} | aligned={res.get("anchor_aligned")} ==========',
            flush=True,
        )
        write_json(out / 'pilot_summary.json', {'results': results})
        write_text(out / 'pilot_report.md', render_pilot_markdown(results, out))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
