"""Independent Stage 3 RefinementAgent graph for variant-driven query generalization."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

from langgraph.graph import END, START, StateGraph

from autoql.query_agent.attempt_loop import (
    analyze_original_databases,
    best_public_summary,
    compile_candidate_query,
    compute_attempt_pacing,
    finish_with_best_or_exhausted,
    format_query_metadata_error_feedback,
    make_best_snapshot,
    orig_non_target_alert_count,
    persist_query_state,
    query_rank,
    run_extract_turn,
    run_model_turn,
    run_tool_turn,
)
from autoql.query_agent.codeql import QueryMetadataAnalysisError
from autoql.query_agent.codeql_lib_index import CodeQLLibContext
from autoql.query_agent.lsp_client import CodeQLLspClient
from autoql.query_agent.semantic_report import build_semantic_report
from autoql.query_agent.state import QueryState
from autoql.query_agent.tools import EvidenceAstContext, QueryDraftContext
from autoql.runtime import BudgetExceeded, write_json, write_text
from autoql.timing import timed, timing_span
from .prompts import render_refinement, summarize_rejected_attempt


def _write_generalization_summary(
    output: Path,
    state: dict[str, Any],
    best: dict[str, Any] | None,
    *,
    budget_interrupted_reason: str | None = None,
) -> None:
    payload: dict[str, Any] = {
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
        'best_query': best_public_summary(best),
        'seed_lock': state.get('seed_lock'),
        'variant_suite_lock': state.get('variant_suite_lock'),
        'four_dim_evaluation': state.get('four_dim_evaluation'),
    }
    if budget_interrupted_reason is not None:
        payload['budget_interrupted_reason'] = budget_interrupted_reason
    write_json(output / 'generalization_summary.json', payload)


@timed('refinement', 'stage')
def run_refinement(
    task,
    spec,
    llm,
    retrieval,
    codeql,
    evaluator,
    limits,
    variant_gate,
    initial: dict[str, Any],
    lsp_client=None,
):
    """Run Stage 3 RefinementAgent: Seed/Variant gate + incremental edit loop + 3 stop points."""
    if variant_gate is None:
        raise ValueError('run_refinement requires a non-None variant_gate')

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
    doc_tools = retrieval.tools() + lib_context.tools()
    ast_tools = ast_context.tools()
    draft_tools = draft_context.tools()

    standard_tools = doc_tools + draft_tools
    regression_tools = doc_tools + ast_tools + draft_tools
    all_by_name = {t.name: t for t in regression_tools}
    retrieval_tool_names = {t.name for t in (doc_tools + ast_tools)}
    draft_tool_names = {t.name for t in draft_tools}

    max_attempt_model_calls, _, retrieval_close_at = compute_attempt_pacing(
        limits.refinement_model_calls_per_attempt,
        max_reserve=5,
    )

    def persist(state):
        persist_query_state(output, state)

    def checkpointed(fn):
        def wrapped(state):
            with timing_span(
                'refinement.' + fn.__name__,
                attempt=state.get('candidate_count', state.get('attempt', 0)),
            ):
                result = fn(state)
            persist({**state, **result})
            return result
        return wrapped

    def _attempt_tools(state: dict[str, Any]) -> list[Any]:
        # Fixed for the entire attempt (KV-Cache invariant!). Only includes get_evidence_ast
        # when the previous attempt actually regressed on the original repository.
        return regression_tools if state.get('attempt_include_ast') else standard_tools

    def prep(state):
        phase = state.get('generation_phase', 'semantic_repair')
        gen_attempts = int(state.get('gen_attempts', 0))
        gen_compile = int(state.get('gen_compile_repairs', 0))
        gen_semantic = int(state.get('gen_semantic_repairs', 0))
        if gen_attempts >= limits.generalization_max_query_attempts:
            return finish_with_best_or_exhausted(
                state, stop_reason_if_best='max_attempts_reached_fallback'
            )
        if phase == 'compile_repair' and gen_compile >= limits.generalization_max_compile_repairs:
            return finish_with_best_or_exhausted(
                state, stop_reason_if_best='compile_budget_exhausted_fallback'
            )
        if phase == 'semantic_repair' and gen_semantic >= limits.generalization_max_semantic_repairs:
            return finish_with_best_or_exhausted(
                state, stop_reason_if_best='max_semantic_repairs_reached'
            )

        base_code = state.get('query_code', '')
        if (
            phase == 'semantic_repair'
            and state.get('use_best_as_repair_base')
            and state.get('best_query') is not None
        ):
            base_code = state['best_query']['query_code']

        draft_context.reset(base_code)
        include_ast = bool(state.get('orig_regressed', False)) and phase != 'compile_repair'

        return {
            'messages': render_refinement(
                spec,
                base_code,
                state.get('feedback', ''),
                retrieval.summaries(limit=24),
                phase,
                rejected_attempts=state.get('rejected_attempts') or [],
                include_full_evidence=include_ast,
            ),
            'calls': 0,
            'tool_calls': 0,
            'retrieval_tool_calls': 0,
            'draft_tool_calls': 0,
            'draft_modified': False,
            'parse_retries': 0,
            'use_best_as_repair_base': False,
            'attempt_include_ast': include_ast,
            'route': 'model',
        }

    def model(state):
        return run_model_turn(
            state,
            llm=llm,
            llm_phase='query_generalization',
            fixed_tools=_attempt_tools(state),
            draft_context=draft_context,
            lsp_client=lsp_client,
            max_attempt_model_calls=max_attempt_model_calls,
            retrieval_close_at=retrieval_close_at,
            persist=persist,
            prefer_edit_in_closeout=True,
        )

    def call_tools(state):
        active_by_name = {t.name: t for t in _attempt_tools(state)}
        return run_tool_turn(
            state,
            by_name=active_by_name,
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
            allow_needs_evidence=False,
            is_refinement_stage=True,
        )

    def compile_node(state):
        candidate = state['candidate_count']
        ok, feedback = compile_candidate_query(codeql, state['query_path'], candidate)
        if ok:
            return {'last_compilable_query': state['query_code'], 'route': 'verify'}
        if state.get('resume_from_q0_mode') and state.get('best_query') is None:
            return {
                'final_status': 'needs_review',
                'stop_reason': 'resume_q0_compile_failed',
                'feedback': feedback,
                'route': 'finish',
            }
        gen_compile = int(state.get('gen_compile_repairs', 0))
        if gen_compile >= limits.generalization_max_compile_repairs:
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
            old, old_run, new, new_run, _timed_out_side, timeout_exc = analyze_original_databases(
                task, codeql, state['query_path'], candidate
            )
        except QueryMetadataAnalysisError as exc:
            fb = format_query_metadata_error_feedback(str(exc))
            if state.get('resume_from_q0_mode') and state.get('best_query') is None:
                return {
                    'final_status': 'needs_review',
                    'stop_reason': 'resume_q0_compile_failed',
                    'feedback': fb,
                    'route': 'finish',
                }
            gen_compile = int(state.get('gen_compile_repairs', 0))
            if gen_compile >= limits.generalization_max_compile_repairs:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='compile_budget_exhausted_fallback'
                )
            return {
                'generation_phase': 'compile_repair',
                'feedback': fb,
                'history': state['history'] + [
                    f'Candidate {candidate}: query metadata/result-pattern error during analysis'
                ],
                'route': 'prep',
            }
        if timeout_exc is not None:
            # Stage 3 already has best_query (or resume_from_q0 Q0); propagate so top-level
            # fallback restores best_query cleanly.
            raise timeout_exc

        with timing_span('refinement.evaluate', attempt=candidate):
            result = evaluator.evaluate(old, new)
        result['runs'] = {'buggy': old_run, 'fixed': new_run}
        write_json(output / 'attempts' / str(candidate) / 'evaluation.json', result)

        if result['verified']:
            return {'evaluation': result, 'route': 'seed_gate'}

        # ---- Failed original repository hard baseline ----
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
        rejected = list(state.get('rejected_attempts') or [])
        if prior_best is not None:
            stagnant += 1
            rejected.append(summarize_rejected_attempt(
                candidate=candidate,
                base_candidate=int(prior_best.get('candidate', 0)),
                base_code=prior_best.get('query_code', ''),
                rejected_code=state.get('query_code', ''),
                outcome='orig_repo_regressed',
                reason='Broke original repository detection (failed hard baseline).',
            ))
            if stagnant >= limits.early_stop_stagnant_rounds:
                return finish_with_best_or_exhausted(
                    state,
                    stop_reason_if_best='early_stop_stagnation',
                    extra_updates={
                        'stagnant_rounds': stagnant,
                        'best_query': prior_best,
                        'rejected_attempts': rejected[-3:],
                    },
                )

        gen_semantic = int(state.get('gen_semantic_repairs', 0))
        if gen_semantic >= limits.generalization_max_semantic_repairs:
            return finish_with_best_or_exhausted(
                state,
                stop_reason_if_best='max_semantic_repairs_reached',
                extra_updates={
                    'evaluation': result,
                    'stagnant_rounds': stagnant,
                    'rejected_attempts': rejected[-3:],
                },
            )

        feedback = build_semantic_report(task, old, new, result, evaluator.granularity)
        if prior_best is not None:
            best_remaining = (prior_best.get('repair_feedback') or '').strip()
            remaining_section = (
                f'\n\nREMAINING GENERALIZATION CHECKS ON CURRENT BEST QUERY:\n{best_remaining}'
                if best_remaining
                else ''
            )
            feedback = (
                'NOTE: Your previous repair candidate regressed and FAILED the original repository hard baseline. '
                'The CURRENT BEST QUERY shown above has been restored to your highest-scoring verified query '
                f'(candidate {prior_best["candidate"]}, variants {prior_best["passed_variants"]}/{prior_best["total_applicable_variants"]}). '
                'Improve its generalization without breaking original repository detection.\n\n'
                + feedback
                + remaining_section
            )
        write_text(output / 'attempts' / str(candidate) / 'semantic_report.txt', feedback)
        return {
            'evaluation': result,
            'stagnant_rounds': stagnant,
            'use_best_as_repair_base': prior_best is not None,
            'orig_regressed': True,
            'rejected_attempts': rejected[-3:],
            'generation_phase': 'semantic_repair',
            'feedback': feedback,
            'history': state['history'] + [f'Candidate {candidate}: target verification failed'],
            'route': 'prep',
        }

    def seed_gate(state):
        candidate = state['candidate_count']
        result = dict(state.get('evaluation') or {})
        updates: dict[str, Any] = {
            'evaluation': result,
            'workflow_stage': 'generalization',
            'orig_regressed': False,
        }

        orig_nt = orig_non_target_alert_count(result)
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
        rejected = list(state.get('rejected_attempts') or [])

        # Anti-Overgeneralization Circuit Breaker: reject runaway non-target alert explosion
        explosion_limit = max(
            base_nt * limits.orig_alert_explosion_factor + 20,
            limits.orig_alert_explosion_floor,
        )
        if prior_best is not None and orig_nt > explosion_limit:
            stagnant += 1
            rejected.append(summarize_rejected_attempt(
                candidate=candidate,
                base_candidate=int(prior_best.get('candidate', 0)),
                base_code=prior_best.get('query_code', ''),
                rejected_code=state.get('query_code', ''),
                outcome='alert_explosion',
                reason=f'Original-repo non-target alerts spiked from {base_nt} to {orig_nt} (limit {explosion_limit}).',
            ))
            updates['best_query'] = best
            updates['stagnant_rounds'] = stagnant
            updates['rejected_attempts'] = rejected[-3:]
            if stagnant >= limits.early_stop_stagnant_rounds:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='early_stop_stagnation', extra_updates=updates
                )
            if gen_semantic >= gen_max_semantic:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='max_semantic_repairs_reached', extra_updates=updates
                )
            best_remaining = (best.get('repair_feedback') or '').strip() if best else ''
            explosion_fb = (
                f'[Original Repository Alert Explosion Guard] Your revised query still detected the target '
                f'vulnerability, but its non-target alerts across the original repository spiked from '
                f'{base_nt} to {orig_nt} (exceeding safety limit {explosion_limit}). '
                'The query has been restored to your highest-scoring clean candidate. '
                'Tighten source/sink/barrier precision so generalization does not cause widespread false positives.'
                + (
                    f'\n\nREMAINING GENERALIZATION CHECKS ON CURRENT BEST QUERY:\n{best_remaining}'
                    if best_remaining
                    else ''
                )
            )
            write_text(output / 'attempts' / str(candidate) / 'variant_feedback.txt', explosion_fb)
            return {
                **updates,
                'generation_phase': 'semantic_repair',
                'use_best_as_repair_base': True,
                'feedback': explosion_fb,
                'history': state['history'] + [
                    f'Candidate {candidate}: rejected by original-repo alert explosion guard '
                    f'({base_nt} -> {orig_nt}, limit={explosion_limit})'
                ],
                'route': 'prep',
            }

        if best is None:
            best = make_best_snapshot(
                candidate=candidate,
                query_code=state['query_code'],
                query_path=state['query_path'],
                evaluation=result,
                anchor_aligned=False,
                passed_variants=0,
                total_applicable_variants=0,
                orig_non_target_alerts=orig_nt,
            )
            # Persist verified Q0 as best_query BEFORE Stage 2 runs so any Stage 2
            # BudgetExceeded / TimeoutExpired falls back cleanly to Q0.
            persist({**state, **updates, 'best_query': best})

        with timing_span('refinement.variant_gate', attempt=candidate):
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
            feedback = gate_outcome.get('repair_feedback') or 'Variant generalization check failed.'
            aligned_entry = make_best_snapshot(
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
                repair_feedback=feedback,
            )

            if query_rank(aligned_entry) > query_rank(best):
                best = aligned_entry
                stagnant = 0
                rejected = []
                next_feedback = feedback
            else:
                stagnant += 1
                rejected.append(summarize_rejected_attempt(
                    candidate=candidate,
                    base_candidate=int(best.get('candidate', 0)),
                    base_code=best.get('query_code', ''),
                    rejected_code=state.get('query_code', ''),
                    outcome='stagnated_variants',
                    reason=(
                        f'Did not improve over best candidate {best.get("candidate")} '
                        f'({best.get("passed_variants")}/{best.get("total_applicable_variants")}, '
                        f'TN {best.get("passed_tn_variants", 0)}/{best.get("total_tn_variants", 0)}).'
                    ),
                    passed_variants=passed_v,
                    total_applicable_variants=total_v,
                    passed_tn_variants=passed_tn,
                    total_tn_variants=total_tn,
                    feedback=feedback,
                    four_dim_evaluation=gate_outcome.get('four_dim_evaluation'),
                ))
                # Always keep feedback aligned with CURRENT BEST QUERY (to which draft.ql rolls back).
                next_feedback = best.get('repair_feedback') or feedback

            updates['best_query'] = best
            updates['stagnant_rounds'] = stagnant
            updates['rejected_attempts'] = rejected[-3:]

            # Stop Point 1: All applicable variants passed (or gate does not request repair)
            if all_passed or not gate_outcome.get('request_semantic_repair'):
                stop_label = 'all_variants_passed' if all_passed else 'anchor_aligned_done'
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best=stop_label, extra_updates=updates
                )

            # Stop Point 2: Early stop after consecutive non-improving rounds
            if stagnant >= limits.early_stop_stagnant_rounds:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='early_stop_stagnation', extra_updates=updates
                )

            # Stop Point 3: Max Stage 3 semantic repairs reached -> output best_query
            if gen_semantic >= gen_max_semantic:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='max_semantic_repairs_reached', extra_updates=updates
                )

            write_text(output / 'attempts' / str(candidate) / 'variant_feedback.txt', feedback)
            return {
                **updates,
                'generation_phase': 'semantic_repair',
                'use_best_as_repair_base': True,
                'feedback': next_feedback,
                'history': state['history'] + [
                    f'Candidate {candidate}: variant score {passed_v}/{total_v} '
                    f'(best {best["passed_variants"]}/{best["total_applicable_variants"]}, stagnant={stagnant})'
                ],
                'route': 'prep',
            }

        # Sub-branch A2: Passed original repo, but did NOT align on Seed
        updates['best_query'] = best
        if gate_outcome.get('request_semantic_repair'):
            feedback = (
                gate_outcome.get('repair_feedback')
                or 'Seed alignment check attributed mismatch to candidate query overfitting.'
            )
            if prior_best is not None:
                stagnant += 1
                rejected.append(summarize_rejected_attempt(
                    candidate=candidate,
                    base_candidate=int(prior_best.get('candidate', 0)),
                    base_code=prior_best.get('query_code', ''),
                    rejected_code=state.get('query_code', ''),
                    outcome='seed_unaligned',
                    reason='Lost alignment on the locked minimal seed pair.',
                    feedback=feedback,
                ))
            updates['stagnant_rounds'] = stagnant
            updates['rejected_attempts'] = rejected[-3:]

            if stagnant >= limits.early_stop_stagnant_rounds:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='early_stop_stagnation', extra_updates=updates
                )

            if gen_semantic >= gen_max_semantic:
                return finish_with_best_or_exhausted(
                    state, stop_reason_if_best='max_semantic_repairs_reached', extra_updates=updates
                )

            write_text(output / 'attempts' / str(candidate) / 'variant_feedback.txt', feedback)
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

        return finish_with_best_or_exhausted(
            state, stop_reason_if_best='anchor_unaligned_fallback', extra_updates=updates
        )

    def finish(state):
        persist(state)
        if state.get('final_status') == 'query_verified':
            best = state.get('best_query')
            final_code = best['query_code'] if best else state['query_code']
            write_text(output / 'final.ql', final_code)
            _write_generalization_summary(output, state, best)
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
        ('seed_gate', seed_gate),
        ('finish', finish),
    ]:
        graph.add_node(name, checkpointed(fn))
    graph.add_conditional_edges(START, lambda s: s.get('route', 'prep'))
    for name in ('prep', 'model', 'tools', 'extract', 'compile', 'verify', 'seed_gate'):
        graph.add_conditional_edges(name, lambda s: s['route'])
    graph.add_edge('finish', END)

    start = dict(initial or {})
    start['workflow_stage'] = 'generalization'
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
    start.setdefault('generation_phase', 'semantic_repair')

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
                _write_generalization_summary(
                    output, recovered, best, budget_interrupted_reason=str(exc)
                )
                return recovered
        raise
    finally:
        if owned_lsp is not None:
            owned_lsp.close()
