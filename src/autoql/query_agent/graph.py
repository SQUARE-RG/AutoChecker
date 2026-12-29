"""Stage 1 QueryAgent (Q0 synthesis) and two-stage handoff into Stage 3 RefinementAgent."""
from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from langgraph.graph import END, START, StateGraph

from autoql.runtime import write_json, write_text
from autoql.timing import timed, timing_span
from .attempt_loop import (
    RAW_DSML_TOOL_MARKUP_RE as _RAW_DSML_TOOL_MARKUP_RE,
    analyze_original_databases,
    best_public_summary as _best_public_summary,
    compile_candidate_query,
    compute_attempt_pacing,
    finish_with_best_or_exhausted,
    format_query_metadata_error_feedback,
    make_best_snapshot as _make_best_snapshot,
    orig_non_target_alert_count as _orig_non_target_alert_count,
    persist_query_state,
    query_rank as _query_rank,
    run_extract_turn,
    run_model_turn,
    run_tool_turn,
)
from .codeql import QueryMetadataAnalysisError
from .codeql_lib_index import CodeQLLibContext
from .lsp_client import CodeQLLspClient
from .nodes import extract_needs_evidence, extract_query, validate_query_text
from .prompt_renderer import render
from .semantic_report import build_semantic_report
from .state import QueryState
from .tools import EvidenceAstContext, QueryDraftContext


@timed('query', 'stage')
def run_q0_synthesis(
    task,
    spec,
    llm,
    retrieval,
    codeql,
    evaluator,
    limits,
    initial=None,
    *,
    lsp_client=None,
    write_final_ql: bool = True,
):
    """Run Stage 1 QueryAgent: synthesize and verify Q0 against the original (buggy, fixed) repo."""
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
    lib_context = CodeQLLibContext.from_codeql(codeql)
    retrieval_tools = retrieval.tools() + lib_context.tools() + ast_context.tools()
    draft_tools = draft_context.tools()
    # Fixed tool schema for the entire Stage 1 attempt (KV-Cache preservation).
    fixed_tools = retrieval_tools + draft_tools
    by_name = {t.name: t for t in fixed_tools}
    retrieval_tool_names = {t.name for t in retrieval_tools}
    draft_tool_names = {t.name for t in draft_tools}

    max_attempt_model_calls, _, retrieval_close_at = compute_attempt_pacing(
        limits.query_model_calls_per_attempt,
        max_reserve=5,
    )

    def persist(state):
        persist_query_state(output, state)

    def checkpointed(fn):
        def wrapped(state):
            with timing_span(
                'query.' + fn.__name__,
                attempt=state.get('candidate_count', state.get('attempt', 0)),
            ):
                result = fn(state)
            persist({**state, **result})
            return result
        return wrapped

    def prep(state):
        phase = state.get('generation_phase', 'initial')
        cur_attempts = int(state.get('candidate_count', state.get('attempt', 0)))
        cur_compile = int(state.get('compile_repairs', 0))
        cur_semantic = int(state.get('semantic_repairs', 0))
        if cur_attempts >= limits.max_query_attempts:
            return finish_with_best_or_exhausted(
                state, stop_reason_if_best='max_attempts_reached_fallback'
            )
        if phase == 'compile_repair' and cur_compile >= limits.max_compile_repairs:
            return finish_with_best_or_exhausted(
                state, stop_reason_if_best='compile_budget_exhausted_fallback'
            )
        if phase == 'semantic_repair' and cur_semantic >= limits.max_semantic_repairs:
            return finish_with_best_or_exhausted(
                state, stop_reason_if_best='max_semantic_repairs_reached'
            )

        base_code = state.get('query_code', '')
        draft_context.reset('' if phase == 'initial' else base_code)

        return {
            'messages': render(
                spec,
                base_code,
                state.get('feedback', ''),
                retrieval.summaries(limit=20),
                phase,
            ),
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
        return run_model_turn(
            state,
            llm=llm,
            llm_phase='query',
            fixed_tools=fixed_tools,
            draft_context=draft_context,
            lsp_client=lsp_client,
            max_attempt_model_calls=max_attempt_model_calls,
            retrieval_close_at=retrieval_close_at,
            persist=persist,
            prefer_edit_in_closeout=False,
        )

    def call_tools(state):
        return run_tool_turn(
            state,
            by_name=by_name,
            retrieval_tool_names=retrieval_tool_names,
            draft_tool_names=draft_tool_names,
            draft_context=draft_context,
            lsp_client=lsp_client,
            max_attempt_model_calls=max_attempt_model_calls,
            retrieval_close_at=retrieval_close_at,
            persist=persist,
        )

    def extract(state):
        return run_extract_turn(
            state,
            output=output,
            spec=spec,
            codeql=codeql,
            limits=limits,
            draft_context=draft_context,
            max_attempt_model_calls=max_attempt_model_calls,
            allow_needs_evidence=True,
            is_refinement_stage=False,
        )

    def compile_node(state):
        candidate = state['candidate_count']
        ok, feedback = compile_candidate_query(codeql, state['query_path'], candidate)
        if ok:
            return {'last_compilable_query': state['query_code'], 'route': 'verify'}
        cur_compile = int(state.get('compile_repairs', 0))
        if cur_compile >= limits.max_compile_repairs:
            return finish_with_best_or_exhausted(
                state, stop_reason_if_best='compile_budget_exhausted_fallback'
            )
        return {
            'generation_phase': 'compile_repair',
            'feedback': feedback,
            'history': state['history'] + [f'Candidate {candidate}: compilation failed'],
            'route': 'prep',
        }

    def verify(state):
        candidate = state['candidate_count']
        try:
            old, old_run, new, new_run, timed_out_side, timeout_exc = analyze_original_databases(
                task, codeql, state['query_path'], candidate
            )
        except QueryMetadataAnalysisError as exc:
            cur_compile = int(state.get('compile_repairs', 0))
            if cur_compile >= limits.max_compile_repairs:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='compile_budget_exhausted_fallback'
                )
            return {
                'generation_phase': 'compile_repair',
                'feedback': format_query_metadata_error_feedback(str(exc)),
                'history': state['history'] + [
                    f'Candidate {candidate}: query metadata/result-pattern error during analysis'
                ],
                'route': 'prep',
            }
        if timeout_exc is not None:
            raw_deadline = getattr(llm, 'deadline', None)
            wall_left = float('inf') if raw_deadline is None else (raw_deadline - time.time())
            cur_semantic = int(state.get('semantic_repairs', 0))
            if cur_semantic >= limits.max_semantic_repairs or wall_left <= 15:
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
            write_text(output / 'attempts' / str(candidate) / 'timeout_feedback.txt', timeout_fb)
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

        if result['verified']:
            return {
                'evaluation': result,
                'final_status': 'query_verified',
                'stop_reason': 'original_repo_verified',
                'feedback': '',
                'route': 'finish',
            }

        if result['fixed_target_status'] == 'unresolved':
            return {'evaluation': result, 'final_status': 'needs_review', 'route': 'finish'}

        cur_semantic = int(state.get('semantic_repairs', 0))
        if cur_semantic >= limits.max_semantic_repairs:
            return finish_with_best_or_exhausted(
                state,
                stop_reason_if_best='max_semantic_repairs_reached',
                extra_updates={'evaluation': result},
            )

        feedback = build_semantic_report(task, old, new, result, evaluator.granularity)
        write_text(output / 'attempts' / str(candidate) / 'semantic_report.txt', feedback)
        return {
            'evaluation': result,
            'generation_phase': 'semantic_repair',
            'feedback': feedback,
            'history': state['history'] + [f'Candidate {candidate}: target verification failed'],
            'route': 'prep',
        }

    def finish(state):
        persist(state)
        if state.get('final_status') == 'query_verified' and write_final_ql:
            write_text(output / 'final.ql', state['query_code'])
            return {'final_query_path': str(output / 'final.ql')}
        return {}

    graph = StateGraph(QueryState)
    for name, fn in [
        ('prep', prep),
        ('model', model),
        ('tools', call_tools),
        ('extract', extract),
        ('compile', compile_node),
        ('verify', verify),
        ('finish', finish),
    ]:
        graph.add_node(name, checkpointed(fn))
    graph.add_conditional_edges(START, lambda s: s.get('route', 'prep'))
    for name in ('prep', 'model', 'tools', 'extract', 'compile', 'verify'):
        graph.add_conditional_edges(name, lambda s: s['route'])
    graph.add_edge('finish', END)

    start = dict(initial or {})
    start['workflow_stage'] = 'q0_synthesis'
    start.setdefault('candidate_count', start.get('attempt', 0))
    start.setdefault('attempt', start['candidate_count'])
    start.setdefault('q0_candidate', 0)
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
    start.setdefault('rejected_attempts', [])
    start.setdefault('orig_regressed', False)
    start.setdefault('attempt_include_ast', False)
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
    finally:
        if owned_lsp is not None:
            owned_lsp.close()


