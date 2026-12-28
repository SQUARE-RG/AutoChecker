"""Variant generation gate: lazy SeedAgent, Router triage, dual locking, and frozen variant evaluation."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from autoql.runtime import Limits, write_json
from autoql.timing import timing_span

from .schemas import (
    STATUS_ANCHOR_ALIGNED,
    STATUS_ANCHOR_UNALIGNED_UNDETERMINED,
    STATUS_ORIGINAL_NOT_VERIFIED,
    STATUS_SEED_BUILD_FAILED,
    STATUS_SEED_LOCK_MISMATCH,
    SeedBundle,
    SeedLock,
    make_not_evaluated_four_dim,
    render_seed_semantic_regen_prompt,
)
from .seed_alignment import SeedAlignmentVerifier
from .seed_inputs import compute_seed_version, discover_seed_bundle, read_json_file


class VariantGenerationGate:
    """Enforces anchor-alignment gating, Router routing, dual locking, and frozen variant scoring."""

    def __init__(
        self,
        *,
        output_dir: Path | str,
        codeql: Any,
        evaluator: Any,
        limits: Limits | None = None,
        task: Any = None,
        seed_buggy_db: Path | str | None = None,
        seed_fixed_db: Path | str | None = None,
        seed_buggy_src: Path | str | None = None,
        seed_fixed_src: Path | str | None = None,
        seed_verification_path: Path | str | None = None,
        seed_target_mapping_path: Path | str | None = None,
        seed_builder: Callable[[], tuple[SeedBundle, list[dict[str, Any]]]] | None = None,
        seed_regenerator: Callable[..., tuple[SeedBundle, list[dict[str, Any]]]] | None = None,
        alignment_router: Callable[..., dict[str, Any]] | None = None,
        variant_generator: Callable[..., dict[str, Any]] | None = None,
        variant_suite_builder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        variant_suite_evaluator: Callable[..., dict[str, Any]] | None = None,
    ):
        self.output_dir = Path(output_dir)
        self.limits = limits or Limits()
        self.task = task
        self.seed_buggy_db = seed_buggy_db
        self.seed_fixed_db = seed_fixed_db
        self.seed_buggy_src = seed_buggy_src
        self.seed_fixed_src = seed_fixed_src
        self.seed_verification_path = seed_verification_path
        self.seed_target_mapping_path = seed_target_mapping_path
        self.seed_builder = seed_builder
        self.seed_regenerator = seed_regenerator
        self.alignment_router = alignment_router
        self.variant_generator = variant_generator
        self.variant_suite_builder = variant_suite_builder
        self.variant_suite_evaluator = variant_suite_evaluator
        self.verifier = SeedAlignmentVerifier(
            codeql=codeql,
            output_dir=self.output_dir,
            original_targets=evaluator,
            evaluator=evaluator,
            task=task,
        )
        self.lock_path = self.output_dir / 'variants' / 'seed_lock.json'
        self.suite_lock_path = self.output_dir / 'variants' / 'variant_suite_lock.json'
        self.verification_path = self.output_dir / 'variants' / 'seed_verification.json'
        self._total_seed_regens = 0
        self._total_router_rounds = 0

    def load_seed_lock(self, current_lock: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if isinstance(current_lock, dict) and current_lock.get('locked') and current_lock.get('seed_version'):
            return dict(current_lock)
        persisted, err = read_json_file(self.lock_path)
        if not err and isinstance(persisted, dict) and persisted.get('locked') and persisted.get('seed_version'):
            return persisted
        return None

    def load_variant_suite_lock(self, current_suite_lock: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if isinstance(current_suite_lock, dict) and current_suite_lock.get('locked'):
            return dict(current_suite_lock)
        persisted, err = read_json_file(self.suite_lock_path)
        if not err and isinstance(persisted, dict) and persisted.get('locked'):
            return persisted
        return None

    def _discover_current_seed(self) -> tuple[SeedBundle, list[dict[str, Any]]]:
        return discover_seed_bundle(
            self.output_dir,
            seed_buggy_db=self.seed_buggy_db,
            seed_fixed_db=self.seed_fixed_db,
            seed_buggy_src=self.seed_buggy_src,
            seed_fixed_src=self.seed_fixed_src,
            seed_verification_path=self.seed_verification_path,
            seed_target_mapping_path=self.seed_target_mapping_path,
        )

    def _persist_seed_verification(
        self,
        *,
        candidate: int,
        alignment: dict[str, Any],
        seed_lock: dict[str, Any] | None,
        variant_generation: dict[str, Any],
        four_dim: dict[str, Any],
        regen_count: int,
    ) -> None:
        existing, _ = read_json_file(self.verification_path)
        payload = dict(existing) if isinstance(existing, dict) else {}
        history = list(payload.get('alignment_history') or [])
        history.append({
            'candidate': candidate,
            'query_sha256': alignment.get('query_sha256'),
            'status': alignment.get('status'),
            'anchor_aligned': alignment.get('anchor_aligned'),
            'seed_version': alignment.get('seed_version'),
            'regen_count': regen_count,
            'enter_variant_generation': variant_generation.get('entered', False),
            'reused_locked_seed': variant_generation.get('reused_locked_seed', False),
        })
        payload.update({
            'alignment_status': alignment.get('status'),
            'anchor_aligned': alignment.get('anchor_aligned'),
            'seed_version': alignment.get('seed_version'),
            'seed_version_basis': alignment.get('seed_version_basis'),
            'seed_buggy_db': alignment.get('seed_buggy_db'),
            'seed_fixed_db': alignment.get('seed_fixed_db'),
            'seed_lock': seed_lock,
            'latest_candidate': candidate,
            'regen_count': regen_count,
            'variant_generation': variant_generation,
            'four_dim_evaluation': four_dim,
            'alignment_history': history,
        })
        write_json(self.verification_path, payload)

    def _enter_variants(
        self,
        *,
        candidate: int,
        query_path: str,
        query_code: str,
        seed_lock: dict[str, Any],
        alignment: dict[str, Any],
        reused_locked_seed: bool,
        current_suite_lock: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Mode A: New frozen VariantSuite lifecycle (build once on first alignment, evaluate on all subsequent candidates)
        if self.variant_suite_builder is not None or self.variant_suite_evaluator is not None:
            suite_lock = self.load_variant_suite_lock(current_suite_lock)
            reused_suite = suite_lock is not None
            if suite_lock is None:
                if self.variant_suite_builder is None:
                    raise RuntimeError('variant_suite_builder is required when variant_suite_lock does not exist')
                with timing_span('stage2.variant_build', 'step', candidate=candidate):
                    suite_lock = self.variant_suite_builder(seed_lock)
                    suite_lock = {
                        'locked': True,
                        'seed_version': seed_lock['seed_version'],
                        'locked_at': datetime.now(timezone.utc).isoformat(),
                        **suite_lock,
                    }
                    write_json(self.suite_lock_path, suite_lock)

            eval_res: dict[str, Any] = {}
            if self.variant_suite_evaluator is not None:
                with timing_span('stage3.variant_eval', 'step', candidate=candidate):
                    eval_res = self.variant_suite_evaluator(
                        candidate=candidate,
                        query_path=query_path,
                        query_code=query_code,
                        suite_lock=suite_lock,
                        seed_lock=seed_lock,
                    ) or {}

            passed_variants = int(eval_res.get('passed_variants', 0))
            total_applicable = int(eval_res.get('total_applicable_variants', 0))
            passed_tn_variants = int(eval_res.get('passed_tn_variants', 0))
            total_tn_variants = int(eval_res.get('total_tn_variants', 0))
            all_passed = bool(
                eval_res.get('all_variants_passed')
                if 'all_variants_passed' in eval_res
                else (total_applicable == 0 or passed_variants >= total_applicable)
            )
            request_repair = bool(
                eval_res.get('request_semantic_repair')
                if 'request_semantic_repair' in eval_res
                else (not all_passed)
            )
            feedback = str(eval_res.get('feedback') or '')
            variant_generation = {
                'entered': True,
                'status': 'completed',
                'locked_seed_version': seed_lock['seed_version'],
                'reused_locked_seed': reused_locked_seed,
                'reused_locked_variants': reused_suite,
                'passed_variants': passed_variants,
                'total_applicable_variants': total_applicable,
                'passed_tn_variants': passed_tn_variants,
                'total_tn_variants': total_tn_variants,
                'all_variants_passed': all_passed,
                'details': eval_res,
            }
            four_dim = eval_res.get('four_dim_evaluation') or {
                'status': 'evaluated' if total_applicable > 0 else 'skipped_no_applicable_variants',
                'locked_seed_version': seed_lock['seed_version'],
                'passed_variants': passed_variants,
                'total_applicable_variants': total_applicable,
                'dimensions': eval_res.get('dimensions', {}),
            }
            return {
                'variant_generation': variant_generation,
                'four_dim': four_dim,
                'variant_suite_lock': suite_lock,
                'passed_variants': passed_variants,
                'total_applicable_variants': total_applicable,
                'passed_tn_variants': passed_tn_variants,
                'total_tn_variants': total_tn_variants,
                'all_variants_passed': all_passed,
                'request_semantic_repair': request_repair,
                'repair_feedback': feedback,
            }

        # Mode B: Legacy custom variant_generator callback (backward-compatible with existing tests)
        if self.variant_generator is not None:
            gen_result = self.variant_generator(
                candidate=candidate,
                query_path=query_path,
                query_code=query_code,
                seed_lock=seed_lock,
                alignment=alignment,
                reused_locked_seed=reused_locked_seed,
            ) or {}
            variant_generation = {
                'entered': True,
                'status': gen_result.get('status', 'completed'),
                'locked_seed_version': seed_lock['seed_version'],
                'reused_locked_seed': reused_locked_seed,
                'details': gen_result,
            }
            four_dim = gen_result.get('four_dim_evaluation') or {
                'status': gen_result.get('four_dim_status', 'evaluated'),
                'dimensions': gen_result.get('dimensions', {}),
            }
            request_repair = bool(gen_result.get('request_semantic_repair', False))
            feedback = str(gen_result.get('feedback') or '')
            passed_variants = int(gen_result.get('passed_variants', 0))
            total_applicable = int(gen_result.get('total_applicable_variants', 0))
            all_passed = bool(
                gen_result.get('all_variants_passed')
                if 'all_variants_passed' in gen_result
                else (not request_repair)
            )
            return {
                'variant_generation': variant_generation,
                'four_dim': four_dim,
                'variant_suite_lock': current_suite_lock,
                'passed_variants': passed_variants,
                'total_applicable_variants': total_applicable,
                'all_variants_passed': all_passed,
                'request_semantic_repair': request_repair,
                'repair_feedback': feedback,
            }

        # Mode C: Gate-only (anchor alignment verified, variant execution deferred)
        variant_generation = {
            'entered': True,
            'status': 'ready',
            'locked_seed_version': seed_lock['seed_version'],
            'reused_locked_seed': reused_locked_seed,
        }
        four_dim = {
            'status': 'pending_variant_execution',
            'locked_seed_version': seed_lock['seed_version'],
            'dimensions': {},
        }
        return {
            'variant_generation': variant_generation,
            'four_dim': four_dim,
            'variant_suite_lock': current_suite_lock,
            'passed_variants': 0,
            'total_applicable_variants': 0,
            'all_variants_passed': False,
            'request_semantic_repair': False,
            'repair_feedback': '',
        }

    def evaluate_candidate(
        self,
        *,
        candidate: int,
        query_path: Path | str,
        query_code: str,
        original_evaluation: dict[str, Any],
        current_lock: dict[str, Any] | None = None,
        current_suite_lock: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run the seed-alignment & frozen-variant gate after a candidate passes original 2-DB verification."""
        if not original_evaluation or not original_evaluation.get('verified'):
            four_dim = make_not_evaluated_four_dim(STATUS_ORIGINAL_NOT_VERIFIED)
            variant_generation = {
                'entered': False,
                'status': 'blocked',
                'reason': STATUS_ORIGINAL_NOT_VERIFIED,
                'locked_seed_version': None,
                'reused_locked_seed': False,
            }
            return {
                'status': STATUS_ORIGINAL_NOT_VERIFIED,
                'anchor_aligned': False,
                'original_verified': False,
                'seed_alignment': {
                    'status': STATUS_ORIGINAL_NOT_VERIFIED,
                    'anchor_aligned': False,
                    'original_verified': False,
                    'seed_executed': False,
                },
                'seed_lock': self.load_seed_lock(current_lock),
                'variant_suite_lock': self.load_variant_suite_lock(current_suite_lock),
                'variant_generation': variant_generation,
                'four_dim_evaluation': four_dim,
                'regen_count': 0,
                'passed_variants': 0,
                'total_applicable_variants': 0,
                'all_variants_passed': False,
                'request_semantic_repair': False,
                'repair_feedback': '',
            }

        existing_lock = self.load_seed_lock(current_lock)

        # Case 1: Seed is ALREADY locked — reuse frozen seed & frozen variants (NEVER mutate either!)
        if existing_lock is not None:
            locked_bundle, locked_missing = discover_seed_bundle(
                self.output_dir,
                seed_buggy_db=existing_lock['seed_buggy_db'],
                seed_fixed_db=existing_lock['seed_fixed_db'],
                seed_buggy_src=existing_lock.get('seed_buggy_src'),
                seed_fixed_src=existing_lock.get('seed_fixed_src'),
                seed_verification_path=self.seed_verification_path,
                seed_target_mapping_path=self.seed_target_mapping_path,
            )
            current_ver = compute_seed_version(
                existing_lock['seed_buggy_db'] if locked_bundle.buggy_db_meta else None,
                existing_lock['seed_fixed_db'] if locked_bundle.fixed_db_meta else None,
                seed_buggy_src=existing_lock.get('seed_buggy_src'),
                seed_fixed_src=existing_lock.get('seed_fixed_src'),
            )
            if (not locked_bundle.databases_ready
                    or current_ver['seed_version'] != existing_lock['seed_version']):
                alignment = {
                    'status': STATUS_SEED_LOCK_MISMATCH,
                    'anchor_aligned': False,
                    'original_verified': True,
                    'seed_executed': False,
                    'expected_seed_version': existing_lock['seed_version'],
                    'observed_seed_version': current_ver['seed_version'],
                    'seed_buggy_db': existing_lock['seed_buggy_db'],
                    'seed_fixed_db': existing_lock['seed_fixed_db'],
                    'missing_items': locked_missing,
                }
                four_dim = make_not_evaluated_four_dim(STATUS_SEED_LOCK_MISMATCH)
                variant_generation = {
                    'entered': False,
                    'status': 'skipped',
                    'reason': STATUS_SEED_LOCK_MISMATCH,
                    'locked_seed_version': existing_lock['seed_version'],
                    'reused_locked_seed': True,
                }
                self._persist_seed_verification(
                    candidate=candidate,
                    alignment=alignment,
                    seed_lock=existing_lock,
                    variant_generation=variant_generation,
                    four_dim=four_dim,
                    regen_count=0,
                )
                return {
                    'status': STATUS_SEED_LOCK_MISMATCH,
                    'anchor_aligned': False,
                    'original_verified': True,
                    'seed_alignment': alignment,
                    'seed_lock': existing_lock,
                    'variant_suite_lock': self.load_variant_suite_lock(current_suite_lock),
                    'variant_generation': variant_generation,
                    'four_dim_evaluation': four_dim,
                    'regen_count': 0,
                    'passed_variants': 0,
                    'total_applicable_variants': 0,
                    'all_variants_passed': False,
                    'request_semantic_repair': False,
                    'repair_feedback': '',
                }

            with timing_span('stage3.seed_eval', 'step', candidate=candidate):
                alignment = self.verifier.verify(
                    query_path=query_path,
                    seed_bundle=locked_bundle,
                    original_evaluation=original_evaluation,
                    attempt_label=candidate,
                    seed_missing_items=locked_missing,
                )
            alignment['reused_locked_seed'] = True
            alignment['locked_seed_version'] = existing_lock['seed_version']

            if alignment['anchor_aligned']:
                v_out = self._enter_variants(
                    candidate=candidate,
                    query_path=str(query_path),
                    query_code=query_code,
                    seed_lock=existing_lock,
                    alignment=alignment,
                    reused_locked_seed=True,
                    current_suite_lock=current_suite_lock,
                )
                self._persist_seed_verification(
                    candidate=candidate,
                    alignment=alignment,
                    seed_lock=existing_lock,
                    variant_generation=v_out['variant_generation'],
                    four_dim=v_out['four_dim'],
                    regen_count=0,
                )
                return {
                    'status': alignment['status'],
                    'anchor_aligned': True,
                    'original_verified': True,
                    'seed_alignment': alignment,
                    'seed_lock': existing_lock,
                    'variant_suite_lock': v_out['variant_suite_lock'],
                    'variant_generation': v_out['variant_generation'],
                    'four_dim_evaluation': v_out['four_dim'],
                    'regen_count': 0,
                    'passed_variants': v_out['passed_variants'],
                    'total_applicable_variants': v_out['total_applicable_variants'],
                    'passed_tn_variants': v_out.get('passed_tn_variants', 0),
                    'total_tn_variants': v_out.get('total_tn_variants', 0),
                    'all_variants_passed': v_out['all_variants_passed'],
                    'request_semantic_repair': v_out['request_semantic_repair'],
                    'repair_feedback': v_out['repair_feedback'],
                }

            # Candidate regressed on the already-locked seed! Do NOT modify seed.
            four_dim = make_not_evaluated_four_dim(alignment['status'])
            variant_generation = {
                'entered': False,
                'status': 'skipped',
                'reason': alignment['status'],
                'locked_seed_version': existing_lock['seed_version'],
                'reused_locked_seed': True,
            }
            # Request semantic repair ONLY when frozen variant lifecycle is active (so legacy gate-only tests stay unaffected)
            has_variant_lifecycle = (
                self.variant_suite_builder is not None
                or self.variant_suite_evaluator is not None
                or self.alignment_router is not None
            )
            reg_feedback = ''
            if has_variant_lifecycle:
                buggy_hit = bool((alignment.get('seed_buggy') or {}).get('target_hit'))
                fixed_hit = bool((alignment.get('seed_fixed') or {}).get('target_hit'))
                reg_feedback = (
                    '[Baseline Anchor Regression] This candidate passed the full repository but regressed '
                    f'on the locked minimal vulnerability/repair anchor (buggy_hit={buggy_hit}, fixed_hit={fixed_hit}). '
                    'Preserve core vulnerability detection and repair distinction while improving generalization.'
                )
            self._persist_seed_verification(
                candidate=candidate,
                alignment=alignment,
                seed_lock=existing_lock,
                variant_generation=variant_generation,
                four_dim=four_dim,
                regen_count=0,
            )
            return {
                'status': alignment['status'],
                'anchor_aligned': False,
                'locked_seed_regressed': True,
                'original_verified': True,
                'seed_alignment': alignment,
                'seed_lock': existing_lock,
                'variant_suite_lock': self.load_variant_suite_lock(current_suite_lock),
                'variant_generation': variant_generation,
                'four_dim_evaluation': four_dim,
                'regen_count': 0,
                'passed_variants': 0,
                'total_applicable_variants': 0,
                'all_variants_passed': False,
                'request_semantic_repair': has_variant_lifecycle,
                'repair_feedback': reg_feedback,
            }

        # Case 2: No seed locked yet — lazily build seed if needed, then verify & route mismatches
        seed_bundle, seed_missing = self._discover_current_seed()
        if (
            not seed_bundle.databases_ready
            and seed_bundle.build_status != STATUS_SEED_BUILD_FAILED
            and self.seed_builder is not None
        ):
            with timing_span('stage2.seed_build', 'step', candidate=candidate):
                seed_bundle, seed_missing = self.seed_builder()

        regen_count = 0
        regen_history: list[dict[str, Any]] = []
        router_history: list[dict[str, Any]] = []
        route_request_query_repair = False
        route_query_feedback = ''
        last_route_verdict: str | None = None

        with timing_span('stage2.seed_align_check', 'step', candidate=candidate):
            alignment = self.verifier.verify(
                query_path=query_path,
                seed_bundle=seed_bundle,
                original_evaluation=original_evaluation,
                attempt_label=candidate,
                seed_missing_items=seed_missing,
            )

        if self.alignment_router is not None:
            # Bidirectional Router loop (REGEN_SEED vs REPAIR_QUERY vs UNDETERMINED)
            while (
                alignment['status'] == STATUS_ANCHOR_UNALIGNED_UNDETERMINED
                and self._total_router_rounds < self.limits.router_max_rounds
            ):
                self._total_router_rounds += 1
                with timing_span('stage2.router', 'step', candidate=candidate, round=self._total_router_rounds):
                    decision = self.alignment_router(
                        candidate=candidate,
                        round_index=self._total_router_rounds,
                        query_code=query_code,
                        alignment=alignment,
                        seed_buggy_src=seed_bundle.seed_buggy_src,
                        seed_fixed_src=seed_bundle.seed_fixed_src,
                    )
                verdict = str(decision.get('verdict') or 'UNDETERMINED')
                last_route_verdict = verdict
                router_history.append({
                    'round_index': self._total_router_rounds,
                    'verdict': verdict,
                    'source': decision.get('source'),
                    'rationale': decision.get('rationale'),
                    'warnings': decision.get('warnings') or [],
                })

                if verdict == 'REGEN_SEED':
                    if (
                        self.seed_regenerator is None
                        or self._total_seed_regens >= self.limits.seed_semantic_max_regens
                    ):
                        break
                    self._total_seed_regens += 1
                    regen_count += 1
                    prompt = render_seed_semantic_regen_prompt(
                        regen_index=self._total_seed_regens,
                        buggy_target_hit=bool((alignment.get('seed_buggy') or {}).get('target_hit')),
                        fixed_target_hit=bool((alignment.get('seed_fixed') or {}).get('target_hit')),
                        buggy_total=int((alignment.get('seed_buggy') or {}).get('total_alerts', 0)),
                        fixed_total=int((alignment.get('seed_fixed') or {}).get('total_alerts', 0)),
                        router_guidance=str(decision.get('seed_feedback') or ''),
                    )
                    regen_history.append({
                        'regen_index': self._total_seed_regens,
                        'prior_seed_version': alignment.get('seed_version'),
                        'prior_misalignment_reason': alignment.get('misalignment_reason'),
                        'router_round': self._total_router_rounds,
                        'prompt': prompt,
                    })
                    with timing_span('stage2.seed_regen', 'step', candidate=candidate, regen=self._total_seed_regens):
                        seed_bundle, seed_missing = self.seed_regenerator(
                            regen_index=self._total_seed_regens,
                            prompt=prompt,
                            prior_alignment=alignment,
                        )
                    with timing_span('stage2.seed_align_check', 'step', candidate=candidate, regen=self._total_seed_regens):
                        alignment = self.verifier.verify(
                            query_path=query_path,
                            seed_bundle=seed_bundle,
                            original_evaluation=original_evaluation,
                            attempt_label=f'{candidate}-regen-{self._total_seed_regens}',
                            seed_missing_items=seed_missing,
                        )
                    if alignment['status'] == STATUS_SEED_BUILD_FAILED:
                        break
                elif verdict == 'REPAIR_QUERY':
                    route_request_query_repair = True
                    route_query_feedback = str(decision.get('query_feedback') or '').strip()
                    break
                else:
                    # UNDETERMINED: stop routing and fall back gracefully
                    break
        else:
            # Legacy one-sided seed regeneration loop (when no alignment_router is wired)
            while (
                alignment['status'] == STATUS_ANCHOR_UNALIGNED_UNDETERMINED
                and self.seed_regenerator is not None
                and regen_count < self.limits.seed_semantic_max_regens
            ):
                regen_count += 1
                prompt = render_seed_semantic_regen_prompt(
                    regen_index=regen_count,
                    buggy_target_hit=bool((alignment.get('seed_buggy') or {}).get('target_hit')),
                    fixed_target_hit=bool((alignment.get('seed_fixed') or {}).get('target_hit')),
                    buggy_total=int((alignment.get('seed_buggy') or {}).get('total_alerts', 0)),
                    fixed_total=int((alignment.get('seed_fixed') or {}).get('total_alerts', 0)),
                )
                regen_history.append({
                    'regen_index': regen_count,
                    'prior_seed_version': alignment.get('seed_version'),
                    'prior_misalignment_reason': alignment.get('misalignment_reason'),
                    'prompt': prompt,
                })
                with timing_span('stage2.seed_regen', 'step', candidate=candidate, regen=regen_count):
                    seed_bundle, seed_missing = self.seed_regenerator(
                        regen_index=regen_count,
                        prompt=prompt,
                        prior_alignment=alignment,
                    )
                with timing_span('stage2.seed_align_check', 'step', candidate=candidate, regen=regen_count):
                    alignment = self.verifier.verify(
                        query_path=query_path,
                        seed_bundle=seed_bundle,
                        original_evaluation=original_evaluation,
                        attempt_label=f'{candidate}-regen-{regen_count}',
                        seed_missing_items=seed_missing,
                    )
                if alignment['status'] == STATUS_SEED_BUILD_FAILED:
                    break

        alignment['regen_count'] = regen_count
        if regen_history:
            alignment['regen_history'] = regen_history
        if router_history:
            alignment['router_history'] = router_history

        if alignment['status'] == STATUS_ANCHOR_ALIGNED and alignment.get('seed_version'):
            lock_obj = SeedLock(
                locked=True,
                seed_version=alignment['seed_version'],
                seed_version_basis=alignment.get('seed_version_basis') or 'unknown',
                seed_buggy_db=alignment['seed_buggy_db'],
                seed_fixed_db=alignment['seed_fixed_db'],
                seed_buggy_src=alignment.get('seed_buggy_src'),
                seed_fixed_src=alignment.get('seed_fixed_src'),
                locked_by_candidate=candidate,
                locked_by_query_sha256=alignment['query_sha256'],
                locked_at=datetime.now(timezone.utc).isoformat(),
                target_mapping=alignment['target_mapping'],
            ).to_dict()
            write_json(self.lock_path, lock_obj)
            alignment['reused_locked_seed'] = False
            alignment['locked_seed_version'] = lock_obj['seed_version']

            v_out = self._enter_variants(
                candidate=candidate,
                query_path=str(query_path),
                query_code=query_code,
                seed_lock=lock_obj,
                alignment=alignment,
                reused_locked_seed=False,
                current_suite_lock=current_suite_lock,
            )
            self._persist_seed_verification(
                candidate=candidate,
                alignment=alignment,
                seed_lock=lock_obj,
                variant_generation=v_out['variant_generation'],
                four_dim=v_out['four_dim'],
                regen_count=regen_count,
            )
            return {
                'status': STATUS_ANCHOR_ALIGNED,
                'anchor_aligned': True,
                'original_verified': True,
                'seed_alignment': alignment,
                'seed_lock': lock_obj,
                'variant_suite_lock': v_out['variant_suite_lock'],
                'variant_generation': v_out['variant_generation'],
                'four_dim_evaluation': v_out['four_dim'],
                'regen_count': regen_count,
                'route_verdict': last_route_verdict,
                'passed_variants': v_out['passed_variants'],
                'total_applicable_variants': v_out['total_applicable_variants'],
                'passed_tn_variants': v_out.get('passed_tn_variants', 0),
                'total_tn_variants': v_out.get('total_tn_variants', 0),
                'all_variants_passed': v_out['all_variants_passed'],
                'request_semantic_repair': v_out['request_semantic_repair'],
                'repair_feedback': v_out['repair_feedback'],
            }

        # Not aligned (REPAIR_QUERY route OR fallback undetermined / build_failed / missing)
        four_dim = make_not_evaluated_four_dim(alignment['status'])
        variant_generation = {
            'entered': False,
            'status': 'skipped',
            'reason': alignment['status'],
            'locked_seed_version': None,
            'reused_locked_seed': False,
        }
        self._persist_seed_verification(
            candidate=candidate,
            alignment=alignment,
            seed_lock=None,
            variant_generation=variant_generation,
            four_dim=four_dim,
            regen_count=regen_count,
        )
        return {
            'status': alignment['status'],
            'anchor_aligned': False,
            'original_verified': True,
            'seed_alignment': alignment,
            'seed_lock': None,
            'variant_suite_lock': None,
            'variant_generation': variant_generation,
            'four_dim_evaluation': four_dim,
            'regen_count': regen_count,
            'route_verdict': last_route_verdict,
            'passed_variants': 0,
            'total_applicable_variants': 0,
            'all_variants_passed': False,
            'request_semantic_repair': route_request_query_repair,
            'repair_feedback': route_query_feedback,
        }
