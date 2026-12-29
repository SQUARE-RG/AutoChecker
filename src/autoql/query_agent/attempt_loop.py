"""Shared KV-Cache-preserving single-attempt loop and verification helpers.

Used by both Stage 1 (QueryAgent / Q0 synthesis) and Stage 3 (RefinementAgent /
variant-driven generalization refinement) so both stages share:
- immutable tool schemas per attempt (zero KV-Cache invalidation during close-out
  or parse-retry turns),
- runtime soft-refusal of retrieval tools once retrieval closes,
- append-only retrieval budget countdown watermarks,
- raw DSML tool-call markup interception,
- uniform candidate persistence, compilation, and ranking helpers.
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
from typing import Any, Callable

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, messages_to_dict

from autoql.runtime import remaining, write_json, write_text
from autoql.thread_limits import is_transient_resource_error
from .nodes import extract_needs_evidence, extract_query, validate_query_text

RAW_DSML_TOOL_MARKUP_RE = re.compile(
    r'<[|｜]+DSML[|｜]+\s*(?:calls|invoke|function_calls)\b',
    re.IGNORECASE,
)


def compute_attempt_pacing(
    max_attempt_model_calls: int,
    *,
    max_reserve: int = 5,
) -> tuple[int, int, int]:
    """Return (max_calls, draft_reserve_turns, retrieval_close_at)."""
    max_calls = max(1, int(max_attempt_model_calls))
    draft_reserve_turns = (
        max(2, min(max_reserve, max_calls // 2))
        if max_calls >= 3
        else 1
    )
    retrieval_close_at = max(0, max_calls - draft_reserve_turns)
    return max_calls, draft_reserve_turns, retrieval_close_at


def orig_non_target_alert_count(evaluation: dict[str, Any] | None) -> int:
    """Count non-target alerts across original (buggy, fixed) evaluations."""
    if not isinstance(evaluation, dict):
        return 0
    gran = evaluation.get('evaluation_granularity', 'function')
    hit_key = 'function_hit' if gran == 'function' else 'file_hit'
    total_nt = 0
    for side in ('buggy', 'fixed'):
        s = evaluation.get(side)
        if not isinstance(s, dict):
            continue
        num_res = int(s.get('num_results', 0) or 0)
        target_ids = {
            tuple(h['result_id'])
            for h in (s.get('hits') or [])
            if isinstance(h, dict)
            and h.get('basis') != 'primary_auxiliary'
            and h.get(hit_key)
            and h.get('result_id') is not None
        }
        total_nt += max(0, num_res - len(target_ids))
    return total_nt


def query_rank(entry: dict[str, Any] | None) -> tuple[int, int, int, int]:
    """Monotonic ranking key: (anchor_aligned, passed_variants, passed_tn, -orig_non_target_alerts)."""
    if not entry:
        return (-1, -1, -1, -10**9)
    return (
        1 if entry.get('anchor_aligned') else 0,
        int(entry.get('passed_variants', 0)),
        int(entry.get('passed_tn_variants', 0)),
        -int(entry.get('orig_non_target_alerts', 0)),
    )


def make_best_snapshot(
    *,
    candidate: int,
    query_code: str,
    query_path: str,
    evaluation: dict[str, Any],
    anchor_aligned: bool,
    passed_variants: int,
    total_applicable_variants: int,
    passed_tn_variants: int = 0,
    total_tn_variants: int = 0,
    orig_non_target_alerts: int = 0,
    dimension_verdicts: dict[str, Any] | None = None,
    repair_feedback: str = '',
) -> dict[str, Any]:
    return {
        'candidate': candidate,
        'query_code': query_code,
        'query_path': query_path,
        'evaluation': evaluation,
        'anchor_aligned': anchor_aligned,
        'passed_variants': passed_variants,
        'total_applicable_variants': total_applicable_variants,
        'passed_tn_variants': passed_tn_variants,
        'total_tn_variants': total_tn_variants,
        'orig_non_target_alerts': orig_non_target_alerts,
        'dimension_verdicts': dimension_verdicts or {},
        'repair_feedback': repair_feedback,
    }


def best_public_summary(best: dict[str, Any] | None) -> dict[str, Any] | None:
    if not best:
        return None
    return {
        'candidate': best.get('candidate'),
        'query_path': best.get('query_path'),
        'anchor_aligned': best.get('anchor_aligned'),
        'passed_variants': best.get('passed_variants'),
        'total_applicable_variants': best.get('total_applicable_variants'),
        'passed_tn_variants': best.get('passed_tn_variants', 0),
        'total_tn_variants': best.get('total_tn_variants', 0),
        'orig_non_target_alerts': best.get('orig_non_target_alerts', 0),
    }


def persist_query_state(output: Path, state: dict[str, Any]) -> None:
    serial = dict(state)
    serial['messages'] = messages_to_dict(state.get('messages', []))
    write_json(output / 'query_state.json', serial)


def finish_with_best_or_exhausted(
    state: dict[str, Any],
    *,
    stop_reason_if_best: str,
    extra_updates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    updates = dict(extra_updates or {})
    best = updates.get('best_query') if 'best_query' in updates else state.get('best_query')
    if best is not None:
        return {
            **updates,
            'best_query': best,
            'query_code': best['query_code'],
            'query_path': best['query_path'],
            'evaluation': best['evaluation'],
            'final_status': 'query_verified',
            'stop_reason': stop_reason_if_best,
            'feedback': '',
            'route': 'finish',
        }
    return {
        **updates,
        'final_status': 'budget_exhausted',
        'stop_reason': 'budget_exhausted',
        'route': 'finish',
    }


def run_model_turn(
    state: dict[str, Any],
    *,
    llm: Any,
    llm_phase: str,
    fixed_tools: list[Any],
    draft_context: Any,
    lsp_client: Any,
    max_attempt_model_calls: int,
    retrieval_close_at: int,
    persist: Callable[[dict[str, Any]], None],
    prefer_edit_in_closeout: bool = False,
) -> dict[str, Any]:
    """Execute one LLM turn while keeping ``tools`` schema strictly invariant for KV-Cache."""
    remaining(llm.deadline, 1)
    draft_modified = bool(state.get('draft_modified', False))
    if state['calls'] >= max_attempt_model_calls:
        if draft_modified and draft_context.read_current().strip():
            return {'route': 'extract'}
        return finish_with_best_or_exhausted(
            state, stop_reason_if_best='model_calls_per_attempt_fallback'
        )

    in_parse_retry = state.get('parse_retries', 0) > 0
    can_retrieve = (not in_parse_retry) and (state['calls'] < retrieval_close_at)

    # CRITICAL FOR KV-CACHE: keep the tool list sent to the LLM identical on every turn
    # within an attempt. Retrieval closure and parse-retry restrictions are enforced via
    # append-only reminders here and runtime soft-refusal in run_tool_turn().
    available = list(fixed_tools)
    messages = state['messages']
    if not can_retrieve and not in_parse_retry:
        turns_left = max(1, max_attempt_model_calls - state['calls'])
        if draft_modified:
            edit_hint = (
                'finish any final edit/check via edit_query/check_query'
                if lsp_client is not None
                else 'finish any final edit via edit_query/write_query'
            )
            messages = messages + [HumanMessage(
                content=(
                    f'Retrieval phase closed for this attempt ({turns_left} turn(s) remaining). '
                    'Do NOT call retrieval tools again. '
                    f'Your query is already saved in draft.ql; '
                    f'{edit_hint} or reply SUBMIT now to compile and verify it.'
                )
            )]
        else:
            primary_write = 'edit_query/write_query' if prefer_edit_in_closeout else 'write_query/edit_query'
            write_hint = (
                f'Call {primary_write} now (then verify 0 errors with check_query before replying SUBMIT)'
                if lsp_client is not None
                else f'Call {primary_write} now'
            )
            messages = messages + [HumanMessage(
                content=(
                    f'Retrieval phase closed for this attempt ({turns_left} turn(s) remaining). '
                    'Do NOT call retrieval tools again. '
                    f'{write_hint} or return one complete ```query fenced block.'
                )
            )]

    # Reserve before invoking: a crash/restart must not replenish this attempt's calls.
    persist({**state, 'messages': messages, 'calls': state['calls'] + 1, 'route': 'model'})
    response = llm.call(messages, available, llm_phase)
    updated = {
        'messages': messages + [response],
        'calls': state['calls'] + 1,
        'route': 'tools' if response.tool_calls else 'extract',
    }
    persist({**state, **updated})
    return updated


def run_tool_turn(
    state: dict[str, Any],
    *,
    by_name: dict[str, Any],
    retrieval_tool_names: set[str],
    draft_tool_names: set[str],
    draft_context: Any,
    lsp_client: Any,
    max_attempt_model_calls: int,
    retrieval_close_at: int,
    persist: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Execute tool calls with runtime soft-refusal after retrieval close-out and countdown notices."""
    responses: list[ToolMessage] = []
    retrieval_used = state.get('retrieval_tool_calls', state.get('tool_calls', 0))
    draft_used = state.get('draft_tool_calls', 0)
    draft_context.sync_from_state(bool(state.get('draft_modified', False)))

    # ``calls`` was already incremented by run_model_turn before invoking tools.
    turn_call_index = max(0, int(state.get('calls', 1)) - 1)
    retrieval_closed = (state.get('parse_retries', 0) > 0) or (turn_call_index >= retrieval_close_at)
    turns_left = max(1, max_attempt_model_calls - int(state.get('calls', 0)))
    executed_retrieval = False

    for call in state['messages'][-1].tool_calls:
        name = call['name']
        if name not in by_name:
            text = 'Tool unavailable; call edit_query/write_query or submit the query.'
        elif name in retrieval_tool_names:
            if retrieval_closed:
                check_part = ' (then verify 0 errors with check_query)' if lsp_client is not None else ''
                text = (
                    f'Retrieval phase is closed for this attempt ({turns_left} turn(s) remaining). '
                    f'Tool `{name}` was not executed. Do NOT call retrieval tools again; '
                    f'apply your changes to draft.ql via edit_query/write_query{check_part}, '
                    'or reply SUBMIT now.'
                )
            else:
                executed_retrieval = True
                retrieval_used += 1
                persist({
                    **state,
                    'retrieval_tool_calls': retrieval_used,
                    'draft_tool_calls': draft_used,
                    'tool_calls': retrieval_used + draft_used,
                    'route': 'tools',
                })
                try:
                    text = by_name[name].invoke(call['args'])
                except Exception as exc:
                    text = 'Retrieval failed: ' + type(exc).__name__
        elif name in draft_tool_names:
            draft_used += 1
            persist({
                **state,
                'retrieval_tool_calls': retrieval_used,
                'draft_tool_calls': draft_used,
                'tool_calls': retrieval_used + draft_used,
                'route': 'tools',
            })
            try:
                text = by_name[name].invoke(call['args'])
            except Exception as exc:
                text = 'Draft edit failed: ' + type(exc).__name__
        else:
            text = 'Tool unavailable; submit the query.'
        responses.append(ToolMessage(content=text, tool_call_id=call['id']))

    # Append-only countdown watermark on the last 1-2 retrieval turns so the model
    # transitions smoothly into drafting before close-out without breaking KV-Cache.
    if (not retrieval_closed) and executed_retrieval and retrieval_close_at > 0 and responses:
        retrieval_turns_left = retrieval_close_at - int(state.get('calls', 0))
        if 0 < retrieval_turns_left <= 2:
            last_resp = responses[-1]
            notice = (
                f'\n\n[Budget notice: {retrieval_turns_left} retrieval turn(s) remaining '
                'before the draft-only close-out phase; wrap up retrieval and update draft.ql soon.]'
            )
            responses[-1] = ToolMessage(
                content=str(last_resp.content) + notice,
                tool_call_id=last_resp.tool_call_id,
            )

    modified = draft_context.modified
    next_route = (
        'extract'
        if modified and state['calls'] >= max_attempt_model_calls
        else 'model'
    )
    return {
        'messages': state['messages'] + responses,
        'retrieval_tool_calls': retrieval_used,
        'draft_tool_calls': draft_used,
        'tool_calls': retrieval_used + draft_used,
        'draft_modified': modified,
        'route': next_route,
    }


