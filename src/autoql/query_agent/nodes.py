"""Pure node operations used by the query orchestration graph."""
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class NeedsEvidenceRequest(BaseModel):
    """The only non-query response accepted during initial generation."""

    model_config = ConfigDict(extra='forbid')
    status: Literal['needs_evidence']
    reason: str = Field(min_length=1, max_length=4000)

    @field_validator('reason')
    @classmethod
    def nonblank_reason(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('reason must not be blank')
        return value


def extract_needs_evidence(text):
    """Parse an exclusive raw or JSON-fenced needs-evidence response."""
    stripped = text.strip()
    fenced = re.fullmatch(r'```json\s*([\s\S]*?)```', stripped)
    payload = fenced.group(1).strip() if fenced else stripped
    try:
        value = json.loads(payload)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError('Not a needs_evidence JSON response') from exc
    try:
        return NeedsEvidenceRequest.model_validate(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Invalid needs_evidence response: ' + str(exc)) from exc


_FORBIDDEN_OFFICIAL_QUERY_IMPORT_RE = re.compile(
    r'^\s*(?:private\s+)?import\s+semmle\.code\.java\.security\.[A-Za-z0-9_]+Query\b',
    re.MULTILINE,
)

_QUERY_PLACEHOLDERS = (
    '{{', '[Vulnerability ', '[Description ', '[Numeric ',
    '[stable-query-id]', '[AST node ', '[Semantic ', '[Source ',
    '[Sensitive ', '[Sanitized ', '[Evidenced ', '[Alert ', '[doc ',
    '### Search:', 'Code Example', '**Type**', '**Path**',
)


def validate_query_text(raw_query: str) -> str:
    """Validate and normalize a raw Java CodeQL query string.

    Shared by tool-based draft editing (`write_query`/`edit_query`) and fenced
    text extraction (`extract_query`) so both channels enforce identical rules.
    """
    if not isinstance(raw_query, str):
        raise ValueError('Query text must be a string.')
    stripped = raw_query.strip()
    if len(stripped) < 50 or any(marker in stripped for marker in _QUERY_PLACEHOLDERS):
        raise ValueError(
            'Return a complete Java CodeQL query without placeholders.')
    query = stripped + '\n'
    if not re.search(r'@kind\s+(?:path-problem|problem)\b', query) or 'select' not in query:
        raise ValueError('Missing query metadata (@kind problem|path-problem) or select clause.')
    if _FORBIDDEN_OFFICIAL_QUERY_IMPORT_RE.search(query):
        raise ValueError(
            'Direct import of pre-built official `*Query` modules '
            '(`semmle.code.java.security.*Query`) is forbidden. Model the '
            'vulnerability detection logic directly using standard CodeQL '
            'building blocks.'
        )
    return query


def _looks_like_complete_query(snippet: str) -> bool:
    stripped = snippet.strip()
    return (
        len(stripped) >= 50
        and not any(marker in stripped for marker in _QUERY_PLACEHOLDERS)
        and bool(re.search(r'@kind\s+(?:path-problem|problem)\b', stripped))
        and 'select' in stripped
    )


def extract_query(text):
    """Extract one complete Java CodeQL query from model text.

    Tolerates:
    - short explanatory/diagnostic code snippets alongside a single complete query block;
    - a single unclosed trailing ```query/ql/codeql fence when the body is complete.
    Still rejects ambiguous multiple complete queries, placeholders, or forbidden imports.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError(
            'Return exactly one complete ```query fenced block without '
            'placeholders or additional text.')

    matches = re.findall(r'```(?:query|ql|codeql)\s*([\s\S]*?)```', text)
    all_blocks = re.findall(r'```[^\n]*\n[\s\S]*?```', text)

    candidate: str | None = None
    if len(matches) == 1 and len(all_blocks) == 1:
        candidate = matches[0]
    elif len(matches) >= 1:
        # Disambiguate when the response includes short diagnostic snippets in prose
        # alongside exactly one complete query block.
        complete_matches = [m for m in matches if _looks_like_complete_query(m)]
        if len(complete_matches) == 1:
            candidate = complete_matches[0]
    elif not all_blocks:
        # Tolerate a single unclosed trailing ```query/ql/codeql fence (e.g., omitted
        # closing ``` at end of response) only when the query body is structurally complete.
        openers = list(re.finditer(r'```(?:query|ql|codeql)[ \t]*\r?\n', text))
        if len(openers) == 1:
            tail = text[openers[0].end():]
            if '```' not in tail and _looks_like_complete_query(tail):
                candidate = tail

    if candidate is None:
        raise ValueError(
            'Return exactly one complete ```query fenced block without '
            'placeholders or additional text.')

    # Preserve canonical format error for placeholder/short single blocks.
    stripped = candidate.strip()
    if len(stripped) < 50 or any(marker in stripped for marker in _QUERY_PLACEHOLDERS):
        raise ValueError(
            'Return exactly one complete ```query fenced block without '
            'placeholders or additional text.')
    return validate_query_text(candidate)
