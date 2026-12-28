#!/usr/bin/env python3
"""Aggregate RQ3 cost & efficiency metrics for AutoQL, AutoQL-Init, and QLCoder.

Strictly aligned with ``autoql_issta27/eval_plan.md`` (RQ3 & Section 4.3):
- Reads one or more AutoQL batch/run directories (automatically extracting BOTH
  ``autoql_init`` [Stage 1] and ``autoql`` [Stage 1-3] from full runs) and/or
  QLCoder output directories.
- Applies exact cross-tool token normalization (converting QLCoder's Claude CLI
  non-overlapping counts into AutoQL's inclusive ``known_input_tokens`` /
  ``known_total_tokens`` convention) and unified CNY pricing from
  ``src/llm_interface/llm_provider.py`` (preventing QLCoder's CNY-as-USD bug).
- Splits AutoQL wall time additively into Stage 1 / Stage 2 / Stage 3 using the
  explicit ``stage2.*`` spans in ``timing_summary.json`` (with automatic
  ``timing_events.jsonl`` fallback for pre-span historical runs).
- Performs data-integrity checks (``unknown_usage_requests == 0``,
  ``unknown_cost_requests == 0``, ``measurement_complete``, QLCoder
  ``parsing_errors == []``).
- Writes:
  1. ``rq3_summary.jsonl`` (Section 4.3C schema, one line per ``(tool, cve_id)``)
  2. ``rq3_per_cve.csv`` (flat per-CVE metrics for spreadsheet inspection)
  3. ``rq3_table8.md`` (Paper Table 8 Panel A & Panel B + P90 & integrity audit)
  4. ``rq3_table8.tex`` (LaTeX booktabs Table 8 Panel A & Panel B)

Examples:
    # Summarize a single full AutoQL batch (emits both AutoQL-Init and AutoQL)
    python3 autoql_scripts/aggregate_rq3.py \
        --autoql-dir autoql_runs/batch-20261228-120000 \
        --output-dir experiment/rq3_eval/batch1

    # Compare QLCoder + AutoQL-Init + AutoQL together
    python3 autoql_scripts/aggregate_rq3.py \
        --autoql-dir autoql_runs/batch-full \
        --qlcoder-dir reference/qlcoder-baseline/results_batch1 \
        --usd-rate 7.20 \
        --output-dir experiment/rq3_eval/all
"""
from __future__ import annotations

import argparse
import ast
import csv
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
CVE_RE = re.compile(r'CVE-\d{4}-\d{4,}', re.IGNORECASE)
QLCODER_DIR_RE = re.compile(r'^ql_agent_(CVE-\d{4}-\d{4,})_', re.IGNORECASE)
CONTEXT_SUFFIX_RE = re.compile(r'\[[^\]]*\]\s*$')

STAGE1_PHASES = ('analysis', 'query')
STAGE2_KNOWN_PHASES = (
    'seed',
    'router',
    'variant',
    'variant_planner',
    'variant_v2_buggy',
    'variant_v2_fixed',
    'variant_critic',
)
STAGE3_PHASES = ('query_generalization',)
STAGE2_TIMING_SPANS = (
    'stage2.seed_build',
    'stage2.seed_align_check',
    'stage2.router',
    'stage2.seed_regen',
    'stage2.variant_build',
)

DEFAULT_DEEPSEEK_RATES = {
    'input_cache_hit': 0.04,
    'input_cache_miss': 2.0,
    'output': 8.0,
}


def load_deepseek_price_table(root: Path = REPO_ROOT) -> dict[str, dict[str, float]]:
    """Read DEEPSEEK_PRICE_PER_1M_TOKENS directly from llm_provider.py without importing clients."""
    source = root / 'src' / 'llm_interface' / 'llm_provider.py'
    if not source.is_file():
        return {}
    try:
        tree = ast.parse(source.read_text(encoding='utf-8'))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == 'DEEPSEEK_PRICE_PER_1M_TOKENS'
                for t in node.targets
            ):
                table = ast.literal_eval(node.value)
                if isinstance(table, dict):
                    return {str(k).lower(): dict(v) for k, v in table.items()}
    except Exception:
        pass
    return {}


def resolve_model_price_cny(
    model_name: str,
    price_table: dict[str, dict[str, float]],
) -> dict[str, float] | None:
    """Resolve CNY-per-1M-tokens rates for a model name."""
    norm = CONTEXT_SUFFIX_RE.sub('', (model_name or '').strip()).lower()
    if not norm:
        return None
    if norm in price_table:
        return price_table[norm]
    # Handle provider suffix variations such as deepseek-v4.1-flash-261214-ark
    if 'deepseek-v4.1-flash' in norm or 'deepseek-v4-1-flash' in norm:
        return dict(DEFAULT_DEEPSEEK_RATES)
    if 'deepseek-v4-flash' in norm:
        return {'input_cache_hit': 0.05, 'input_cache_miss': 1.5, 'output': 4.5}
    return None


def compute_cost_cny_from_inclusive_tokens(
    known_input_tokens: int,
    known_cached_tokens: int,
    known_output_tokens: int,
    rates: dict[str, float],
) -> float:
    """Compute CNY cost from inclusive input/cached/output counts (eval_plan.md §4.3A)."""
    uncached = max(0, int(known_input_tokens) - int(known_cached_tokens))
    return (
        int(known_cached_tokens) * float(rates['input_cache_hit'])
        + uncached * float(rates['input_cache_miss'])
        + int(known_output_tokens) * float(rates['output'])
    ) / 1_000_000.0


