"""Lightweight isolated JDK & on-demand CLASSPATH resolution for SeedAgent (0 CodeQL, 0 LLM)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import struct
from typing import Any
import zipfile

from autoql.runtime import write_json, write_text

SDKMAN_JAVA_DIR = Path('/root/.sdkman/candidates/java')
DEFAULT_CACHE_PATH = Path('/root/code_check/.cache/m2_jar_index.json')

_IMPORT_RE = re.compile(r'^\s*import\s+(static\s+)?([A-Za-z_][\w.]*(?:\.\*)?)\s*;', re.MULTILINE)
_PACKAGE_RE = re.compile(r'^\s*package\s+([A-Za-z_][\w.]*)\s*;', re.MULTILINE)
_JAVAC_MISSING_PKG_RE = re.compile(r'package\s+([A-Za-z_][\w.]*)\s+does not exist')
_JAVAC_CANNOT_ACCESS_RE = re.compile(r'cannot access\s+([A-Za-z_][\w.]*)')
_JAVAC_CLASS_FILE_NOT_FOUND_RE = re.compile(r'class file for\s+([A-Za-z_][\w.]*)\s+not found')
_JAVAC_SYMBOL_CLASS_RE = re.compile(r'symbol:\s+class\s+([A-Za-z_]\w*)')


def resolve_javac_for_jdk(jdk_major: str | int | None) -> tuple[str, str]:
    """Resolve javac binary matching the CVE's build JDK (falling back to PATH javac)."""
    if jdk_major is not None and SDKMAN_JAVA_DIR.is_dir():
        prefix = f'{str(jdk_major).strip()}.'
        candidates = sorted(
            p for p in SDKMAN_JAVA_DIR.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name.startswith(prefix) and (p / 'bin' / 'javac').is_file()
        )
        if candidates:
            return str(candidates[0] / 'bin' / 'javac'), candidates[0].name
    fallback = shutil.which('javac') or 'javac'
    return fallback, 'default'


