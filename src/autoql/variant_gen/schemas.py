"""Shared status constants, contracts, and helpers for seed dual-DB verification."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

STATUS_ANCHOR_ALIGNED = 'anchor_aligned'
STATUS_ANCHOR_UNALIGNED_UNDETERMINED = 'anchor_unaligned_undetermined'
STATUS_SEED_QUERY_EXEC_FAILED = 'seed_query_exec_failed'
STATUS_SEED_BUILD_FAILED = 'seed_build_failed'
STATUS_SEED_INPUTS_MISSING = 'seed_inputs_missing'
STATUS_ORIGINAL_NOT_VERIFIED = 'original_not_verified'
STATUS_SEED_LOCK_MISMATCH = 'seed_lock_mismatch'

NOT_EVALUATED = 'not_evaluated'

FOUR_DIMENSIONS = (
    'dim1_context_syntax',
    'dim2_interproc_dependency',
    'dim3_type_polymorphism',
    'dim4_guard_completeness',
)


def make_not_evaluated_four_dim(reason: str) -> dict[str, Any]:
    """Return the canonical four-dimension generalization record when skipped."""
    return {
        'status': NOT_EVALUATED,
        'reason': reason,
        'dimensions': {dim: NOT_EVALUATED for dim in FOUR_DIMENSIONS},
    }


def missing_item(code: str, message: str, **details: Any) -> dict[str, Any]:
    """Create a structured missing-input record."""
    item: dict[str, Any] = {'code': code, 'message': message}
    if details:
        item['details'] = details
    return item


def render_seed_semantic_regen_prompt(
    regen_index: int,
    buggy_target_hit: bool,
    fixed_target_hit: bool,
    buggy_total: int,
    fixed_total: int,
    router_guidance: str = '',
) -> str:
    """Render the design-doc semantic-regeneration prompt without exposing query code."""
    observed = (
        f'seed_buggy_db target_hit={buggy_target_hit} '
        f'(total={buggy_total}, expected target_hit=True), '
        f'seed_fixed_db target_hit={fixed_target_hit} '
        f'(total={fixed_total}, expected target_hit=False)'
    )
    guidance_block = (
        f'\n\n### Specific Missing/Distorted Repository Semantics to Restore\n{router_guidance.strip()}'
        if (router_guidance or '').strip()
        else ''
    )
    return (
        f'## Semantic Alignment Regeneration Request (Attempt {regen_index})\n\n'
        'A static analysis query that correctly detects the vulnerability on `/buggy` '
        'and stays silent on `/fixed` did NOT match the expected behavior on your '
        f'minimal databases: **{observed}**.{guidance_block}\n\n'
        '### Task\n'
        '1. Re-inspect `/buggy` and `/fixed` around the evidenced code paths to check '
        'what semantic context was omitted or distorted during minimization — for example:\n'
        '   - an upstream caller, entrypoint method, or parameter source;\n'
        '   - field/constructor initialization or object state setup;\n'
        '   - control-flow/branching conditions, return-value usage, or exception handling;\n'
        '   - an oversimplified helper body in `seed_buggy_src`, or an incomplete guard/configuration in `seed_fixed_src`.\n'
        '2. Update `/work/variants/seed_buggy_src/` and `/work/variants/seed_fixed_src/` '
        'to restore the faithful vulnerability and repair semantics.\n'
        '3. Re-run `verify_seed_build` until it returns `PASS`, then submit the updated `SeedBuildSummary`.'
    )


@dataclass
class SeedBundle:
    """Discovered paths and metadata for an existing (seed_buggy, seed_fixed) pair."""

    seed_buggy_db: str | None = None
    seed_fixed_db: str | None = None
    seed_buggy_src: str | None = None
    seed_fixed_src: str | None = None
    seed_verification_path: str | None = None
    seed_target_mapping_path: str | None = None
    buggy_db_meta: dict[str, Any] | None = None
    fixed_db_meta: dict[str, Any] | None = None
    seed_verification: dict[str, Any] | None = None
    explicit_target_mapping: dict[str, Any] | None = None
    build_status: str = 'unknown'
    seed_version: str | None = None
    seed_version_basis: str | None = None
    version_details: dict[str, Any] = field(default_factory=dict)

    @property
    def databases_ready(self) -> bool:
        return self.buggy_db_meta is not None and self.fixed_db_meta is not None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SeedLock:
    """Locked seed version persisted once anchor alignment succeeds."""

    locked: bool
    seed_version: str
    seed_version_basis: str
    seed_buggy_db: str
    seed_fixed_db: str
    seed_buggy_src: str | None
    seed_fixed_src: str | None
    locked_by_candidate: int
    locked_by_query_sha256: str
    locked_at: str
    target_mapping: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
