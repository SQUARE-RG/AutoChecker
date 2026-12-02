"""End-to-end generalization orchestrator wiring SeedAgent, AlignmentRouterAgent, and frozen VariantAgent suites."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from autoql.runtime import Limits

from .alignment_router import AlignmentRouterAgent
from .schemas import FOUR_DIMENSIONS, NOT_EVALUATED
from .seed_agent import SeedAgent
from .seed_extractor import prepare_seed_environment
from .seed_verifier import SeedBuildVerifier
from .variant_agent import VariantAgent
from .variant_evaluator import evaluate_query_on_variant_pair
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
    active_dimensions: tuple[str, ...] = DEFAULT_ACTIVE_DIMENSIONS,
    source_workspace_dir: Path | str | None = None,
    seed_buggy_db: Path | str | None = None,
    seed_fixed_db: Path | str | None = None,
    seed_buggy_src: Path | str | None = None,
    seed_fixed_src: Path | str | None = None,
    seed_verification_path: Path | str | None = None,
    seed_target_mapping_path: Path | str | None = None,
) -> VariantGenerationGate:
    """Create a VariantGenerationGate wired with lazy SeedAgent, Router, and frozen Dim-1/Dim-2 variants."""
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
        variant_suite_builder=variant_suite_builder,
        variant_suite_evaluator=variant_suite_evaluator,
    )


__all__ = [
    'DEFAULT_ACTIVE_DIMENSIONS',
    'build_full_generalization_gate',
]