def run_extract_turn(
    state: dict[str, Any],
    *,
    output: Path,
    spec: dict[str, Any],
    codeql: Any,
    limits: Any,
    draft_context: Any,
    max_attempt_model_calls: int,
    allow_needs_evidence: bool,
    is_refinement_stage: bool,
) -> dict[str, Any]:
    """Validate draft.ql or extract fenced query, intercepting DSML/parse failures."""
    last_msg = state['messages'][-1]
    text = last_msg.content if isinstance(last_msg.content, str) else str(last_msg.content or '')
    draft_modified = bool(state.get('draft_modified', False))
    draft_context.sync_from_state(draft_modified)

    if (
        isinstance(last_msg, AIMessage)
        and not getattr(last_msg, 'tool_calls', None)
        and RAW_DSML_TOOL_MARKUP_RE.search(text)
    ):
        error = (
            'Your previous response emitted raw DSML tool-call markup as plain text '
            'instead of invoking a structured tool call, so the edit was NOT applied to draft.ql. '
            'Re-issue the edit using a proper structured tool call (edit_query/write_query), '
            'or reply SUBMIT only after draft.ql contains the complete fix.'
        )
        if (
            state['parse_retries'] < limits.query_parse_retries
            and state['calls'] < max_attempt_model_calls
        ):
            return {
                'messages': state['messages'] + [HumanMessage(content=error)],
                'parse_retries': state['parse_retries'] + 1,
                'route': 'model',
            }
        if not (draft_modified and draft_context.read_current().strip()):
            return finish_with_best_or_exhausted(
                state,
                stop_reason_if_best='parse_budget_fallback',
                extra_updates={'feedback': error},
            )

    if not draft_modified:
        try:
            evidence_request = extract_needs_evidence(text)
        except ValueError:
            evidence_request = None
    else:
        evidence_request = None

    if evidence_request is not None:
        phase = state.get('generation_phase', 'initial')
        candidate_count = state.get('candidate_count', state.get('attempt', 0))
        request_count = state.get('evidence_request_count', 0)
        if allow_needs_evidence and phase == 'initial' and candidate_count == 0:
            if request_count >= limits.evidence_refresh_limit:
                return {
                    'final_status': 'needs_review',
                    'feedback': (
                        'Evidence request limit reached. Last request: '
                        + evidence_request.reason
                    ),
                    'route': 'finish',
                }
            request = evidence_request.model_dump()
            return {
                'final_status': 'needs_evidence',
                'evidence_request': request,
                'feedback': evidence_request.reason,
                'route': 'finish',
            }
        error = (
            f'needs_evidence is not allowed during {phase}. '
            'Update draft.ql via edit_query/write_query or return exactly one '
            'complete ```query fenced block without additional text.'
        )
        if (
            state['parse_retries'] < limits.query_parse_retries
            and state['calls'] < max_attempt_model_calls
        ):
            return {
                'messages': state['messages'] + [HumanMessage(content=error)],
                'parse_retries': state['parse_retries'] + 1,
                'route': 'model',
            }
        if not (draft_modified and draft_context.read_current().strip()):
            return finish_with_best_or_exhausted(
                state,
                stop_reason_if_best='parse_budget_fallback',
                extra_updates={'feedback': error},
            )

    try:
        if draft_modified:
            query = validate_query_text(draft_context.read_current())
        else:
            query = extract_query(text)
    except ValueError as exc:
        if (
            state['parse_retries'] < limits.query_parse_retries
            and state['calls'] < max_attempt_model_calls
        ):
            return {
                'messages': state['messages'] + [HumanMessage(content=str(exc))],
                'parse_retries': state['parse_retries'] + 1,
                'route': 'model',
            }
        return finish_with_best_or_exhausted(
            state,
            stop_reason_if_best='parse_budget_fallback',
            extra_updates={'feedback': str(exc)},
        )

    phase = state.get('generation_phase', 'initial')
    candidate_count = state.get('candidate_count', state.get('attempt', 0)) + 1
    query_path = codeql.pack / f'candidate-{candidate_count}.ql'
    write_text(query_path, query)
    write_text(output / 'attempts' / str(candidate_count) / 'query.ql', query)
    write_json(output / 'attempts' / str(candidate_count) / 'vuln_spec.json', spec)
    write_json(output / 'attempts' / str(candidate_count) / 'messages.json', messages_to_dict(state['messages']))
    updates: dict[str, Any] = {
        'query_code': query,
        'query_path': str(query_path),
        'candidate_count': candidate_count,
        'attempt': candidate_count,
        'draft_modified': False,
        'route': 'compile',
    }
    if phase == 'compile_repair':
        updates['compile_repairs'] = state.get('compile_repairs', 0) + 1
    elif phase == 'semantic_repair':
        updates['semantic_repairs'] = state.get('semantic_repairs', 0) + 1
    if is_refinement_stage:
        updates['gen_attempts'] = int(state.get('gen_attempts', 0)) + 1
        if phase == 'compile_repair':
            updates['gen_compile_repairs'] = int(state.get('gen_compile_repairs', 0)) + 1
        elif phase == 'semantic_repair':
            updates['gen_semantic_repairs'] = int(state.get('gen_semantic_repairs', 0)) + 1
    return updates