def run_query(
    task,
    spec,
    llm,
    retrieval,
    codeql,
    evaluator,
    limits,
    initial=None,
    variant_gate=None,
    lsp_client=None,
):
    """Coordinate Stage 1 QueryAgent (Q0 synthesis) and Stage 3 RefinementAgent (generalization).

    Shares a single warm CodeQLLspClient across both stages when running end-to-end,
    while allowing Stage 3 RefinementAgent to be entered directly on ``--resume-from-q0``
    or when resuming a checkpoint already inside Stage 3.
    """
    from autoql.refinement_agent import run_refinement

    owned_lsp = None
    if (
        lsp_client is None
        and codeql is not None
        and getattr(codeql, 'pack', None) is not None
        and (Path(codeql.pack) / 'qlpack.yml').is_file()
    ):
        owned_lsp = CodeQLLspClient(codeql.pack, fallback_compiler=codeql)
        lsp_client = owned_lsp

    try:
        init = dict(initial or {})
        in_refinement = (
            init.get('workflow_stage') == 'generalization'
            or init.get('best_query') is not None
        )
        if variant_gate is not None and in_refinement:
            return run_refinement(
                task,
                spec,
                llm,
                retrieval,
                codeql,
                evaluator,
                limits,
                variant_gate=variant_gate,
                initial=init,
                lsp_client=lsp_client,
            )

        q0_state = run_q0_synthesis(
            task,
            spec,
            llm,
            retrieval,
            codeql,
            evaluator,
            limits,
            initial=init,
            lsp_client=lsp_client,
            write_final_ql=(variant_gate is None),
        )
        if variant_gate is None or q0_state.get('final_status') != 'query_verified':
            return q0_state

        handoff = dict(q0_state)
        handoff.update(
            workflow_stage='generalization',
            final_status='',
            stop_reason='',
            route='seed_gate',
        )
        return run_refinement(
            task,
            spec,
            llm,
            retrieval,
            codeql,
            evaluator,
            limits,
            variant_gate=variant_gate,
            initial=handoff,
            lsp_client=lsp_client,
        )
    finally:
        if owned_lsp is not None:
            owned_lsp.close()
