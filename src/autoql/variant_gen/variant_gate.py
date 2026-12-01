"""Variant generation gate: lock seed version only on anchor_aligned and reuse across candidates."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from autoql.runtime import Limits, write_json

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
    """Enforces anchor-alignment gating, seed version locking, and four-dim fallback."""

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
        seed_regenerator: Callable[..., tuple[SeedBundle, list[dict[str, Any]]]] | None = None,
        variant_generator: Callable[..., dict[str, Any]] | None = None,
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
        self.seed_regenerator = seed_regenerator
        self.variant_generator = variant_generator
        self.verifier = SeedAlignmentVerifier(
            codeql=codeql,
            output_dir=self.output_dir,
            original_targets=evaluator,
            evaluator=evaluator,
            task=task,
        )
        self.lock_path = self.output_dir / 'variants' / 'seed_lock.json'
        self.verification_path = self.output_dir / 'variants' / 'seed_verification.json'

    def load_seed_lock(self, current_lock: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if isinstance(current_lock, dict) and current_lock.get('locked') and current_lock.get('seed_version'):
            return dict(current_lock)
        persisted, err = read_json_file(self.lock_path)
        if not err and isinstance(persisted, dict) and persisted.get('locked') and persisted.get('seed_version'):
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

    def _persist_seed_verification(self, *, candidate: int, alignment: dict[str, Any], seed_lock: dict[str, Any] | None, variant_generation: dict[str, Any], four_dim: dict[str, Any], regen_count: int) -> None:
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
    ) -> tuple[dict[str, Any], dict[str, Any], bool, str]:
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
            repair_feedback = str(gen_result.get('feedback') or '')
            return variant_generation, four_dim, request_repair, repair_feedback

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
        return variant_generation, four_dim, False, ''

    def evaluate_candidate(
        self,
        *,
        candidate: int,
        query_path: Path | str,
        query_code: str,
        original_evaluation: dict[str, Any],
        current_lock: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run the seed-alignment gate after a candidate passes original 2-DB verification."""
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
                'variant_generation': variant_generation,
                'four_dim_evaluation': four_dim,
                'regen_count': 0,
                'request_semantic_repair': False,
                'repair_feedback': '',
            }

        existing_lock = self.load_seed_lock(current_lock)

        # Case 1: Reuse locked seed version for subsequent candidates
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
                    'variant_generation': variant_generation,
                    'four_dim_evaluation': four_dim,
                    'regen_count': 0,
                    'request_semantic_repair': False,
                    'repair_feedback': '',
                }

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
                variant_generation, four_dim, req_repair, feedback = self._enter_variants(
                    candidate=candidate,
                    query_path=str(query_path),
                    query_code=query_code,
                    seed_lock=existing_lock,
                    alignment=alignment,
                    reused_locked_seed=True,
                )
            else:
                four_dim = make_not_evaluated_four_dim(alignment['status'])
                variant_generation = {
                    'entered': False,
                    'status': 'skipped',
                    'reason': alignment['status'],
                    'locked_seed_version': existing_lock['seed_version'],
                    'reused_locked_seed': True,
                }
                req_repair, feedback = False, ''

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
                'anchor_aligned': alignment['anchor_aligned'],
                'original_verified': True,
                'seed_alignment': alignment,
                'seed_lock': existing_lock,
                'variant_generation': variant_generation,
                'four_dim_evaluation': four_dim,
                'regen_count': 0,
                'request_semantic_repair': req_repair,
                'repair_feedback': feedback,
            }

        # Case 2: No seed locked yet — verify current existing seed pair
        seed_bundle, seed_missing = self._discover_current_seed()
        regen_count = 0
        regen_history: list[dict[str, Any]] = []

        alignment = self.verifier.verify(
            query_path=query_path,
            seed_bundle=seed_bundle,
            original_evaluation=original_evaluation,
            attempt_label=candidate,
            seed_missing_items=seed_missing,
        )

        # Optional bounded semantic regeneration (never exposes candidate .ql source)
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
            seed_bundle, seed_missing = self.seed_regenerator(
                regen_index=regen_count,
                prompt=prompt,
                prior_alignment=alignment,
            )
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
            variant_generation, four_dim, req_repair, feedback = self._enter_variants(
                candidate=candidate,
                query_path=str(query_path),
                query_code=query_code,
                seed_lock=lock_obj,
                alignment=alignment,
                reused_locked_seed=False,
            )
            self._persist_seed_verification(
                candidate=candidate,
                alignment=alignment,
                seed_lock=lock_obj,
                variant_generation=variant_generation,
                four_dim=four_dim,
                regen_count=regen_count,
            )
            return {
                'status': STATUS_ANCHOR_ALIGNED,
                'anchor_aligned': True,
                'original_verified': True,
                'seed_alignment': alignment,
                'seed_lock': lock_obj,
                'variant_generation': variant_generation,
                'four_dim_evaluation': four_dim,
                'regen_count': regen_count,
                'request_semantic_repair': req_repair,
                'repair_feedback': feedback,
            }

        # Not aligned (unaligned / exec failed / build failed / inputs missing):
        # Do NOT lock seed, do NOT enter variant generation, preserve original verdict,
        # and mark 4-dim evaluation as not_evaluated.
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
            'variant_generation': variant_generation,
            'four_dim_evaluation': four_dim,
            'regen_count': regen_count,
            'request_semantic_repair': False,
            'repair_feedback': '',
        }
