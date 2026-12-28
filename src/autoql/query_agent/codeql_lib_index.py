"""Declaration-aware read-only search & reading tools for local CodeQL Java standard libraries.

Replaces unchunked ChromaDB retrieval of ``java_codeql_local_queries`` with fast,
zero-embedding-overhead, zero-truncation source navigation over the installed
CodeQL library packs:
- Strictly excludes pre-built official ``*Query.qll`` modules and ``java-queries``
  CWE query files to maintain the paper's anti-shortcut library boundary.
- Parses top-level and 1-level nested QL declarations (``module``, ``class``,
  ``predicate``, ``signature predicate``) with exact ``start_line..end_line``
  bounds so search hits return either the complete short declaration (<= 30 lines)
  or the exact line range to pass to ``read_codeql_lib``.
- Supports ``mode="outline"`` in ``read_codeql_lib`` so agents can inspect the full
  symbol index of a large ``.qll`` file in ~20-40 lines before reading specific bodies.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import threading
from typing import Any

from langchain_core.tools import tool

# Sibling generic CodeQL packs that define shared signatures/contracts used by java-all
# (e.g. ``guardChecksSig`` in codeql/controlflow, ``ConfigSig`` in codeql/dataflow).
CORE_SIBLING_PACKS = ('controlflow', 'dataflow', 'ssa', 'regex', 'util')

MAX_QUERIES_PER_SEARCH = 4
SHORT_DECLARATION_MAX_LINES = 30
SEARCH_MAX_CHARS = 6000
READ_MAX_LINES = 150
OUTLINE_MAX_CHARS = 6000

_FORBIDDEN_QLL_NAME_RE = re.compile(r'Query\.qll$')
_EXCLUDED_DIR_PARTS = frozenset({'deprecated', 'test', 'tests', '.codeql'})

# Matches QL declarations (top-level or 1-level nested) on a stripped code line.
_DECL_MODIFIERS = (
    r'(?:(?:private|public|protected|override|abstract|final|cached|inline|noinline|'
    r'nomagic|pragma\[[^\]]*\]|bindingset\[[^\]]*\]|deprecated|overlay\[[^\]]*\]|'
    r'signature|extensible|default)\s+)*'
)
_DECL_MODULE_CLASS_RE = re.compile(
    rf'^{_DECL_MODIFIERS}(module|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b'
)
_DECL_PREDICATE_RE = re.compile(
    rf'^{_DECL_MODIFIERS}(?:(?:[A-Za-z_][A-Za-z0-9_:<>.?]*\s+)?predicate\s+|'
    r'(?:[A-Z][A-Za-z0-9_:<>.]*|int|string|boolean|float|date)\s+)'
    r'([a-z][A-Za-z0-9_]*)\s*\('
)
_DECL_CTOR_RE = re.compile(
    rf'^{_DECL_MODIFIERS}([A-Z][A-Za-z0-9_]*)\s*\(\s*\)\s*\{{'
)
_NON_DECL_KEYWORDS = frozenset({
    'import', 'from', 'where', 'select', 'exists', 'forall', 'forex',
    'if', 'then', 'else', 'and', 'or', 'not', 'any', 'none', 'count',
    'min', 'max', 'sum', 'concat', 'rank', 'strictconcat', 'strictcount',
    'strictsum', 'avg', 'unique', 'return',
})
_SEARCH_STOPWORDS = frozenset({
    'class', 'module', 'predicate', 'signature', 'import', 'extends',
    'implements', 'instanceof', 'private', 'public', 'protected',
    'override', 'abstract', 'final', 'cached', 'inline', 'noinline',
    'bindingset', 'deprecated', 'newtype', 'and', 'or', 'not', 'in',
    'to', 'of', 'from', 'as', 'the', 'a', 'an', 'for', 'with',
    'method', 'call', 'step', 'taint', 'java', 'codeql',
})
_IDENT_TOKEN_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_DOTTED_MODULE_RE = re.compile(r'^(?:import\s+)?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){2,})$')

_INDEX_CACHE: dict[tuple[tuple[str, str], ...], 'CodeQLLibIndex'] = {}
_INDEX_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class QLDeclaration:
    kind: str  # 'module', 'class', 'predicate', 'signature'
    name: str
    depth: int  # 0 = top-level, 1 = member/nested
    start_line: int  # 1-indexed (includes leading QLDoc comment if present)
    sig_line: int  # 1-indexed declaration header line
    end_line: int  # 1-indexed inclusive
    signature: str
    doc_summary: str = ''
    parent_name: str = ''

    @property
    def line_count(self) -> int:
        return max(1, self.end_line - self.start_line + 1)


@dataclass(frozen=True)
class QLFileRecord:
    pack_name: str
    rel_path: str  # POSIX relative path inside pack root
    logical_path: str  # "{pack_name}:{rel_path}"
    abs_path: Path
    import_path: str
    is_internal: bool
    is_generic_pack: bool
    lines: tuple[str, ...]
    declarations: tuple[QLDeclaration, ...]


def _is_allowed_qll(rel_posix: str, filename: str) -> bool:
    if not filename.endswith('.qll'):
        return False
    if _FORBIDDEN_QLL_NAME_RE.search(filename):
        return False
    parts = set(Path(rel_posix).parts[:-1])
    if parts.intersection(_EXCLUDED_DIR_PARTS):
        return False
    return True


def _compute_import_hint(pack_name: str, rel_posix: str) -> tuple[str, bool, bool]:
    """Return (import_path, is_internal, is_generic_pack)."""
    no_ext = rel_posix[:-4] if rel_posix.endswith('.qll') else rel_posix
    dotted = no_ext.replace('/', '.')
    parts = Path(rel_posix).parts
    is_internal = 'internal' in parts
    is_generic = pack_name != 'java-all'
    return dotted, is_internal, is_generic


def _clean_doc_summary(doc_lines: list[str]) -> str:
    cleaned = []
    for raw in doc_lines:
        s = raw.strip()
        s = re.sub(r'^/\*\*+\s*', '', s)
        s = re.sub(r'\*+/\s*$', '', s)
        s = re.sub(r'^\*\s?', '', s).strip()
        if s and not s.startswith('@'):
            cleaned.append(s)
    text = ' '.join(cleaned).strip()
    if not text:
        return ''
    # Keep first sentence up to 140 chars
    m = re.match(r'^(.+?[.!?])(?:\s|$)', text)
    first = m.group(1) if m else text
    return first[:140]


def _scan_code_mask(lines: list[str]) -> tuple[list[str], list[int], list[int], dict[int, tuple[int, str]]]:
    """Scan QL lines skipping comments and string literals.

    Returns:
      - ``code_lines``: per-line code-only text (comments & string bodies blanked)
      - ``depth_before``: brace depth at start of each line (0-indexed)
      - ``depth_after``: brace depth at end of each line (0-indexed)
      - ``qldocs``: map from ``end_line_1idx`` -> ``(doc_start_1idx, summary)`` for ``/** ... */`` blocks
    """
    code_lines: list[str] = []
    depth_before: list[int] = []
    depth_after: list[int] = []
    qldocs: dict[int, tuple[int, str]] = {}

    depth = 0
    in_block = False
    in_qldoc = False
    qldoc_start = 0
    qldoc_buf: list[str] = []

    for idx, raw in enumerate(lines, start=1):
        depth_before.append(depth)
        out_chars: list[str] = []
        i = 0
        n = len(raw)
        in_str = False
        if in_qldoc:
            qldoc_buf.append(raw)
        while i < n:
            ch = raw[i]
            nxt = raw[i + 1] if i + 1 < n else ''
            if in_block:
                if ch == '*' and nxt == '/':
                    in_block = False
                    if in_qldoc:
                        qldocs[idx] = (qldoc_start, _clean_doc_summary(qldoc_buf))
                        in_qldoc = False
                        qldoc_buf = []
                    out_chars.append('  ')
                    i += 2
                    continue
                out_chars.append(' ')
                i += 1
                continue
            if in_str:
                if ch == '\\' and i + 1 < n:
                    out_chars.append('  ')
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
                out_chars.append(' ')
                i += 1
                continue
            if ch == '/' and nxt == '/':
                break
            if ch == '/' and nxt == '*':
                in_block = True
                if i + 2 < n and raw[i + 2] == '*' and not (i + 3 < n and raw[i + 3] == '/'):
                    in_qldoc = True
                    qldoc_start = idx
                    qldoc_buf = [raw[i:]]
                out_chars.append('  ')
                i += 2
                continue
            if ch == '"':
                in_str = True
                out_chars.append('"')
                i += 1
                continue
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth = max(0, depth - 1)
            out_chars.append(ch)
            i += 1
        code_lines.append(''.join(out_chars))
        depth_after.append(depth)

    return code_lines, depth_before, depth_after, qldocs


def _match_decl_header(code_stripped: str) -> tuple[str, str] | None:
    if not code_stripped:
        return None
    first_word = code_stripped.split(None, 1)[0].rstrip('({;')
    if first_word in _NON_DECL_KEYWORDS:
        return None
    m = _DECL_MODULE_CLASS_RE.match(code_stripped)
    if m:
        kind = 'signature' if 'signature ' in code_stripped.split(m.group(1), 1)[0] else m.group(1)
        return kind, m.group(2)
    m = _DECL_PREDICATE_RE.match(code_stripped)
    if m:
        name = m.group(1)
        if name in _NON_DECL_KEYWORDS:
            return None
        kind = 'signature' if re.match(r'^(?:[a-z]+\s+)*signature\b', code_stripped) else 'predicate'
        return kind, name
    m = _DECL_CTOR_RE.match(code_stripped)
    if m:
        return 'predicate', m.group(1)
    return None


def parse_ql_declarations(lines: list[str]) -> tuple[QLDeclaration, ...]:
    """Parse top-level (depth 0) and 1-level nested (depth 1) QL declarations with exact line ranges."""
    if not lines:
        return ()
    code_lines, depth_before, depth_after, qldocs = _scan_code_mask(lines)
    total = len(lines)
    raw_decls: list[QLDeclaration] = []

    # Track active depth-0 container name for attributing depth-1 members.
    enclosing_stack: list[tuple[int, str, int]] = []  # (depth, name, end_line)

    i = 0
    while i < total:
        d = depth_before[i]
        line_no = i + 1
        while enclosing_stack and line_no > enclosing_stack[-1][2]:
            enclosing_stack.pop()

        if d > 1:
            i += 1
            continue

        stripped = code_lines[i].strip()
        matched = _match_decl_header(stripped)
        if not matched:
            i += 1
            continue

        kind, name = matched
        # Skip single-line module file headers like `module;`
        if kind == 'module' and stripped.rstrip().endswith('module;'):
            i += 1
            continue

        # Find end_line: either closes with `;` before opening `{` at depth d, or opens `{` and closes back to d.
        end_idx = i
        opened_brace = '{' in code_lines[i]
        if opened_brace:
            if depth_after[i] <= d:
                end_idx = i
            else:
                j = i + 1
                while j < total and depth_after[j] > d:
                    j += 1
                end_idx = min(j, total - 1)
        else:
            # Multi-line signature/header until `{` or `;`
            j = i
            found_brace = False
            while j < total:
                c = code_lines[j]
                if '{' in c:
                    found_brace = True
                    if depth_after[j] <= d:
                        end_idx = j
                    else:
                        k = j + 1
                        while k < total and depth_after[k] > d:
                            k += 1
                        end_idx = min(k, total - 1)
                    break
                if ';' in c and depth_after[j] <= d:
                    end_idx = j
                    break
                # Bound runaway scan on non-declaration lines
                if j - i >= 12:
                    end_idx = i
                    break
                j += 1
            if not found_brace and j == total:
                end_idx = i

        # Attach immediately preceding QLDoc comment (skipping blank lines / annotations)
        doc_start = line_no
        doc_summary = ''
        probe = line_no - 1
        while probe >= 1:
            prev_raw = lines[probe - 1].strip()
            if probe in qldocs:
                doc_start, doc_summary = qldocs[probe]
                break
            if not prev_raw or prev_raw.startswith(('bindingset[', 'pragma[', 'overlay[', 'deprecated')):
                probe -= 1
                continue
            break

        # Build compact signature text (join multi-line header up to `{` or `;`, max 160 chars)
        sig_parts = []
        for k in range(i, min(end_idx + 1, i + 4)):
            part = lines[k].strip()
            if part:
                sig_parts.append(part)
            if '{' in code_lines[k] or ';' in code_lines[k]:
                break
        sig_text = ' '.join(sig_parts)
        brace_pos = sig_text.find('{')
        if brace_pos != -1:
            sig_text = sig_text[:brace_pos].strip()
        sig_text = sig_text[:160]

        parent_name = enclosing_stack[-1][1] if (d == 1 and enclosing_stack) else ''
        decl = QLDeclaration(
            kind=kind,
            name=name,
            depth=d,
            start_line=doc_start,
            sig_line=line_no,
            end_line=end_idx + 1,
            signature=sig_text,
            doc_summary=doc_summary,
            parent_name=parent_name,
        )
        raw_decls.append(decl)

        if d == 0 and kind in ('module', 'class') and (end_idx + 1) > line_no:
            enclosing_stack.append((d, name, end_idx + 1))

        # For top-level module/class, continue scanning inside it (at depth 1) for member predicates;
        # for predicates/signatures or depth-1 members, jump past the declaration body.
        if d == 0 and kind in ('module', 'class'):
            i += 1
        else:
            i = max(i + 1, end_idx + 1)

    return tuple(raw_decls)


def _pick_latest_version_dir(pack_dir: Path) -> Path | None:
    if not pack_dir.is_dir():
        return None
    if any(pack_dir.glob('*.qll')):
        return pack_dir
    subdirs = [p for p in pack_dir.iterdir() if p.is_dir()]
    if not subdirs:
        return None

    def _ver_key(p: Path):
        nums = [int(x) for x in re.findall(r'\d+', p.name)]
        return (nums, p.name)

    subdirs.sort(key=_ver_key)
    return subdirs[-1]


def discover_codeql_lib_roots(codeql=None) -> list[tuple[str, Path]]:
    """Discover read-only CodeQL Java standard library roots from an active CodeQL runner."""
    java_pack = getattr(codeql, 'java_pack', None) if codeql is not None else None
    if java_pack is None:
        return []
    java_pack = Path(java_pack)
    if not java_pack.is_dir():
        return []

    roots: list[tuple[str, Path]] = [('java-all', java_pack.resolve())]
    # Locate sibling generic packs under `<bundle>/qlpacks/codeql/<pack>/<ver>`
    codeql_scope_dir = java_pack.resolve().parents[1] if len(java_pack.resolve().parents) >= 2 else None
    if codeql_scope_dir is not None and codeql_scope_dir.is_dir():
        for pack_name in CORE_SIBLING_PACKS:
            ver_dir = _pick_latest_version_dir(codeql_scope_dir / pack_name)
            if ver_dir is not None and ver_dir.is_dir():
                roots.append((pack_name, ver_dir.resolve()))
    return roots


class CodeQLLibIndex:
    """In-memory declaration-aware index of allowed local CodeQL `.qll` files."""

    def __init__(self, roots: list[tuple[str, Path]]):
        self.roots = [(name, Path(root).resolve()) for name, root in roots if Path(root).is_dir()]
        self.files: list[QLFileRecord] = []
        self._by_logical: dict[str, QLFileRecord] = {}
        self._by_rel: dict[str, list[QLFileRecord]] = {}
        self._by_basename: dict[str, list[QLFileRecord]] = {}
        self._build()

    @classmethod
    def get_cached(cls, roots: list[tuple[str, Path]]) -> 'CodeQLLibIndex':
        key = tuple((name, str(Path(root).resolve())) for name, root in roots if Path(root).is_dir())
        with _INDEX_CACHE_LOCK:
            cached = _INDEX_CACHE.get(key)
            if cached is not None:
                return cached
        index = cls(roots)
        with _INDEX_CACHE_LOCK:
            _INDEX_CACHE[key] = index
        return index

    def _build(self) -> None:
        for pack_name, root in self.roots:
            for abs_path in sorted(root.rglob('*.qll')):
                try:
                    rel_posix = abs_path.resolve().relative_to(root).as_posix()
                except ValueError:
                    continue
                if not _is_allowed_qll(rel_posix, abs_path.name):
                    continue
                try:
                    text = abs_path.read_text(encoding='utf-8', errors='replace')
                except OSError:
                    continue
                lines = text.splitlines()
                import_path, is_internal, is_generic = _compute_import_hint(pack_name, rel_posix)
                logical = f'{pack_name}:{rel_posix}'
                rec = QLFileRecord(
                    pack_name=pack_name,
                    rel_path=rel_posix,
                    logical_path=logical,
                    abs_path=abs_path.resolve(),
                    import_path=import_path,
                    is_internal=is_internal,
                    is_generic_pack=is_generic,
                    lines=tuple(lines),
                    declarations=parse_ql_declarations(lines),
                )
                self.files.append(rec)
                self._by_logical[logical] = rec
                self._by_rel.setdefault(rel_posix, []).append(rec)
                self._by_basename.setdefault(abs_path.name.lower(), []).append(rec)

    @property
    def available(self) -> bool:
        return bool(self.files)

    def resolve_file(self, path: str) -> tuple[QLFileRecord | None, str]:
        """Strictly resolve a path against the indexed allowlist (no arbitrary FS access)."""
        raw = (path or '').strip().replace('\\', '/')
        if not raw or '..' in Path(raw).parts or raw.startswith('/'):
            return None, (
                f'Invalid library path {path!r}. Use a logical path returned by '
                'search_codeql_lib (for example "java-all:semmle/code/java/controlflow/Guards.qll").'
            )
        if _FORBIDDEN_QLL_NAME_RE.search(raw) or raw.endswith('.ql'):
            return None, (
                f'Access to official query file {path!r} is forbidden. '
                'Only standard CodeQL building-block libraries (.qll) are accessible.'
            )
        if raw in self._by_logical:
            return self._by_logical[raw], ''
        if raw in self._by_rel:
            matches = self._by_rel[raw]
            if len(matches) == 1:
                return matches[0], ''
            return matches[0], ''
        # Allow shorthand like `controlflow/Guards.qll` or `security/PathSanitizer.qll`
        shorthand = f'semmle/code/java/{raw}'
        if shorthand in self._by_rel:
            return self._by_rel[shorthand][0], ''
        # Allow dotted import notation like `semmle.code.java.controlflow.Guards`
        if '/' not in raw and ':' not in raw and not raw.endswith('.qll'):
            dotted_rel = raw.replace('.', '/') + '.qll'
            if dotted_rel in self._by_rel:
                return self._by_rel[dotted_rel][0], ''
        # Suffix / basename lookup
        low = raw.lower()
        suffix_hits = [
            rec for rec in self.files
            if rec.rel_path.lower().endswith('/' + low) or rec.rel_path.lower() == low
        ]
        if len(suffix_hits) == 1:
            return suffix_hits[0], ''
        if len(suffix_hits) > 1:
            options = ', '.join(r.logical_path for r in suffix_hits[:6])
            return None, f'Ambiguous path {path!r}. Specify one of: {options}'
        return None, f'Library file not found in allowed CodeQL standard libraries: {path!r}.'

    @staticmethod
    def _enclosing_decl(rec: QLFileRecord, line_no: int) -> QLDeclaration | None:
        """Return the innermost declaration containing ``line_no`` (preferring depth 1 over depth 0)."""
        best: QLDeclaration | None = None
        for decl in rec.declarations:
            if decl.start_line <= line_no <= decl.end_line:
                if best is None or decl.depth > best.depth or decl.line_count < best.line_count:
                    best = decl
        return best

    @staticmethod
    def _header_note(rec: QLFileRecord) -> str:
        if rec.is_generic_pack:
            return (
                f'pack={rec.pack_name} | generic contract `{rec.import_path}` '
                '(in Java queries, import the public `semmle.code.java.*` wrapper)'
            )
        if rec.is_internal:
            return (
                f'internal `{rec.import_path}` '
                '(do not import internal modules directly; import the public wrapper such as '
                '`semmle.code.java.dataflow.DataFlow` or `semmle.code.java.controlflow.Guards`)'
            )
        return f'import {rec.import_path}'

    @staticmethod
    def _format_lines(lines: tuple[str, ...], start_line: int, end_line: int) -> str:
        lo = max(1, start_line)
        hi = min(len(lines), end_line)
        return '\n'.join(f'{ln:4d} | {lines[ln - 1]}' for ln in range(lo, hi + 1))

    def format_outline(self, rec: QLFileRecord, *, max_entries: int = 80) -> str:
        header = (
            f'{rec.logical_path} ({len(rec.lines)} lines) | {self._header_note(rec)}\n'
            'Outline (use read_codeql_lib(path=..., start_line=..., end_line=...) to read any body):'
        )
        if not rec.declarations:
            return header + '\n  (no top-level module/class/predicate declarations detected)'
        out_lines = [header]
        for decl in rec.declarations[:max_entries]:
            indent = '    ' if decl.depth > 0 else '  '
            span = f'L{decl.start_line}-L{decl.end_line}' if decl.end_line > decl.start_line else f'L{decl.start_line}'
            doc = f'  // {decl.doc_summary}' if decl.doc_summary else ''
            out_lines.append(f'{indent}{span:11s} {decl.signature}{doc}')
        if len(rec.declarations) > max_entries:
            out_lines.append(
                f'  ... ({len(rec.declarations) - max_entries} more declarations omitted; '
                'narrow with search_codeql_lib or read line slices)'
            )
        text = '\n'.join(out_lines)
        if len(text) > OUTLINE_MAX_CHARS:
            text = text[:OUTLINE_MAX_CHARS].rstrip() + '\n... [outline truncated]'
        return text

    def read_file(
        self,
        path: str,
        start_line: int = 1,
        end_line: int = 120,
        mode: str = 'code',
    ) -> str:
        rec, err = self.resolve_file(path)
        if rec is None:
            return err
        if (mode or 'code').strip().lower() == 'outline':
            return self.format_outline(rec)

        total = len(rec.lines)
        if total == 0:
            return f'{rec.logical_path} is empty.'
        lo = max(1, int(start_line))
        hi = min(total, int(end_line))
        if hi < lo:
            hi = min(total, lo + 80)
        if hi - lo + 1 > READ_MAX_LINES:
            hi = lo + READ_MAX_LINES - 1
        more_hint = (
            f' [more lines available: read_codeql_lib(path={json.dumps(rec.logical_path)}, '
            f'start_line={hi + 1}, end_line={min(total, hi + 120)})]'
            if hi < total
            else ''
        )
        header = f'{rec.logical_path} (lines {lo}-{hi} of {total}) | {self._header_note(rec)}{more_hint}'
        return header + '\n' + self._format_lines(rec.lines, lo, hi)

    def _compile_pattern(self, query: str) -> tuple[re.Pattern[str], bool]:
        q = query.strip()
        try:
            return re.compile(q, re.IGNORECASE), True
        except re.error:
            return re.compile(re.escape(q), re.IGNORECASE), False

    @staticmethod
    def _extract_search_tokens(query: str) -> list[str]:
        seen: set[str] = set()
        tokens: list[str] = []
        for raw in _IDENT_TOKEN_RE.findall(query):
            low = raw.lower()
            if len(low) < 2 or low in _SEARCH_STOPWORDS or low in seen:
                continue
            seen.add(low)
            tokens.append(raw)
        return tokens

    @staticmethod
    def _base_bonus(rec: QLFileRecord, wants_signature: bool) -> int:
        if not rec.is_generic_pack and not rec.is_internal:
            return 40
        if not rec.is_generic_pack and rec.is_internal:
            return 20 if wants_signature else 10
        return 35 if wants_signature else 5

    def _score_exact_hits(
        self,
        q: str,
        pf_low: str,
        wants_signature: bool,
    ) -> list[tuple[int, QLFileRecord, str, int, QLDeclaration | None]]:
        rx, _ = self._compile_pattern(q)
        q_low = q.lower()
        dotted_m = _DOTTED_MODULE_RE.match(q)
        dotted_low = dotted_m.group(1).lower() if dotted_m else ''
        scored_hits: list[tuple[int, QLFileRecord, str, int, QLDeclaration | None]] = []

        for rec in self.files:
            if pf_low and pf_low not in rec.logical_path.lower():
                continue

            base_bonus = self._base_bonus(rec, wants_signature)

            # 1. Filename / dotted import-path match
            fname_low = rec.abs_path.name.lower()
            imp_low = rec.import_path.lower()
            if (
                q_low == fname_low
                or q_low == fname_low[:-4]
                or (len(q_low) >= 4 and q_low in fname_low)
                or (dotted_low and (imp_low == dotted_low or imp_low.endswith('.' + dotted_low) or dotted_low in imp_low))
            ):
                scored_hits.append((base_bonus + 95, rec, 'filename', 1, None))

            # 2. Declaration name / signature match
            seen_decl_keys: set[tuple[int, int]] = set()
            for decl in rec.declarations:
                if rx.search(decl.name) or rx.search(decl.signature):
                    exact_bonus = 35 if decl.name.lower() == q_low else 0
                    sig_bonus = 25 if (wants_signature and decl.kind == 'signature') else 0
                    score = base_bonus + 75 + exact_bonus + sig_bonus
                    scored_hits.append((score, rec, 'declaration', decl.sig_line, decl))
                    seen_decl_keys.add((decl.start_line, decl.end_line))

            # 3. Code body match (deduplicated per enclosing declaration)
            file_body_hits = 0
            for idx, line in enumerate(rec.lines, start=1):
                if not rx.search(line):
                    continue
                stripped = line.strip()
                is_comment = stripped.startswith(('*', '//', '/*'))
                decl = self._enclosing_decl(rec, idx)
                decl_key = (decl.start_line, decl.end_line) if decl is not None else (idx, idx)
                if decl_key in seen_decl_keys:
                    continue
                seen_decl_keys.add(decl_key)
                score = base_bonus + (15 if is_comment else 50)
                scored_hits.append((score, rec, 'code', idx, decl))
                file_body_hits += 1
                if file_body_hits >= 3:
                    break

        return scored_hits

    def _score_multi_token_hits(
        self,
        tokens: list[str],
        pf_low: str,
        wants_signature: bool,
    ) -> list[tuple[int, QLFileRecord, str, int, QLDeclaration | None]]:
        """Fallback declaration-aware multi-token search for queries like 'IfStmt getThen getElse'."""
        low_tokens = [t.lower() for t in tokens]
        token_set = set(low_tokens)
        cooccur_hits: list[tuple[int, QLFileRecord, str, int, QLDeclaration | None]] = []
        exact_single_hits: list[tuple[int, QLFileRecord, str, int, QLDeclaration | None]] = []

        for rec in self.files:
            if pf_low and pf_low not in rec.logical_path.lower():
                continue
            base_bonus = self._base_bonus(rec, wants_signature)
            fname_stem = rec.abs_path.stem.lower()
            imp_low = rec.import_path.lower()

            # Precompute which tokens appear in this file's declarations/path
            file_decl_names = {d.name.lower() for d in rec.declarations}

            for decl in rec.declarations:
                dname_low = decl.name.lower()
                parent_low = decl.parent_name.lower()
                sig_low = decl.signature.lower()
                doc_low = decl.doc_summary.lower()

                matched_count = 0
                exact_name_hit = False
                exact_parent_hit = False
                name_sub_hit = False
                parent_sub_hit = False

                for tok in low_tokens:
                    if dname_low == tok:
                        matched_count += 1
                        exact_name_hit = True
                    elif parent_low and parent_low == tok:
                        matched_count += 1
                        exact_parent_hit = True
                    elif tok in dname_low:
                        matched_count += 1
                        name_sub_hit = True
                    elif parent_low and tok in parent_low:
                        matched_count += 1
                        parent_sub_hit = True
                    elif tok in sig_low:
                        matched_count += 1
                    elif tok in doc_low or tok == fname_stem or tok in imp_low:
                        matched_count += 1

                if matched_count >= 2:
                    score = (
                        base_bonus
                        + matched_count * 45
                        + (40 if exact_name_hit else (15 if name_sub_hit else 0))
                        + (35 if exact_parent_hit else (12 if parent_sub_hit else 0))
                        + (20 if (exact_name_hit and (exact_parent_hit or parent_sub_hit)) else 0)
                        + (20 if (wants_signature and decl.kind == 'signature') else 0)
                    )
                    cooccur_hits.append((score, rec, 'declaration', decl.sig_line, decl))
                elif dname_low in token_set:
                    # Single-token exact declaration match (covers queries listing multiple classes
                    # like 'class TypeFile TypePath' that live in different declarations/files).
                    child_bonus = sum(
                        15 for tok in low_tokens
                        if tok != dname_low and tok in file_decl_names
                    )
                    score = base_bonus + 55 + child_bonus + (20 if (wants_signature and decl.kind == 'signature') else 0)
                    exact_single_hits.append((score, rec, 'declaration', decl.sig_line, decl))

        if cooccur_hits:
            # Blend exact single-symbol hits only when distinct requested symbols live separately
            # (co-occurring multi-token matches always rank higher).
            return cooccur_hits + exact_single_hits
        return exact_single_hits

    def _search_single(
        self,
        query: str,
        path_filter: str = '',
        max_results: int = 5,
    ) -> str:
        q = query.strip()
        if not q:
            return 'Empty query.'
        if _FORBIDDEN_QLL_NAME_RE.search(q) or q.lower().endswith('.ql'):
            return (
                f'### Lib Search: {q}\n'
                'Official `*Query.qll` / `.ql` modules are excluded by the library boundary policy. '
                'Search standard building-block modules instead (e.g. `Guards`, `PathSanitizer`, `FlowSources`, `DataFlow`).'
            )

        q_low = q.lower()
        pf_low = (path_filter or '').strip().lower()
        wants_signature = any(tok in q_low for tok in ('sig', 'signature', 'configsig', 'guardchecks'))
        fallback_notes: list[str] = []

        def _run_with_filter(cur_pf: str) -> tuple[list[tuple[int, QLFileRecord, str, int, QLDeclaration | None]], str]:
            hits = self._score_exact_hits(q, cur_pf, wants_signature)
            if hits:
                return hits, ''
            tokens = self._extract_search_tokens(q)
            if len(tokens) == 1 and tokens[0].lower() != q_low:
                hits = self._score_exact_hits(tokens[0], cur_pf, wants_signature)
                if hits:
                    return hits, f'symbol={tokens[0]!r}'
            if len(tokens) >= 2:
                hits = self._score_multi_token_hits(tokens, cur_pf, wants_signature)
                if hits:
                    return hits, f'multi-token={tokens}'
            # Dotted module fallback on last segment (e.g. Semmle.code.java.controlflow.ControlFlowGraph -> ControlFlowGraph)
            dotted_m = _DOTTED_MODULE_RE.match(q)
            if dotted_m:
                tail = dotted_m.group(1).rsplit('.', 1)[-1]
                if tail and tail.lower() != q_low:
                    hits = self._score_exact_hits(tail, cur_pf, wants_signature)
                    if hits:
                        return hits, f'module-tail={tail!r}'
            return [], ''

        scored_hits, mode_note = _run_with_filter(pf_low)
        if mode_note:
            fallback_notes.append(mode_note)
        if not scored_hits and pf_low:
            scored_hits, mode_note2 = _run_with_filter('')
            if scored_hits:
                fallback_notes.append(f'0 hits under path_filter={path_filter!r}; expanded to all standard libraries')
                if mode_note2:
                    fallback_notes.append(mode_note2)

        if not scored_hits:
            filt_note = f' (path_filter={path_filter!r})' if pf_low else ''
            return (
                f'### Lib Search: {q}{filt_note}\n'
                'No matching declarations or code in allowed CodeQL Java standard libraries. '
                'Try a shorter symbol/API name or search_docs for conceptual documentation.'
            )

        scored_hits.sort(key=lambda item: (-item[0], item[1].logical_path, item[3]))
        limit = max(1, min(max_results, 10))
        # Prefer file diversity (at most 2 hits per file on first pass) so one large file
        # doesn't crowd out complementary examples from other modules.
        selected = []
        per_file_counts: dict[str, int] = {}
        overflow = []
        for hit in scored_hits:
            fpath = hit[1].logical_path
            if per_file_counts.get(fpath, 0) < 2:
                selected.append(hit)
                per_file_counts[fpath] = per_file_counts.get(fpath, 0) + 1
                if len(selected) >= limit:
                    break
            else:
                overflow.append(hit)
        if len(selected) < limit:
            selected.extend(overflow[:limit - len(selected)])

        note_suffix = f' [{"; ".join(fallback_notes)}]' if fallback_notes else ''
        blocks = [f'### Lib Search: {q} ({len(scored_hits)} match(es), showing top {len(selected)}){note_suffix}']
        for rank, (_score, rec, kind, line_no, decl) in enumerate(selected, start=1):
            head = f'[{rank}] {rec.logical_path} ({len(rec.lines)} lines) | {self._header_note(rec)}'
            if kind == 'filename':
                outline_preview = self.format_outline(rec, max_entries=18)
                # Drop duplicated first header line from format_outline
                outline_body = outline_preview.split('\n', 1)[1] if '\n' in outline_preview else outline_preview
                blocks.append(f'{head}\n{outline_body}')
                continue

            if decl is not None and decl.line_count <= SHORT_DECLARATION_MAX_LINES:
                parent_part = f' in `{decl.parent_name}`' if decl.parent_name else ''
                body = self._format_lines(rec.lines, decl.start_line, decl.end_line)
                blocks.append(
                    f'{head}\n'
                    f'Complete `{decl.kind} {decl.name}`{parent_part} (L{decl.start_line}-L{decl.end_line}):\n'
                    f'{body}'
                )
            elif decl is not None:
                parent_part = f' in `{decl.parent_name}`' if decl.parent_name else ''
                sig_preview = self._format_lines(rec.lines, decl.sig_line, min(decl.end_line, decl.sig_line + 3))
                ctx_lo = max(decl.start_line, line_no - 3)
                ctx_hi = min(decl.end_line, line_no + 4)
                if ctx_lo <= decl.sig_line + 4:
                    snippet = self._format_lines(rec.lines, decl.start_line, max(ctx_hi, min(decl.end_line, decl.sig_line + 6)))
                else:
                    snippet = sig_preview + '\n   ...\n' + self._format_lines(rec.lines, ctx_lo, ctx_hi)
                read_hint = (
                    f'read_codeql_lib(path={json.dumps(rec.logical_path)}, '
                    f'start_line={decl.start_line}, end_line={min(decl.end_line, decl.start_line + READ_MAX_LINES - 1)})'
                )
                blocks.append(
                    f'{head}\n'
                    f'Match L{line_no} inside `{decl.kind} {decl.name}`{parent_part} '
                    f'(L{decl.start_line}-L{decl.end_line}, {decl.line_count} lines) — '
                    f'for full body call {read_hint}:\n'
                    f'{snippet}'
                )
            else:
                ctx_lo = max(1, line_no - 3)
                ctx_hi = min(len(rec.lines), line_no + 4)
                snippet = self._format_lines(rec.lines, ctx_lo, ctx_hi)
                blocks.append(
                    f'{head}\n'
                    f'Match L{line_no} (call read_codeql_lib(path={json.dumps(rec.logical_path)}, mode="outline") for file outline):\n'
                    f'{snippet}'
                )
        return '\n\n'.join(blocks)

    def search(
        self,
        queries: str | list[str],
        path_filter: str = '',
        max_results: int = 5,
    ) -> str:
        if isinstance(queries, str):
            queries = [queries]
        if not isinstance(queries, list) or not queries or not all(
            isinstance(q, str) and q.strip() for q in queries
        ):
            return 'queries must be a non-empty string or a list of non-empty strings.'
        if len(queries) > MAX_QUERIES_PER_SEARCH:
            return f'At most {MAX_QUERIES_PER_SEARCH} search patterns may be submitted per call.'

        per_query_results = max(2, min(int(max_results), 8))
        if len(queries) > 1:
            per_query_results = min(per_query_results, 4)

        sections = [
            self._search_single(q, path_filter=path_filter, max_results=per_query_results)
            for q in queries
        ]
        combined = '\n\n'.join(sections)
        if len(combined) > SEARCH_MAX_CHARS:
            combined = (
                combined[:SEARCH_MAX_CHARS].rstrip()
                + '\n\n... [output capped; narrow with path_filter or inspect a specific file via read_codeql_lib]'
            )
        return combined


class CodeQLLibContext:
    """Run-scoped wrapper exposing ``search_codeql_lib`` and ``read_codeql_lib``."""

    def __init__(self, index: CodeQLLibIndex | None = None):
        self.index = index

    @classmethod
    def from_codeql(cls, codeql=None) -> 'CodeQLLibContext':
        roots = discover_codeql_lib_roots(codeql)
        if not roots:
            return cls(None)
        return cls(CodeQLLibIndex.get_cached(roots))

    @classmethod
    def from_roots(cls, roots: list[tuple[str, Path]]) -> 'CodeQLLibContext':
        if not roots:
            return cls(None)
        return cls(CodeQLLibIndex.get_cached(roots))

    @property
    def available(self) -> bool:
        return self.index is not None and self.index.available

    def tools(self) -> list[Any]:
        if not self.available:
            return []
        index = self.index
        assert index is not None

        @tool
        def search_codeql_lib(
            queries: str | list[str],
            path_filter: str = '',
            max_results: int = 5,
        ) -> str:
            """Search local CodeQL Java standard library `.qll` source files (fast, declaration-aware).

            Pass 1-4 symbol names, patterns, or filenames (e.g.
            ``{"queries": ["BarrierGuard<", "guardChecksSig"]}`` or
            ``{"queries": ["Guards.qll"], "path_filter": "controlflow"}``).
            Short matched declarations (<= 30 lines) are returned in full; longer
            declarations report their exact ``Lstart-Lend`` range for ``read_codeql_lib``.
            Pre-built official ``*Query.qll`` modules are excluded.
            """
            return index.search(queries, path_filter=path_filter, max_results=max_results)

        @tool
        def read_codeql_lib(
            path: str,
            start_line: int = 1,
            end_line: int = 120,
            mode: str = 'code',
        ) -> str:
            """Read a CodeQL standard library `.qll` file by exact line slice or symbol outline.

            Pass the logical path returned by ``search_codeql_lib`` (for example
            ``"java-all:semmle/code/java/security/PathSanitizer.qll"``).
            Set ``mode="outline"`` to view all module/class/predicate signatures and
            line ranges in a large file before reading specific bodies with ``mode="code"``.
            """
            return index.read_file(path, start_line=start_line, end_line=end_line, mode=mode)

        return [search_codeql_lib, read_codeql_lib]
