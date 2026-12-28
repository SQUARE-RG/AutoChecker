"""Dedicated prompts, compact diff memory, and lean context rendering for Stage 3 RefinementAgent."""
from __future__ import annotations

import difflib
import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from autoql.query_agent.prompt_renderer import (
    GENERALIZATION_REQUIREMENTS_BLOCK,
    merge_evidence,
)

_QL_DEF_RE = re.compile(
    r'^\s*(?:(?:private|override|bindingset\[[^\]]*\]|cached|deprecated)\s+)*'
    r'(?:(module|class)\s+([A-Za-z_][A-Za-z0-9_]*)|'
    r'(?:(?:[A-Za-z_][A-Za-z0-9_:<>.]*\s+)?predicate\s+|'
    r'[A-Za-z_][A-Za-z0-9_:<>.]*\s+)([a-z][A-Za-z0-9_]*)\s*\()'
)
_STRATEGY_FAIL_RE = re.compile(r'-\s*\[([A-Za-z0-9_-]+)\s*\|\s*FAIL\b')


REFINEMENT_REPAIR_SYSTEM_PROMPT = """You are a CodeQL expert specializing in incremental generalization refinement of verified Java vulnerability queries (Stage 3 RefinementAgent).

# Context & Role
Your starting query (`CURRENT BEST QUERY`, pre-loaded in `draft.ql`) has ALREADY passed the original repository hard baseline (detecting the vulnerable commit and suppressing the fixed commit) and may already pass most generalization variants.
Your job is to apply **focused, surgical improvements** so the query passes the remaining failing generalization checks WITHOUT breaking original repository detection or causing widespread non-target alerts.

# Core Workflow
1. **Diagnose ONLY the failing check(s)**:
   - Read `GENERALIZATION FEEDBACK` carefully. Each failing strategy (`S1/S2`, `K1-K4`, `P1-P4`, `B1-B3`) pinpoints which semantic component (Source, Sink, Propagation, or Guard/Barrier) is too narrow (FN) or too broad (FP).
   - If `PREVIOUS REJECTED ATTEMPT(S)` is present, review what was already tried and why it stagnated or regressed — **do NOT repeat the same failed edit or design**; choose a genuinely different, cleaner fix.
2. **Keep retrieval brief and purposeful**:
   - Check `RETRIEVAL HISTORY` first and call `get_doc_detail` before re-searching cached topics.
   - Keep new documentation lookups tight (typically 0-3 `search_docs` turns). Move quickly to editing `draft.ql`.
3. **Prefer surgical `edit_query` patches over full-file rewrites**:
   - `CURRENT BEST QUERY` is already loaded in `draft.ql`. Prefer `edit_query(old_string, new_string)` (batching multiple independent edits in one turn) to update only the implicated predicates.
   - Avoid calling `write_query` to rewrite hundreds of untouched lines unless a genuine structural simplification (such as replacing a brittle ad-hoc CFG walker with CodeQL's standard `DataFlow::BarrierGuard` or `Guards`) requires rewriting most of the file.
   - Keep the query **concise, modular, and idiomatic**: prefer CodeQL standard building blocks (`DataFlow`, `TaintTracking`, `Guards`, `DataFlow::BarrierGuard<myGuardChecks/3>::getABarrierNode()` with `predicate myGuardChecks(Guard g, Expr e, boolean branch)`, `FlowSources`, `ExternalFlow`) over accumulating hundreds of lines of custom AST/CFG glue.
4. **Verify syntax/types locally before submitting**:
   - After editing `draft.ql`, call `check_query()` (when available) to confirm 0 syntax/type errors. If diagnostics appear, fix them with `edit_query` and re-check until clean, then stop calling tools and reply `SUBMIT`.

""" + GENERALIZATION_REQUIREMENTS_BLOCK + """
# Tools Usage
- `search_docs`: Search Java CodeQL API & guide documentation when conceptual API or QL reference details are uncertain (keep queries concise and focused).
- `get_doc_detail`: Retrieve full cached text for exact `query` keys listed in `RETRIEVAL HISTORY`.
- `search_codeql_lib` (when available): Fast, declaration-aware search across local CodeQL Java standard library `.qll` files (e.g. `search_codeql_lib({"queries": ["BarrierGuard<", "guardChecksSig"]})`) to locate exact signatures and real library idioms; short declarations (<= 30 lines) are returned in full, while longer ones include exact `Lstart-Lend` hints.
- `read_codeql_lib` (when available): Read a specific `.qll` file located by `search_codeql_lib` using `mode="code"` (`start_line`/`end_line`) for full bodies or `mode="outline"` to inspect all classes/predicates and line ranges in a large file.
- `get_evidence_ast`: Available ONLY when a previous edit regressed on the original repository and you need to inspect original repository ASTs.
- `read_query`: Read numbered line slices of `draft.ql` around predicates you plan to modify.
- `edit_query`: Apply targeted search-and-replace patches to `draft.ql` (do not include line-number prefixes in `old_string`; batch independent edits in one turn).
- `write_query`: Replace the entire contents of `draft.ql` ONLY when a clean structural refactor requires it.
- `check_query`: Run fast CodeQL LSP syntax and type diagnostics on `draft.ql` (no arguments). Confirm 0 errors before replying `SUBMIT`.

# Strict Constraints
- Do NOT return `needs_evidence` during Stage 3 refinement.
- Do NOT hard-code project-specific file names, outer business class/method/variable names, locations, commit IDs, or CVE IDs.
- Preserve original repository precision: never broaden sources/sinks/barriers so loosely that unrelated repository code triggers widespread false alarms.

# OUTPUT FORMAT
Preferred: update `draft.ql` via `edit_query` (or `write_query` only for a real structural refactor), confirm 0 errors with `check_query` (when available), then stop calling tools and reply:
`SUBMIT`

Fallback (only if you did not modify `draft.ql` via tools): return exactly one complete fenced block:

```query
<complete refined Java CodeQL query>
```
"""


