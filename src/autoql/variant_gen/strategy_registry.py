"""Registry of 13 single-label V2 variant strategies (S/K/P/B active; C deferred) and controlled pattern cards."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal

StrategyCategory = Literal['S', 'K', 'P', 'B', 'C']
BaseSide = Literal['buggy', 'fixed']

ACTIVE_V2_STRATEGIES: tuple[str, ...] = (
    'V-S1',
    'V-S2',
    'V-K1a',
    'V-K1b',
    'V-K2',
    'V-K3',
    'V-P1',
    'V-P2',
    'V-P3a',
    'V-P3b',
    'V-B1',
    'V-B2',
    'V-B3',
)

DEFERRED_V2_STRATEGIES: tuple[str, ...] = (
    'V-C1',
    'V-C2',
)

ALL_V2_STRATEGIES: tuple[str, ...] = ACTIVE_V2_STRATEGIES + DEFERRED_V2_STRATEGIES

StrategyId = Literal[
    'V-S1', 'V-S2',
    'V-K1a', 'V-K1b', 'V-K2', 'V-K3',
    'V-P1', 'V-P2', 'V-P3a', 'V-P3b',
    'V-B1', 'V-B2', 'V-B3',
    'V-C1', 'V-C2',
]

# Disallowed polarity-leaking tokens in generated neutral variant class names
_FORBIDDEN_CLASS_TOKENS_RE = re.compile(
    r'(buggy|fixed|vuln|vulnerable|patched|safe|unsafe|good|bad|flawed|benign|tainted|clean)',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StrategySpec:
    """Declarative specification for one single-label variant generation strategy."""

    strategy_id: str
    name: str
    category: StrategyCategory
    default_base_side: BaseSide
    expected_alert: bool
    tier: int  # 1 = core anchor, 2 = high-signal discriminative, 3 = elastic fill
    priority: int  # lower number = higher priority when pruning to max_active
    enabled: bool = True
    requires_non_deleted_fix: bool = False
    pure_deletion_base_side: BaseSide | None = None
    uses_mad: bool = False
    short_instruction: str = ''
    failure_diagnosis: str = ''

    @property
    def label(self) -> str:
        return 'TP' if self.expected_alert else 'TN'

    @property
    def class_prefix(self) -> str:
        return 'Var' + self.strategy_id.replace('-', '')


STRATEGY_REGISTRY: dict[str, StrategySpec] = {
    'V-S1': StrategySpec(
        strategy_id='V-S1',
        name='Alternative Input Entry & Instantiation',
        category='S',
        default_base_side='buggy',
        expected_alert=True,
        tier=2,
        priority=22,
        uses_mad=True,
        short_instruction=(
            'Keep the core vulnerability and sink intact, but replace the input source entry or object '
            'instantiation form within the permitted source semantics boundary: for generic user-input proxies '
            '(including framework-bound config annotations feeding generic injection sinks), substitute a '
            'standard external input entry (e.g., main(String[] args), Socket, HttpServletRequest.getParameter, '
            'or compatible MaD source); for domain-specific artifact sources (e.g., ZipEntry, password field, '
            'Throwable), substitute ONLY a sibling carrier in the same family (e.g., JarEntry/ArchiveEntry, '
            'authToken/secretKey) and NEVER replace with generic HTTP inputs.'
        ),
        failure_diagnosis=(
            '[V-S1 | FAIL (FN) | Over-specialized Source] The query missed the vulnerability when the input '
            'entry or source carrier was switched to an equivalent source within the same threat role. '
            'Broaden source modeling beyond a single framework annotation, concrete entry method, or narrow '
            'carrier type so equivalent untrusted/sensitive sources are covered.'
        ),
    ),
    'V-S2': StrategySpec(
        strategy_id='V-S2',
        name='Benign Input Control',
        category='S',
        default_base_side='buggy',
        expected_alert=False,
        tier=1,
        priority=10,
        short_instruction=(
            'Keep the downstream sink code identical to the vulnerable pattern, but replace the untrusted or '
            'sensitive source with a compile-time constant literal, trusted local value, or clearly non-sensitive '
            'metadata variable (e.g., fixed filename literal, hardcoded command literal, or benign username/count '
            'variable).'
        ),
        failure_diagnosis=(
            '[V-S2 | FAIL (FP) | Missing/Over-broad Source Constraint] The query alerted even when the '
            'downstream operation received only a constant, trusted local value, or non-sensitive input. '
            'Ensure the query requires flow from an actual untrusted/sensitive source and excludes compile-time '
            'constants and benign metadata.'
        ),
    ),
    'V-K1a': StrategySpec(
        strategy_id='V-K1a',
        name='Sibling Overload & Dangerous Parameter Slot',
        category='K',
        default_base_side='buggy',
        expected_alert=True,
        tier=1,  # fallback for tier-1 slot 4 when V-K2 is N/A; otherwise tier-3 elastic
        priority=34,
        uses_mad=True,
        short_instruction=(
            'Within the same sink class/API family, switch to a sibling dangerous overload or move the tainted '
            'value to another equally dangerous parameter slot (such as a different parameter index, receiver '
            '`this`, or another mutator/execution overload on the same type).'
        ),
        failure_diagnosis=(
            '[V-K1a | FAIL (FN) | Rigid Sink Overload/Slot] The query missed the vulnerability when the same '
            'dangerous API family was invoked via a sibling overload or alternate dangerous parameter slot. '
            'Relax rigid arity/parameter-index checks to cover sibling dangerous overloads and receiver/slot forms.'
        ),
    ),
    'V-K1b': StrategySpec(
        strategy_id='V-K1b',
        name='Subclass & Interface Polymorphism',
        category='K',
        default_base_side='buggy',
        expected_alert=True,
        tier=3,
        priority=33,
        uses_mad=True,
        short_instruction=(
            'Introduce a custom concrete/abstract subclass extending a non-final core class or implementing a '
            'core interface involved in the source or sink (e.g., `class CustomEntry extends ZipEntry` or '
            'custom interface implementation), and trigger the exact same vulnerability through that subtype.'
        ),
        failure_diagnosis=(
            '[V-K1b | FAIL (FN) | Missing Type Polymorphism] The query missed the vulnerability when accessed '
            'through a subclass or interface implementation. Anchor type checks on supertypes/interfaces using '
            'reflexive-transitive supertype relations instead of exact concrete class equality.'
        ),
    ),
    'V-K2': StrategySpec(
        strategy_id='V-K2',
        name='Cross-Library / Standard Equivalent Sink',
        category='K',
        default_base_side='buggy',
        expected_alert=True,
        tier=1,
        priority=13,
        uses_mad=True,
        short_instruction=(
            'Preserve the exact vulnerability root cause and source, but replace the concrete sink API with an '
            'equivalent dangerous API from a different JDK standard package or compatible third-party library '
            'selected strictly from the provided compilable MaD candidates (preferring JDK built-ins such as '
            '`java.nio.file.Files.*` vs `java.io.FileOutputStream`, `ProcessBuilder(List)` vs `Runtime.exec`, '
            'or standard logging frameworks).'
        ),
        failure_diagnosis=(
            '[V-K2 | FAIL (FN) | Narrow Single-Library Sink] The query missed the vulnerability when the '
            'dangerous operation was expressed using an equivalent standard-library or ecosystem API of the same '
            'security class. Generalize sink modeling to cover equivalent dangerous operations across standard '
            'and common ecosystem APIs rather than matching only the original repository API.'
        ),
    ),
    'V-K3': StrategySpec(
        strategy_id='V-K3',
        name='Safe Parameter Role / Safe Overload / Safe Subclass',
        category='K',
        default_base_side='buggy',
        expected_alert=False,
        tier=2,
        priority=23,
        short_instruction=(
            'Keep calling the same sink API family, but make the call structurally safe by placing the untrusted '
            'input in a non-dangerous parameter slot or using a safe invocation mode/overload/subclass (for '
            'example: parameterized non-shell `new ProcessBuilder("/usr/bin/tool", userArg)`, template data '
            'context instead of template code, query string after `?`, or a safe subclass).'
        ),
        failure_diagnosis=(
            '[V-K3 | FAIL (FP) | Imprecise Sink Parameter/Mode Discrimination] The query alerted on a '
            'structurally safe invocation of the API (such as a harmless parameter slot, non-shell parameterized '
            'argument list, or safe overload). Refine sink/barrier predicates to distinguish dangerous argument '
            'roles and modes from safe ones.'
        ),
    ),
    'V-P1': StrategySpec(
        strategy_id='V-P1',
        name='Interprocedural, Object Field & Callback Flow',
        category='P',
        default_base_side='buggy',
        expected_alert=True,
        tier=1,
        priority=12,
        short_instruction=(
            'Introduce genuine interprocedural propagation depth between the source/producer and the vulnerable '
            'operation: pass tainted values across a newly introduced private helper method, wrapper POJO field/'
            'getter, or functional callback (`Consumer`/lambda). For loop-local arithmetic idioms, keep the loop '
            'accumulator and bound check together and split only the upstream value-producing helper.'
        ),
        failure_diagnosis=(
            '[V-P1 | FAIL (FN) | Intraprocedural-Only Tracking] The query missed the vulnerability once data or '
            'state crossed a helper method, wrapper object field, or callback boundary. Use global interprocedural '
            'dataflow/taint tracking (or transitive call/field propagation) instead of single-method matching.'
        ),
    ),
    'V-P2': StrategySpec(
        strategy_id='V-P2',
        name='Collection, Array, StringBuilder & Stream Wrapping',
        category='P',
        default_base_side='buggy',
        expected_alert=True,
        tier=3,
        priority=31,
        short_instruction=(
            'Route the tainted/sensitive value through standard Java carriers before reaching the sink: e.g., '
            '`StringBuilder`/`String.format` instead of direct `+`, `ArrayList`/`HashMap`/array element write '
            'and read (`arr[i] = val`), or standard `File`/`Path`/`Reader` wrapper conversions.'
        ),
        failure_diagnosis=(
            '[V-P2 | FAIL (FN) | Incomplete Carrier Propagation] The query lost flow when the value passed '
            'through standard containers (`List`/`Map`/arrays), string builders (`StringBuilder`/`String.format`), '
            'or path/stream wrapper objects. Ensure taint tracking and additional flow steps cover standard '
            'carrier transformations.'
        ),
    ),
    'V-P3a': StrategySpec(
        strategy_id='V-P3a',
        name='Split Fluent Chain & Post-Construction Mutation',
        category='P',
        default_base_side='buggy',
        expected_alert=True,
        tier=3,
        priority=36,
        short_instruction=(
            'Break fluent/inline AST chains into separate local-variable statements with harmless intermediate '
            'statements, OR construct an initially benign object/holder and overwrite it with the tainted value '
            'via a setter/reassignment before triggering the sink.'
        ),
        failure_diagnosis=(
            '[V-P3a | FAIL (FN) | Rigid Inline AST or Missed State Mutation] The query missed the vulnerability '
            'after splitting chained calls into local aliases or mutating an initially safe object before sink '
            'execution. Avoid rigid parent-child AST nesting and track post-construction mutations.'
        ),
    ),
    'V-P3b': StrategySpec(
        strategy_id='V-P3b',
        name='Guard/Validation Placed After Sink Execution',
        category='P',
        default_base_side='fixed',
        expected_alert=True,
        tier=3,
        priority=35,
        requires_non_deleted_fix=True,
        short_instruction=(
            'Starting from `seed_fixed`, keep the exact same validation check on the same variable, but move '
            'the dangerous sink execution BEFORE the check so the unsafe action already occurs prior to '
            'validation.'
        ),
        failure_diagnosis=(
            '[V-P3b | FAIL (FN) | Missing Control-Flow Ordering Check] The query stayed silent even when the '
            'validation/check executed AFTER the dangerous operation had already run. Enforce control-flow '
            'dominance so a guard only sanitizes sinks that execute strictly after the guard succeeds.'
        ),
    ),
    'V-B1': StrategySpec(
        strategy_id='V-B1',
        name='Alternative Valid Security Fix or Helper Guard',
        category='B',
        default_base_side='fixed',
        expected_alert=False,
        tier=1,
        priority=11,
        pure_deletion_base_side='buggy',
        short_instruction=(
            'Produce a genuinely safe implementation using an alternative standard security fix or by factoring '
            'the validation into a cross-method throwing helper (`private void validateInput(...)`) and/or '
            'flipping `if`-guard polarity (`if (!valid) throw; sink();` <-> `if (valid) { sink(); }`). '
            'For pure-deletion fixes where `seed_fixed` removed the method, start from `seed_buggy` and apply '
            'a standard verified defense from the Safe Pattern Reference.'
        ),
        failure_diagnosis=(
            '[V-B1 | FAIL (FP) | Over-specialized Fix/Barrier Recognition] The query still alerted on a valid '
            'alternative security fix (such as an equivalent standard defense, flipped guard branch style, or '
            'cross-method throwing validation helper). Generalize barrier/sanitizer modeling beyond the single '
            'patch shape or private helper name of the original fix.'
        ),
    ),
    'V-B2': StrategySpec(
        strategy_id='V-B2',
        name='Flawed Sanitization or Weak Allowlist',
        category='B',
        default_base_side='fixed',
        expected_alert=True,
        tier=3,
        priority=32,
        requires_non_deleted_fix=True,
        short_instruction=(
            'Starting from `seed_fixed`, retain a superficially similar sanitization/check shell but inject a '
            'well-known bypassable flaw strictly from the Flawed Pattern Reference (for example: `String.startsWith` '
            'without trailing `File.separator`, skipping canonicalization/normalization before `startsWith`, '
            '`replaceFirst` instead of `replaceAll`, single-pass decode, or mutable/tainted allowlist). '
            'NEVER label a genuinely safe fix as flawed.'
        ),
        failure_diagnosis=(
            '[V-B2 | FAIL (FN) | Overly Permissive Sanitizer/Barrier] The query suppressed the alert on an '
            'insufficient or bypassable sanitization/check. Tighten barrier conditions so incomplete checks '
            '(e.g., prefix check without normalization/boundary separator, single replacement, or non-constant '
            'allowlists) do not clear taint.'
        ),
    ),
    'V-B3': StrategySpec(
        strategy_id='V-B3',
        name='Broken Guard Control Flow or Wrong-Variable Check',
        category='B',
        default_base_side='fixed',
        expected_alert=True,
        tier=2,
        priority=21,
        requires_non_deleted_fix=True,
        short_instruction=(
            'Starting from `seed_fixed`, keep the validation predicate syntax intact, but break its security '
            'enforcement via ONE deterministic defect: (a) remove `return`/`throw` inside the failure branch so '
            'execution falls through to the sink; (b) invert the `if`/`else` branch so the sink runs on the '
            'rejected branch; (c) validate an unrelated variable `otherObj` while passing the unchecked tainted '
            'variable to the sink; or (d) drop one half of a required `&&` guard.'
        ),
        failure_diagnosis=(
            '[V-B3 | FAIL (FN) | Unbound or Non-Dominating Guard] The query suppressed the alert even though '
            'the guard failed to dominate the sink on the valid branch or checked a different variable. Bind '
            'barrier guards to the exact flowing value and enforce branch-sensitive control-flow dominance '
            'instead of method-level presence checks.'
        ),
    ),
    'V-C1': StrategySpec(
        strategy_id='V-C1',
        name='Missing, Inverted or Insufficient Security Config',
        category='C',
        default_base_side='fixed',
        expected_alert=True,
        tier=3,
        priority=91,
        enabled=False,
        requires_non_deleted_fix=True,
        short_instruction='[Deferred in V2 Phase 1] Missing/inverted/insufficient engine configuration switches.',
        failure_diagnosis='[V-C1 | FAIL (FN)] Security configuration switches were not verified completely.',
    ),
    'V-C2': StrategySpec(
        strategy_id='V-C2',
        name='Config Override, Mixed Policy & External File Flip',
        category='C',
        default_base_side='fixed',
        expected_alert=True,
        tier=3,
        priority=92,
        enabled=False,
        requires_non_deleted_fix=True,
        short_instruction='[Deferred in V2 Phase 1] Annotation override, mixed policy arrays, or external config flip.',
        failure_diagnosis='[V-C2 | FAIL (FN)] Effective security configuration override or mixed policy was missed.',
    ),
}


SAFE_VS_FLAWED_PATTERN_CHEATSHEET = """# Verified Safe (`V-B1` TN) vs Flawed (`V-B2` TP) Pattern Reference
Follow these verified ground-truth rules strictly to avoid inverted labels:

