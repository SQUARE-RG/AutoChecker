"""Offline CodeQL Models-as-Data (.model.yml) index & JDK-compatible API lookup (0 LLM)."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import yaml

from autoql.runtime import write_json

from .seed_extractor import (
    _pick_best_jar,
    extract_source_imports,
    jdk_to_bytecode_major,
    parse_jdk_major_version,
)
from .seed_verifier import _list_java_files

DEFAULT_MAD_EXT_ROOT = Path('/root/code_check/reference/codeql/java/ql/lib/ext')
DEFAULT_MAD_CACHE_PATH = Path('/root/code_check/.cache/codeql_mad_index.json')
_MAD_SCHEMA_VERSION = 1

# Core JDK javax.* packages present in standard JDK 8..21 (excludes javax.servlet / javax.persistence / etc.)
_JDK_BUILTIN_JAVAX_PREFIXES: tuple[str, ...] = (
    'javax.crypto',
    'javax.imageio',
    'javax.management',
    'javax.naming',
    'javax.net',
    'javax.print',
    'javax.rmi',
    'javax.script',
    'javax.security',
    'javax.smartcardio',
    'javax.sound',
    'javax.sql',
    'javax.swing',
    'javax.tools',
    'javax.transaction.xa',
    'javax.xml',
)

# Common implicit java.lang / java.io / java.nio / java.util / java.net types often referenced via wildcard or java.lang
_JAVA_LANG_TYPES: frozenset[str] = frozenset({
    'Class', 'ClassLoader', 'Module', 'ProcessBuilder', 'Runtime', 'String',
    'StringBuilder', 'StringBuffer', 'System', 'Thread', 'Object', 'Throwable',
})

# Domain-specific artifact sources whose semantics are tied to a specific carrier/object
# (S1 must stay within the same carrier family, never replacing with generic HTTP inputs).
# NOTE: Do NOT list bare `IOException`/`Exception` because almost every Java I/O method declares `throws IOException`.
DOMAIN_ARTIFACT_SOURCE_HINTS: dict[str, tuple[str, ...]] = {
    'archive_entry': ('ZipEntry', 'JarEntry', 'ArchiveEntry', 'ZipArchiveEntry', 'TarArchiveEntry'),
    'credential': ('password', 'secretKey', 'privateKey', 'apiKey', 'authToken', 'accessToken'),
    'exception_info': ('printStackTrace', 'getStackTrace', 'getLocalizedMessage'),
    'temp_dir_env': ('java.io.tmpdir',),
}

# JDK standard library types introduced after JDK 8
_JDK_MIN_VERSION_TYPES: dict[tuple[str, str], int] = {
    ('java.lang', 'System$Logger'): 9,
    ('java.lang', 'ProcessHandle'): 9,
    ('java.lang', 'StackWalker'): 9,
    ('java.lang', 'Runtime$Version'): 9,
}

# Auxiliary sink kinds that should lose ties to primary vulnerability sink kinds (e.g. path-injection)
_SECONDARY_SINK_KINDS: frozenset[str] = frozenset({
    'file-content-store',
    'create-file',
    'read-file',
    'write-file',
})

# Low-priority metadata/provider lookup methods that should rank behind actual I/O or execution sinks
_LOW_PRIORITY_SINK_METHODS: frozenset[str] = frozenset({
    'canExecute', 'canRead', 'canWrite', 'exists', 'isDirectory', 'isFile', 'isHidden',
    'setExecutable', 'setLastModified', 'setReadable', 'setReadOnly', 'setWritable',
    'getFileSystem', 'getResource', 'getResourceAsStream',
})

# JDK classes that are `final` or have private constructors and therefore CANNOT be subclassed for K2
_NON_SUBCLASSABLE_JDK_TYPES: frozenset[tuple[str, str]] = frozenset({
    ('java.lang', 'String'),
    ('java.lang', 'ProcessBuilder'),
    ('java.lang', 'Runtime'),
    ('java.lang', 'System'),
    ('java.lang', 'Math'),
    ('java.nio.file', 'Files'),
    ('java.nio.file', 'Paths'),
})

# High-value I/O write/open methods prioritized for path-injection cross-library / sibling swaps
_HIGH_PRIORITY_PATH_SINK_METHODS: frozenset[str] = frozenset({
    'newOutputStream', 'newBufferedWriter', 'write', 'writeString', 'copy', 'move',
    'createFile', 'FileOutputStream', 'FileWriter', 'RandomAccessFile', 'PrintWriter',
    'PrintStream', 'open', 'writeByteArrayToFile', 'writeStringToFile', 'openOutputStream',
})

# Generic injection sink kinds where framework-bound configuration inputs act as untrusted user-input proxies
GENERIC_INJECTION_SINK_KINDS: frozenset[str] = frozenset({
    'command-injection',
    'sql-injection',
    'jndi-injection',
    'ldap-injection',
    'xpath-injection',
    'ognl-injection',
    'groovy-injection',
    'jexl-injection',
    'mvel-injection',
    'template-injection',
    'xslt-injection',
    'request-forgery',
    'url-redirection',
    'url-forward',
    'html-injection',
    'js-injection',
    'regex-use',
    'deserialization',
})

_NEW_EXPR_RE = re.compile(r'\bnew\s+([A-Za-z_][\w.]*)\s*(?:<[^>]*>)?\s*\(')
_CALL_EXPR_RE = re.compile(r'(?:([A-Za-z_][\w.]*)\s*\.\s*)?([A-Za-z_]\w*)\s*\(')
_JAVA_KEYWORDS: frozenset[str] = frozenset({
    'if', 'for', 'while', 'switch', 'catch', 'synchronized', 'return', 'throw',
    'new', 'super', 'this', 'assert', 'try', 'else', 'do', 'case',
})


def _yaml_loader():
    return getattr(yaml, 'CSafeLoader', yaml.SafeLoader)


def _normalize_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() == 'true'


def build_mad_index(ext_root: Path = DEFAULT_MAD_EXT_ROOT) -> dict[str, Any]:
    """Parse all CodeQL Java `.model.yml` files into a compact deterministic JSON index."""
    root = Path(ext_root)
    if not root.is_dir():
        return {
            'schema_version': _MAD_SCHEMA_VERSION,
            'ext_root': str(root),
            'file_count': 0,
            'source_models': [],
            'sink_models': [],
            'summary_count': 0,
            'source_kinds': {},
            'sink_kinds': {},
        }

    loader = _yaml_loader()
    yml_files = sorted(root.rglob('*.model.yml'))
    source_models: list[dict[str, Any]] = []
    sink_models: list[dict[str, Any]] = []
    summary_count = 0
    source_kinds: dict[str, int] = {}
    sink_kinds: dict[str, int] = {}

    for yml_path in yml_files:
        try:
            doc = yaml.load(yml_path.read_text(encoding='utf-8', errors='replace'), Loader=loader)
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        extensions = doc.get('extensions')
        if not isinstance(extensions, list):
            continue
        for ext in extensions:
            if not isinstance(ext, dict):
                continue
            adds_to = ext.get('addsTo')
            if not isinstance(adds_to, dict):
                continue
            extensible = str(adds_to.get('extensible') or '').strip()
            rows = ext.get('data')
            if not isinstance(rows, list):
                continue
            if extensible == 'summaryModel':
                summary_count += len(rows)
                continue
            if extensible not in ('sourceModel', 'sinkModel'):
                continue
            for row in rows:
                if not isinstance(row, list) or len(row) < 8:
                    continue
                pkg = str(row[0] or '').strip()
                typ = str(row[1] or '').strip()
                subtypes = _normalize_bool(row[2])
                method = str(row[3] or '').strip()
                sig = str(row[4] or '').strip()
                ext_field = str(row[5] or '').strip()
                slot = str(row[6] or '').strip()
                kind = str(row[7] or '').strip()
                provenance = str(row[8] or '').strip() if len(row) > 8 else ''
                if not pkg or not typ or not kind:
                    continue
                entry = {
                    'pkg': pkg,
                    'type': typ,
                    'subtypes': subtypes,
                    'method': method,
                    'sig': sig,
                    'ext': ext_field,
                    'slot': slot,
                    'kind': kind,
                    'provenance': provenance,
                }
                if extensible == 'sourceModel':
                    source_models.append(entry)
                    source_kinds[kind] = source_kinds.get(kind, 0) + 1
                else:
                    sink_models.append(entry)
                    sink_kinds[kind] = sink_kinds.get(kind, 0) + 1

    return {
        'schema_version': _MAD_SCHEMA_VERSION,
        'ext_root': str(root),
        'file_count': len(yml_files),
        'source_models': source_models,
        'sink_models': sink_models,
        'summary_count': summary_count,
        'source_kinds': dict(sorted(source_kinds.items(), key=lambda kv: (-kv[1], kv[0]))),
        'sink_kinds': dict(sorted(sink_kinds.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def load_or_build_mad_index(
    ext_root: Path = DEFAULT_MAD_EXT_ROOT,
    cache_path: Path = DEFAULT_MAD_CACHE_PATH,
) -> dict[str, Any]:
    """Load cached MaD index if valid, otherwise parse `.model.yml` files and persist cache."""
    root = Path(ext_root)
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            if (
                isinstance(cached, dict)
                and cached.get('schema_version') == _MAD_SCHEMA_VERSION
                and cached.get('ext_root') == str(root)
                and isinstance(cached.get('source_models'), list)
                and isinstance(cached.get('sink_models'), list)
            ):
                return cached
        except (OSError, json.JSONDecodeError):
            pass

    built = build_mad_index(root)
    if built['file_count'] > 0:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(cache_path, built)
    return built


def is_jdk_builtin_package(pkg: str, target_jdk_major: int | None = None) -> bool:
    """Return True if `pkg` is part of the target JDK standard library (no external jar needed)."""
    if not pkg:
        return False
    if pkg == 'java' or pkg.startswith('java.'):
        if pkg.startswith('java.net.http') and target_jdk_major is not None and target_jdk_major < 11:
            return False
        return True
    for pfx in _JDK_BUILTIN_JAVAX_PREFIXES:
        if pkg == pfx or pkg.startswith(pfx + '.'):
            return True
    return False


def _type_availability(
    pkg: str,
    typ: str,
    *,
    target_jdk_major: int | None,
    jar_index: dict[str, list[str]] | None,
    jar_majors: dict[str, int] | None,
    preferred_tokens: set[str] | None = None,
) -> tuple[bool, str, str | None]:
    """Check whether `(pkg, typ)` is compilable under `target_jdk_major`.

    Returns `(available, origin_kind, jar_path_or_none)` where `origin_kind` is `'jdk'`, `'jar'`, or `'missing'`.
    """
    if is_jdk_builtin_package(pkg, target_jdk_major):
        min_jdk = _JDK_MIN_VERSION_TYPES.get((pkg, typ))
        if min_jdk is not None and target_jdk_major is not None and target_jdk_major < min_jdk:
            return False, 'missing', None
        return True, 'jdk', None
    if not jar_index:
        return False, 'missing', None

    max_bc = jdk_to_bytecode_major(target_jdk_major)
    # Handle nested MaD names like `Outer$Inner` or `Outer`
    qname = f'{pkg}.{typ}'
    candidates = [qname]
    if '$' in typ:
        candidates.append(f'{pkg}.{typ.split("$", 1)[0]}')
    for cand in candidates:
        jars = jar_index.get(cand)
        if not jars:
            continue
        chosen = _pick_best_jar(
            jars,
            preferred_tokens or set(),
            qname=cand,
            jar_majors=jar_majors,
            max_bytecode_major=max_bc,
        )
        if chosen is not None:
            return True, 'jar', chosen
    return False, 'missing', None


def extract_java_api_references(src_root: Path | str) -> dict[str, Any]:
    """Deterministically extract imported types, constructor calls, and method calls from a Java source tree."""
    root = Path(src_root)
    exact_types, wildcard_pkgs, local_types = extract_source_imports(root)
    all_text = '\n'.join(
        p.read_text(encoding='utf-8', errors='replace')
        for p in _list_java_files(root)
    )

    # Also capture java.* imports directly (extract_source_imports intentionally skips java.*)
    java_exact_types: set[str] = set()
    java_wildcard_pkgs: set[str] = set()
    for is_static, target in re.findall(
        r'^\s*import\s+(static\s+)?([A-Za-z_][\w.]*(?:\.\*)?)\s*;',
        all_text,
        re.MULTILINE,
    ):
        if not (target.startswith('java.') or target == 'java'):
            continue
        if target.endswith('.*'):
            base = target[:-2]
            if is_static:
                java_exact_types.add(base)
            else:
                java_wildcard_pkgs.add(base)
        elif is_static and '.' in target:
            java_exact_types.add(target.rsplit('.', 1)[0])
        else:
            java_exact_types.add(target)

    all_exact = sorted(set(exact_types) | java_exact_types)
    all_wildcards = sorted(set(wildcard_pkgs) | java_wildcard_pkgs)

    simple_to_pkgs: dict[str, set[str]] = {}
    for fq in all_exact:
        if '.' in fq:
            pkg, cls = fq.rsplit('.', 1)
            simple_to_pkgs.setdefault(cls, set()).add(pkg)
    for t in _JAVA_LANG_TYPES:
        simple_to_pkgs.setdefault(t, set()).add('java.lang')

    constructors = sorted({
        m.split('.')[-1]
        for m in _NEW_EXPR_RE.findall(all_text)
        if m and m.split('.')[-1][:1].isupper()
    })

    method_names: set[str] = set()
    qualified_calls: set[tuple[str, str]] = set()
    for qual, meth in _CALL_EXPR_RE.findall(all_text):
        if meth in _JAVA_KEYWORDS:
            continue
        method_names.add(meth)
        if qual:
            tail = qual.split('.')[-1]
            if tail and tail[:1].isupper():
                qualified_calls.add((tail, meth))

    # Detect domain-specific artifact source hints in source text
    domain_hints: list[str] = []
    for tag, markers in DOMAIN_ARTIFACT_SOURCE_HINTS.items():
        if any(re.search(rf'\b{re.escape(mk)}\b', all_text) or ('.' in mk and mk in all_text) for mk in markers):
            domain_hints.append(tag)

    # Capture referenced UpperCamelCase type identifiers (e.g. parameter/field types under wildcard imports)
    referenced_types = sorted(set(re.findall(r'\b([A-Z][A-Za-z0-9_]*)\b', all_text)))

    return {
        'exact_types': all_exact,
        'wildcard_pkgs': all_wildcards,
        'local_types': sorted(local_types),
        'simple_to_pkgs': {k: sorted(v) for k, v in simple_to_pkgs.items()},
        'constructors': constructors,
        'method_names': sorted(method_names),
        'qualified_calls': sorted(qualified_calls),
        'referenced_types': referenced_types,
        'domain_source_hints': domain_hints,
        'all_text_length': len(all_text),
    }


def lookup_mad_kind(
    api_refs: dict[str, Any],
    mad_index: dict[str, Any],
) -> dict[str, Any]:
    """Reverse-lookup MaD `sourceModel` / `sinkModel` kinds from extracted Java API references."""
    exact_set = set(api_refs.get('exact_types') or [])
    wildcard_set = set(api_refs.get('wildcard_pkgs') or []) | {'java.lang'}
    constructors = set(api_refs.get('constructors') or [])
    method_names = set(api_refs.get('method_names') or [])
    qualified_calls = {(q, m) for q, m in (api_refs.get('qualified_calls') or [])}
    simple_to_pkgs = api_refs.get('simple_to_pkgs') or {}
    referenced_types = set(api_refs.get('referenced_types') or [])

    def _type_in_scope(pkg: str, typ: str) -> bool:
        base_type = typ.split('$', 1)[0]
        if f'{pkg}.{base_type}' in exact_set or f'{pkg}.{typ}' in exact_set:
            return True
        if pkg in wildcard_set:
            if base_type in constructors or any(q == base_type for q, _ in qualified_calls):
                return True
            if pkg != 'java.lang' and (base_type in simple_to_pkgs or base_type in referenced_types):
                return True
        return False

    def _match_table(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        matches: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, str, str]] = set()
        for row in rows:
            pkg = row['pkg']
            typ = row['type']
            meth = row['method']
            base_type = typ.split('$', 1)[0]
            if not _type_in_scope(pkg, typ):
                continue
            is_ctor = (meth == base_type or meth == typ)
            if is_ctor:
                if base_type not in constructors:
                    continue
            else:
                if meth and meth not in method_names:
                    continue
            # Avoid noisy generic String.matches/split/replaceFirst/replaceAll regex-use hits
            # unless regex/Pattern is explicitly imported
            if row['kind'].startswith('regex-use') and pkg == 'java.lang' and typ == 'String':
                if 'java.util.regex.Pattern' not in exact_set and 'java.util.regex' not in wildcard_set:
                    continue
            key = (pkg, typ, meth, row['sig'], row['kind'])
            if key in seen:
                continue
            seen.add(key)
            matches.append(row)
        return matches

    src_matches = _match_table(mad_index.get('source_models') or [])
    sink_matches = _match_table(mad_index.get('sink_models') or [])

    def _rank_kinds(matches: list[dict[str, Any]], *, is_sink: bool = False) -> list[dict[str, Any]]:
        distinct_methods: dict[str, set[tuple[str, str, str]]] = {}
        high_signal_methods: dict[str, set[tuple[str, str, str]]] = {}
        examples: dict[str, list[str]] = {}
        # Order high-signal methods first so examples showcase real sinks/sources rather than metadata checks
        ordered_matches = (
            sorted(matches, key=lambda m: (1 if m['method'] in _LOW_PRIORITY_SINK_METHODS else 0, m['pkg'], m['type'], m['method']))
            if is_sink
            else matches
        )
        for m in ordered_matches:
            k = m['kind']
            mtuple = (m['pkg'], m['type'], m['method'])
            distinct_methods.setdefault(k, set()).add(mtuple)
            if not is_sink or m['method'] not in _LOW_PRIORITY_SINK_METHODS:
                high_signal_methods.setdefault(k, set()).add(mtuple)
            sig_label = f"{m['pkg']}.{m['type']}#{m['method']}{m['sig']} [{m['slot']}]"
            bucket = examples.setdefault(k, [])
            if len(bucket) < 5 and sig_label not in bucket:
                bucket.append(sig_label)
        return [
            {
                'kind': k,
                'match_count': len(ms),
                'high_signal_match_count': len(high_signal_methods.get(k, ())),
                'matched_apis': examples[k],
            }
            for k, ms in sorted(
                distinct_methods.items(),
                key=lambda kv: (
                    1 if (is_sink and kv[0] in _SECONDARY_SINK_KINDS) else 0,
                    0 if len(high_signal_methods.get(kv[0], ())) > 0 else 1,
                    -len(high_signal_methods.get(kv[0], ())),
                    -len(kv[1]),
                    kv[0],
                ),
            )
        ]

    ranked_src = _rank_kinds(src_matches, is_sink=False)
    ranked_sink = _rank_kinds(sink_matches, is_sink=True)

    return {
        'detected_source_kind': ranked_src[0]['kind'] if ranked_src else None,
        'detected_sink_kind': ranked_sink[0]['kind'] if ranked_sink else None,
        'source_kind_candidates': ranked_src,
        'sink_kind_candidates': ranked_sink,
        'source_matches': src_matches[:20],
        'sink_matches': sink_matches[:30],
    }


def find_compatible_mad_candidates(
    extensible: str,
    kind: str,
    *,
    mad_index: dict[str, Any],
    target_jdk_major: int | None = None,
    jar_index: dict[str, list[str]] | None = None,
    jar_majors: dict[str, int] | None = None,
    preferred_tokens: set[str] | None = None,
    mode: str = 'cross_library',
    orig_pkg: str = '',
    orig_type: str = '',
    orig_method: str = '',
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Return JDK/local-jar compilable MaD API candidates for a given kind and variation mode.

    Modes:
    - `sibling_overload`: same (orig_pkg, orig_type), same kind, different method/sig/slot (K1)
    - `subtype_capable`: `subtypes == True`, same kind (K2)
    - `cross_library`: different package (or different type), same kind, JDK-first then compatible .m2 jars (K3 / S1)
    """
    rows = (
        mad_index.get('source_models')
        if extensible == 'sourceModel'
        else mad_index.get('sink_models')
    ) or []

    candidates: list[dict[str, Any]] = []
    seen_api: set[tuple[str, str, str, str, str]] = set()
    # Cap per-class results in cross_library mode so one huge class doesn't crowd out other libraries
    per_type_counts: dict[tuple[str, str], int] = {}

    for row in rows:
        if row['kind'] != kind:
            continue
        pkg, typ, meth, sig, slot = row['pkg'], row['type'], row['method'], row['sig'], row['slot']
        # Skip obscure Kotlin / internal / Android classes when compiling standard Java backend variants
        if pkg.startswith(('android.', 'androidx.', 'kotlin.', 'kotlinx.')):
            continue

        if mode == 'sibling_overload':
            if orig_pkg and pkg != orig_pkg:
                continue
            if orig_type and typ != orig_type:
                continue
            if orig_method and meth == orig_method and not sig:
                continue
        elif mode == 'subtype_capable':
            if not row.get('subtypes') or (pkg, typ) in _NON_SUBCLASSABLE_JDK_TYPES:
                continue
        elif mode == 'cross_library':
            if orig_pkg and orig_type and pkg == orig_pkg and typ == orig_type:
                continue
        else:
            raise ValueError(f'Unsupported MaD lookup mode: {mode}')

        key = (pkg, typ, meth, sig, slot)
        if key in seen_api:
            continue

        avail, origin, jar_path = _type_availability(
            pkg,
            typ,
            target_jdk_major=target_jdk_major,
            jar_index=jar_index,
            jar_majors=jar_majors,
            preferred_tokens=preferred_tokens,
        )
        if not avail:
            continue

        seen_api.add(key)
        candidates.append({
            'pkg': pkg,
            'type': typ,
            'subtypes': bool(row.get('subtypes')),
            'method': meth,
            'sig': sig,
            'slot': slot,
            'kind': kind,
            'provenance': str(row.get('provenance') or ''),
            'origin': origin,  # 'jdk' | 'jar'
            'jar': Path(jar_path).name if jar_path else None,
            'diff_package': bool(orig_pkg and pkg != orig_pkg),
        })

    # Sort: JDK built-ins first, then different package (for cross_library), then high-value write/open sinks
    # over low-priority metadata predicates, then manual provenance, then shorter clean class names.
    def _method_priority(c: dict[str, Any]) -> int:
        m = c['method']
        if m in _LOW_PRIORITY_SINK_METHODS:
            return 2
        if kind == 'path-injection' and m in _HIGH_PRIORITY_PATH_SINK_METHODS:
            return 0
        return 1

    candidates.sort(
        key=lambda c: (
            0 if c['origin'] == 'jdk' else 1,
            0 if (mode == 'cross_library' and c['diff_package']) else 1,
            _method_priority(c),
            0 if c.get('provenance') == 'manual' else 1,
            len(c['pkg']),
            c['pkg'],
            c['type'],
            c['method'],
            c['sig'],
        )
    )

    # Apply per-type diversity cap in cross_library mode
    if mode == 'cross_library':
        diversified: list[dict[str, Any]] = []
        for c in candidates:
            tk = (c['pkg'], c['type'])
            if per_type_counts.get(tk, 0) >= 2:
                continue
            per_type_counts[tk] = per_type_counts.get(tk, 0) + 1
            diversified.append(c)
            if len(diversified) >= limit:
                break
        return diversified

    return candidates[:limit]