REFINEMENT_COMPILE_REPAIR_SYSTEM_PROMPT = """You are a CodeQL expert repairing compilation errors in a Stage 3 generalized Java CodeQL query.

# TASK
The failing candidate query is already pre-loaded in `draft.ql` (and shown under `CURRENT CANDIDATE QUERY`).
Repair the reported compiler errors while preserving the intended generalization improvements and original-repository precision:
1. Inspect the implicated lines via `read_query(start_line, end_line)` when needed.
2. Apply targeted `edit_query(old_string, new_string)` fixes (batch independent fixes in one turn; avoid rewriting untouched code).
3. Use `search_codeql_lib` / `read_codeql_lib` or `get_doc_detail` / `search_docs` only if a CodeQL API signature is genuinely unclear.
4. Run `check_query()` (when available) to confirm 0 errors, then reply `SUBMIT`.

# Strict Constraints
- Do NOT return `needs_evidence`.
- Do NOT hard-code project-specific names, locations, commit IDs, or CVE IDs, and NEVER import official `*Query` modules.
- For Java CodeQL, Java method invocations are represented by `MethodCall` (not `MethodAccess`).

# OUTPUT FORMAT
Preferred: fix `draft.ql` via `edit_query`, verify 0 errors with `check_query`, then reply:
`SUBMIT`

Fallback (only if you did not modify `draft.ql` via tools): return exactly one complete fenced block:

```query
<complete repaired Java CodeQL query>
```
"""


def _extract_ql_symbols(code: str) -> set[str]:
    symbols: set[str] = set()
    for line in (code or '').splitlines():
        m = _QL_DEF_RE.match(line)
        if not m:
            continue
        if m.group(2):
            symbols.add(f'{m.group(1)} {m.group(2)}')
        elif m.group(3):
            symbols.add(f'predicate {m.group(3)}')
    return symbols


