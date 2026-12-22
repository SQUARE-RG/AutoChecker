"""Standalone CLI pilot to run multi-dimension VariantAgent (Dim 1 / Dim 2) on locked seeds and test queries."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import traceback
from typing import Any

from autoql.llm import StreamingLLM
from autoql.query_agent.codeql import CodeQL
from autoql.runtime import Limits, compute_deadline, write_json, write_text

from .historical_runner import _stage_query_in_pack
from .seed_extractor import prepare_seed_environment
from .seed_inputs import load_historical_run_inputs
from .variant_agent import VariantAgent
from .variant_evaluator import evaluate_query_on_variant_pair
from .variant_prompts import DIMENSION_SPECS, get_dimension_spec
from .variant_verifier import VariantBuildVerifier

DEFAULT_SEED_PILOT_DIR = '/root/code_check/doc/reports/seed_e2e_4cves_v3'
DEFAULT_OUTPUT_DIR = '/root/code_check/doc/reports/variant_dim1_4cves'


def _extract_orig_target_classes(seed_case: dict[str, Any]) -> tuple[set[str], dict[str, Any]]:
    seed_lock = seed_case.get('seed_lock') or {}
    mapping = seed_lock.get('target_mapping') or {}
    buggy_matched = (mapping.get('buggy') or {}).get('matched_targets') or []
    fixed_map = mapping.get('fixed') or {}
    orig_classes = {t['class_name'] for t in buggy_matched if t.get('class_name')}
    seed_targets = {
        'granularity': mapping.get('granularity', 'function'),
        'buggy_targets': [
            {
                'file': t.get('seed_file'),
                'class_name': t.get('class_name'),
                'method': t.get('method'),
                'signature': t.get('signature'),
            }
            for t in buggy_matched
        ],
        'fixed_target_deleted': fixed_map.get('status') == 'target_deleted',
    }
    return orig_classes, seed_targets


def _collect_variant_files(src_root: Path) -> list[dict[str, Any]]:
    files = []
    if not src_root.is_dir():
        return files
    for p in sorted(src_root.rglob('*.java')):
        files.append({
            'relative_path': p.relative_to(src_root).as_posix(),
            'abs_path': str(p),
            'lines': len(p.read_text(encoding='utf-8', errors='replace').splitlines()),
        })
    return files


def run_variant_case(
    *,
    seed_case: dict[str, Any],
    output_root: Path,
    repo_root: Path,
    limits: Limits,
    dimension: str = 'dim1_context_syntax',
) -> dict[str, Any]:
    dim_spec = get_dimension_spec(dimension)
    pfx = dim_spec['prefix']

    case_name = seed_case['case']
    case_out = (output_root / case_name).resolve()
    case_out.mkdir(parents=True, exist_ok=True)
    writable_ws = case_out / 'workspace'
    (writable_ws / 'work' / 'variants' / f'{pfx}_buggy_src').mkdir(parents=True, exist_ok=True)
    (writable_ws / 'work' / 'variants' / f'{pfx}_fixed_src').mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    seed_lock = seed_case.get('seed_lock') or {}
    seed_buggy_src = Path(seed_lock['seed_buggy_src']).resolve()
    seed_fixed_src = Path(seed_lock['seed_fixed_src']).resolve()
    spec_path = Path(seed_case['vuln_spec_source']).resolve()
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    vuln_summary = spec['vulnerability_summary']

    hist_dir = Path(seed_case['historical_run_dir']).resolve()
    inputs = load_historical_run_inputs(hist_dir)
    task = inputs['task']
    query_path = seed_case.get('candidate_query_path') or (inputs['selected_candidate'] or {}).get('query_path')
    orig_target_classes, seed_targets = _extract_orig_target_classes(seed_case)

    record: dict[str, Any] = {
        'case': case_name,
        'cve_id': seed_case.get('cve_id'),
        'dimension': dimension,
        'variant_id': dim_spec['variant_id'],
        'prefix': pfx,
        'seed_version': seed_lock.get('seed_version'),
        'seed_buggy_src': str(seed_buggy_src),
        'seed_fixed_src': str(seed_fixed_src),
        'vuln_spec_source': str(spec_path),
        'candidate_query_path': query_path,
        'output_dir': str(case_out),
        'error': None,
    }

    deadline = compute_deadline(limits.task_wall_timeout_seconds)
    llm = None
    try:
        llm = StreamingLLM(repo_root, case_out, limits, deadline)
        codeql = CodeQL(case_out, limits, deadline)

        t_env = time.monotonic()
        seed_env = prepare_seed_environment(
            task=task,
            output_dir=case_out,
        )
        env_sec = round(time.monotonic() - t_env, 2)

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

        verifier = VariantBuildVerifier(
            output_dir=case_out,
            workspace_dir=writable_ws,
            seed_buggy_src=seed_buggy_src,
            seed_fixed_src=seed_fixed_src,
            codeql=codeql,
            seed_env=seed_env,
            orig_target_classes=orig_target_classes,
            deadline=deadline,
            dimension=dimension,
            prefix=pfx,
        )

        t_agent = time.monotonic()
        agent = VariantAgent(
            workspace_dir=writable_ws,
            output_dir=case_out,
            vulnerability_summary=vuln_summary,
            seed_buggy_src=seed_buggy_src,
            seed_fixed_src=seed_fixed_src,
            verifier=verifier,
            llm=llm,
            limits=limits,
            dimension=dimension,
            seed_targets=seed_targets,
            env_summary=env_summary,
        )
        agent_outcome = agent.run()
        agent_sec = round(time.monotonic() - t_agent, 2)

        usage_summary = (
            json.loads((case_out / 'usage_summary.json').read_text(encoding='utf-8'))
            if (case_out / 'usage_summary.json').is_file() else {}
        )

        record['agent'] = {
            'build_passed': agent_outcome['build_passed'],
            'applicable': agent_outcome.get('applicable', True),
            'error': agent_outcome.get('error'),
            'summary': agent_outcome.get('summary'),
            'model_calls': llm.counts.get('variant', 0),
            'tool_calls': agent.policy.tool_calls,
            'build_attempt_count': len(verifier.build_attempts),
            'build_attempt_results': [a.get('result') for a in verifier.build_attempts],
            'fidelity_summary': (verifier.build_attempts[-1].get('fidelity_summary') if verifier.build_attempts else None),
            'usage_variant': usage_summary.get('variant'),
        }
        record['generated_files'] = {
            'buggy': _collect_variant_files(verifier.var_buggy_src),
            'fixed': _collect_variant_files(verifier.var_fixed_src),
        }
        record['resolved_ground_truth'] = verifier.last_resolved_ground_truth

        eval_sec = 0.0
        if agent_outcome['build_passed'] and query_path and verifier.last_resolved_ground_truth:
            t_eval = time.monotonic()
            staged_q = _stage_query_in_pack(Path(query_path), Path(codeql.pack), 'historical-final.ql')
            eval_report = evaluate_query_on_variant_pair(
                codeql=codeql,
                query_path=staged_q,
                var_buggy_db=case_out / 'variants' / f'{pfx}_buggy_db',
                var_fixed_db=case_out / 'variants' / f'{pfx}_fixed_db',
                var_buggy_src=verifier.var_buggy_src,
                var_fixed_src=verifier.var_fixed_src,
                ground_truth=verifier.last_resolved_ground_truth,
                output_dir=case_out,
                dimension=dimension,
                attempt_label=1,
            )
            eval_sec = round(time.monotonic() - t_eval, 2)
            record['variant_evaluation'] = eval_report
            if dimension == 'dim1_context_syntax':
                record['dim1_evaluation'] = eval_report
        else:
            record['variant_evaluation'] = None

        record['timings_seconds'] = {
            'env_setup': env_sec,
            'variant_agent': agent_sec,
            'variant_query_eval': eval_sec,
            'total': round(time.monotonic() - started, 2),
        }
    except Exception as exc:
        record['error'] = f'{type(exc).__name__}: {exc}'
        record['traceback'] = traceback.format_exc()[-4000:]
    finally:
        if llm is not None:
            llm.close()

    write_json(case_out / 'variant_case_report.json', record)
    return record


def render_variant_pilot_markdown(results: list[dict[str, Any]], *, dimension: str = 'dim1_context_syntax') -> str:
    dim_spec = get_dimension_spec(dimension)
    pfx = dim_spec['prefix'].upper()
    vid = dim_spec['variant_id']
    lines = [
        f'# `{dimension}` (`{vid}`) VariantAgent 实测报告',
        '',
        f"- **生成时间**: `{datetime.now(timezone.utc).isoformat()}`",
        f'- **测试案例数**: `{len(results)}`',
        '',
        '## 1. 汇总总览',
        '',
        f'| CVE | Build 状态 | 构建尝试 | Model / Tool Calls | 文件数 (B/F) | {pfx} 行数 (B/F) | 历史 Query 结论 | {pfx} Buggy Hit | {pfx} Fixed Hit | 耗时 (s) | 费用 (CNY) |',
        '| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |',
    ]
    for r in results:
        ag = r.get('agent') or {}
        ev = r.get('variant_evaluation') or r.get('dim1_evaluation') or {}
        gf = r.get('generated_files') or {}
        tm = r.get('timings_seconds') or {}
        b_files = gf.get('buggy') or []
        f_files = gf.get('fixed') or []
        b_lines = sum(x['lines'] for x in b_files)
        f_lines = sum(x['lines'] for x in f_files)
        usage = ag.get('usage_variant') or {}
        cost = (usage.get('known_cost_by_currency') or {}).get('CNY')
        cost_str = f'{cost:.3f}' if isinstance(cost, (int, float)) else '-'
        build_label = 'SKIPPED' if (ag.get('build_passed') and ag.get('applicable') is False) else ('PASS' if ag.get('build_passed') else 'FAIL')
        verdict = ev.get('verdict') or ('BUILD_FAILED' if not ag.get('build_passed') else '-')
        if ev.get('failure_reason'):
            verdict = f"{verdict} (`{ev['failure_reason']}`)"
        lines.append(
            f"| `{r['case']}` | `{build_label}` "
            f"| `{' -> '.join(ag.get('build_attempt_results') or []) or 'NONE'}` "
            f"| `{ag.get('model_calls', 0)} / {ag.get('tool_calls', 0)}` "
            f"| `{len(b_files)} / {len(f_files)}` "
            f"| `{b_lines} / {f_lines}` "
            f"| {verdict} "
            f"| `{ev.get('buggy_target_hit')}` "
            f"| `{ev.get('fixed_target_hit')}` "
            f"| `{tm.get('total', 0)}` "
            f"| `{cost_str}` |"
        )
    lines.append('')
    for r in results:
        ag = r.get('agent') or {}
        ev = r.get('variant_evaluation') or r.get('dim1_evaluation') or {}
        gt = r.get('resolved_ground_truth') or {}
        summary = ag.get('summary') or {}
        fid_sum = ag.get('fidelity_summary') or {}
        lines.extend([
            f"## 2. `{r['case']}` (`{r.get('cve_id')}`)",
            f"- **Build Passed**: `{ag.get('build_passed')}` | Applicable: `{ag.get('applicable', True)}` | Attempts: `{ag.get('build_attempt_results')}`",
        ])
        if summary.get('rename_mapping'):
            lines.append(f"- **Rename Mapping**: `{json.dumps(summary['rename_mapping'], ensure_ascii=False)}`")
        if summary.get('interproc_edges'):
            lines.append(f"- **Agent Interproc Edges**: `{json.dumps(summary['interproc_edges'], ensure_ascii=False)}`")
        if fid_sum.get('new_interproc_edges'):
            lines.append(f"- **Verified DB Call Edges**: `{json.dumps(fid_sum['new_interproc_edges'], ensure_ascii=False)}`")
        if summary.get('syntax_transforms'):
            lines.append(f"- **Transforms**: `{json.dumps(summary['syntax_transforms'], ensure_ascii=False)}`")
        if gt.get('skip_reason'):
            lines.append(f"- **Skip Reason**: {gt['skip_reason']}")
        lines.extend([
            f"- **Resolved Ground Truth (buggy)**: `{json.dumps((gt.get('buggy') or {}).get('targets') or [], ensure_ascii=False)}`",
            f"- **Resolved Ground Truth (fixed)**: `deleted={(gt.get('fixed') or {}).get('target_deleted')}`, targets=`{json.dumps((gt.get('fixed') or {}).get('targets') or [], ensure_ascii=False)}`",
        ])
        if ev:
            lines.append(
                f"- **Historical Query Result**: verdict=`{ev.get('verdict')}`, "
                f"buggy_hit=`{ev.get('buggy_target_hit')}` (non_target=`{ev.get('buggy_non_target_alerts')}`), "
                f"fixed_hit=`{ev.get('fixed_target_hit')}` (non_target=`{ev.get('fixed_non_target_alerts')}`)"
            )
            if ev.get('repair_feedback'):
                lines.append(f"- **Repair Feedback**: {ev['repair_feedback']}")
        if r.get('error'):
            lines.append(f"- **Error**: `{r['error']}`")
        lines.append('')
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run multi-dimension VariantAgent pilot on locked seeds.')
    parser.add_argument('--dimension', default='dim1_context_syntax', choices=sorted(DIMENSION_SPECS.keys()))
    parser.add_argument('--seed-pilot-dir', default=DEFAULT_SEED_PILOT_DIR)
    parser.add_argument('--output', default=DEFAULT_OUTPUT_DIR)
    parser.add_argument('--repo-root', default='/root/code_check')
    parser.add_argument('--cases', nargs='*', default=None, help='Optional subset of case names to run.')
    args = parser.parse_args(argv)

    seed_summary_path = Path(args.seed_pilot_dir).resolve() / 'pilot_summary.json'
    seed_summary = json.loads(seed_summary_path.read_text(encoding='utf-8'))
    seed_cases = seed_summary.get('results') or []
    if args.cases:
        want = set(args.cases)
        seed_cases = [c for c in seed_cases if c.get('case') in want]

    output_root = Path(args.output).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    repo_root = Path(args.repo_root).resolve()
    limits = Limits()

    results: list[dict[str, Any]] = []
    for seed_case in seed_cases:
        print(f"[variant_pilot:{args.dimension}] === Starting {seed_case['case']} ===", flush=True)
        res = run_variant_case(
            seed_case=seed_case,
            output_root=output_root,
            repo_root=repo_root,
            limits=limits,
            dimension=args.dimension,
        )
        results.append(res)
        ag = res.get('agent') or {}
        ev = res.get('variant_evaluation') or {}
        print(
            f"[variant_pilot:{args.dimension}] Done {seed_case['case']}: "
            f"build_passed={ag.get('build_passed')}, applicable={ag.get('applicable')}, "
            f"verdict={ev.get('verdict')}, total={res.get('timings_seconds', {}).get('total')}s",
            flush=True,
        )

    write_json(output_root / 'variant_pilot_summary.json', {'dimension': args.dimension, 'results': results})
    write_text(output_root / 'variant_pilot_report.md', render_variant_pilot_markdown(results, dimension=args.dimension))
    print(f'[variant_pilot:{args.dimension}] Wrote summary to {output_root}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