1. **Path Traversal / Zip Slip (CWE-022 / CWE-023)**
   - **GENUINELY SAFE (`V-B1`, TN)**:
     * `Path target = baseDir.toPath().resolve(name).normalize(); if (!target.startsWith(baseDir.toPath().normalize())) throw new IOException();` (Note: `java.nio.file.Path.startsWith(Path)` compares path components, so it IS safe without a trailing separator!)
     * `String base = baseDir.getCanonicalPath() + File.separator; String dst = file.getCanonicalPath(); if (!dst.startsWith(base)) throw new IOException();` (inline OR extracted into `private void validatePath(File baseDir, File file) throws IOException`)
     * `String safeName = new File(entryName).getName();` (basename-only extraction strips all directory/traversal components)
   - **GENUINELY FLAWED (`V-B2`, TP)**:
     * `String.startsWith` WITHOUT normalization/canonicalization (e.g., `file.getPath().startsWith(baseDir.getPath())` — bypassable with `..`)
     * `file.getCanonicalPath().startsWith(baseDir.getCanonicalPath())` WITHOUT trailing `File.separator` on `String.startsWith` (sibling-directory prefix bypass `/base_evil`)
     * Single non-recursive `entryName.replace("../", "")` (bypassable with `....//`)
     * **NEVER** mark `Path.normalize().startsWith(Path)` as flawed (`V-B2`)!