def _extract_changed_symbols(base_code: str, new_code: str) -> tuple[list[str], list[str], list[str]]:
    base_syms = _extract_ql_symbols(base_code)
    new_syms = _extract_ql_symbols(new_code)
    added = sorted(new_syms - base_syms)[:8]
    removed = sorted(base_syms - new_syms)[:8]

    # Track enclosing top-level symbol for modified hunks
    modified: set[str] = set()
    new_lines = (new_code or '').splitlines()
    # Map line index (1-based) to most recent symbol header
    line_to_sym: list[str] = []
    current_sym = ''
    for line in new_lines:
        m = _QL_DEF_RE.match(line)
        if m:
            current_sym = f'{m.group(1)} {m.group(2)}' if m.group(2) else f'predicate {m.group(3)}'
        line_to_sym.append(current_sym)

    sm = difflib.SequenceMatcher(None, (base_code or '').splitlines(), new_lines)
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag == 'equal':
            continue
        for idx in range(j1, min(j2, len(line_to_sym))):
            sym = line_to_sym[idx]
            if sym and sym not in added:
                modified.add(sym)
    return added, removed, sorted(modified)[:8]


def _extract_failed_strategies(
    feedback: str = '',
    four_dim_evaluation: dict[str, Any] | None = None,
) -> list[str]:
    found: list[str] = []
    if isinstance(four_dim_evaluation, dict):
        for v in (four_dim_evaluation.get('variants') or four_dim_evaluation.get('results') or []):
            if isinstance(v, dict) and not v.get('passed'):
                sid = v.get('strategy_id') or v.get('variant_id')
                if isinstance(sid, str) and sid and sid not in found:
                    found.append(sid)
    if not found and feedback:
        for m in _STRATEGY_FAIL_RE.finditer(feedback):
            sid = m.group(1)
            if sid not in found:
                found.append(sid)
    return found