def build_mad_hints_for_seed(
    *,
    seed_buggy_src: Path | str,
    seed_env: dict[str, Any] | None = None,
    mad_index: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One-shot deterministic MaD reverse lookup + JDK-compatible candidate recommendations for a seed."""
    index = mad_index if mad_index is not None else load_or_build_mad_index()
    api_refs = extract_java_api_references(seed_buggy_src)
    lookup = lookup_mad_kind(api_refs, index)

    buggy_rt = ((seed_env or {}).get('sides') or {}).get('buggy') or {}
    target_jdk = parse_jdk_major_version(buggy_rt.get('jdk_major') or buggy_rt.get('jdk'))
    jar_index = (seed_env or {}).get('jar_index') or {}
    jar_majors = (seed_env or {}).get('jar_majors') or {}
    preferred_tokens = (seed_env or {}).get('preferred_tokens') or set()

    sink_kind = lookup['detected_sink_kind']
    source_kind = lookup['detected_source_kind']
    ranked_sink_cands = lookup.get('sink_kind_candidates') or []
    # Expose up to top-3 primary (or matched) sink kinds so StrategyPlanner can pick the true vulnerability
    # sink kind instead of being locked to a single static guess when multiple APIs appear in the seed.
    top_sink_kinds: list[str] = []
    has_primary_sink = any(
        entry.get('kind') and entry.get('kind') not in _SECONDARY_SINK_KINDS
        for entry in ranked_sink_cands
    )
    for entry in ranked_sink_cands:
        k = entry.get('kind')
        if not k or k in top_sink_kinds:
            continue
        if len(top_sink_kinds) >= 3:
            break
        # Include secondary kinds only if we haven't found any primary kind yet
        if k in _SECONDARY_SINK_KINDS and has_primary_sink:
            continue
        top_sink_kinds.append(k)
    if sink_kind and sink_kind not in top_sink_kinds:
        top_sink_kinds.insert(0, sink_kind)
        top_sink_kinds = top_sink_kinds[:3]

    raw_domain_hints = list(api_refs.get('domain_source_hints') or [])
    # `credential` (password/apiKey) is a domain-specific source ONLY for sensitive-data exposure/logging,
    # NOT when flowing into a generic injection sink (e.g., command-injection, sql-injection, SSRF).
    has_generic_injection_sink = any(k in GENERIC_INJECTION_SINK_KINDS for k in top_sink_kinds)
    if has_generic_injection_sink:
        domain_hints = [h for h in raw_domain_hints if h != 'credential']
    else:
        domain_hints = raw_domain_hints

    def _primary_sink_for_kind(k_name: str) -> dict[str, Any] | None:
        same_kind = [m for m in (lookup.get('sink_matches') or []) if m.get('kind') == k_name]
        if not same_kind:
            return None
        ranked = sorted(
            same_kind,
            key=lambda m: (
                1 if m.get('method') in _LOW_PRIORITY_SINK_METHODS else 0,
                0 if (k_name == 'path-injection' and m.get('method') in _HIGH_PRIORITY_PATH_SINK_METHODS) else 1,
                m.get('pkg', ''),
                m.get('type', ''),
                m.get('method', ''),
            ),
        )
        return ranked[0]

    def _build_sink_candidates_for_kind(
        k_name: str,
        *,
        k1_limit: int = 8,
        k2_limit: int = 6,
        k3_limit: int = 10,
    ) -> dict[str, list[dict[str, Any]]]:
        primary = _primary_sink_for_kind(k_name)
        o_pkg = primary['pkg'] if primary else ''
        o_type = primary['type'] if primary else ''
        o_meth = primary['method'] if primary else ''
        k1_cands: list[dict[str, Any]] = []
        if o_pkg and o_type:
            k1_cands = find_compatible_mad_candidates(
                'sinkModel',
                k_name,
                mad_index=index,
                target_jdk_major=target_jdk,
                jar_index=jar_index,
                jar_majors=jar_majors,
                preferred_tokens=preferred_tokens,
                mode='sibling_overload',
                orig_pkg=o_pkg,
                orig_type=o_type,
                orig_method=o_meth,
                limit=k1_limit,
            )
        k2_cands = find_compatible_mad_candidates(
            'sinkModel',
            k_name,
            mad_index=index,
            target_jdk_major=target_jdk,
            jar_index=jar_index,
            jar_majors=jar_majors,
            preferred_tokens=preferred_tokens,
            mode='subtype_capable',
            orig_pkg=o_pkg,
            orig_type=o_type,
            limit=k2_limit,
        )
        k3_cands = find_compatible_mad_candidates(
            'sinkModel',
            k_name,
            mad_index=index,
            target_jdk_major=target_jdk,
            jar_index=jar_index,
            jar_majors=jar_majors,
            preferred_tokens=preferred_tokens,
            mode='cross_library',
            orig_pkg=o_pkg,
            orig_type=o_type,
            limit=k3_limit,
        )
        return {'K1': k1_cands, 'K2': k2_cands, 'K3': k3_cands}

    first_src = (lookup.get('source_matches') or [None])[0]
    orig_src_pkg = first_src['pkg'] if first_src else ''
    orig_src_type = first_src['type'] if first_src else ''

    # Source semantics dichotomy: domain-specific artifact source vs generic user-input proxy
    is_domain_artifact_source = bool(domain_hints)
    allow_generic_source_swap = (
        not is_domain_artifact_source
        and (
            source_kind in ('remote', 'environment', 'file')
            or has_generic_injection_sink
        )
    )

    s1_candidates: list[dict[str, Any]] = []
    if allow_generic_source_swap:
        src_lookup_kind = source_kind or 'remote'
        s1_candidates = find_compatible_mad_candidates(
            'sourceModel',
            src_lookup_kind,
            mad_index=index,
            target_jdk_major=target_jdk,
            jar_index=jar_index,
            jar_majors=jar_majors,
            preferred_tokens=preferred_tokens,
            mode='cross_library',
            orig_pkg=orig_src_pkg,
            orig_type=orig_src_type,
            limit=8,
        )

    compatible_by_sink_kind: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for idx_k, k_name in enumerate(top_sink_kinds):
        if idx_k == 0:
            compatible_by_sink_kind[k_name] = _build_sink_candidates_for_kind(
                k_name, k1_limit=8, k2_limit=6, k3_limit=10,
            )
        else:
            compatible_by_sink_kind[k_name] = _build_sink_candidates_for_kind(
                k_name, k1_limit=5, k2_limit=4, k3_limit=6,
            )

    primary_sink_bucket = compatible_by_sink_kind.get(sink_kind) if sink_kind else None
    k1_candidates = (primary_sink_bucket or {}).get('K1') or []
    k2_candidates = (primary_sink_bucket or {}).get('K2') or []
    k3_candidates = (primary_sink_bucket or {}).get('K3') or []

    # Collect representative matched sink APIs across top detected sink kinds (prioritizing high-signal APIs)
    matched_sink_apis: list[str] = []
    seen_sink_labels: set[str] = set()
    for entry in ranked_sink_cands[:3]:
        for lbl in entry.get('matched_apis') or []:
            full_lbl = f"{lbl} ({entry['kind']})"
            if full_lbl not in seen_sink_labels and len(matched_sink_apis) < 10:
                seen_sink_labels.add(full_lbl)
                matched_sink_apis.append(full_lbl)

    return {
        'target_jdk_major': target_jdk,
        'detected_source_kind': source_kind,
        'detected_sink_kind': sink_kind,
        'detected_sink_kinds': top_sink_kinds,
        'domain_source_hints': domain_hints,
        'source_semantics_class': (
            'domain_artifact_source' if is_domain_artifact_source else (
                'generic_user_input_proxy' if allow_generic_source_swap else 'unknown'
            )
        ),
        'allow_generic_source_swap': allow_generic_source_swap,
        'matched_source_apis': [
            f"{m['pkg']}.{m['type']}#{m['method']}{m['sig']} [{m['slot']}] ({m['kind']})"
            for m in (lookup.get('source_matches') or [])[:6]
        ],
        'matched_sink_apis': matched_sink_apis,
        'compatible_candidates': {
            'S1': s1_candidates,
            'K1': k1_candidates,
            'K2': k2_candidates,
            'K3': k3_candidates,
        },
        'compatible_candidates_by_sink_kind': compatible_by_sink_kind,
    }


__all__ = [
    'DEFAULT_MAD_CACHE_PATH',
    'DEFAULT_MAD_EXT_ROOT',
    'DOMAIN_ARTIFACT_SOURCE_HINTS',
    'GENERIC_INJECTION_SINK_KINDS',
    'build_mad_hints_for_seed',
    'build_mad_index',
    'extract_java_api_references',
    'find_compatible_mad_candidates',
    'is_jdk_builtin_package',
    'load_or_build_mad_index',
    'lookup_mad_kind',
]