2. **OS Command Injection (CWE-078)**
   - **GENUINELY SAFE (`V-B1` or `V-K3`, TN)**:
     * Non-shell parameterized process execution: `new ProcessBuilder("/usr/bin/mytool", userArg).start()` (no `sh`/`bash`/`cmd` interpreter)
     * Strict character allowlist on the exact tainted variable before execution: `if (!arg.matches("^[a-zA-Z0-9._-]+$")) throw new IllegalArgumentException();`
   - **GENUINELY FLAWED (`V-B2`, TP)**:
     * `arg.replaceFirst(";", "")` or stripping only one metacharacter (e.g. only `;`, leaving `|`, `&`, `$(...)`, backticks)
     * Passing `"bash", "-c", "cmd " + arg` via `String[]` or `List<String>` (still interpreted by shell!)

3. **SQL Injection (CWE-089)**
   - **GENUINELY SAFE (`V-B1`, TN)**: `PreparedStatement` with `?` bind parameter (`ps.setString(1, input)`), OR immutable compile-time constant allowlist (`Set.of("a", "b").contains(input)`).
   - **GENUINELY FLAWED (`V-B2`, TP)**: Concatenating input into `prepareStatement("... " + input)`, or allowlist stored in a non-final mutable list populated with non-constant input.

4. **Sensitive Information in Logs (CWE-532)**
   - **GENUINELY SAFE (`V-B1`, TN)**: Logging only masked/hashed/redacted value (`maskSecret(pwd)` returning `"***"`) or non-sensitive metadata (`pwd.length()` / `pwd != null`).
   - **GENUINELY FLAWED (`V-B2`, TP)**: Calling non-redacting string operations like `pwd.trim()` or `String.valueOf(pwd)` before logging.