_FATAL_COMPILE_METADATA_WARNING_RE = re.compile(
    r'WARNING:\s*(?:'
    r'A (?:path-)?problem query must [^\n]+'
    r'|The (?:select clause|result pattern) of a (?:path-)?problem query[^\n]+'
    r'|Query metadata[^\n]*(?:invalid|missing|unsupported)[^\n]*'
    r')',
    re.IGNORECASE,
)


def find_fatal_compile_metadata_warning(stderr: str, stdout: str = '') -> str | None:
    """Return fatal query metadata/result-pattern warnings emitted during `codeql query compile`."""
    combined = '\n'.join(text for text in (stderr, stdout) if text)
    matches = _FATAL_COMPILE_METADATA_WARNING_RE.findall(combined)
    if not matches:
        return None
    return '\n'.join(dict.fromkeys(m.strip() for m in matches if m.strip()))


def format_query_metadata_error_feedback(diagnostic: str) -> str:
    """Build actionable compile-repair feedback for `@kind` / `select` / `PathGraph` mismatches."""
    return (
        diagnostic.strip()
        + '\n\n[Query Metadata / Result-Pattern Error] `codeql database analyze` cannot interpret '
        'this query because its `@kind` metadata does not match its query clauses / `select` columns:\n'
        '- If using `@kind problem`: remove any `import ...::PathGraph` and any extra `query predicate`, '
        'and keep precisely ONE `select <element>, "<message>"` clause (2+ columns).\n'
        '- If using `@kind path-problem`: import `<FlowModule>::PathGraph`, bind '
        '`<FlowModule>::PathNode source, <FlowModule>::PathNode sink` via '
        '`<FlowModule>::flowPath(source, sink)`, and write '
        '`select sink.getNode(), source, sink, "<message>"` (4+ columns).'
    )