def load_cve_cwe_map(root: Path = REPO_ROOT) -> dict[str, str]:
    """Load CVE -> CWE mapping from autoql_data/project_info.csv if available."""
    mapping: dict[str, str] = {}
    csv_path = root / 'autoql_data' / 'project_info.csv'
    if not csv_path.is_file():
        return mapping
    with csv_path.open('r', encoding='utf-8', newline='') as handle:
        for row in csv.DictReader(handle):
            cve = (row.get('cve_id') or '').strip().upper()
            cwe = (row.get('cwe_id') or '').strip().upper()
            if cve and cwe:
                mapping[cve] = cwe
    return mapping


def empty_phase_bucket() -> dict[str, Any]:
    return {
        'llm_calls': 0,
        'known_input_tokens': 0,
        'known_cached_tokens': 0,
        'known_output_tokens': 0,
        'known_reasoning_tokens': 0,
        'known_total_tokens': 0,
        'cost_cny': 0.0,
    }


def sum_phase_buckets(by_phase: dict[str, dict[str, Any]]) -> dict[str, Any]:
    total = empty_phase_bucket()
    for bucket in by_phase.values():
        total['llm_calls'] += int(bucket['llm_calls'])
        total['known_input_tokens'] += int(bucket['known_input_tokens'])
        total['known_cached_tokens'] += int(bucket['known_cached_tokens'])
        total['known_output_tokens'] += int(bucket['known_output_tokens'])
        total['known_reasoning_tokens'] += int(bucket['known_reasoning_tokens'])
        total['known_total_tokens'] += int(bucket['known_total_tokens'])
        total['cost_cny'] += float(bucket['cost_cny'])
    total['cost_cny'] = round(total['cost_cny'], 8)
    return total


def autoql_phase_to_stage(phase: str) -> str:
    if phase in STAGE1_PHASES:
        return 'stage1'
    if phase in STAGE3_PHASES:
        return 'stage3'
    if phase in STAGE2_KNOWN_PHASES or phase.startswith('variant'):
        return 'stage2'
    return 'stage1'


def discover_autoql_run_dirs(path: Path) -> list[Path]:
    """Accept either a single AutoQL CVE run dir or a batch directory containing runs/ or summary.json."""
    resolved = path.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f'AutoQL directory not found: {path}')

    # Single run directory?
    if any((resolved / marker).is_file() for marker in ('manifest.json', 'usage.jsonl', 'result.json')):
        return [resolved]

    found: list[Path] = []
    seen: set[Path] = set()
    summary_path = resolved / 'summary.json'
    if summary_path.is_file():
        try:
            summary = json.loads(summary_path.read_text(encoding='utf-8'))
            for item in summary.get('results') or []:
                raw_out = item.get('output_dir') or ''
                cand = Path(raw_out)
                if not cand.is_dir() and raw_out:
                    cand = resolved / 'runs' / Path(raw_out).name
                if cand.is_dir() and cand.resolve() not in seen:
                    seen.add(cand.resolve())
                    found.append(cand.resolve())
        except (OSError, json.JSONDecodeError):
            pass

    runs_dir = resolved / 'runs'
    if runs_dir.is_dir():
        for child in sorted(runs_dir.iterdir()):
            if child.is_dir() and child.resolve() not in seen:
                if any((child / m).is_file() for m in ('manifest.json', 'usage.jsonl', 'result.json')):
                    seen.add(child.resolve())
                    found.append(child.resolve())
    return found


def discover_qlcoder_run_dirs(path: Path) -> list[Path]:
    """Accept either a single QLCoder CVE output dir or a parent dir containing ql_agent_CVE-* dirs."""
    resolved = path.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f'QLCoder directory not found: {path}')

    if (
        (resolved / 'iterative_metadata.json').is_file()
        or any(resolved.glob('*_metrics.json'))
    ):
        return [resolved]

    found: list[Path] = []
    for child in sorted(resolved.iterdir()):
        if not child.is_dir():
            continue
        if (
            QLCODER_DIR_RE.match(child.name)
            or (child / 'iterative_metadata.json').is_file()
            or any(child.glob('*_metrics.json'))
        ):
            found.append(child.resolve())
    return found