def _load_build_report(cve_dir: Path) -> dict[str, Any]:
    report_path = cve_dir / 'build-report.json'
    if not report_path.is_file():
        return {}
    try:
        data = json.loads(report_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(data, list):
        return data[0] if data and isinstance(data[0], dict) else {}
    return data if isinstance(data, dict) else {}


def _discover_worktree_bytecode(worktree: Path | None) -> tuple[list[Path], list[Path]]:
    """Find compiled class directories and jars strictly inside one side's worktree."""
    if worktree is None or not worktree.is_dir():
        return [], []
    class_roots: set[Path] = set()
    jars: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(worktree):
        cur = Path(dirpath)
        dirnames[:] = [d for d in dirnames if d not in ('.git', 'test-classes', 'node_modules')]
        if cur.name == 'classes' and cur.parent.name in ('target', 'build', 'output', 'WEB-INF'):
            added_sub = False
            for sub in (cur / 'main', cur / 'java' / 'main', cur / 'thrifty'):
                if sub.is_dir():
                    class_roots.add(sub)
                    added_sub = True
            if not added_sub or any(f.endswith('.class') for f in filenames):
                class_roots.add(cur)
            dirnames[:] = []
            continue
        for fname in filenames:
            if fname.endswith('.jar') and not fname.endswith(('-sources.jar', '-javadoc.jar', '-tests.jar')):
                jars.add(cur / fname)
    return sorted(class_roots), sorted(jars)


def _class_exists_in_roots(qualified_name: str, class_roots: list[Path]) -> str | None:
    rel = qualified_name.replace('.', '/') + '.class'
    for root in class_roots:
        if (root / rel).is_file():
            return str(root)
    return None


def _package_exists_in_roots(pkg_name: str, class_roots: list[Path]) -> str | None:
    rel = pkg_name.replace('.', '/')
    for root in class_roots:
        p = root / rel
        if p.is_dir():
            return str(root)
    return None


def parse_jdk_major_version(jdk_spec: str | int | None) -> int | None:
    """Parse a Java major version (e.g. 8, '1.8', '17.0.10-tem') into an integer major version."""
    if jdk_spec is None:
        return None
    if isinstance(jdk_spec, int):
        return jdk_spec if jdk_spec > 0 else None
    text = str(jdk_spec).strip()
    if not text or text.lower() == 'default':
        return None
    m = re.match(r'^1\.(\d+)', text)
    if m:
        return int(m.group(1))
    m = re.match(r'^(\d+)', text)
    if m:
        return int(m.group(1))
    return None


def jdk_to_bytecode_major(jdk_spec: str | int | None) -> int | None:
    """Convert Java major version (e.g. 8, 11, 17, 21) to classfile major version (52, 55, 61, 65)."""
    major = parse_jdk_major_version(jdk_spec)
    if major is None:
        return None
    return major + 44


def _probe_jar_bytecode_major(zf: zipfile.ZipFile, *, max_samples: int = 16) -> int | None:
    """Read classfile major version (bytes 6..7) from up to `max_samples` .class entries in a jar."""
    max_major: int | None = None
    sampled = 0
    for name in zf.namelist():
        if (
            not name.endswith('.class')
            or name.endswith('module-info.class')
            or name.endswith('package-info.class')
            or name.startswith('META-INF/versions/')
        ):
            continue
        try:
            with zf.open(name, 'r') as fh:
                header = fh.read(8)
            if len(header) == 8 and header[:4] == b'\xca\xfe\xba\xbe':
                _, major = struct.unpack('>HH', header[4:8])
                if max_major is None or major > max_major:
                    max_major = major
                sampled += 1
                if sampled >= max_samples:
                    break
        except (OSError, zipfile.BadZipFile, RuntimeError):
            continue
    return max_major


def _index_jar_classes_with_majors(jar_paths: list[Path]) -> tuple[dict[str, list[str]], dict[str, int]]:
    index: dict[str, list[str]] = {}
    jar_majors: dict[str, int] = {}
    for jar in jar_paths:
        jar_str = str(jar)
        try:
            with zipfile.ZipFile(jar, 'r') as zf:
                major = _probe_jar_bytecode_major(zf)
                if major is not None:
                    jar_majors[jar_str] = major
                for name in zf.namelist():
                    if not name.endswith('.class') or name.endswith('module-info.class') or name.endswith('package-info.class'):
                        continue
                    qname = name[:-6].replace('/', '.')
                    index.setdefault(qname, []).append(jar_str)
                    if '$' in qname:
                        outer = qname.split('$', 1)[0]
                        if jar_str not in index.get(outer, []):
                            index.setdefault(outer, []).append(jar_str)
        except (OSError, zipfile.BadZipFile):
            continue
    return index, jar_majors


def _index_jar_classes(jar_paths: list[Path]) -> dict[str, list[str]]:
    index, _ = _index_jar_classes_with_majors(jar_paths)
    return index


def load_or_build_jar_index_with_versions(
    cache_path: Path = DEFAULT_CACHE_PATH,
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """Build or load cached mapping of qualified class names -> jars and jar -> bytecode major version."""
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and isinstance(data.get('classes'), dict):
                classes = data['classes']
                jar_majors = data.get('jar_majors')
                if isinstance(jar_majors, dict) and jar_majors:
                    return classes, {str(k): int(v) for k, v in jar_majors.items()}
                # Upgrade existing v1 cache in-place with bytecode major versions (fast, ~0.5s).
                unique_jars = sorted({j for js in classes.values() for j in js})
                upgraded_majors: dict[str, int] = {}
                for j in unique_jars:
                    jp = Path(j)
                    if not jp.is_file():
                        continue
                    try:
                        with zipfile.ZipFile(jp, 'r') as zf:
                            major = _probe_jar_bytecode_major(zf)
                        if major is not None:
                            upgraded_majors[j] = major
                    except (OSError, zipfile.BadZipFile):
                        continue
                data['jar_majors'] = upgraded_majors
                write_json(cache_path, data)
                return classes, upgraded_majors
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    scan_roots = [
        Path('/root/.m2/repository'),
        Path('/root/.gradle/caches'),
        Path('/root/tomcat-build-libs'),
    ]
    jars: list[Path] = []
    for root in scan_roots:
        if not root.is_dir():
            continue
        for p in root.rglob('*.jar'):
            name = p.name
            if name.endswith(('-sources.jar', '-javadoc.jar', '-tests.jar', '-test-sources.jar')):
                continue
            jars.append(p)
    jars.sort()
    classes, jar_majors = _index_jar_classes_with_majors(jars)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(
        cache_path,
        {
            'jar_count': len(jars),
            'class_count': len(classes),
            'jar_majors': jar_majors,
            'classes': classes,
        },
    )
    return classes, jar_majors


def load_or_build_jar_index(cache_path: Path = DEFAULT_CACHE_PATH) -> dict[str, list[str]]:
    """Build or load cached mapping from qualified Java class names to local .jar files."""
    classes, _ = load_or_build_jar_index_with_versions(cache_path)
    return classes


def _build_package_index(class_index: dict[str, list[str]]) -> dict[str, list[str]]:
    """Build mapping from Java package name -> deduplicated list of jars containing classes in that package."""
    pkg_map: dict[str, set[str]] = {}
    for qname, jars in class_index.items():
        if '.' not in qname:
            continue
        pkg = qname.rsplit('.', 1)[0]
        bucket = pkg_map.setdefault(pkg, set())
        bucket.update(jars)
    return {pkg: sorted(js) for pkg, js in pkg_map.items()}


def filter_compatible_jars(
    jars: list[str],
    *,
    jar_majors: dict[str, int] | None = None,
    max_bytecode_major: int | None = None,
) -> list[str]:
    """Filter jar candidates to those whose bytecode major version is <= max_bytecode_major."""
    if max_bytecode_major is None or not jar_majors:
        return list(jars)
    return [
        j for j in jars
        if jar_majors.get(j) is None or int(jar_majors[j]) <= max_bytecode_major
    ]


def _pick_best_jar(
    jars: list[str],
    preferred_tokens: set[str],
    *,
    qname: str | None = None,
    jar_majors: dict[str, int] | None = None,
    max_bytecode_major: int | None = None,
) -> str | None:
    """Choose the cleanest, JDK-compatible jar providing `qname` (avoiding unrelated fat bundles)."""
    compat = filter_compatible_jars(
        jars, jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
    )
    if not compat:
        return None
    pkg_parts: list[str] = []
    if qname:
        pkg = qname.rsplit('.', 1)[0] if '.' in qname and qname.rsplit('.', 1)[1][:1].isupper() else qname
        pkg_parts = [p.lower() for p in pkg.split('.') if p and p not in ('org', 'com', 'io', 'net', 'java', 'javax', 'apache')]

    def score(j: str) -> tuple[int, int, int, int, int, str]:
        low = j.lower()
        name = Path(j).name.lower()
        path_tokens = set(re.findall(r'[a-z0-9]+', low))

        # 1. Package-to-artifact/groupId affinity (strongest signal: e.g. org.slf4j -> slf4j-api,
        #    org.apache.commons.logging -> commons-logging, io.undertow -> undertow-core)
        pkg_match = 0
        if pkg_parts:
            matched_parts = sum(1 for tok in pkg_parts if tok in path_tokens or tok in name)
            pkg_match = matched_parts * 4
            # Extra bonus if jar filename itself starts with or contains joined pkg tokens (e.g. commons-logging, slf4j-api)
            joined_dash = '-'.join(pkg_parts[:2])
            if joined_dash and joined_dash in name:
                pkg_match += 6
            elif pkg_parts[-1] in name:
                pkg_match += 3
            if f'{pkg_parts[0]}-api' in name or (len(pkg_parts) > 1 and f'{pkg_parts[-1]}-api' in name):
                pkg_match += 3

        # 2. Penalize unrelated fat/uber/tooling bundles
        fat_penalty = 0
        for bad in ('shaded', 'uber', 'fat', 'all', 'bundle', 'bnd', 'elytron', 'snapshot', 'alpha', 'beta', 'rc', 'test'):
            if bad in path_tokens or bad in name:
                fat_penalty -= 3
        # Non-tomcat classes should prefer .m2 over /root/tomcat-build-libs
        is_m2 = 1 if '/.m2/repository/' in low else 0
        if '/tomcat-build-libs/' in low and 'tomcat' not in (qname or '').lower() and 'catalina' not in (qname or '').lower():
            fat_penalty -= 4

        # 3. Project token preference (e.g. camel / tomcat / beanutils)
        pref = sum(1 for tok in preferred_tokens if tok in low)

        # 4. Prefer shorter artifact names (clean API jars over bloated extensions)
        shortness = -len(name)
        return (pkg_match, fat_penalty, is_m2, pref, shortness, j)

    return max(compat, key=score)


def extract_source_imports(src_root: Path) -> tuple[list[str], list[str], set[str]]:
    """Parse exact external types, wildcard packages, and local defined types from Java sources."""
    exact_types: set[str] = set()
    wildcard_pkgs: set[str] = set()
    local_types: set[str] = set()

    if not src_root.is_dir():
        return [], [], local_types

    for path in sorted(src_root.rglob('*.java')):
        text = path.read_text(encoding='utf-8', errors='replace')
        pkg_m = _PACKAGE_RE.search(text)
        pkg = pkg_m.group(1) if pkg_m else ''
        cls = path.stem
        local_types.add(f'{pkg}.{cls}' if pkg else cls)

        for is_static, target in _IMPORT_RE.findall(text):
            if target.startswith('java.') or target == 'java':
                continue
            if target.endswith('.*'):
                base = target[:-2]
                if is_static:
                    # import static a.b.ClassName.* -> class is a.b.ClassName
                    exact_types.add(base)
                else:
                    wildcard_pkgs.add(base)
            elif is_static:
                # import static a.b.ClassName.MEMBER -> class is a.b.ClassName
                if '.' in target:
                    exact_types.add(target.rsplit('.', 1)[0])
            else:
                exact_types.add(target)

    exact_types -= local_types
    return sorted(exact_types), sorted(wildcard_pkgs), local_types


def parse_javac_missing_refs(stderr: str) -> tuple[list[str], list[str], list[str]]:
    """Extract missing packages, missing qualified types, and missing simple class names from javac stderr."""
    missing_pkgs = sorted({
        m for m in _JAVAC_MISSING_PKG_RE.findall(stderr or '')
        if not m.startswith('java.') and m != 'java'
    })
    missing_fqns = sorted({
        m for m in (
            _JAVAC_CANNOT_ACCESS_RE.findall(stderr or '')
            + _JAVAC_CLASS_FILE_NOT_FOUND_RE.findall(stderr or '')
        )
        if '.' in m and not m.startswith('java.')
    })
    missing_simple = sorted(set(_JAVAC_SYMBOL_CLASS_RE.findall(stderr or '')))
    return missing_pkgs, missing_fqns, missing_simple


def _assemble_side_classpath(
    *,
    side: str,
    worktree: Path | None,
    external_types: list[str],
    wildcard_packages: list[str] | None = None,
    jar_index: dict[str, list[str]],
    jar_majors: dict[str, int] | None = None,
    pkg_index: dict[str, list[str]] | None = None,
    jdk_major: str | int | None,
    preferred_tokens: set[str],
    extra_jar_dirs: list[Path] | None = None,
    precomputed_worktree: tuple[list[Path], list[Path], dict[str, list[str]]] | None = None,
    precomputed_extra: dict[str, list[str]] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    javac_path, jdk_label = resolve_javac_for_jdk(jdk_major)
    max_bytecode_major = jdk_to_bytecode_major(jdk_major if jdk_major is not None else jdk_label)
    if precomputed_worktree is not None:
        class_roots, wt_jars, wt_jar_index = precomputed_worktree
    else:
        class_roots, wt_jars = _discover_worktree_bytecode(worktree)
        wt_jar_index = _index_jar_classes(wt_jars)

    if precomputed_extra is not None:
        extra_jar_index = precomputed_extra
    else:
        extra_jars: list[Path] = []
        for d in extra_jar_dirs or []:
            if d.is_dir():
                extra_jars.extend(
                    sorted(
                        p for p in d.rglob('*.jar')
                        if not p.name.endswith(('-sources.jar', '-javadoc.jar', '-tests.jar'))
                    )
                )
        extra_jar_index = _index_jar_classes(extra_jars) if extra_jars else {}

    cp_entries: list[str] = []
    cp_seen: set[str] = set()

    def add_cp(entry: str) -> None:
        if entry not in cp_seen:
            cp_seen.add(entry)
            cp_entries.append(entry)

    # Always mount this side's own compiled class roots and worktree jars first.
    # Collapse directories with many jars (e.g. unpacked *-bin/lib/*.jar dists) into
    # standard Java classpath wildcards `dir/*` to stay well under Linux MAX_ARG_STRLEN (128 KiB).
    for root in class_roots:
        add_cp(str(root))
    jars_by_parent: dict[Path, list[Path]] = {}
    for jar in wt_jars:
        jars_by_parent.setdefault(jar.parent, []).append(jar)
    for parent, group in jars_by_parent.items():
        if len(group) >= 10:
            add_cp(f'{parent}/*')
        else:
            for jar in group:
                add_cp(str(jar))

    exact_worktree: list[dict[str, Any]] = []
    heuristic_cache_jar: list[dict[str, Any]] = []
    missing_dependency: list[str] = []

    def _lookup_type(qname: str) -> bool:
        # Handle nested class imports like Outer.Inner by falling back to outer class
        candidates = [qname]
        parts = qname.split('.')
        for i in range(len(parts) - 1, 1, -1):
            if parts[i - 1][:1].isupper():
                candidates.append('.'.join(parts[:i]) + '$' + '$'.join(parts[i:]))
                candidates.append('.'.join(parts[:i]))

        for cand in candidates:
            root_hit = _class_exists_in_roots(cand, class_roots)
            if root_hit:
                exact_worktree.append({'type': qname, 'source': root_hit})
                return True
            if cand in wt_jar_index:
                chosen = wt_jar_index[cand][0]
                add_cp(chosen)
                exact_worktree.append({'type': qname, 'source': chosen})
                return True
            if cand in extra_jar_index:
                matches = extra_jar_index[cand]
                chosen = _pick_best_jar(
                    matches, preferred_tokens, qname=cand,
                    jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
                )
                if chosen is not None:
                    add_cp(chosen)
                    heuristic_cache_jar.append({
                        'type': qname,
                        'jar': chosen,
                        'version_ambiguous': len(matches) > 1,
                        'candidate_count': len(matches),
                        'source_kind': 'extra_build_libs',
                    })
                    return True
            if cand in jar_index:
                matches = jar_index[cand]
                chosen = _pick_best_jar(
                    matches, preferred_tokens, qname=cand,
                    jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
                )
                if chosen is not None:
                    add_cp(chosen)
                    heuristic_cache_jar.append({
                        'type': qname,
                        'jar': chosen,
                        'version_ambiguous': len(matches) > 1,
                        'candidate_count': len(matches),
                        'source_kind': 'local_cache',
                    })
                    return True
        return False

    for qname in sorted(set(external_types)):
        if not _lookup_type(qname):
            missing_dependency.append(qname)

    if wildcard_packages:
        p_idx = pkg_index if pkg_index is not None else _build_package_index(jar_index)
        for pkg in sorted(set(wildcard_packages)):
            if not pkg or pkg.startswith('java.') or pkg == 'java':
                continue
            root_hit = _package_exists_in_roots(pkg, class_roots)
            if root_hit:
                exact_worktree.append({'type': pkg + '.*', 'source': root_hit})
                continue
            # Check exact package match or subpackage matches in jar index
            matches = list(p_idx.get(pkg, []))
            if not matches:
                prefix = pkg + '.'
                sub_jars: set[str] = set()
                for k, js in p_idx.items():
                    if k.startswith(prefix):
                        sub_jars.update(js)
                matches = sorted(sub_jars)
            if matches:
                chosen = _pick_best_jar(
                    matches, preferred_tokens, qname=pkg,
                    jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
                )
                if chosen is not None:
                    add_cp(chosen)
                    heuristic_cache_jar.append({
                        'type': pkg + '.*',
                        'jar': chosen,
                        'version_ambiguous': len(matches) > 1,
                        'candidate_count': len(matches),
                        'source_kind': 'local_cache',
                    })
                else:
                    missing_dependency.append(pkg + '.*')
            else:
                missing_dependency.append(pkg + '.*')

    dep_report = {
        'side': side,
        'jdk': jdk_label,
        'javac_path': javac_path,
        'worktree': str(worktree) if worktree else None,
        'worktree_class_root_count': len(class_roots),
        'worktree_jar_count': len(wt_jars),
        'classpath_entry_count': len(cp_entries),
        'exact_worktree': exact_worktree,
        'heuristic_cache_jar': heuristic_cache_jar,
        'missing_dependency': missing_dependency,
    }
    return cp_entries, dep_report


def prepare_seed_environment(
    *,
    task: Any,
    output_dir: Path | str,
    cache_path: Path = DEFAULT_CACHE_PATH,
) -> dict[str, Any]:
    """Prepare isolated buggy/fixed JDK + worktree bytecode + jar index without running CodeQL."""
    out = Path(output_dir).resolve()
    variants_dir = out / 'variants'
    variants_dir.mkdir(parents=True, exist_ok=True)

    cve_dir = Path(task.buggy_db_path).resolve().parent
    build_report = _load_build_report(cve_dir)
    vul_wt = Path(build_report['vul_worktree']) if build_report.get('vul_worktree') else None
    fix_wt = Path(build_report['fix_worktree']) if build_report.get('fix_worktree') else None
    if vul_wt is None:
        repo_name = Path(task.repo_path).name
        cand_v = cve_dir / f'{repo_name}-vul'
        cand_f = cve_dir / f'{repo_name}-fix'
        if cand_v.is_dir():
            vul_wt = cand_v
        if cand_f.is_dir():
            fix_wt = cand_f

    preferred_tokens = {
        Path(task.repo_path).name.lower(),
        str(build_report.get('project_slug') or '').lower(),
    }
    preferred_tokens.discard('')
    extra_dirs = [Path('/root/tomcat-build-libs')] if 'tomcat' in str(task.repo_path).lower() else []

    jar_index, jar_majors = load_or_build_jar_index_with_versions(cache_path)
    pkg_index = _build_package_index(jar_index)

    extra_jars: list[Path] = []
    for d in extra_dirs:
        if d.is_dir():
            extra_jars.extend(
                sorted(
                    p for p in d.rglob('*.jar')
                    if not p.name.endswith(('-sources.jar', '-javadoc.jar', '-tests.jar'))
                )
            )
    extra_jar_index = _index_jar_classes(extra_jars) if extra_jars else {}

    sides_runtime: dict[str, dict[str, Any]] = {}
    seed_dependencies: dict[str, Any] = {'cve_id': task.cve_id}
    for side, wt, jdk_major in (
        ('buggy', vul_wt, build_report.get('vul_jdk')),
        ('fixed', fix_wt, build_report.get('fix_jdk')),
    ):
        class_roots, wt_jars = _discover_worktree_bytecode(wt)
        wt_jar_index = _index_jar_classes(wt_jars)
        cp_entries, dep_report = _assemble_side_classpath(
            side=side,
            worktree=wt,
            external_types=[],
            jar_index=jar_index,
            jar_majors=jar_majors,
            pkg_index=pkg_index,
            jdk_major=jdk_major,
            preferred_tokens=preferred_tokens,
            extra_jar_dirs=extra_dirs,
            precomputed_worktree=(class_roots, wt_jars, wt_jar_index),
            precomputed_extra=extra_jar_index,
        )
        write_text(variants_dir / f'classpath_{side}.txt', os.pathsep.join(cp_entries) + '\n')
        seed_dependencies[side] = dep_report
        sides_runtime[side] = {
            'side': side,
            'worktree': wt,
            'jdk_major': jdk_major,
            'javac_path': dep_report['javac_path'],
            'jdk': dep_report['jdk'],
            'class_roots': class_roots,
            'wt_jars': wt_jars,
            'wt_jar_index': wt_jar_index,
        }

    write_json(variants_dir / 'seed_dependencies.json', seed_dependencies)
    return {
        'cve_id': task.cve_id,
        'variants_dir': variants_dir,
        'preferred_tokens': preferred_tokens,
        'extra_jar_dirs': extra_dirs,
        'extra_jar_index': extra_jar_index,
        'jar_index': jar_index,
        'jar_majors': jar_majors,
        'pkg_index': pkg_index,
        'sides': sides_runtime,
        'seed_dependencies': seed_dependencies,
    }


def resolve_classpath_for_sources(
    *,
    env: dict[str, Any],
    side: str,
    src_root: Path,
    extra_types: list[str] | None = None,
    extra_packages: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Dynamically resolve isolated classpath for `side` from actual `.java` imports + optional javac misses."""
    exact_types, wildcard_pkgs, _ = extract_source_imports(src_root)
    all_types = sorted(set(exact_types) | set(extra_types or []))
    all_pkgs = sorted(set(wildcard_pkgs) | set(extra_packages or []))

    s_rt = env['sides'][side]
    cp_entries, dep_report = _assemble_side_classpath(
        side=side,
        worktree=s_rt['worktree'],
        external_types=all_types,
        wildcard_packages=all_pkgs,
        jar_index=env['jar_index'],
        jar_majors=env.get('jar_majors'),
        pkg_index=env['pkg_index'],
        jdk_major=s_rt['jdk_major'],
        preferred_tokens=env['preferred_tokens'],
        extra_jar_dirs=env['extra_jar_dirs'],
        precomputed_worktree=(s_rt['class_roots'], s_rt['wt_jars'], s_rt['wt_jar_index']),
        precomputed_extra=env['extra_jar_index'],
    )
    cp_str = os.pathsep.join(cp_entries)
    variants_dir = Path(env['variants_dir'])
    write_text(variants_dir / f'classpath_{side}.txt', cp_str + '\n')
    env['seed_dependencies'][side] = dep_report
    write_json(variants_dir / 'seed_dependencies.json', env['seed_dependencies'])
    return cp_str, dep_report
