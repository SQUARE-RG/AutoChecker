"""Bidirectional alignment triage router (Seed defect vs Query overfit) with one-way sanitization."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .seed_verifier import _list_java_files


class AlignmentRouteDecision(BaseModel):
    """Structured attribution verdict returned by AlignmentRouterAgent."""

    model_config = ConfigDict(extra='forbid')
    verdict: Literal['REGEN_SEED', 'REPAIR_QUERY', 'UNDETERMINED']
    rationale: str = Field(min_length=1)
    seed_feedback: str = ''
    query_feedback: str = ''


# Deterministic non-semantic anti-cheat patterns that are 100% Query defects
_QUERY_HARDCODE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ('hardcoded filename check', re.compile(r'\.getFile\s*\(\s*\)\s*\.\s*(getBaseName|getRelativePath|getAbsolutePath)\s*\(')),
    ('hardcoded line number check', re.compile(r'\.getStartLine\s*\(\s*\)\s*(=|<=|>=|<|>)\s*\d+')),
    ('hardcoded CVE identifier', re.compile(r'CVE-\d{4}-\d{4,}', re.IGNORECASE)),
]

# Leakage guards: forbid QL terms in seed_feedback and seed paths/code blocks in query_feedback
_QL_LEAK_RE = re.compile(
    r'\b(import\s+java|from\s+\w+|select\s+\w+|MethodCall|ClassInstanceExpr|DataFlow::|TaintTracking::|'
    r'getEnclosingCallable|getASourceSupertype|getAnAncestor|hasQualifiedName|CompileTimeConstantExpr|'
    r'BarrierGuard|isAdditionalFlowStep|\.ql)\b',
    re.IGNORECASE,
)
_SEED_LEAK_RE = re.compile(
    r'(seed_buggy_src|seed_fixed_src|seed_buggy_db|seed_fixed_db|```java|```)',
    re.IGNORECASE,
)

ROUTER_SYSTEM_PROMPT = """You are a senior Java program-analysis and CodeQL triage architect.

A candidate CodeQL query PASSED differential verification on the full original repository (`orig_buggy_db` target hit AND `orig_fixed_db` target cleared), but FAILED to align on the minimal reproduction pair (`seed_buggy_db`, `seed_fixed_db`).

Your job is to diagnose the TRUE root cause of the mismatch and route cleanly to ONE of three verdicts:
1. `REGEN_SEED`: The candidate query is semantically reasonable and general, while `seed_buggy_src` or `seed_fixed_src` omitted or distorted real repository vulnerability/repair semantics needed to reproduce the vulnerability (for example: dropped a real interface/supertype like `implements HttpServletRequest`, removed a real upstream caller/entry/factory call, omitted constructor/field initialization, oversimplified a helper body, or failed to apply the real repair in `seed_fixed_src`).
2. `REPAIR_QUERY`: The minimal seed pair faithfully preserves the real vulnerability root cause and exact security repair, while the candidate query is overfitted, fragile, or logically defective (for example: relies on incidental unrelated callers/refactoring in the full commit, hardcodes unrelated class/method/file names, uses non-semantic commit noise to pass `orig_fixed_db` while failing to distinguish the actual fix on `seed_fixed_db`, or checks an incidental side-effect outside the root-cause chain).
3. `UNDETERMINED`: Evidence is genuinely ambiguous and cannot be cleanly attributed to one side.

# STRICT ONE-WAY INFORMATION ISOLATION RULES (CRITICAL!)
- If `verdict == "REGEN_SEED"`:
  - Fill `seed_feedback` ONLY with concrete missing/distorted repository semantics from `/buggy`, `/fixed`, or `vuln_spec` that `SeedAgent` should restore.
  - **NEVER** mention CodeQL syntax, QL predicate names, AST node classes (e.g. `MethodCall`, `DataFlow`, `select`, `from`, `where`), or how the query is written!
  - Set `query_feedback` to `""`.
- If `verdict == "REPAIR_QUERY"`:
  - Fill `query_feedback` ONLY with concrete semantic/generalization flaws in the candidate query itself (e.g., overfitted naming, reliance on unrelated commit refactoring or outer callers, missing modeling of the core repair).
  - **NEVER** mention `seed_buggy_src`, `seed_fixed_src`, seed file paths, or paste Java source code from the seed!
  - Set `seed_feedback` to `""`.
- If `verdict == "UNDETERMINED"`:
  - Set both `seed_feedback` and `query_feedback` to `""`.