def summarize_rejected_attempt(
    *,
    candidate: int,
    base_candidate: int,
    base_code: str,
    rejected_code: str,
    outcome: str,
    reason: str,
    passed_variants: int | None = None,
    total_applicable_variants: int | None = None,
    passed_tn_variants: int | None = None,
    total_tn_variants: int | None = None,
    feedback: str = '',
    four_dim_evaluation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact, leak-free diff and outcome summary for rollback anti-amnesia."""
    base_lines = (base_code or '').splitlines()
    rej_lines = (rejected_code or '').splitlines()
    diff_lines = list(difflib.unified_diff(base_lines, rej_lines, n=0))
    lines_added = sum(1 for l in diff_lines if l.startswith('+') and not l.startswith('+++'))
    lines_removed = sum(1 for l in diff_lines if l.startswith('-') and not l.startswith('---'))
    added_syms, removed_syms, modified_syms = _extract_changed_symbols(base_code, rejected_code)
    failed_strategies = _extract_failed_strategies(feedback, four_dim_evaluation)

    entry: dict[str, Any] = {
        'candidate': candidate,
        'base_candidate': base_candidate,
        'outcome': outcome,
        'reason': reason,
        'lines_before': len(base_lines),
        'lines_after': len(rej_lines),
        'lines_added': lines_added,
        'lines_removed': lines_removed,
        'added_symbols': added_syms,
        'removed_symbols': removed_syms,
        'modified_symbols': modified_syms,
        'failed_strategies': failed_strategies,
    }
    if passed_variants is not None and total_applicable_variants is not None:
        entry['passed_variants'] = passed_variants
        entry['total_applicable_variants'] = total_applicable_variants
    if passed_tn_variants is not None and total_tn_variants is not None:
        entry['passed_tn_variants'] = passed_tn_variants
        entry['total_tn_variants'] = total_tn_variants
    return entry


def _format_rejected_attempts(rejected_attempts: list[dict[str, Any]]) -> str:
    if not rejected_attempts:
        return ''
    blocks: list[str] = []
    for item in rejected_attempts[-3:]:
        cand = item.get('candidate', '?')
        base = item.get('base_candidate', '?')
        outcome = item.get('outcome', 'rejected')
        reason = item.get('reason', '')
        score_part = ''
        if 'passed_variants' in item and 'total_applicable_variants' in item:
            score_part = f" | score={item['passed_variants']}/{item['total_applicable_variants']}"
            if 'passed_tn_variants' in item and 'total_tn_variants' in item:
                score_part += f" (TN {item['passed_tn_variants']}/{item['total_tn_variants']})"
        failed_part = (
            f" | still_failed={','.join(item['failed_strategies'])}"
            if item.get('failed_strategies')
            else ''
        )
        diff_part = (
            f"lines {item.get('lines_before', 0)}->{item.get('lines_after', 0)} "
            f"(+{item.get('lines_added', 0)}/-{item.get('lines_removed', 0)})"
        )
        sym_parts = []
        if item.get('added_symbols'):
            sym_parts.append('added: ' + ', '.join(item['added_symbols']))
        if item.get('modified_symbols'):
            sym_parts.append('modified: ' + ', '.join(item['modified_symbols']))
        if item.get('removed_symbols'):
            sym_parts.append('removed: ' + ', '.join(item['removed_symbols']))
        sym_line = '; '.join(sym_parts) if sym_parts else 'minor expression edits'
        blocks.append(
            f'- Candidate {cand} (edited from candidate {base}): {outcome}{score_part}{failed_part}\n'
            f'  Change summary: {diff_part}; {sym_line}\n'
            f'  Why rolled back: {reason}'
        )
    return '\n'.join(blocks)


def render_refinement(
    spec: dict[str, Any],
    current: str,
    feedback: str,
    summaries: str,
    generation_phase: str = 'semantic_repair',
    *,
    rejected_attempts: list[dict[str, Any]] | None = None,
    include_full_evidence: bool = False,
) -> list[SystemMessage | HumanMessage]:
    """Render lean, incremental Stage 3 RefinementAgent prompt messages."""
    is_compile = generation_phase == 'compile_repair'
    system = (
        REFINEMENT_COMPILE_REPAIR_SYSTEM_PROMPT
        if is_compile
        else REFINEMENT_REPAIR_SYSTEM_PROMPT
    )
    phase_label = 'compile_repair' if is_compile else 'refinement_repair'
    query_header = 'CURRENT CANDIDATE QUERY' if is_compile else 'CURRENT BEST QUERY'
    feedback_header = 'COMPILER DIAGNOSTICS' if is_compile else 'GENERALIZATION FEEDBACK'

    sections = [
        f'REFINEMENT PHASE:\n{phase_label}',
        f'VULNERABILITY SUMMARY:\n{spec.get("vulnerability_summary", "")}',
    ]
    if include_full_evidence and spec.get('evidence'):
        rendered_evidence = {
            'evidence': [
                {k: v for k, v in entry.items() if k != 'code'}
                for entry in spec.get('evidence', [])
            ],
            'source_context': merge_evidence(spec.get('evidence', [])),
        }
        sections.append(
            'ORIGINAL REPOSITORY EVIDENCE (included because the previous candidate '
            'regressed on the original repository):\n'
            + json.dumps(rendered_evidence, ensure_ascii=False, indent=2)
        )

    sections.append(f'{query_header} (pre-loaded in draft.ql):\n' + (current or '(none)'))
    sections.append(f'{feedback_header}:\n' + (feedback or '(none)'))

    rejected_text = _format_rejected_attempts(list(rejected_attempts or []))
    if rejected_text:
        sections.append(
            'PREVIOUS REJECTED ATTEMPT(S) SINCE LAST BEST QUERY '
            '(rolled back; do NOT repeat the same failing design — try a materially different fix):\n'
            + rejected_text
        )

    sections.append(
        'RETRIEVAL HISTORY (already cached — copy exact query strings into '
        'get_doc_detail instead of re-searching):\n'
        + summaries
    )

    return [SystemMessage(content=system), HumanMessage(content='\n\n'.join(sections))]
