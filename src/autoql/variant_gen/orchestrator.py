"""End-to-end generalization orchestrator wiring SeedAgent, AlignmentRouterAgent, and frozen VariantAgent suites."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

from autoql.runtime import Limits
from autoql.timing import submit_with_context

from .alignment_router import AlignmentRouterAgent
from .mad_index import build_mad_hints_for_seed, load_or_build_mad_index
from .packed_builder import BatchVariantAgent, PackedVariantDBBuilder, SingleVariantVerifier
from .schemas import FOUR_DIMENSIONS, NOT_EVALUATED
from .seed_agent import SeedAgent
from .seed_extractor import prepare_seed_environment
from .seed_verifier import SeedBuildVerifier
from .strategy_planner import StrategyPlanner, VariantCritic
from .strategy_registry import DEFERRED_V2_STRATEGIES, STRATEGY_REGISTRY
from .variant_agent import VariantAgent
from .variant_evaluator import evaluate_query_on_packed_suite, evaluate_query_on_variant_pair
from .variant_gate import VariantGenerationGate
from .variant_prompts import get_dimension_spec
from .variant_verifier import VariantBuildVerifier

DEFAULT_ACTIVE_DIMENSIONS: tuple[str, ...] = (
    'dim1_context_syntax',
    'dim2_interproc_dependency',
)


def _env_summary_from_seed_env(seed_env: dict[str, Any]) -> dict[str, Any]:
    deps = seed_env['seed_dependencies']
    return {
        side: {
            'jdk': deps[side]['jdk'],
            'worktree_class_root_count': deps[side]['worktree_class_root_count'],
            'worktree_jar_count': deps[side]['worktree_jar_count'],
            'precompiled_repo_classes_mounted': bool(
                deps[side]['worktree_class_root_count'] or deps[side]['worktree_jar_count']
            ),
        }
        for side in ('buggy', 'fixed')
    }


def build_full_generalization_gate(
    *,
    task: Any,
    spec: dict[str, Any],
    output_dir: Path | str,
    codeql: Any,
    evaluator: Any,
    llm: Any,
    limits: Limits,
    deadline: float,
    variant_mode: Literal['v1', 'v2'] = 'v1',
    active_dimensions: tuple[str, ...] = DEFAULT_ACTIVE_DIMENSIONS,
    source_workspace_dir: Path | str | None = None,
    seed_buggy_db: Path | str | None = None,
    seed_fixed_db: Path | str | None = None,
    seed_buggy_src: Path | str | None = None,
    seed_fixed_src: Path | str | None = None,
    seed_verification_path: Path | str | None = None,
    seed_target_mapping_path: Path | str | None = None,
) -> VariantGenerationGate:
    """Create a VariantGenerationGate wired with lazy SeedAgent, Router, and V1 (Dim1/2) or V2 (MaD + 13-Strategy Packed) variants."""
    out = Path(output_dir).resolve()
    writable_ws = Path(task.workspace).resolve()
    if source_workspace_dir is not None:
        src_ws = Path(source_workspace_dir).resolve()
    else:
        src_ws = writable_ws

    state: dict[str, Any] = {
        'seed_env': None,
        'env_summary': None,
        'seed_agent': None,
    }

    def _ensure_env() -> tuple[dict[str, Any], dict[str, Any]]:
        if state['seed_env'] is None:
            seed_env = prepare_seed_environment(task=task, output_dir=out)
            state['seed_env'] = seed_env
            state['env_summary'] = _env_summary_from_seed_env(seed_env)
        return state['seed_env'], state['env_summary']

    def _ensure_seed_agent() -> SeedAgent:
        if state['seed_agent'] is None:
            seed_env, env_summary = _ensure_env()
            ground_truth = {
                'granularity': evaluator.granularity,
                'orig_buggy_targets': evaluator.targets,
                'orig_files': sorted(evaluator.files),
            }
            verifier = SeedBuildVerifier(
                output_dir=out,
                workspace_dir=writable_ws,
                codeql=codeql,
                seed_env=seed_env,
                ground_truth=ground_truth,
                deadline=deadline,
            )
            state['seed_agent'] = SeedAgent(
                workspace_dir=writable_ws,
                source_workspace_dir=src_ws if src_ws != writable_ws else None,
                output_dir=out,
                spec=spec,
                env_summary=env_summary,
                verifier=verifier,
                llm=llm,
                limits=limits,
            )
        return state['seed_agent']

    def seed_builder():
        agent = _ensure_seed_agent()
        agent.run()
        return agent.verifier.current_bundle()

    def seed_regenerator(*, regen_index: int, prompt: str, prior_alignment: dict[str, Any]):
        agent = _ensure_seed_agent()
        return agent.regenerate(
            regen_index=regen_index,
            prompt=prompt,
            prior_alignment=prior_alignment,
        )

    router_agent = AlignmentRouterAgent(llm=llm, output_dir=out, spec=spec)

    def alignment_router_cb(
        *,
        candidate: int,
        round_index: int,
        query_code: str,
        alignment: dict[str, Any],
        seed_buggy_src: str | Path | None = None,
        seed_fixed_src: str | Path | None = None,
    ) -> dict[str, Any]:
        return router_agent.route(
            candidate=candidate,
            round_index=round_index,
            query_code=query_code,
            alignment=alignment,
            seed_buggy_src=seed_buggy_src,
            seed_fixed_src=seed_fixed_src,
        )

    def variant_suite_builder(seed_lock: dict[str, Any]) -> dict[str, Any]:
        """Build & freeze all active generalization dimensions ONCE from the locked seed."""
        seed_env, env_summary = _ensure_env()
        locked_buggy_src = Path(seed_lock['seed_buggy_src']).resolve()
        locked_fixed_src = Path(seed_lock['seed_fixed_src']).resolve()

        mapping = seed_lock.get('target_mapping') or {}
        buggy_matched = (mapping.get('buggy') or {}).get('matched_targets') or []
        fixed_map = mapping.get('fixed') or {}
        orig_target_classes = {t['class_name'] for t in buggy_matched if t.get('class_name')}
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

        vuln_summary = str(spec.get('vulnerability_summary') or '')
        built_dimensions: dict[str, Any] = {}

        for dim in active_dimensions:
            dim_spec = get_dimension_spec(dim)
            pfx = dim_spec['prefix']
            dim_ws = out / 'variants' / f'{pfx}_workspace'
            (dim_ws / 'work' / 'variants' / f'{pfx}_buggy_src').mkdir(parents=True, exist_ok=True)
            (dim_ws / 'work' / 'variants' / f'{pfx}_fixed_src').mkdir(parents=True, exist_ok=True)

            verifier = VariantBuildVerifier(
                output_dir=out,
                workspace_dir=dim_ws,
                seed_buggy_src=locked_buggy_src,
                seed_fixed_src=locked_fixed_src,
                codeql=codeql,
                seed_env=seed_env,
                orig_target_classes=orig_target_classes,
                deadline=deadline,
                dimension=dim,
                prefix=pfx,
            )
            agent = VariantAgent(
                workspace_dir=dim_ws,
                output_dir=out,
                vulnerability_summary=vuln_summary,
                seed_buggy_src=locked_buggy_src,
                seed_fixed_src=locked_fixed_src,
                verifier=verifier,
                llm=llm,
                limits=limits,
                dimension=dim,
                seed_targets=seed_targets,
                env_summary=env_summary,
            )
            outcome = agent.run()

            gt = outcome.get('resolved_ground_truth')
            if outcome.get('build_passed') and outcome.get('applicable') is False:
                built_dimensions[dim] = {
                    'dimension': dim,
                    'variant_id': dim_spec['variant_id'],
                    'prefix': pfx,
                    'status': 'SKIPPED',
                    'applicable': False,
                    'skip_reason': (gt or {}).get('skip_reason'),
                    'ground_truth': gt,
                }
            elif outcome.get('build_passed') and gt is not None:
                built_dimensions[dim] = {
                    'dimension': dim,
                    'variant_id': dim_spec['variant_id'],
                    'prefix': pfx,
                    'status': 'READY',
                    'applicable': True,
                    'buggy_db': str(out / 'variants' / f'{pfx}_buggy_db'),
                    'fixed_db': str(out / 'variants' / f'{pfx}_fixed_db'),
                    'buggy_src': str(dim_ws / 'work' / 'variants' / f'{pfx}_buggy_src'),
                    'fixed_src': str(dim_ws / 'work' / 'variants' / f'{pfx}_fixed_src'),
                    'ground_truth': gt,
                }
            else:
                built_dimensions[dim] = {
                    'dimension': dim,
                    'variant_id': dim_spec['variant_id'],
                    'prefix': pfx,
                    'status': 'BUILD_FAILED',
                    'applicable': False,
                    'error': outcome.get('error'),
                    'ground_truth': None,
                }

        return {
            'active_dimensions': list(active_dimensions),
            'dimensions': built_dimensions,
        }

    def variant_suite_evaluator(
        *,
        candidate: int,
        query_path: str,
        query_code: str,
        suite_lock: dict[str, Any],
        seed_lock: dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate candidate query on every applicable frozen variant pair (never mutates variants)."""
        dims_lock = suite_lock.get('dimensions') or {}
        per_dim_results: dict[str, Any] = {}
        passed_count = 0
        total_applicable = 0
        feedback_items: list[str] = []

        for dim in FOUR_DIMENSIONS:
            entry = dims_lock.get(dim)
            if entry is None:
                per_dim_results[dim] = NOT_EVALUATED
                continue
            status = entry.get('status')
            if status == 'SKIPPED':
                per_dim_results[dim] = {
                    'verdict': 'SKIPPED',
                    'applicable': False,
                    'skip_reason': entry.get('skip_reason'),
                    'passed': True,
                }
                continue
            if status != 'READY' or not entry.get('applicable'):
                per_dim_results[dim] = {
                    'verdict': 'BUILD_FAILED',
                    'applicable': False,
                    'error': entry.get('error'),
                    'passed': False,
                }
                continue

            total_applicable += 1
            ev = evaluate_query_on_variant_pair(
                codeql=codeql,
                query_path=query_path,
                var_buggy_db=entry['buggy_db'],
                var_fixed_db=entry['fixed_db'],
                var_buggy_src=entry['buggy_src'],
                var_fixed_src=entry['fixed_src'],
                ground_truth=entry['ground_truth'],
                output_dir=out,
                dimension=dim,
                attempt_label=candidate,
            )
            per_dim_results[dim] = ev
            if ev.get('passed'):
                passed_count += 1
            else:
                fb = str(ev.get('repair_feedback') or '').strip()
                if fb:
                    feedback_items.append(fb)
                else:
                    feedback_items.append(
                        f'[{dim}] Query failed generalization check (verdict={ev.get("verdict")}).'
                    )

        all_passed = (total_applicable == 0) or (passed_count >= total_applicable)
        feedback = ''
        if not all_passed:
            header = (
                f'GENERALIZATION VARIANT EVALUATION ({passed_count}/{total_applicable} applicable dimensions passed).\n'
                'Your query passed the original repository and minimal baseline anchor, but failed the following '
                'generalization check(s). Revise the query so it satisfies ALL generalization dimensions without '
                'breaking original repository detection:\n'
            )
            feedback = header + '\n'.join(f'- {item}' for item in feedback_items)

        return {
            'status': 'completed',
            'passed_variants': passed_count,
            'total_applicable_variants': total_applicable,
            'all_variants_passed': all_passed,
            'request_semantic_repair': not all_passed,
            'feedback': feedback,
            'dimensions': per_dim_results,
            'four_dim_evaluation': {
                'status': 'evaluated' if total_applicable > 0 else 'skipped_no_applicable_variants',
                'locked_seed_version': seed_lock['seed_version'],
                'passed_variants': passed_count,
                'total_applicable_variants': total_applicable,
                'all_variants_passed': all_passed,
                'dimensions': per_dim_results,
            },
        }

    def variant_suite_builder_v2(seed_lock: dict[str, Any]) -> dict[str, Any]:
        """Build & freeze V2 MaD-guided single-label variants packed into <=2 shared DBs."""
        seed_env, env_summary = _ensure_env()
        locked_buggy_src = Path(seed_lock['seed_buggy_src']).resolve()
        locked_fixed_src = Path(seed_lock['seed_fixed_src']).resolve()

        mapping = seed_lock.get('target_mapping') or {}
        buggy_matched = (mapping.get('buggy') or {}).get('matched_targets') or []
        fixed_map = mapping.get('fixed') or {}
        orig_target_classes = {t['class_name'] for t in buggy_matched if t.get('class_name')}
        fixed_is_pure_deletion = fixed_map.get('status') == 'target_deleted'
        vuln_summary = str(spec.get('vulnerability_summary') or '')

        mad_index = load_or_build_mad_index()
        mad_hints = build_mad_hints_for_seed(
            seed_buggy_src=locked_buggy_src,
            seed_env=seed_env,
            mad_index=mad_index,
        )
        planner = StrategyPlanner(
            llm=llm,
            output_dir=out,
            max_active=limits.variant_max_active_strategies,
        )
        plan = planner.plan(
            cve_id=str(getattr(task, 'cve_id', '') or ''),
            vulnerability_summary=vuln_summary,
            seed_buggy_src=locked_buggy_src,
            seed_fixed_src=locked_fixed_src,
            fixed_is_pure_deletion=fixed_is_pure_deletion,
            mad_hints=mad_hints,
            orig_target_classes=orig_target_classes,
        )

        skipped_records: dict[str, dict[str, Any]] = {}
        for sid in DEFERRED_V2_STRATEGIES:
            st = STRATEGY_REGISTRY[sid]
            skipped_records[sid] = {
                'strategy_id': sid,
                'strategy_name': st.name,
                'category': st.category,
                'status': 'DEFERRED',
                'applicable': False,
                'expected_alert': st.expected_alert,
                'skip_reason': 'Deferred in V2 Phase 1 (C-category disabled)',
            }

        buggy_assigned: list[dict[str, Any]] = []
        fixed_assigned: list[dict[str, Any]] = []
        for item in plan.items:
            d = item.model_dump()
            if not item.applicable:
                skipped_records[item.strategy_id] = {
                    'strategy_id': item.strategy_id,
                    'strategy_name': STRATEGY_REGISTRY[item.strategy_id].name,
                    'category': STRATEGY_REGISTRY[item.strategy_id].category,
                    'status': 'SKIPPED',
                    'applicable': False,
                    'expected_alert': item.expected_alert,
                    'skip_reason': item.skip_reason or 'Marked inapplicable by StrategyPlanner',
                }
            elif item.base_side == 'fixed':
                fixed_assigned.append(d)
            else:
                buggy_assigned.append(d)

        def _run_side_batch(side_label: Literal['buggy', 'fixed'], assigned: list[dict[str, Any]]) -> dict[str, Any]:
            side_ws = out / 'variants' / f'v2_{side_label}_workspace'
            (side_ws / 'work' / 'variants' / f'from_{side_label}_src').mkdir(parents=True, exist_ok=True)
            verifier = SingleVariantVerifier(
                base_side=side_label,
                output_dir=out,
                workspace_dir=side_ws,
                seed_buggy_src=locked_buggy_src,
                seed_fixed_src=locked_fixed_src,
                seed_env=seed_env,
                assigned_items=assigned,
                orig_target_classes=orig_target_classes,
                deadline=deadline,
            )
            agent = BatchVariantAgent(
                base_side=side_label,
                workspace_dir=side_ws,
                output_dir=out,
                vulnerability_summary=vuln_summary,
                seed_buggy_src=locked_buggy_src,
                seed_fixed_src=locked_fixed_src,
                assigned_items=assigned,
                verifier=verifier,
                llm=llm,
                limits=limits,
                seed_env=seed_env,
                mad_index=mad_index,
                mad_hints=mad_hints,
                env_summary=env_summary,
            )
            return agent.run()

        active_batches: list[tuple[Literal['buggy', 'fixed'], list[dict[str, Any]]]] = [
            (side_label, assigned)
            for side_label, assigned in (('buggy', buggy_assigned), ('fixed', fixed_assigned))
            if assigned
        ]
        batch_outputs: dict[str, dict[str, Any]] = {}
        if len(active_batches) == 2:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [
                    (side_label, submit_with_context(pool, _run_side_batch, side_label, assigned))
                    for side_label, assigned in active_batches
                ]
                for side_label, fut in futs:
                    batch_outputs[side_label] = fut.result()
        elif len(active_batches) == 1:
            side_label, assigned = active_batches[0]
            batch_outputs[side_label] = _run_side_batch(side_label, assigned)

        compiled_units: list[dict[str, Any]] = []
        for side_label, _assigned in active_batches:
            batch_out = batch_outputs[side_label]
            compiled_units.extend(batch_out.get('verified_units') or [])
            for sid, reason in (batch_out.get('skipped_units') or {}).items():
                st = STRATEGY_REGISTRY[sid]
                skipped_records[sid] = {
                    'strategy_id': sid,
                    'strategy_name': st.name,
                    'category': st.category,
                    'status': 'SKIPPED',
                    'applicable': False,
                    'expected_alert': st.expected_alert,
                    'skip_reason': reason,
                }

        # Independent VariantCritic semantic review before packing DBs
        critic = VariantCritic(llm=llm, output_dir=out)
        critic_verdicts = critic.review(
            vulnerability_summary=vuln_summary,
            seed_buggy_src=locked_buggy_src,
            seed_fixed_src=locked_fixed_src,
            compiled_units=compiled_units,
        )
        approved_units: list[dict[str, Any]] = []
        for u in compiled_units:
            sid = u['strategy_id']
            ver = critic_verdicts.get(sid) or {'verdict': 'KEEP', 'rationale': ''}
            if ver.get('verdict') == 'DROP':
                skipped_records[sid] = {
                    'strategy_id': sid,
                    'strategy_name': u['strategy_name'],
                    'category': u['category'],
                    'status': 'DROPPED_BY_CRITIC',
                    'applicable': False,
                    'expected_alert': u['expected_alert'],
                    'skip_reason': f"Dropped by VariantCritic: {ver.get('rationale', '')}",
                }
            else:
                approved_units.append(u)

        fixed_matched = (fixed_map.get('matched_targets') or []) if isinstance(fixed_map, dict) else []
        target_seed_files = {
            'buggy': {t['seed_file'] for t in buggy_matched if t.get('seed_file')},
            'fixed': {t['seed_file'] for t in fixed_matched if t.get('seed_file')},
        }
        packer = PackedVariantDBBuilder(
            output_dir=out,
            codeql=codeql,
            seed_env=seed_env,
            deadline=deadline,
            seed_buggy_src=locked_buggy_src,
            seed_fixed_src=locked_fixed_src,
            target_seed_files=target_seed_files,
        )
        packed_lock = packer.build(
            approved_units=approved_units,
            skipped_records=skipped_records,
        )
        return {
            'variant_mode': 'v2',
            'plan': plan.model_dump(),
            'critic_verdicts': critic_verdicts,
            **packed_lock,
        }

    def variant_suite_evaluator_v2(
        *,
        candidate: int,
        query_path: str,
        query_code: str,
        suite_lock: dict[str, Any],
        seed_lock: dict[str, Any],
    ) -> dict[str, Any]:
        return evaluate_query_on_packed_suite(
            codeql=codeql,
            query_path=query_path,
            suite_lock=suite_lock,
            output_dir=out,
            attempt_label=candidate,
        )

    use_v2 = (variant_mode == 'v2')
    return VariantGenerationGate(
        output_dir=out,
        codeql=codeql,
        evaluator=evaluator,
        limits=limits,
        task=task,
        seed_buggy_db=seed_buggy_db,
        seed_fixed_db=seed_fixed_db,
        seed_buggy_src=seed_buggy_src,
        seed_fixed_src=seed_fixed_src,
        seed_verification_path=seed_verification_path,
        seed_target_mapping_path=seed_target_mapping_path,
        seed_builder=seed_builder,
        seed_regenerator=seed_regenerator,
        alignment_router=alignment_router_cb,
        variant_suite_builder=variant_suite_builder_v2 if use_v2 else variant_suite_builder,
        variant_suite_evaluator=variant_suite_evaluator_v2 if use_v2 else variant_suite_evaluator,
    )


__all__ = [
    'DEFAULT_ACTIVE_DIMENSIONS',
    'build_full_generalization_gate',
]