# OUTPUT FORMAT
Return ONLY one JSON object matching this exact schema (no markdown commentary outside JSON):
```json
{
  "verdict": "REGEN_SEED | REPAIR_QUERY | UNDETERMINED",
  "rationale": "Internal audit explanation referencing both query and seed facts.",
  "seed_feedback": "Sanitized semantic-restoration guidance for SeedAgent (only if REGEN_SEED, else empty string).",
  "query_feedback": "Sanitized closed-book generalization guidance for QueryAgent (only if REPAIR_QUERY, else empty string)."
}
```
"""


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = (text or '').strip()
    fence = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', raw, re.DOTALL)
    candidate = fence.group(1) if fence else raw
    if not candidate.startswith('{'):
        start = candidate.find('{')
        end = candidate.rfind('}')
        if start != -1 and end > start:
            candidate = candidate[start:end + 1]
    return json.loads(candidate)


def sanitize_route_decision(
    decision: AlignmentRouteDecision,
    *,
    alignment: dict[str, Any] | None = None,
) -> tuple[AlignmentRouteDecision, list[str]]:
    """Enforce strict one-way information isolation on router feedback."""
    warnings: list[str] = []
    verdict = decision.verdict
    seed_fb = (decision.seed_feedback or '').strip()
    query_fb = (decision.query_feedback or '').strip()

    buggy_hit = bool(((alignment or {}).get('seed_buggy') or {}).get('target_hit'))
    fixed_hit = bool(((alignment or {}).get('seed_fixed') or {}).get('target_hit'))

    if verdict == 'REGEN_SEED':
        query_fb = ''
        if not seed_fb or _QL_LEAK_RE.search(seed_fb):
            if _QL_LEAK_RE.search(seed_fb):
                warnings.append('sanitized_ql_leak_from_seed_feedback')
            seed_fb = (
                'Re-inspect `/buggy` and `/fixed` around the evidenced root-cause chain and repair: '
                'restore any omitted supertypes/interfaces, constructor/field initialization, upstream entry/caller wiring, '
                'helper logic, or exact repair statements that were dropped during minimization.'
            )
    elif verdict == 'REPAIR_QUERY':
        seed_fb = ''
        if not query_fb or _SEED_LEAK_RE.search(query_fb):
            if _SEED_LEAK_RE.search(query_fb):
                warnings.append('sanitized_seed_leak_from_query_feedback')
            if buggy_hit and fixed_hit:
                query_fb = (
                    'Your query detected the vulnerable pattern on the minimal reproduction, but still alerted '
                    'after the exact security fix was applied. Avoid relying on unrelated commit refactoring or '
                    'surrounding repository noise to stay silent on the fixed revision; model the actual security repair directly.'
                )
            else:
                query_fb = (
                    'Your query passed on the full repository but failed to detect the core vulnerability when '
                    'isolated from surrounding repository context. Remove assumptions about incidental outer callers, '
                    'project-specific file/class/method names, or unrelated surrounding code.'
                )
    else:
        seed_fb = ''
        query_fb = ''

    clean = AlignmentRouteDecision(
        verdict=verdict,
        rationale=decision.rationale.strip(),
        seed_feedback=seed_fb,
        query_feedback=query_fb,
    )
    return clean, warnings


def deterministic_query_overfit_check(query_code: str) -> str | None:
    """Fast 0-LLM check for blatant non-semantic hardcoding in candidate query."""
    hits = [label for label, pat in _QUERY_HARDCODE_PATTERNS if pat.search(query_code or '')]
    if not hits:
        return None
    return (
        'Your query contains non-semantic hardcoding (' + ', '.join(hits) + '). '
        'Remove hardcoded file paths, line numbers, and CVE identifiers, and model the underlying vulnerability '
        'and repair semantics directly.'
    )


def _read_seed_tree_bundle(src_root: str | Path | None, *, max_chars: int = 16000) -> dict[str, str]:
    if not src_root:
        return {}
    root = Path(src_root)
    if not root.is_dir():
        return {}
    out: dict[str, str] = {}
    used = 0
    for path in _list_java_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding='utf-8', errors='replace')
        remaining_chars = max_chars - used
        if remaining_chars <= 0:
            out[rel] = '[truncated due to size budget]'
            continue
        if len(text) > remaining_chars:
            out[rel] = text[:remaining_chars] + '\n/* ... truncated ... */'
            used = max_chars
        else:
            out[rel] = text
            used += len(text)
    return out


def render_router_user_prompt(
    *,
    spec: dict[str, Any],
    query_code: str,
    alignment: dict[str, Any],
    seed_buggy_src: str | Path | None,
    seed_fixed_src: str | Path | None,
) -> str:
    buggy_sources = _read_seed_tree_bundle(seed_buggy_src)
    fixed_sources = _read_seed_tree_bundle(seed_fixed_src)

    alignment_summary = {
        'status': alignment.get('status'),
        'misalignment_reason': alignment.get('misalignment_reason'),
        'original_evaluation_summary': alignment.get('original_evaluation_summary'),
        'seed_buggy': {
            'target_hit': (alignment.get('seed_buggy') or {}).get('target_hit'),
            'total_alerts': (alignment.get('seed_buggy') or {}).get('total_alerts'),
            'non_target_alert_count': (alignment.get('seed_buggy') or {}).get('non_target_alert_count'),
            'target_status': (alignment.get('seed_buggy') or {}).get('target_status'),
        },
        'seed_fixed': {
            'target_hit': (alignment.get('seed_fixed') or {}).get('target_hit'),
            'total_alerts': (alignment.get('seed_fixed') or {}).get('total_alerts'),
            'non_target_alert_count': (alignment.get('seed_fixed') or {}).get('non_target_alert_count'),
            'target_status': (alignment.get('seed_fixed') or {}).get('target_status'),
        },
        'target_mapping': alignment.get('target_mapping'),
    }

    sections = [
        '## VULNERABILITY SPEC\n' + json.dumps(spec, ensure_ascii=False, indent=2),
        '## ALIGNMENT OBSERVATION (Original Repo PASSED, Seed Pair FAILED)\n'
        + json.dumps(alignment_summary, ensure_ascii=False, indent=2),
        '## CANDIDATE CODEQL QUERY\n```ql\n' + (query_code or '').strip() + '\n```',
        '## MINIMAL SEED_BUGGY_SRC FILES\n' + json.dumps(buggy_sources, ensure_ascii=False, indent=2),
        '## MINIMAL SEED_FIXED_SRC FILES\n' + json.dumps(fixed_sources, ensure_ascii=False, indent=2),
        'Diagnose whether this mismatch is primarily a `REGEN_SEED`, `REPAIR_QUERY`, or `UNDETERMINED` issue, '
        'strictly obeying the one-way sanitization rules, and return ONLY the JSON decision object.',
    ]
    return '\n\n'.join(sections)


class AlignmentRouterAgent:
    """Routes seed-alignment mismatches between SeedAgent regeneration and QueryAgent repair."""

    def __init__(self, *, llm: Any, output_dir: Path | str, spec: dict[str, Any]):
        self.llm = llm
        self.output_dir = Path(output_dir).resolve()
        self.variants_dir = self.output_dir / 'variants'
        self.variants_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.variants_dir / 'router_decisions.jsonl'
        self.spec = spec

    def _log_decision(self, record: dict[str, Any]) -> None:
        with self.log_path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')

    def route(
        self,
        *,
        candidate: int,
        round_index: int,
        query_code: str,
        alignment: dict[str, Any],
        seed_buggy_src: str | Path | None = None,
        seed_fixed_src: str | Path | None = None,
    ) -> dict[str, Any]:
        # Fast deterministic check first (0 LLM): blatant non-semantic hardcoding is 100% a Query flaw
        hardcode_msg = deterministic_query_overfit_check(query_code)
        if hardcode_msg:
            decision = AlignmentRouteDecision(
                verdict='REPAIR_QUERY',
                rationale='Deterministic pre-check detected non-semantic hardcoding in candidate query.',
                seed_feedback='',
                query_feedback=hardcode_msg,
            )
            payload = {
                'timestamp': datetime.now(timezone.utc).isoformat(),
                'candidate': candidate,
                'round_index': round_index,
                'source': 'deterministic_precheck',
                'warnings': [],
                **decision.model_dump(),
            }
            self._log_decision(payload)
            return payload

        user_prompt = render_router_user_prompt(
            spec=self.spec,
            query_code=query_code,
            alignment=alignment,
            seed_buggy_src=seed_buggy_src or alignment.get('seed_buggy_src'),
            seed_fixed_src=seed_fixed_src or alignment.get('seed_fixed_src'),
        )
        messages = [
            SystemMessage(content=ROUTER_SYSTEM_PROMPT),
            HumanMessage(content=user_prompt),
        ]
        try:
            response = self.llm.call(messages, [], 'router')
            raw_text = getattr(response, 'content', str(response))
            parsed = _extract_json_object(raw_text)
            raw_decision = AlignmentRouteDecision.model_validate(parsed)
            clean_decision, warnings = sanitize_route_decision(raw_decision, alignment=alignment)
            payload = {
                'timestamp': datetime.now(timezone.utc).isoformat(),
                'candidate': candidate,
                'round_index': round_index,
                'source': 'llm_router',
                'warnings': warnings,
                **clean_decision.model_dump(),
            }
        except (ValueError, json.JSONDecodeError, ValidationError, Exception) as exc:
            payload = {
                'timestamp': datetime.now(timezone.utc).isoformat(),
                'candidate': candidate,
                'round_index': round_index,
                'source': 'router_error_fallback',
                'warnings': [f'{type(exc).__name__}: {exc}'],
                'verdict': 'UNDETERMINED',
                'rationale': f'Router call or parsing failed: {type(exc).__name__}: {exc}',
                'seed_feedback': '',
                'query_feedback': '',
            }
        self._log_decision(payload)
        return payload


__all__ = [
    'AlignmentRouteDecision',
    'AlignmentRouterAgent',
    'ROUTER_SYSTEM_PROMPT',
    'deterministic_query_overfit_check',
    'render_router_user_prompt',
    'sanitize_route_decision',
]