def compile_candidate_query(
    codeql: Any,
    query_path: str,
    candidate: int,
) -> tuple[bool, str]:
    """Compile candidate query; rejects fatal metadata warnings and raises on OS EAGAIN."""
    result = codeql.compile(query_path, candidate)
    stderr = result.get('stderr', '') or ''
    stdout = result.get('stdout', '') or ''
    if result['returncode'] == 0:
        fatal_warning = find_fatal_compile_metadata_warning(stderr, stdout)
        if fatal_warning:
            combined = '\n\n'.join(
                text.strip() for text in (stderr, stdout) if text.strip()
            ) or fatal_warning
            return False, format_query_metadata_error_feedback(combined)
        return True, ''
    feedback = '\n\n'.join(
        text.strip()
        for text in (stderr, stdout)
        if text.strip()
    ) or 'CodeQL compilation failed without diagnostic output.'
    if is_transient_resource_error(feedback):
        raise RuntimeError(
            'CodeQL compilation failed due to OS resource exhaustion (EAGAIN / Cannot fork): '
            + feedback[-2000:]
        )
    return False, feedback


def analyze_original_databases(
    task: Any,
    codeql: Any,
    query_path: str,
    candidate: int,
) -> tuple[Any, Any, Any, Any, str | None, subprocess.TimeoutExpired | None]:
    """Run CodeQL analyze on original (buggy, fixed) databases, capturing per-DB timeout."""
    try:
        old, old_run = codeql.analyze(task.buggy_db_path, query_path, 'buggy', candidate)
    except subprocess.TimeoutExpired as exc:
        return None, None, None, None, 'buggy', exc
    try:
        new, new_run = codeql.analyze(task.fixed_db_path, query_path, 'fixed', candidate)
    except subprocess.TimeoutExpired as exc:
        return old, old_run, None, None, 'fixed', exc
    return old, old_run, new, new_run, None, None
