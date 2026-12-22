"""Explicit generate/retrieve/compile/verify/repair graph with best_query tracking and 3 stop points."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, messages_to_dict
from langgraph.graph import StateGraph, START, END

from autoql.runtime import BudgetExceeded, remaining, write_json, write_text
from autoql.thread_limits import is_transient_resource_error
from autoql.timing import timed, timing_span
from .lsp_client import CodeQLLspClient
from .nodes import extract_needs_evidence, extract_query, validate_query_text
from .prompt_renderer import render
from .semantic_report import build_semantic_report
from .state import QueryState
from .tools import EvidenceAstContext, QueryDraftContext

_RAW_DSML_TOOL_MARKUP_RE = re.compile(
    r'<[|｜]+DSML[|｜]+\s*(?:calls|invoke|function_calls)\b',
    re.IGNORECASE,
)


def _orig_non_target_alert_count(evaluation: dict[str, Any] | None) -> int:
    """Count non-target alerts across original (buggy, fixed) evaluations (0 if unavailable)."""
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
            if isinstance(h, dict) and h.get('basis') != 'primary_auxiliary' and h.get(hit_key) and h.get('result_id') is not None
        }
        total_nt += max(0, num_res - len(target_ids))
    return total_nt


def _query_rank(entry: dict[str, Any] | None) -> tuple[int, int, int, int]:
    """Monotonic ranking key: (anchor_aligned, passed_variants, passed_tn_variants, -orig_non_target_alerts)."""
    if not entry:
        return (-1, -1, -1, -10**9)
    return (
        1 if entry.get('anchor_aligned') else 0,
        int(entry.get('passed_variants', 0)),
        int(entry.get('passed_tn_variants', 0)),
        -int(entry.get('orig_non_target_alerts', 0)),
    )


def _make_best_snapshot(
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
    }


def _best_public_summary(best: dict[str, Any] | None) -> dict[str, Any] | None:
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


@timed('query', 'stage')
def run_query(task, spec, llm, retrieval, codeql, evaluator, limits, initial=None, variant_gate=None, lsp_client=None):
    output = Path(task.output_dir)
    ast_context = EvidenceAstContext(task, spec, limits)
    owned_lsp = None
    if (
        lsp_client is None
        and codeql is not None
        and getattr(codeql, 'pack', None) is not None
        and (Path(codeql.pack) / 'qlpack.yml').is_file()
    ):
        owned_lsp = CodeQLLspClient(codeql.pack, fallback_compiler=codeql)
        lsp_client = owned_lsp
    draft_context = QueryDraftContext(output, lsp_client=lsp_client)
    retrieval_tools = retrieval.tools() + ast_context.tools()
    draft_tools = draft_context.tools()
    tools = retrieval_tools + draft_tools
    by_name = {t.name: t for t in tools}
    retrieval_tool_names = {t.name for t in retrieval_tools}
    draft_tool_names = {t.name for t in draft_tools}
    # Single unified per-attempt model-call budget; close retrieval early enough
    # (up to 5 reserved turns for default 14-call attempts, at least 2 for small budgets)
    # so write_query -> check_query -> edit_query -> check_query -> SUBMIT fits inside Attempt 1.
    max_attempt_model_calls = max(1, limits.query_model_calls_per_attempt)
    draft_reserve_turns = (
        max(2, min(5, max_attempt_model_calls // 2))
        if max_attempt_model_calls >= 3
        else 1
    )
    retrieval_close_at = max(0, max_attempt_model_calls - draft_reserve_turns)

    def _is_gen_stage(state: dict[str, Any]) -> bool:
        return state.get('workflow_stage') == 'generalization'

    def _stage_limits(state: dict[str, Any]) -> tuple[int, int, int]:
        if _is_gen_stage(state):
            return (
                limits.generalization_max_query_attempts,
                limits.generalization_max_compile_repairs,
                limits.generalization_max_semantic_repairs,
            )
        return (
            limits.max_query_attempts,
            limits.max_compile_repairs,
            limits.max_semantic_repairs,
        )

    def _stage_counts(state: dict[str, Any]) -> tuple[int, int, int]:
        if _is_gen_stage(state):
            return (
                int(state.get('gen_attempts', 0)),
                int(state.get('gen_compile_repairs', 0)),
                int(state.get('gen_semantic_repairs', 0)),
            )
        return (
            int(state.get('candidate_count', state.get('attempt', 0))),
            int(state.get('compile_repairs', 0)),
            int(state.get('semantic_repairs', 0)),
        )

    def persist(state):
        serial = dict(state)
        serial['messages'] = messages_to_dict(state.get('messages', []))
        write_json(output / 'query_state.json', serial)

    def checkpointed(fn):
        def wrapped(state):
            with timing_span(
                    'query.' + fn.__name__,
                    attempt=state.get('candidate_count', state.get('attempt', 0))):
                result = fn(state)
            persist({**state, **result})
            return result
        return wrapped

    def _finish_with_best_or_exhausted(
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

    def prep(state):
        phase = state.get('generation_phase', 'initial')
        cur_attempts, cur_compile, cur_semantic = _stage_counts(state)
        max_attempts, max_compile, max_semantic = _stage_limits(state)
        if cur_attempts >= max_attempts:
            return _finish_with_best_or_exhausted(
                state, stop_reason_if_best='max_attempts_reached_fallback')
        if phase == 'compile_repair' and cur_compile >= max_compile:
            return _finish_with_best_or_exhausted(
                state, stop_reason_if_best='compile_budget_exhausted_fallback')
        if phase == 'semantic_repair' and cur_semantic >= max_semantic:
            return _finish_with_best_or_exhausted(
                state, stop_reason_if_best='max_semantic_repairs_reached')

        base_code = state.get('query_code', '')
        if (
            phase == 'semantic_repair'
            and state.get('use_best_as_repair_base')
            and state.get('best_query') is not None
        ):
            base_code = state['best_query']['query_code']

        draft_context.reset('' if phase == 'initial' else base_code)

        return {
            'messages': render(
                spec, base_code, state.get('feedback', ''),
                retrieval.summaries(), phase),
            'calls': 0,
            'tool_calls': 0,
            'retrieval_tool_calls': 0,
            'draft_tool_calls': 0,
            'draft_modified': False,
            'parse_retries': 0,
            'use_best_as_repair_base': False,
            'route': 'model',
        }

    def model(state):
        remaining(llm.deadline, 1)
        draft_modified = bool(state.get('draft_modified', False))
        if state['calls'] >= max_attempt_model_calls:
            if draft_modified and draft_context.read_current().strip():
                return {'route': 'extract'}
            return _finish_with_best_or_exhausted(
                state, stop_reason_if_best='model_calls_per_attempt_fallback')

        in_parse_retry = state.get('parse_retries', 0) > 0
        can_retrieve = (not in_parse_retry) and (state['calls'] < retrieval_close_at)
        has_draft_text = bool(draft_context.read_current().strip())
        write_only_tools = [
            t for t in draft_tools
            if t.name == 'write_query' or (has_draft_text and t.name == 'edit_query')
        ]

        messages = state['messages']
        if in_parse_retry:
            available = write_only_tools
        elif can_retrieve:
            available = retrieval_tools + draft_tools
        else:
            turns_left = max(1, max_attempt_model_calls - state['calls'])
            if draft_modified:
                available = draft_tools
                edit_hint = (
                    'finish any final edit/check via edit_query/check_query'
                    if lsp_client is not None
                    else 'finish any final edit via edit_query/write_query'
                )
                messages = messages + [HumanMessage(
                    content=(
                        f'Retrieval phase closed for this attempt ({turns_left} turn(s) remaining). '
                        f'Your query is already saved in draft.ql; '
                        f'{edit_hint} or reply SUBMIT now to compile and verify it.'
                    ))]
            else:
                available = write_only_tools
                write_hint = (
                    'Call write_query/edit_query now (then verify 0 errors with check_query before replying SUBMIT)'
                    if lsp_client is not None
                    else 'Call write_query/edit_query now'
                )
                messages = messages + [HumanMessage(
                    content=(
                        f'Retrieval phase closed for this attempt ({turns_left} turn(s) remaining). '
                        f'{write_hint} or return one complete ```query fenced block.'
                    ))]

        # Reserve before invoking: a crash/restart must not replenish this attempt's calls.
        persist({**state, 'messages': messages, 'calls': state['calls'] + 1, 'route': 'model'})
        llm_phase = 'query_generalization' if _is_gen_stage(state) else 'query'
        response = llm.call(messages, available, llm_phase)
        updated = {'messages': messages + [response], 'calls': state['calls'] + 1,
                   'route': 'tools' if response.tool_calls else 'extract'}
        persist({**state, **updated})
        return updated

    def call_tools(state):
        responses = []
        retrieval_used = state.get('retrieval_tool_calls', state.get('tool_calls', 0))
        draft_used = state.get('draft_tool_calls', 0)
        draft_context.sync_from_state(bool(state.get('draft_modified', False)))
        for call in state['messages'][-1].tool_calls:
            name = call['name']
            if name not in by_name:
                text = 'Tool unavailable; call write_query/edit_query or submit the query.'
            elif name in retrieval_tool_names:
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

    def extract(state):
        last_msg = state['messages'][-1]
        text = last_msg.content if isinstance(last_msg.content, str) else str(last_msg.content or '')
        draft_modified = bool(state.get('draft_modified', False))
        draft_context.sync_from_state(draft_modified)
        if (
            isinstance(last_msg, AIMessage)
            and not getattr(last_msg, 'tool_calls', None)
            and _RAW_DSML_TOOL_MARKUP_RE.search(text)
        ):
            error = (
                'Your previous response emitted raw DSML tool-call markup as plain text '
                'instead of invoking a structured tool call, so the edit was NOT applied to draft.ql. '
                'Re-issue the edit using a proper structured tool call (edit_query/write_query), '
                'or reply SUBMIT only after draft.ql contains the complete fix.'
            )
            if (state['parse_retries'] < limits.query_parse_retries and
                    state['calls'] < max_attempt_model_calls):
                return {
                    'messages': state['messages'] + [HumanMessage(content=error)],
                    'parse_retries': state['parse_retries'] + 1,
                    'route': 'model',
                }
            # If draft.ql already has saved edits, fall through and let compile/verify
            # evaluate it (entering normal compile_repair if needed) instead of aborting
            # the entire CVE with budget_exhausted.
            if not (draft_modified and draft_context.read_current().strip()):
                return _finish_with_best_or_exhausted(
                    state, stop_reason_if_best='parse_budget_fallback',
                    extra_updates={'feedback': error})
        if not draft_modified:
            try:
                evidence_request = extract_needs_evidence(text)
            except ValueError:
                evidence_request = None
        else:
            evidence_request = None
        if evidence_request is not None:
            phase = state.get('generation_phase', 'initial')
            candidate_count = state.get(
                'candidate_count', state.get('attempt', 0))
            request_count = state.get('evidence_request_count', 0)
            if phase == 'initial' and candidate_count == 0:
                if request_count >= limits.evidence_refresh_limit:
                    return {
                        'final_status': 'needs_review',
                        'feedback': (
                            'Evidence request limit reached. Last request: ' +
                            evidence_request.reason),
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
                'Update draft.ql via write_query/edit_query or return exactly one '
                'complete ```query fenced block without additional text.')
            if (state['parse_retries'] < limits.query_parse_retries and
                    state['calls'] < max_attempt_model_calls):
                return {
                    'messages': state['messages'] + [HumanMessage(content=error)],
                    'parse_retries': state['parse_retries'] + 1,
                    'route': 'model',
                }
            # If draft.ql already has saved edits, fall through and let compile/verify
            # evaluate it (entering normal compile_repair if needed) instead of aborting
            # the entire CVE with budget_exhausted.
            if not (draft_modified and draft_context.read_current().strip()):
                return _finish_with_best_or_exhausted(
                    state, stop_reason_if_best='parse_budget_fallback',
                    extra_updates={'feedback': error})
        try:
            if draft_modified:
                query = validate_query_text(draft_context.read_current())
            else:
                query = extract_query(text)
        except ValueError as exc:
            if (state['parse_retries'] < limits.query_parse_retries and
                    state['calls'] < max_attempt_model_calls):
                return {'messages': state['messages'] + [HumanMessage(content=str(exc))],
                        'parse_retries': state['parse_retries'] + 1, 'route': 'model'}
            return _finish_with_best_or_exhausted(
                state, stop_reason_if_best='parse_budget_fallback',
                extra_updates={'feedback': str(exc)})
        phase = state.get('generation_phase', 'initial')
        candidate_count = state.get('candidate_count', state.get('attempt', 0)) + 1
        query_path = codeql.pack / f'candidate-{candidate_count}.ql'
        write_text(query_path, query)
        write_text(output / 'attempts' / str(candidate_count) / 'query.ql', query)
        write_json(output / 'attempts' / str(candidate_count) / 'vuln_spec.json', spec)
        write_json(output / 'attempts' / str(candidate_count) / 'messages.json', messages_to_dict(state['messages']))
        updates = {
            'query_code': query,
            'query_path': str(query_path),
            'candidate_count': candidate_count,
            'attempt': candidate_count,
            'draft_modified': False,
            'route': 'compile',
        }
        if phase == 'compile_repair':
            updates['compile_repairs'] = state['compile_repairs'] + 1
        elif phase == 'semantic_repair':
            updates['semantic_repairs'] = state['semantic_repairs'] + 1
        if _is_gen_stage(state):
            updates['gen_attempts'] = int(state.get('gen_attempts', 0)) + 1
            if phase == 'compile_repair':
                updates['gen_compile_repairs'] = int(state.get('gen_compile_repairs', 0)) + 1
            elif phase == 'semantic_repair':
                updates['gen_semantic_repairs'] = int(state.get('gen_semantic_repairs', 0)) + 1
        return updates

    def compile_node(state):
        candidate = state['candidate_count']
        result = codeql.compile(state['query_path'], candidate)
        if result['returncode'] == 0:
            return {'last_compilable_query': state['query_code'], 'route': 'verify'}
        feedback = '\n\n'.join(
            text.strip()
            for text in (result.get('stderr', ''), result.get('stdout', ''))
            if text.strip()
        ) or 'CodeQL compilation failed without diagnostic output.'
        if is_transient_resource_error(feedback):
            raise RuntimeError(
                'CodeQL compilation failed due to OS resource exhaustion (EAGAIN / Cannot fork): '
                + feedback[-2000:]
            )
        if state.get('resume_from_q0_mode') and state.get('best_query') is None:
            return {
                'final_status': 'needs_review',
                'stop_reason': 'resume_q0_compile_failed',
                'feedback': feedback,
                'route': 'finish',
            }
        _, cur_compile, _ = _stage_counts(state)
        _, max_compile, _ = _stage_limits(state)
        if cur_compile >= max_compile:
            return _finish_with_best_or_exhausted(
                state, stop_reason_if_best='compile_budget_exhausted_fallback')
        return {
            'generation_phase': 'compile_repair',
            'feedback': feedback,
            'history': state['history'] + [
                f'Candidate {candidate}: compilation failed'],
            'route': 'prep',
        }

    def verify(state):
        candidate = state['candidate_count']
        timed_out_side = None
        timeout_exc = None
        try:
            old, old_run = codeql.analyze(task.buggy_db_path, state['query_path'], 'buggy', candidate)
        except subprocess.TimeoutExpired as exc:
            timed_out_side = 'buggy'
            timeout_exc = exc
        if timeout_exc is None:
            try:
                new, new_run = codeql.analyze(task.fixed_db_path, state['query_path'], 'fixed', candidate)
            except subprocess.TimeoutExpired as exc:
                timed_out_side = 'fixed'
                timeout_exc = exc
        if timeout_exc is not None:
            raw_deadline = getattr(llm, 'deadline', None)
            wall_left = float('inf') if raw_deadline is None else (raw_deadline - time.time())
            _, _, cur_semantic = _stage_counts(state)
            _, _, max_semantic = _stage_limits(state)
            if (
                state.get('best_query') is not None
                or state.get('resume_from_q0_mode')
                or cur_semantic >= max_semantic
                or wall_left <= 15
            ):
                raise timeout_exc
            timeout_val = getattr(timeout_exc, 'timeout', limits.database_run_timeout_seconds)
            timeout_fb = (
                f'[Query Execution Timeout] Candidate {candidate} exceeded the per-database CodeQL '
                f'analysis timeout ({timeout_val}s) while scanning the original {timed_out_side} database '
                'and produced no usable results.\n'
                'Simplify and optimize the query to eliminate evaluation blowup:\n'
                '- Avoid nested transitive closures (e.g., `getAChildExpr*()` / `getAChildExpr+()` inside `not exists(...)`) '
                'and unconstrained Cartesian products across AST nodes.\n'
                '- Restrict `isSource`, `isSink`, `isBarrier`, and helper predicates to the specific relevant APIs/types '
                'instead of scanning all expressions or strings in the repository.\n'
                '- Prefer standard CodeQL `Guards` / `DataFlow` / `TaintTracking` primitives over hand-rolled recursive AST walkers.'
            )
            write_text(
                output / 'attempts' / str(candidate) / 'timeout_feedback.txt',
                timeout_fb,
            )
            return {
                'generation_phase': 'semantic_repair',
                'feedback': timeout_fb,
                'history': state['history'] + [
                    f'Candidate {candidate}: {timed_out_side} database analysis timed out ({timeout_val}s)'
                ],
                'route': 'prep',
            }
        with timing_span('query.evaluate', attempt=candidate):
            result = evaluator.evaluate(old, new)
        result['runs'] = {'buggy': old_run, 'fixed': new_run}
        write_json(output / 'attempts' / str(candidate) / 'evaluation.json', result)

        # ---- Branch A: Passed original full-repo hard baseline ----
        if result['verified']:
            if variant_gate is None:
                return {
                    'evaluation': result,
                    'final_status': 'query_verified',
                    'stop_reason': 'original_repo_verified',
                    'feedback': '',
                    'route': 'finish',
                }

            updates: dict[str, Any] = {
                'evaluation': result,
                'workflow_stage': 'generalization',
            }

            # Backup the very first query that passes the original repo (baseline ablation copy Q0)
            orig_nt = _orig_non_target_alert_count(result)
            target_only_path = state.get('target_only_verified_path')
            if not target_only_path:
                t_path = output / 'target_only_verified.ql'
                write_text(t_path, state['query_code'])
                target_only_path = str(t_path)
                updates['target_only_verified_path'] = target_only_path
                updates['q0_candidate'] = candidate
                updates['baseline_orig_non_target_alerts'] = orig_nt
                base_nt = orig_nt
            elif state.get('baseline_orig_non_target_alerts') is None:
                # e.g. --resume-from-q0 pre-populated target_only_verified_path before verifying Q0
                updates['q0_candidate'] = state.get('q0_candidate') or candidate
                updates['baseline_orig_non_target_alerts'] = orig_nt
                base_nt = orig_nt
            else:
                base_nt = int(state['baseline_orig_non_target_alerts'])

            gen_semantic = int(state.get('gen_semantic_repairs', 0))
            gen_max_semantic = limits.generalization_max_semantic_repairs

            prior_best = state.get('best_query')
            best = prior_best
            stagnant = int(state.get('stagnant_rounds', 0))

            # Anti-Overgeneralization Circuit Breaker: reject runaway non-target alert explosion
            explosion_limit = max(
                base_nt * limits.orig_alert_explosion_factor + 20,
                limits.orig_alert_explosion_floor,
            )
            if prior_best is not None and orig_nt > explosion_limit:
                stagnant += 1
                updates['best_query'] = best
                updates['stagnant_rounds'] = stagnant
                if stagnant >= limits.early_stop_stagnant_rounds:
                    return _finish_with_best_or_exhausted(
                        state, stop_reason_if_best='early_stop_stagnation', extra_updates=updates)
                if gen_semantic >= gen_max_semantic:
                    return _finish_with_best_or_exhausted(
                        state, stop_reason_if_best='max_semantic_repairs_reached', extra_updates=updates)
                explosion_fb = (
                    f'[Original Repository Alert Explosion Guard] Your revised query still detected the target '
                    f'vulnerability, but its non-target alerts across the original repository spiked from '
                    f'{base_nt} to {orig_nt} (exceeding safety limit {explosion_limit}). '
                    'The query has been restored to your highest-scoring clean candidate. '
                    'Tighten source/sink/barrier precision so generalization does not cause widespread false positives.'
                )
                write_text(
                    output / 'attempts' / str(candidate) / 'variant_feedback.txt',
                    explosion_fb,
                )
                return {
                    **updates,
                    'generation_phase': 'semantic_repair',
                    'use_best_as_repair_base': True,
                    'feedback': explosion_fb,
                    'history': state['history'] + [
                        f'Candidate {candidate}: rejected by original-repo alert explosion guard ({base_nt} -> {orig_nt}, limit={explosion_limit})'
                    ],
                    'route': 'prep',
                }

            if best is None:
                best = _make_best_snapshot(
                    candidate=candidate,
                    query_code=state['query_code'],
                    query_path=state['query_path'],
                    evaluation=result,
                    anchor_aligned=False,
                    passed_variants=0,
                    total_applicable_variants=0,
                    orig_non_target_alerts=orig_nt,
                )

            with timing_span('query.seed_align', attempt=candidate):
                gate_outcome = variant_gate.evaluate_candidate(
                    candidate=candidate,
                    query_path=state['query_path'],
                    query_code=state['query_code'],
                    original_evaluation=result,
                    current_lock=state.get('seed_lock'),
                    current_suite_lock=state.get('variant_suite_lock'),
                )
            result['seed_alignment'] = gate_outcome['seed_alignment']
            result['variant_generation'] = gate_outcome['variant_generation']
            result['four_dim_evaluation'] = gate_outcome['four_dim_evaluation']
            write_json(output / 'attempts' / str(candidate) / 'evaluation.json', result)

            updates.update({
                'evaluation': result,
                'seed_alignment': gate_outcome['seed_alignment'],
                'variant_generation': gate_outcome['variant_generation'],
                'four_dim_evaluation': gate_outcome['four_dim_evaluation'],
            })
            if gate_outcome.get('seed_lock') is not None:
                updates['seed_lock'] = gate_outcome['seed_lock']
            if gate_outcome.get('variant_suite_lock') is not None:
                updates['variant_suite_lock'] = gate_outcome['variant_suite_lock']

            # Sub-branch A1: Anchor-aligned (passed orig repo + seed pair)
            if gate_outcome.get('anchor_aligned'):
                passed_v = int(gate_outcome.get('passed_variants', 0))
                total_v = int(gate_outcome.get('total_applicable_variants', 0))
                passed_tn = int(gate_outcome.get('passed_tn_variants', 0))
                total_tn = int(gate_outcome.get('total_tn_variants', 0))
                all_passed = bool(gate_outcome.get('all_variants_passed', False))
                aligned_entry = _make_best_snapshot(
                    candidate=candidate,
                    query_code=state['query_code'],
                    query_path=state['query_path'],
                    evaluation=result,
                    anchor_aligned=True,
                    passed_variants=passed_v,
                    total_applicable_variants=total_v,
                    passed_tn_variants=passed_tn,
                    total_tn_variants=total_tn,
                    orig_non_target_alerts=orig_nt,
                    dimension_verdicts=(gate_outcome.get('four_dim_evaluation') or {}).get('dimensions'),
                )

                if _query_rank(aligned_entry) > _query_rank(best):
                    best = aligned_entry
                    stagnant = 0
                else:
                    stagnant += 1

                updates['best_query'] = best
                updates['stagnant_rounds'] = stagnant

                # Stop Point 1: All applicable variants passed (or gate does not request repair)
                if all_passed or not gate_outcome.get('request_semantic_repair'):
                    stop_label = 'all_variants_passed' if all_passed else 'anchor_aligned_done'
                    return _finish_with_best_or_exhausted(
                        state, stop_reason_if_best=stop_label, extra_updates=updates)

                # Stop Point 2: Early stop after 2 consecutive non-improving rounds
                if stagnant >= limits.early_stop_stagnant_rounds:
                    return _finish_with_best_or_exhausted(
                        state, stop_reason_if_best='early_stop_stagnation', extra_updates=updates)

                # Stop Point 3: Max Stage 2 semantic repairs reached -> output best_query
                if gen_semantic >= gen_max_semantic:
                    return _finish_with_best_or_exhausted(
                        state, stop_reason_if_best='max_semantic_repairs_reached', extra_updates=updates)

                feedback = (
                    gate_outcome.get('repair_feedback')
                    or 'Variant generalization check failed.'
                )
                write_text(
                    output / 'attempts' / str(candidate) / 'variant_feedback.txt',
                    feedback,
                )
                return {
                    **updates,
                    'generation_phase': 'semantic_repair',
                    'use_best_as_repair_base': True,
                    'feedback': feedback,
                    'history': state['history'] + [
                        f'Candidate {candidate}: variant score {passed_v}/{total_v} (best {best["passed_variants"]}/{best["total_applicable_variants"]}, stagnant={stagnant})'
                    ],
                    'route': 'prep',
                }

            # Sub-branch A2: Passed original repo, but did NOT align on Seed
            updates['best_query'] = best
            if gate_outcome.get('request_semantic_repair'):
                if prior_best is not None:
                    stagnant += 1
                updates['stagnant_rounds'] = stagnant

                if stagnant >= limits.early_stop_stagnant_rounds:
                    return _finish_with_best_or_exhausted(
                        state, stop_reason_if_best='early_stop_stagnation', extra_updates=updates)

                if gen_semantic >= gen_max_semantic:
                    return _finish_with_best_or_exhausted(
                        state, stop_reason_if_best='max_semantic_repairs_reached', extra_updates=updates)

                feedback = (
                    gate_outcome.get('repair_feedback')
                    or 'Seed alignment check attributed mismatch to candidate query overfitting.'
                )
                write_text(
                    output / 'attempts' / str(candidate) / 'variant_feedback.txt',
                    feedback,
                )
                return {
                    **updates,
                    'generation_phase': 'semantic_repair',
                    'use_best_as_repair_base': prior_best is not None,
                    'feedback': feedback,
                    'history': state['history'] + [
                        f'Candidate {candidate}: alignment router requested query repair (stagnant={stagnant})'
                    ],
                    'route': 'prep',
                }

            # Fallback when unaligned and no further repair requested (e.g. UNDETERMINED or legacy gate)
            updates['stagnant_rounds'] = stagnant
            return _finish_with_best_or_exhausted(
                state, stop_reason_if_best='anchor_unaligned_fallback', extra_updates=updates)

        # ---- Branch B: Failed original full-repo hard baseline ----
        if result['fixed_target_status'] == 'unresolved':
            return {'evaluation': result, 'final_status': 'needs_review', 'route': 'finish'}

        prior_best = state.get('best_query')
        if state.get('resume_from_q0_mode') and prior_best is None:
            return {
                'evaluation': result,
                'final_status': 'needs_review',
                'stop_reason': 'resume_q0_not_verified',
                'feedback': 'Supplied Q0 query failed original repository verification.',
                'route': 'finish',
            }

        stagnant = int(state.get('stagnant_rounds', 0))
        if prior_best is not None:
            stagnant += 1
            if variant_gate is not None and stagnant >= limits.early_stop_stagnant_rounds:
                return _finish_with_best_or_exhausted(
                    state,
                    stop_reason_if_best='early_stop_stagnation',
                    extra_updates={'stagnant_rounds': stagnant, 'best_query': prior_best},
                )

        _, _, cur_semantic = _stage_counts(state)
        _, _, max_semantic = _stage_limits(state)
        if cur_semantic >= max_semantic:
            return _finish_with_best_or_exhausted(
                state,
                stop_reason_if_best='max_semantic_repairs_reached',
                extra_updates={'evaluation': result, 'stagnant_rounds': stagnant},
            )

        feedback = build_semantic_report(
            task, old, new, result, evaluator.granularity)
        if prior_best is not None:
            feedback = (
                'NOTE: Your previous repair candidate regressed and FAILED the original repository hard baseline. '
                'The CURRENT COMPLETE QUERY shown above has been restored to your highest-scoring verified query '
                f'(candidate {prior_best["candidate"]}, variants {prior_best["passed_variants"]}/{prior_best["total_applicable_variants"]}). '
                'Improve its generalization without breaking original repository detection.\n\n'
                + feedback
            )
        write_text(
            output / 'attempts' / str(candidate) / 'semantic_report.txt',
            feedback)
        return {
            'evaluation': result,
            'stagnant_rounds': stagnant,
            'use_best_as_repair_base': prior_best is not None,
            'generation_phase': 'semantic_repair',
            'feedback': feedback,
            'history': state['history'] + [
                f'Candidate {candidate}: target verification failed'],
            'route': 'prep',
        }

    def finish(state):
        persist(state)
        if state.get('final_status') == 'query_verified':
            best = state.get('best_query')
            final_code = (best['query_code'] if best else state['query_code'])
            write_text(output / 'final.ql', final_code)
            if variant_gate is not None:
                write_json(output / 'generalization_summary.json', {
                    'final_status': state.get('final_status'),
                    'stop_reason': state.get('stop_reason'),
                    'workflow_stage': state.get('workflow_stage', 'generalization'),
                    'q0_candidate': state.get('q0_candidate'),
                    'stagnant_rounds': state.get('stagnant_rounds', 0),
                    'semantic_repairs': state.get('semantic_repairs', 0),
                    'compile_repairs': state.get('compile_repairs', 0),
                    'candidate_count': state.get('candidate_count', 0),
                    'gen_attempts': state.get('gen_attempts', 0),
                    'gen_semantic_repairs': state.get('gen_semantic_repairs', 0),
                    'gen_compile_repairs': state.get('gen_compile_repairs', 0),
                    'target_only_verified_path': state.get('target_only_verified_path'),
                    'best_query': _best_public_summary(best),
                    'seed_lock': state.get('seed_lock'),
                    'variant_suite_lock': state.get('variant_suite_lock'),
                    'four_dim_evaluation': state.get('four_dim_evaluation'),
                })
            return {'final_query_path': str(output / 'final.ql')}
        return {}

    graph = StateGraph(QueryState)
    for name, fn in [('prep', prep), ('model', model), ('tools', call_tools), ('extract', extract),
                     ('compile', compile_node), ('verify', verify), ('finish', finish)]:
        graph.add_node(name, checkpointed(fn))
    graph.add_conditional_edges(START, lambda s: s.get('route', 'prep'))
    for name in ('prep', 'model', 'tools', 'extract', 'compile', 'verify'):
        graph.add_conditional_edges(name, lambda s: s['route'])
    graph.add_edge('finish', END)
    start = dict(initial or {})
    start.setdefault('candidate_count', start.get('attempt', 0))
    start.setdefault('attempt', start['candidate_count'])
    start.setdefault('q0_candidate', 0)
    start.setdefault('workflow_stage', 'generalization' if start.get('best_query') is not None else 'q0_synthesis')
    start.setdefault('resume_from_q0_mode', False)
    start.setdefault('compile_repairs', 0)
    start.setdefault('semantic_repairs', 0)
    start.setdefault('gen_attempts', 0)
    start.setdefault('gen_compile_repairs', 0)
    start.setdefault('gen_semantic_repairs', 0)
    start.setdefault('stagnant_rounds', 0)
    start.setdefault('evidence_request_count', 0)
    start.setdefault('history', [])
    start.setdefault('query_code', '')
    start.setdefault('best_query', None)
    start.setdefault('use_best_as_repair_base', False)
    start.setdefault('retrieval_tool_calls', start.get('tool_calls', 0))
    start.setdefault('draft_tool_calls', 0)
    start.setdefault('draft_modified', False)
    draft_context.sync_from_state(bool(start.get('draft_modified', False)))
    if 'generation_phase' not in start:
        last_event = start['history'][-1] if start['history'] else ''
        if 'compilation failed' in last_event:
            start['generation_phase'] = 'compile_repair'
        elif start['candidate_count']:
            start['generation_phase'] = 'semantic_repair'
        else:
            start['generation_phase'] = 'initial'
    try:
        return graph.compile().invoke(start, {'recursion_limit': limits.query_graph_recursion_limit})
    except (BudgetExceeded, subprocess.TimeoutExpired) as exc:
        state_file = output / 'query_state.json'
        if state_file.is_file():
            try:
                saved = json.loads(state_file.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError):
                saved = None
            best = saved.get('best_query') if isinstance(saved, dict) else None
            if isinstance(best, dict) and best.get('query_code'):
                stop_reason = (
                    'subprocess_timeout_fallback'
                    if isinstance(exc, subprocess.TimeoutExpired)
                    else 'wall_budget_exhausted_fallback'
                )
                recovered = dict(saved)
                recovered.update(
                    final_status='query_verified',
                    stop_reason=stop_reason,
                    budget_interrupted_reason=str(exc),
                    query_code=best['query_code'],
                    query_path=best['query_path'],
                    evaluation=best['evaluation'],
                    route='finish',
                )
                write_text(output / 'final.ql', best['query_code'])
                recovered['final_query_path'] = str(output / 'final.ql')
                if variant_gate is not None:
                    write_json(output / 'generalization_summary.json', {
                        'final_status': recovered.get('final_status'),
                        'stop_reason': recovered.get('stop_reason'),
                        'budget_interrupted_reason': str(exc),
                        'workflow_stage': recovered.get('workflow_stage', 'generalization'),
                        'q0_candidate': recovered.get('q0_candidate'),
                        'stagnant_rounds': recovered.get('stagnant_rounds', 0),
                        'semantic_repairs': recovered.get('semantic_repairs', 0),
                        'compile_repairs': recovered.get('compile_repairs', 0),
                        'candidate_count': recovered.get('candidate_count', 0),
                        'gen_attempts': recovered.get('gen_attempts', 0),
                        'gen_semantic_repairs': recovered.get('gen_semantic_repairs', 0),
                        'gen_compile_repairs': recovered.get('gen_compile_repairs', 0),
                        'target_only_verified_path': recovered.get('target_only_verified_path'),
                        'best_query': _best_public_summary(best),
                        'seed_lock': recovered.get('seed_lock'),
                        'variant_suite_lock': recovered.get('variant_suite_lock'),
                        'four_dim_evaluation': recovered.get('four_dim_evaluation'),
                    })
                return recovered
        raise
    finally:
        if owned_lsp is not None:
            owned_lsp.close()