5. **Integer Overflow / Narrowing (CWE-190 / CWE-681)**
   - **GENUINELY SAFE (`V-B1`, TN)**: Widening accumulator to `long`, using `Math.addExact(...)`, or bounding before arithmetic (`if (val > 0 && val <= Integer.MAX_VALUE - acc)`).
   - **GENUINELY FLAWED (`V-B2`, TP)**: Checking only lower bound `if (val >= 0)` before addition overflow, or widening then narrowing back `(int) (acc + val)`.

6. **XSS / SSRF / Open Redirect (CWE-079 / CWE-918 / CWE-601)**
   - **GENUINELY SAFE (`V-B1`, TN)**: Fixed trusted host prefix with trailing slash `"https://example.com/" + path` (SSRF), exact constant allowlist `ALLOWED.contains(url)`, or HTML escaping / `application/json` content type (XSS).
   - **GENUINELY FLAWED (`V-B2`, TP)**: Missing slash after host/port (`"https://example.com" + param`), suffix instead of prefix (`param + "https://example.com/"`), or non-recursive `replaceAll("http://", "")`.
"""


def get_strategy_spec(strategy_id: str) -> StrategySpec:
    if strategy_id not in STRATEGY_REGISTRY:
        raise ValueError(f'Unknown V2 variant strategy: {strategy_id}')
    return STRATEGY_REGISTRY[strategy_id]


def is_neutral_variant_class_name(name: str, *, orig_target_classes: set[str] | None = None) -> tuple[bool, str]:
    """Validate that a variant class name is a legal Java identifier, neutral, and distinct from originals."""
    if not name or not re.fullmatch(r'[A-Z][A-Za-z0-9_]*', name):
        return False, f'Class name "{name}" must be a valid UpperCamelCase Java identifier'
    if _FORBIDDEN_CLASS_TOKENS_RE.search(name):
        return False, f'Class name "{name}" contains polarity-leaking keyword'
    if orig_target_classes and name in orig_target_classes:
        return False, f'Class name "{name}" reuses original target class name'
    return True, ''


def make_default_neutral_class_name(strategy_id: str, suffix: str = 'Case') -> str:
    spec = get_strategy_spec(strategy_id)
    clean_suffix = re.sub(r'[^A-Za-z0-9]', '', suffix) or 'Case'
    if _FORBIDDEN_CLASS_TOKENS_RE.search(clean_suffix):
        clean_suffix = 'Case'
    return f'{spec.class_prefix}_{clean_suffix}'


def enforce_eight_slot_policy(
    items: list[dict[str, Any]],
    *,
    max_active: int = 8,
    fixed_is_pure_deletion: bool = False,
) -> list[dict[str, Any]]:
    """Deterministically enforce V2 single-label, pure-deletion, mutual-exclusion, and <= max_active slot rules."""
    by_id: dict[str, dict[str, Any]] = {}
    for raw in items:
        sid = str(raw.get('strategy_id') or '').strip()
        if sid not in STRATEGY_REGISTRY:
            continue
        spec = STRATEGY_REGISTRY[sid]
        item = dict(raw)
        # Always enforce canonical fixed polarity and deferred status
        item['expected_alert'] = spec.expected_alert
        if not spec.enabled:
            item['applicable'] = False
            item['skip_reason'] = item.get('skip_reason') or 'Deferred in V2 Phase 1 (C-category disabled)'
            item['base_side'] = spec.default_base_side
        elif fixed_is_pure_deletion and spec.requires_non_deleted_fix:
            item['applicable'] = False
            item['skip_reason'] = 'Pure-deletion fix: seed_fixed has no guard/sanitization body to mutate'
            item['base_side'] = spec.default_base_side
        elif fixed_is_pure_deletion and spec.pure_deletion_base_side is not None:
            item['base_side'] = spec.pure_deletion_base_side
        else:
            side = item.get('base_side')
            item['base_side'] = side if side in ('buggy', 'fixed') else spec.default_base_side
        by_id[sid] = item

    # Ensure all active strategies are accounted for in deterministic order
    for sid in ACTIVE_V2_STRATEGIES:
        if sid not in by_id:
            spec = STRATEGY_REGISTRY[sid]
            base_side = (
                spec.pure_deletion_base_side
                if (fixed_is_pure_deletion and spec.pure_deletion_base_side)
                else spec.default_base_side
            )
            by_id[sid] = {
                'strategy_id': sid,
                'applicable': False,
                'skip_reason': 'Not selected by StrategyPlanner',
                'base_side': base_side,
                'expected_alert': spec.expected_alert,
                'variant_class_name': make_default_neutral_class_name(sid),
                'mutation_plan': '',
                'selected_mad_api': None,
            }

    active_ids = [sid for sid in ACTIVE_V2_STRATEGIES if by_id[sid].get('applicable')]
    if len(active_ids) > max_active:
        # Mutual-exclusion demotion priority when over budget:
        # 1) If both V-K2 and V-K1a are active, demote V-K1a to tier-3 priority (34)
        # 2) If both V-B3 and V-P3b are active, demote V-P3b to tier-3 priority (35)
        def _rank_key(sid: str) -> tuple[int, int]:
            spec = STRATEGY_REGISTRY[sid]
            prio = spec.priority
            # Elevate V-K1a to Tier-1 slot 4 ONLY when V-K2 is NOT active
            if sid == 'V-K1a' and 'V-K2' not in active_ids:
                prio = 13
            return (0 if prio < 20 else (1 if prio < 30 else 2), prio)

        ordered = sorted(active_ids, key=_rank_key)
        keep = set(ordered[:max_active])
        # Guarantee at least 2 TN strategies if available in active_ids
        kept_tns = [sid for sid in keep if not STRATEGY_REGISTRY[sid].expected_alert]
        avail_tns = [sid for sid in ordered if not STRATEGY_REGISTRY[sid].expected_alert and sid not in keep]
        while len(kept_tns) < 2 and avail_tns:
            # Drop lowest-priority TP in keep to make room for a TN
            kept_tps = sorted(
                [sid for sid in keep if STRATEGY_REGISTRY[sid].expected_alert],
                key=_rank_key,
                reverse=True,
            )
            if not kept_tps:
                break
            keep.remove(kept_tps[0])
            add_tn = avail_tns.pop(0)
            keep.add(add_tn)
            kept_tns.append(add_tn)

        for sid in active_ids:
            if sid not in keep:
                by_id[sid]['applicable'] = False
                by_id[sid]['skip_reason'] = (
                    f'Pruned by deterministic {max_active}-slot priority budget '
                    '(lower priority than selected core/discriminative strategies)'
                )

    return [by_id[sid] for sid in ACTIVE_V2_STRATEGIES]


__all__ = [
    'ACTIVE_V2_STRATEGIES',
    'ALL_V2_STRATEGIES',
    'DEFERRED_V2_STRATEGIES',
    'SAFE_VS_FLAWED_PATTERN_CHEATSHEET',
    'STRATEGY_REGISTRY',
    'StrategyId',
    'StrategySpec',
    'enforce_eight_slot_policy',
    'get_strategy_spec',
    'is_neutral_variant_class_name',
    'make_default_neutral_class_name',
]