def _read_json_optional(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_jsonl_optional(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except json.JSONDecodeError:
            continue
    return rows


def _estimate_legacy_stage2_seconds(
    run_dir: Path,
    refinement_sec: float,
    stage2_llm_sec: float,
) -> float:
    """Fallback Stage 2 duration estimator for runs recorded before explicit stage2.* spans."""
    events = _read_jsonl_optional(run_dir / 'timing_events.jsonl')
    if not events:
        return min(refinement_sec, stage2_llm_sec)

    # First refinement.variant_gate span start -> end of last variant-build verification span
    # (or end of first refinement.variant_gate if no finer end marker exists).
    vg_starts = [
        e for e in events
        if e.get('name') == 'refinement.variant_gate' and e.get('event') == 'start'
    ]
    if not vg_starts:
        return min(refinement_sec, stage2_llm_sec)

    first_vg = vg_starts[0]
    first_vg_id = first_vg.get('span_id')
    t_start = float(first_vg.get('timestamp', 0.0))
    vg_end = next(
        (
            e for e in events
            if e.get('span_id') == first_vg_id and e.get('event') == 'end'
        ),
        None,
    )
    if vg_end is None:
        return min(refinement_sec, stage2_llm_sec)

    t_vg_end = float(vg_end.get('timestamp', t_start))
    # Prefer the exact end of variant DB build verification before Q0 evaluation runs
    build_end_markers = [
        float(e.get('timestamp', 0.0))
        for e in events
        if e.get('event') == 'end'
        and t_start <= float(e.get('timestamp', 0.0)) <= t_vg_end
        and (
            str(e.get('name') or '').startswith('codeql.verify-variant')
            or str(e.get('name') or '').startswith('codeql.verify-seed')
            or str(e.get('name') or '').startswith('codeql.structure-seed')
            or (
                e.get('name') == 'llm.physical_request'
                and autoql_phase_to_stage(str((e.get('metadata') or {}).get('phase') or '')) == 'stage2'
            )
        )
    ]
    if build_end_markers:
        est = max(0.0, max(build_end_markers) - t_start)
        return min(refinement_sec, max(est, stage2_llm_sec))
    return min(refinement_sec, max(0.0, t_vg_end - t_start))


def parse_autoql_run(
    run_dir: Path,
    *,
    cwe_map: dict[str, str],
    price_table: dict[str, dict[str, float]],
    emit_full: bool = True,
    emit_init: bool = True,
) -> list[dict[str, Any]]:
    """Parse one AutoQL run directory into normalized RQ3 record(s) (autoql and/or autoql_init)."""
    manifest = _read_json_optional(run_dir / 'manifest.json')
    result = _read_json_optional(run_dir / 'result.json')
    gen_summary = _read_json_optional(run_dir / 'generalization_summary.json')
    budget = _read_json_optional(run_dir / 'budget.json')
    timing_summary = _read_json_optional(run_dir / 'timing_summary.json')
    usage_rows = _read_jsonl_optional(run_dir / 'usage.jsonl')

    cve_id = (manifest.get('cve_id') or '').strip().upper()
    if not cve_id:
        m = CVE_RE.search(run_dir.name)
        cve_id = m.group(0).upper() if m else run_dir.name
    cwe_id = (manifest.get('cwe_id') or cwe_map.get(cve_id) or '').strip().upper()

    model_name = ''
    for row in usage_rows:
        if row.get('configured_model'):
            model_name = str(row['configured_model'])
            break

    # Aggregate tokens, cost, LLM durations, and integrity flags from usage.jsonl (authoritative)
    by_phase: dict[str, dict[str, Any]] = {}
    llm_time_by_stage = {'stage1': 0.0, 'stage2': 0.0, 'stage3': 0.0}
    logical_ids_by_phase: dict[str, set[str]] = {}
    unknown_usage_success = 0
    unknown_cost_success = 0
    failed_physical_requests = 0

    for row in usage_rows:
        phase = str(row.get('phase') or 'unknown')
        bucket = by_phase.setdefault(phase, empty_phase_bucket())
        lid = row.get('logical_call_id')
        if lid:
            logical_ids_by_phase.setdefault(phase, set()).add(str(lid))

        stage = autoql_phase_to_stage(phase)
        dur = float(row.get('duration_seconds') or 0.0)
        llm_time_by_stage[stage] += dur

        status = row.get('status')
        if status != 'success':
            failed_physical_requests += 1
            continue

        usage = row.get('usage')
        if not isinstance(usage, dict):
            unknown_usage_success += 1
            continue

        inp = int(usage.get('input_tokens') or 0)
        out = int(usage.get('output_tokens') or 0)
        tot = int(usage.get('total_tokens') or (inp + out))
        cached = int((usage.get('input_token_details') or {}).get('cache_read') or 0)
        reas = int((usage.get('output_token_details') or {}).get('reasoning') or 0)

        cost = row.get('cost')
        if cost is None:
            rates = resolve_model_price_cny(str(row.get('configured_model') or model_name), price_table)
            if rates is not None:
                cost = compute_cost_cny_from_inclusive_tokens(inp, cached, out, rates)
            else:
                unknown_cost_success += 1
                cost = 0.0

        bucket['known_input_tokens'] += inp
        bucket['known_cached_tokens'] += cached
        bucket['known_output_tokens'] += out
        bucket['known_reasoning_tokens'] += reas
        bucket['known_total_tokens'] += tot
        bucket['cost_cny'] += float(cost)

    # Populate logical llm_calls per phase from budget.json (fallback to distinct logical_call_id)
    logical_calls = budget.get('logical_calls') if isinstance(budget.get('logical_calls'), dict) else {}
    all_phases = list(by_phase.keys())
    for ph, count in logical_calls.items():
        if int(count or 0) > 0 and ph not in by_phase:
            by_phase[ph] = empty_phase_bucket()
            all_phases.append(ph)
    for ph in all_phases:
        if ph in logical_calls and int(logical_calls[ph] or 0) > 0:
            by_phase[ph]['llm_calls'] = int(logical_calls[ph])
        else:
            by_phase[ph]['llm_calls'] = len(logical_ids_by_phase.get(ph, set()))
        by_phase[ph]['cost_cny'] = round(by_phase[ph]['cost_cny'], 8)

    # Timing breakdown (strictly additive Stage 1 + Stage 2 + Stage 3 == total)
    breakdown = timing_summary.get('breakdown') if isinstance(timing_summary.get('breakdown'), dict) else {}
    total_wall = float(
        timing_summary.get('measured_active_seconds')
        or timing_summary.get('wall_seconds')
        or 0.0
    )
    refinement_sec = float((breakdown.get('refinement') or {}).get('duration_seconds') or 0.0)
    if refinement_sec > 0.0:
        stage1_sec = max(0.0, total_wall - refinement_sec)
        has_explicit_stage2 = any(k in breakdown for k in STAGE2_TIMING_SPANS)
        if has_explicit_stage2:
            stage2_sec = sum(
                float((breakdown.get(k) or {}).get('duration_seconds') or 0.0)
                for k in STAGE2_TIMING_SPANS
            )
            timing_split_mode = 'explicit_spans'
        else:
            stage2_sec = _estimate_legacy_stage2_seconds(
                run_dir, refinement_sec, llm_time_by_stage['stage2']
            )
            timing_split_mode = 'legacy_events_fallback'
        stage2_sec = min(refinement_sec, max(0.0, stage2_sec))
        stage3_sec = max(0.0, refinement_sec - stage2_sec)
    else:
        stage1_sec = total_wall
        stage2_sec = 0.0
        stage3_sec = 0.0
        timing_split_mode = 'stage1_only'

    total_llm_sec = sum(llm_time_by_stage.values())
    total_build_sec = max(0.0, total_wall - total_llm_sec)

    # Status & iteration metadata
    raw_status = str(result.get('final_status') or gen_summary.get('final_status') or 'unknown')
    stop_reason = str(result.get('stop_reason') or gen_summary.get('stop_reason') or '')

    def _norm_status(st: str) -> str:
        if st == 'query_verified':
            return 'verified'
        if 'timeout' in st or 'budget' in st:
            return 'timeout' if 'timeout' in st else 'unverified'
        if st in ('infrastructure_error', 'error', 'unknown'):
            return 'crash'
        return 'unverified'

    q0_path = run_dir / 'target_only_verified.ql'
    final_path = run_dir / 'final.ql'
    has_stage2_or_3 = bool(
        gen_summary
        or refinement_sec > 0.0
        or any(autoql_phase_to_stage(p) in ('stage2', 'stage3') for p in by_phase)
    )
    q0_verified = q0_path.is_file() or (not has_stage2_or_3 and raw_status == 'query_verified')
    full_verified = raw_status == 'query_verified'

    q0_candidate = int(
        gen_summary.get('q0_candidate')
        or result.get('q0_candidate')
        or (result.get('candidate_count') if not has_stage2_or_3 else 0)
        or 0
    )
    total_candidates = int(
        gen_summary.get('candidate_count')
        or result.get('candidate_count')
        or result.get('attempt')
        or q0_candidate
        or 0
    )

    warnings: list[str] = []
    if unknown_usage_success > 0:
        warnings.append(f'unknown_usage_requests={unknown_usage_success}')
    if unknown_cost_success > 0:
        warnings.append(f'unknown_cost_requests={unknown_cost_success}')
    if timing_summary and not timing_summary.get('measurement_complete', True):
        warnings.append('timing_measurement_incomplete')

    records: list[dict[str, Any]] = []

    if emit_init:
        s1_by_phase = {p: dict(by_phase[p]) for p in STAGE1_PHASES if p in by_phase}
        s1_total = sum_phase_buckets(s1_by_phase)
        s1_llm = round(llm_time_by_stage['stage1'], 3)
        s1_wall = round(stage1_sec, 3)
        records.append({
            'cve_id': cve_id,
            'cwe_id': cwe_id,
            'tool': 'autoql_init',
            'model': model_name,
            'codeql_version': '2.23.3',
            'final_status': 'verified' if q0_verified else _norm_status(raw_status),
            'stop_reason': 'original_repo_verified' if q0_verified else (stop_reason or raw_status),
            'final_ql_path': str(q0_path if q0_path.is_file() else (final_path if q0_verified and final_path.is_file() else '')),
            'rule_iterations': q0_candidate or total_candidates,
            'source_dir': str(run_dir),
            'timing': {
                'total_wall_time_sec': s1_wall,
                'llm_time_sec': s1_llm,
                'analysis_build_time_sec': round(max(0.0, stage1_sec - llm_time_by_stage['stage1']), 3),
                'by_stage_sec': {
                    'stage1': s1_wall,
                    'stage2': 0.0,
                    'stage3': 0.0,
                },
                'timing_split_mode': timing_split_mode,
            },
            'usage': {
                'by_phase': s1_by_phase,
                'total': s1_total,
            },
            'integrity': {
                'unknown_usage_requests': unknown_usage_success,
                'unknown_cost_requests': unknown_cost_success,
                'failed_physical_requests': failed_physical_requests,
                'measurement_complete': bool(timing_summary.get('measurement_complete', True)),
                'warnings': list(warnings),
            },
        })

    if emit_full:
        full_total = sum_phase_buckets(by_phase)
        records.append({
            'cve_id': cve_id,
            'cwe_id': cwe_id,
            'tool': 'autoql',
            'model': model_name,
            'codeql_version': '2.23.3',
            'final_status': 'verified' if full_verified else _norm_status(raw_status),
            'stop_reason': stop_reason or raw_status,
            'final_ql_path': str(final_path if final_path.is_file() else ''),
            'rule_iterations': total_candidates,
            'source_dir': str(run_dir),
            'timing': {
                'total_wall_time_sec': round(total_wall, 3),
                'llm_time_sec': round(total_llm_sec, 3),
                'analysis_build_time_sec': round(total_build_sec, 3),
                'by_stage_sec': {
                    'stage1': round(stage1_sec, 3),
                    'stage2': round(stage2_sec, 3),
                    'stage3': round(stage3_sec, 3),
                },
                'timing_split_mode': timing_split_mode,
            },
            'usage': {
                'by_phase': by_phase,
                'total': full_total,
            },
            'integrity': {
                'unknown_usage_requests': unknown_usage_success,
                'unknown_cost_requests': unknown_cost_success,
                'failed_physical_requests': failed_physical_requests,
                'measurement_complete': bool(timing_summary.get('measurement_complete', True)),
                'warnings': list(warnings),
            },
        })

    return records


def _parse_claude_output_stream(output_path: Path) -> tuple[int, float, str, bool]:
    """Extract (num_turns, duration_sec, model_name, used_fallback) from QLCoder phase*_output.txt."""
    if not output_path.is_file():
        return 0, 0.0, '', True
    text = output_path.read_text(encoding='utf-8', errors='replace')
    result_obj: dict[str, Any] | None = None
    assistant_ids: set[str] = set()
    assistant_count = 0
    model_name = ''

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith('{'):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ev_type = obj.get('type')
        if ev_type == 'result':
            result_obj = obj
        elif ev_type == 'assistant':
            msg = obj.get('message') if isinstance(obj.get('message'), dict) else {}
            mid = msg.get('id') or obj.get('uuid')
            if mid:
                assistant_ids.add(str(mid))
            else:
                assistant_count += 1
            if not model_name and msg.get('model'):
                model_name = str(msg['model'])

    if result_obj is not None:
        num_turns = int(result_obj.get('num_turns') or 0)
        duration_sec = float(result_obj.get('duration_ms') or 0.0) / 1000.0
        model_usage = result_obj.get('modelUsage')
        if isinstance(model_usage, dict) and model_usage:
            first_key = next(iter(model_usage.keys()))
            entry = model_usage[first_key]
            if isinstance(entry, dict) and entry.get('canonicalModel'):
                model_name = str(entry['canonicalModel'])
            else:
                model_name = str(first_key)
        return num_turns, duration_sec, model_name, False

    fallback_turns = len(assistant_ids) if assistant_ids else assistant_count
    return fallback_turns, 0.0, model_name, True


def parse_qlcoder_run(
    ql_dir: Path,
    *,
    cwe_map: dict[str, str],
    price_table: dict[str, dict[str, float]],
) -> dict[str, Any]:
    """Parse one QLCoder CVE directory per eval_plan.md §4.3A–C."""
    meta_doc = _read_json_optional(ql_dir / 'iterative_metadata.json')
    am = meta_doc.get('analysis_metadata') if isinstance(meta_doc.get('analysis_metadata'), dict) else {}

    cve_id = str(am.get('cve_id') or '').strip().upper()
    if not cve_id:
        m = CVE_RE.search(ql_dir.name)
        cve_id = m.group(0).upper() if m else ql_dir.name
    cwe_id = (cwe_map.get(cve_id) or '').strip().upper()

    by_phase = {
        'phase1': empty_phase_bucket(),
        'phase2': empty_phase_bucket(),
        'phase3': empty_phase_bucket(),
    }
    by_phase_sec = {'phase1': 0.0, 'phase2': 0.0, 'phase3': 0.0}
    warnings: list[str] = []
    detected_model = ''
    parsing_errors_count = 0

    metrics_files = sorted(ql_dir.glob('*_metrics.json'))
    for mf in metrics_files:
        stem = mf.name[:-len('_metrics.json')]
        if stem.startswith('phase1'):
            target_phase = 'phase1'
        elif stem.startswith('phase2'):
            target_phase = 'phase2'
        elif stem.startswith('phase3'):
            target_phase = 'phase3'
        else:
            continue

        mdata = _read_json_optional(mf)
        api_usage = mdata.get('api_usage') if isinstance(mdata.get('api_usage'), dict) else {}
        perrs = api_usage.get('parsing_errors') or []
        if perrs:
            parsing_errors_count += len(perrs)
            warnings.append(f'{mf.name}:parsing_errors={len(perrs)}')

        out_file = ql_dir / f'{stem}_output.txt'
        turns, phase_dur, m_name, used_fallback = _parse_claude_output_stream(out_file)
        if m_name and not detected_model:
            detected_model = m_name
        if used_fallback and target_phase != 'phase2' and out_file.is_file():
            warnings.append(f'{out_file.name}:missing_result_object_fallback_turns')

        raw_in = int(api_usage.get('total_input_tokens') or 0)
        raw_cache_read = int(api_usage.get('total_cache_read_tokens') or 0)
        raw_cache_create = int(api_usage.get('total_cache_creation_tokens') or 0)
        raw_out = int(api_usage.get('total_output_tokens') or 0)

        # Eval plan §4.3A exact Claude CLI -> AutoQL inclusive conversion
        known_cached = raw_cache_read
        known_input = raw_in + raw_cache_read + raw_cache_create
        known_output = raw_out
        known_total = known_input + known_output

        rates = resolve_model_price_cny(detected_model, price_table) or dict(DEFAULT_DEEPSEEK_RATES)
        cost_cny = compute_cost_cny_from_inclusive_tokens(
            known_input, known_cached, known_output, rates
        )

        bucket = by_phase[target_phase]
        bucket['llm_calls'] += turns
        bucket['known_input_tokens'] += known_input
        bucket['known_cached_tokens'] += known_cached
        bucket['known_output_tokens'] += known_output
        bucket['known_reasoning_tokens'] += 0
        bucket['known_total_tokens'] += known_total
        bucket['cost_cny'] = round(bucket['cost_cny'] + cost_cny, 8)
        by_phase_sec[target_phase] = round(by_phase_sec[target_phase] + phase_dur, 3)

    total_usage = sum_phase_buckets(by_phase)
    total_wall = float(am.get('duration_seconds') or sum(by_phase_sec.values()))
    llm_sec = sum(by_phase_sec.values())
    build_sec = max(0.0, total_wall - llm_sec)

    iterations = am.get('iterations') if isinstance(am.get('iterations'), list) else []
    rule_iterations = int(am.get('total_iterations') or len(iterations))
    verified = bool(am.get('success', False))
    final_ql_path = ''
    for it in reversed(iterations):
        if isinstance(it, dict) and it.get('query_path'):
            if verified and not it.get('success'):
                continue
            final_ql_path = str(it['query_path'])
            break

    return {
        'cve_id': cve_id,
        'cwe_id': cwe_id,
        'tool': 'qlcoder',
        'model': detected_model,
        'codeql_version': '2.23.3',
        'final_status': 'verified' if verified else 'unverified',
        'stop_reason': 'passed_both_dbs' if verified else 'max_iteration_reached',
        'final_ql_path': final_ql_path,
        'rule_iterations': rule_iterations,
        'source_dir': str(ql_dir),
        'timing': {
            'total_wall_time_sec': round(total_wall, 3),
            'llm_time_sec': round(llm_sec, 3),
            'analysis_build_time_sec': round(build_sec, 3),
            'by_phase_sec': by_phase_sec,
        },
        'usage': {
            'by_phase': by_phase,
            'total': total_usage,
        },
        'integrity': {
            'parsing_errors': parsing_errors_count,
            'warnings': warnings,
        },
    }


def percentile(values: list[float], p: float) -> float:
    """Linear-interpolation percentile (0 <= p <= 100)."""
    if not values:
        return 0.0
    xs = sorted(float(v) for v in values)
    if len(xs) == 1:
        return xs[0]
    rank = (p / 100.0) * (len(xs) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (rank - lo)


def summarize_series(values: list[float]) -> dict[str, float]:
    if not values:
        return {'mean': 0.0, 'median': 0.0, 'p90': 0.0, 'sum': 0.0}
    return {
        'mean': statistics.fmean(values),
        'median': statistics.median(values),
        'p90': percentile(values, 90.0),
        'sum': sum(values),
    }


def _autoql_stage_usage(rec: dict[str, Any], stage: str) -> dict[str, Any]:
    by_phase = (rec.get('usage') or {}).get('by_phase') or {}
    subset = {p: b for p, b in by_phase.items() if autoql_phase_to_stage(p) == stage}
    return sum_phase_buckets(subset)


def build_table8_outputs(
    records: list[dict[str, Any]],
    *,
    usd_rate: float,
) -> tuple[str, str]:
    """Build Markdown and LaTeX representations of Paper Table 8 (Panel A & Panel B)."""
    tool_order = [
        ('qlcoder', 'QLCoder'),
        ('autoql_init', 'AutoQL-Init ($Q_0$)'),
        ('autoql', '**AutoQL**'),
    ]
    tool_latex_labels = {
        'qlcoder': 'QLCoder',
        'autoql_init': r'AutoQL-Init ($Q_0$)',
        'autoql': r'\textbf{AutoQL}',
    }

    by_tool: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_tool.setdefault(rec['tool'], []).append(rec)

    md_lines: list[str] = [
        '# RQ3 Cost & Efficiency Summary (Table 8)',
        '',
        f'- Exchange rate: `1 USD = {usd_rate:.2f} CNY`',
        f'- Total records: `{len(records)}`',
        '',
        '## Panel A: End-to-End Per-CVE Cost & Efficiency (`Mean (Med.)`)',
        '',
        '| Method | N | Verified | Wall Time (s) | LLM Calls | Total Tokens (k) | Cost (USD) | Cost / Verified (USD) |',
        '| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |',
    ]

    tex_lines: list[str] = [
        '% Auto-generated by autoql_scripts/aggregate_rq3.py',
        f'% Exchange rate: 1 USD = {usd_rate:.2f} CNY',
        r'\begin{table}[t]',
        r'\centering',
        r'\caption{RQ3: Cost and efficiency comparison (Mean (Median)).}',
        r'\label{tab:rq3-cost}',
        r'\begin{tabular}{lccccc}',
        r'\toprule',
        r'\textbf{Method} & \textbf{Wall Time (s)} & \textbf{LLM Calls} & \textbf{Total Tokens (k)} & \textbf{Cost (USD)} & \textbf{Cost / Verified (USD)} \\',
        r'\midrule',
    ]

    detail_rows: list[str] = [
        '',
        '## Detailed Distribution (Mean / Median / P90, CNY & Cache/Reasoning Shares)',
        '',
        '| Method | Wall Time s (Mean/Med/P90) | LLM Time s (Mean) | Analysis+Build s (Mean) | LLM Calls (Mean/Med/P90) | Total Tokens k (Mean/Med/P90) | Cache Hit (%) | Reasoning / Out (%) | Cost CNY (Mean/Med/P90) |',
        '| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |',
    ]

    for tool_key, label in tool_order:
        rows = by_tool.get(tool_key)
        if not rows:
            continue
        n = len(rows)
        n_verified = sum(1 for r in rows if r.get('final_status') == 'verified')
        wall_s = summarize_series([r['timing']['total_wall_time_sec'] for r in rows])
        llm_s = summarize_series([r['timing']['llm_time_sec'] for r in rows])
        build_s = summarize_series([r['timing']['analysis_build_time_sec'] for r in rows])
        calls_s = summarize_series([r['usage']['total']['llm_calls'] for r in rows])
        toks_k = summarize_series([r['usage']['total']['known_total_tokens'] / 1000.0 for r in rows])
        cost_cny = summarize_series([r['usage']['total']['cost_cny'] for r in rows])
        cost_usd = summarize_series([r['usage']['total']['cost_cny'] / usd_rate for r in rows])
        cost_per_ver_usd = (cost_usd['sum'] / n_verified) if n_verified > 0 else None

        tot_in = sum(r['usage']['total']['known_input_tokens'] for r in rows)
        tot_cached = sum(r['usage']['total']['known_cached_tokens'] for r in rows)
        tot_out = sum(r['usage']['total']['known_output_tokens'] for r in rows)
        tot_reas = sum(r['usage']['total']['known_reasoning_tokens'] for r in rows)
        cache_pct = (100.0 * tot_cached / tot_in) if tot_in > 0 else 0.0
        reas_pct = (100.0 * tot_reas / tot_out) if tot_out > 0 else 0.0

        cpv_str = f'{cost_per_ver_usd:.3f}' if cost_per_ver_usd is not None else '—'
        bold = tool_key == 'autoql'
        w_fmt = f"{wall_s['mean']:.1f} ({wall_s['median']:.1f})"
        c_fmt = f"{calls_s['mean']:.1f} ({calls_s['median']:.1f})"
        t_fmt = f"{toks_k['mean']:.1f} ({toks_k['median']:.1f})"
        u_fmt = f"{cost_usd['mean']:.3f} ({cost_usd['median']:.3f})"
        if bold:
            md_lines.append(
                f'| {label} | {n} | {n_verified}/{n} | **{w_fmt}** | **{c_fmt}** | **{t_fmt}** | **{u_fmt}** | **{cpv_str}** |'
            )
            tex_lines.append(
                rf"{tool_latex_labels[tool_key]} & \textbf{{{w_fmt}}} & \textbf{{{c_fmt}}} & \textbf{{{t_fmt}}} & \textbf{{{u_fmt}}} & \textbf{{{cpv_str}}} \\"
            )
        else:
            md_lines.append(
                f'| {label} | {n} | {n_verified}/{n} | {w_fmt} | {c_fmt} | {t_fmt} | {u_fmt} | {cpv_str} |'
            )
            tex_lines.append(
                rf"{tool_latex_labels[tool_key]} & {w_fmt} & {c_fmt} & {t_fmt} & {u_fmt} & {cpv_str} \\"
            )

        detail_rows.append(
            f"| {label} "
            f"| {wall_s['mean']:.1f} / {wall_s['median']:.1f} / {wall_s['p90']:.1f} "
            f"| {llm_s['mean']:.1f} "
            f"| {build_s['mean']:.1f} "
            f"| {calls_s['mean']:.1f} / {calls_s['median']:.1f} / {calls_s['p90']:.1f} "
            f"| {toks_k['mean']:.1f} / {toks_k['median']:.1f} / {toks_k['p90']:.1f} "
            f"| {cache_pct:.1f}% "
            f"| {reas_pct:.1f}% "
            f"| ¥{cost_cny['mean']:.3f} / ¥{cost_cny['median']:.3f} / ¥{cost_cny['p90']:.3f} |"
        )

    tex_lines.extend([r'\bottomrule', r'\end{tabular}', r'\end{table}', ''])

    # Panel B: AutoQL stage-wise mean breakdown (strictly additive to Total)
    autoql_rows = by_tool.get('autoql') or []
    if autoql_rows:
        md_lines.extend([
            '',
            '## Panel B: AutoQL Stage-Wise Mean Overhead Breakdown',
            '',
            '| AutoQL Stage | Time (s) | Time Share (%) | LLM Calls | Total Tokens (k) | Cost (USD) | Cost Share (%) |',
            '| :--- | :---: | :---: | :---: | :---: | :---: | :---: |',
        ])
        tex_lines.extend([
            r'\begin{table}[t]',
            r'\centering',
            r'\caption{RQ3 Panel B: AutoQL stage-wise mean overhead breakdown.}',
            r'\label{tab:rq3-stages}',
            r'\begin{tabular}{lcccccc}',
            r'\toprule',
            r'\textbf{AutoQL Stage} & \textbf{Time (s)} & \textbf{Time (\%)} & \textbf{LLM Calls} & \textbf{Tokens (k)} & \textbf{Cost (USD)} & \textbf{Cost (\%)} \\',
            r'\midrule',
        ])

        stage_defs = [
            ('stage1', 'Stage 1 (Drafting)'),
            ('stage2', 'Stage 2 (Variants)'),
            ('stage3', 'Stage 3 (Refinement)'),
        ]
        stage_means: list[tuple[str, float, float, float, float]] = []
        for skey, sname in stage_defs:
            mean_time = statistics.fmean(r['timing']['by_stage_sec'][skey] for r in autoql_rows)
            usages = [_autoql_stage_usage(r, skey) for r in autoql_rows]
            mean_calls = statistics.fmean(u['llm_calls'] for u in usages)
            mean_toks_k = statistics.fmean(u['known_total_tokens'] / 1000.0 for u in usages)
            mean_usd = statistics.fmean(u['cost_cny'] / usd_rate for u in usages)
            stage_means.append((sname, mean_time, mean_calls, mean_toks_k, mean_usd))

        tot_time = sum(x[1] for x in stage_means)
        tot_calls = sum(x[2] for x in stage_means)
        tot_toks_k = sum(x[3] for x in stage_means)
        tot_usd = sum(x[4] for x in stage_means)

        for sname, mt, mc, mtk, musd in stage_means:
            t_share = (100.0 * mt / tot_time) if tot_time > 0 else 0.0
            c_share = (100.0 * musd / tot_usd) if tot_usd > 0 else 0.0
            md_lines.append(
                f'| {sname} | {mt:.1f} | {t_share:.1f} | {mc:.1f} | {mtk:.1f} | {musd:.3f} | {c_share:.1f} |'
            )
            tex_lines.append(
                rf'{sname} & {mt:.1f} & {t_share:.1f} & {mc:.1f} & {mtk:.1f} & {musd:.3f} & {c_share:.1f} \\'
            )

        md_lines.append(
            f'| **Total** | **{tot_time:.1f}** | **100.0** | **{tot_calls:.1f}** | **{tot_toks_k:.1f}** | **{tot_usd:.3f}** | **100.0** |'
        )
        tex_lines.extend([
            r'\midrule',
            rf'\textbf{{Total}} & \textbf{{{tot_time:.1f}}} & \textbf{{100.0}} & \textbf{{{tot_calls:.1f}}} & \textbf{{{tot_toks_k:.1f}}} & \textbf{{{tot_usd:.3f}}} & \textbf{{100.0}} \\',
            r'\bottomrule',
            r'\end{tabular}',
            r'\end{table}',
            '',
        ])

    md_lines.extend(detail_rows)

    # Data integrity summary
    flagged = [
        (r['tool'], r['cve_id'], r.get('integrity', {}).get('warnings') or [])
        for r in records
        if r.get('integrity', {}).get('warnings')
    ]
    md_lines.extend(['', '## Data Integrity Check', ''])
    if not flagged:
        md_lines.append('- All records passed integrity checks (`unknown_usage=0`, `unknown_cost=0`, `measurement_complete=True`, `parsing_errors=0`).')
    else:
        for tool_k, cve_k, warns in flagged:
            md_lines.append(f'- `{tool_k}` / `{cve_k}`: ' + ', '.join(warns))
    md_lines.append('')

    return '\n'.join(md_lines), '\n'.join(tex_lines)


def write_per_cve_csv(path: Path, records: list[dict[str, Any]], *, usd_rate: float) -> None:
    fields = [
        'tool', 'cve_id', 'cwe_id', 'model', 'final_status', 'stop_reason', 'rule_iterations',
        'total_wall_time_sec', 'llm_time_sec', 'analysis_build_time_sec',
        'stage1_sec', 'stage2_sec', 'stage3_sec',
        'llm_calls', 'known_input_tokens', 'known_cached_tokens',
        'known_output_tokens', 'known_reasoning_tokens', 'known_total_tokens',
        'cost_cny', 'cost_usd', 'integrity_warnings', 'source_dir',
    ]
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for r in records:
            tot = r['usage']['total']
            tim = r['timing']
            st = tim.get('by_stage_sec') or {}
            writer.writerow({
                'tool': r['tool'],
                'cve_id': r['cve_id'],
                'cwe_id': r['cwe_id'],
                'model': r['model'],
                'final_status': r['final_status'],
                'stop_reason': r['stop_reason'],
                'rule_iterations': r['rule_iterations'],
                'total_wall_time_sec': tim['total_wall_time_sec'],
                'llm_time_sec': tim['llm_time_sec'],
                'analysis_build_time_sec': tim['analysis_build_time_sec'],
                'stage1_sec': st.get('stage1', ''),
                'stage2_sec': st.get('stage2', ''),
                'stage3_sec': st.get('stage3', ''),
                'llm_calls': tot['llm_calls'],
                'known_input_tokens': tot['known_input_tokens'],
                'known_cached_tokens': tot['known_cached_tokens'],
                'known_output_tokens': tot['known_output_tokens'],
                'known_reasoning_tokens': tot['known_reasoning_tokens'],
                'known_total_tokens': tot['known_total_tokens'],
                'cost_cny': round(tot['cost_cny'], 6),
                'cost_usd': round(tot['cost_cny'] / usd_rate, 6),
                'integrity_warnings': ';'.join(r.get('integrity', {}).get('warnings') or []),
                'source_dir': r.get('source_dir', ''),
            })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--autoql-dir', type=Path, action='append', default=[],
        help='AutoQL full Stage 1-3 batch or single run directory (emits both autoql_init and autoql)',
    )
    parser.add_argument(
        '--autoql-init-dir', type=Path, action='append', default=[],
        help='Stage-1-only AutoQL batch or single run directory (emits only autoql_init)',
    )
    parser.add_argument(
        '--qlcoder-dir', type=Path, action='append', default=[],
        help='QLCoder batch parent directory or single ql_agent_CVE-* directory',
    )
    parser.add_argument(
        '--no-auto-init', action='store_true',
        help='Do not automatically emit autoql_init slice from --autoql-dir runs',
    )
    parser.add_argument(
        '--usd-rate', type=float, default=7.20,
        help='CNY per 1 USD conversion rate for paper Table 8 (default: 7.20)',
    )
    parser.add_argument(
        '--output-dir', type=Path, required=True,
        help='Directory where rq3_summary.jsonl, rq3_per_cve.csv, rq3_table8.md, rq3_table8.tex are written',
    )
    args = parser.parse_args(argv)
    if not (args.autoql_dir or args.autoql_init_dir or args.qlcoder_dir):
        parser.error('Provide at least one of --autoql-dir, --autoql-init-dir, or --qlcoder-dir')
    if args.usd_rate <= 0:
        parser.error('--usd-rate must be positive')

    cwe_map = load_cve_cwe_map(REPO_ROOT)
    price_table = load_deepseek_price_table(REPO_ROOT)

    records: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(rec: dict[str, Any]) -> None:
        key = (rec['tool'], rec['cve_id'])
        if key in seen_keys:
            # Later directory overrides earlier duplicate for the same (tool, cve_id)
            records[:] = [r for r in records if (r['tool'], r['cve_id']) != key]
        seen_keys.add(key)
        records.append(rec)

    for d in args.autoql_init_dir:
        for run_dir in discover_autoql_run_dirs(d):
            for rec in parse_autoql_run(
                run_dir, cwe_map=cwe_map, price_table=price_table,
                emit_full=False, emit_init=True,
            ):
                _add(rec)

    for d in args.autoql_dir:
        for run_dir in discover_autoql_run_dirs(d):
            for rec in parse_autoql_run(
                run_dir, cwe_map=cwe_map, price_table=price_table,
                emit_full=True, emit_init=not args.no_auto_init,
            ):
                _add(rec)

    for d in args.qlcoder_dir:
        for ql_dir in discover_qlcoder_run_dirs(d):
            _add(parse_qlcoder_run(ql_dir, cwe_map=cwe_map, price_table=price_table))

    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    jsonl_path = out_dir / 'rq3_summary.jsonl'
    with jsonl_path.open('w', encoding='utf-8') as handle:
        for rec in records:
            handle.write(json.dumps(rec, ensure_ascii=False) + '\n')

    csv_path = out_dir / 'rq3_per_cve.csv'
    write_per_cve_csv(csv_path, records, usd_rate=args.usd_rate)

    md_text, tex_text = build_table8_outputs(records, usd_rate=args.usd_rate)
    md_path = out_dir / 'rq3_table8.md'
    tex_path = out_dir / 'rq3_table8.tex'
    md_path.write_text(md_text, encoding='utf-8')
    tex_path.write_text(tex_text, encoding='utf-8')

    print(md_text)
    print(f'Wrote RQ3 artifacts to {out_dir}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
