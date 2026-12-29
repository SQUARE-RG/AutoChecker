"""Lightweight isolated JDK & on-demand CLASSPATH resolution for SeedAgent (0 CodeQL, 0 LLM)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import threading
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from autoql.runtime import write_json, write_text

SDKMAN_JAVA_DIR = Path('/root/.sdkman/candidates/java')
SDKMAN_MAVEN_DIR = Path('/root/.sdkman/candidates/maven')
M2_REPO_DIR = Path('/root/.m2/repository')
M2_SETTINGS_XML = Path('/root/.m2/settings.xml')
DEFAULT_CACHE_PATH = Path('/root/code_check/.cache/m2_jar_index.json')

_IMPORT_RE = re.compile(r'^\s*import\s+(static\s+)?([A-Za-z_][\w.]*(?:\.\*)?)\s*;', re.MULTILINE)
_PACKAGE_RE = re.compile(r'^\s*package\s+([A-Za-z_][\w.]*)\s*;', re.MULTILINE)
_JAVAC_MISSING_PKG_RE = re.compile(r'package\s+([A-Za-z_][\w.]*)\s+does not exist')
_JAVAC_CANNOT_ACCESS_RE = re.compile(r'cannot access\s+([A-Za-z_][\w.]*)')
_JAVAC_CLASS_FILE_NOT_FOUND_RE = re.compile(r'class file for\s+([A-Za-z_][\w.]*)\s+not found')
_JAVAC_SYMBOL_CLASS_RE = re.compile(r'symbol:\s+class\s+([A-Za-z_]\w*)')
_SEED_DEPS_LOCK = threading.Lock()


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


def _is_valid_jar(path: Path) -> bool:
    """Return True if `path` is a readable zip/jar archive (rejects corrupt/dummy fixtures)."""
    try:
        with zipfile.ZipFile(path) as zf:
            zf.namelist()
        return True
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, ValueError):
        return False


def _discover_worktree_bytecode(worktree: Path | None) -> tuple[list[Path], list[Path]]:
    """Find compiled class directories and valid non-test jars strictly inside one side's worktree."""
    if worktree is None or not worktree.is_dir():
        return [], []
    class_roots: set[Path] = set()
    jars: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(worktree):
        cur = Path(dirpath)
        skip_names = {'.git', 'test-classes', 'test-resources', 'node_modules', '__MACOSX'}
        if cur.name == 'src':
            skip_names.update({'test', 'it'})
        elif cur.name == 'test':
            skip_names.add('resources')
        dirnames[:] = [d for d in dirnames if d not in skip_names]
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
            if (
                fname.endswith('.jar')
                and not fname.startswith('.')
                and not fname.endswith(('-sources.jar', '-javadoc.jar', '-tests.jar'))
            ):
                cand = cur / fname
                if _is_valid_jar(cand):
                    jars.add(cand)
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


_PRERELEASE_RE = re.compile(r'(?:^|[^a-z])(?:rc|alpha|beta|snapshot)\d*(?:[^a-z]|$)')
_JAR_FILENAME_VER_RE = re.compile(r'^(.+?)-(\d+(?:\.\d+)*)(?:[.\-_].*)?$')
_VER_PREFIX_RE = re.compile(r'^(\d+(?:\.\d+)*)')
_POM_PROP_RE = re.compile(r'\$\{([^}]+)\}')
_GRADLE_DEP_RE = re.compile(r'["\']([A-Za-z0-9_.\-]+):([A-Za-z0-9_.\-]+):(\d[A-Za-z0-9_.\-]*)["\']')


def _strip_xml_ns(tag: str) -> str:
    return tag.rsplit('}', 1)[-1] if '}' in tag else tag


def _resolve_pom_props(val: str, props: dict[str, str]) -> str:
    cur = (val or '').strip()
    for _ in range(4):
        if '${' not in cur:
            break
        nxt = _POM_PROP_RE.sub(lambda m: props.get(m.group(1).strip(), m.group(0)), cur)
        if nxt == cur:
            break
        cur = nxt.strip()
    return cur


def extract_worktree_declared_versions(worktree: Path | None) -> dict[str, set[str]]:
    """Statically extract declared dependency versions (artifactId -> {version, ...})
    from Maven pom.xml and Gradle build scripts in `worktree` (fast, zero subprocess).
    """
    declared: dict[str, set[str]] = {}
    if worktree is None or not worktree.is_dir():
        return declared

    pom_files: list[Path] = []
    gradle_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(worktree):
        dirnames[:] = [d for d in dirnames if d not in ('.git', 'target', 'build', 'node_modules', '.gradle')]
        cur = Path(dirpath)
        for fname in filenames:
            if fname == 'pom.xml':
                pom_files.append(cur / fname)
            elif fname in ('build.gradle', 'build.gradle.kts'):
                gradle_files.append(cur / fname)

    # Pass 1: collect shared Maven properties across reactor/parent POMs
    global_props: dict[str, str] = {}
    parsed_roots: list[ET.Element] = []
    for pf in sorted(pom_files):
        try:
            root = ET.fromstring(pf.read_text(encoding='utf-8', errors='replace'))
        except (OSError, ET.ParseError):
            continue
        parsed_roots.append(root)
        for child in root:
            tag = _strip_xml_ns(child.tag)
            if tag == 'properties':
                for prop in child:
                    ptag = _strip_xml_ns(prop.tag)
                    if prop.text and prop.text.strip():
                        global_props.setdefault(ptag, prop.text.strip())
            elif tag == 'version' and child.text and child.text.strip():
                global_props.setdefault('project.version', child.text.strip())

    # Pass 2: collect <dependency> artifactId/version pairs
    for root in parsed_roots:
        local_props = dict(global_props)
        for child in root:
            tag = _strip_xml_ns(child.tag)
            if tag == 'properties':
                for prop in child:
                    ptag = _strip_xml_ns(prop.tag)
                    if prop.text and prop.text.strip():
                        local_props[ptag] = prop.text.strip()
            elif tag == 'version' and child.text and child.text.strip():
                local_props['project.version'] = child.text.strip()

        for elem in root.iter():
            if _strip_xml_ns(elem.tag) != 'dependency':
                continue
            art = ''
            ver = ''
            for sub in elem:
                stag = _strip_xml_ns(sub.tag)
                if stag == 'artifactId' and sub.text:
                    art = sub.text.strip()
                elif stag == 'version' and sub.text:
                    ver = sub.text.strip()
            if not art or not ver:
                continue
            resolved = _resolve_pom_props(ver, local_props)
            if resolved and '${' not in resolved:
                declared.setdefault(art.lower(), set()).add(resolved.lower())

    for gf in sorted(gradle_files):
        try:
            text = gf.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        for _grp, art, ver in _GRADLE_DEP_RE.findall(text):
            if art and ver:
                declared.setdefault(art.lower(), set()).add(ver.lower())

    return declared


def _hash_worktree_poms(worktree: Path | None) -> str | None:
    if worktree is None or not worktree.is_dir() or not (worktree / 'pom.xml').is_file():
        return None
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(worktree):
        dirnames[:] = sorted(d for d in dirnames if d not in ('.git', 'target', 'build', 'node_modules'))
        if 'pom.xml' in filenames:
            p = Path(dirpath) / 'pom.xml'
            try:
                rel = p.relative_to(worktree).as_posix()
                h.update(rel.encode('utf-8'))
                h.update(b'\0')
                h.update(p.read_bytes())
                h.update(b'\0')
            except OSError:
                continue
    return h.hexdigest()


def _resolve_maven_binary(build_tool: str | None) -> str | None:
    if SDKMAN_MAVEN_DIR.is_dir():
        if build_tool and str(build_tool).startswith('maven-'):
            ver = str(build_tool).removeprefix('maven-').strip()
            cand = SDKMAN_MAVEN_DIR / ver / 'bin' / 'mvn'
            if cand.is_file():
                return str(cand)
        cands = sorted(
            (p / 'bin' / 'mvn' for p in SDKMAN_MAVEN_DIR.iterdir()
             if p.is_dir() and not p.is_symlink() and (p / 'bin' / 'mvn').is_file()),
            reverse=True,
        )
        if cands:
            return str(cands[0])
    return shutil.which('mvn')


def _pick_cached_dep_plugin_version() -> str | None:
    plugin_dir = M2_REPO_DIR / 'org' / 'apache' / 'maven' / 'plugins' / 'maven-dependency-plugin'
    if not plugin_dir.is_dir():
        return None
    available = {p.name for p in plugin_dir.iterdir() if p.is_dir()}
    for preferred in ('3.1.1', '3.6.0', '3.8.1', '3.5.0', '2.10'):
        if preferred in available:
            return preferred
    return sorted(available)[-1] if available else None


def resolve_maven_worktree_classpath(
    worktree: Path | None,
    *,
    build_tool: str | None = None,
    jdk_major: str | int | None = None,
    timeout: int = 25,
) -> list[Path]:
    """Best-effort offline Maven compile classpath export for `worktree` (returns [] on failure)."""
    if worktree is None or not worktree.is_dir() or not (worktree / 'pom.xml').is_file():
        return []
    mvn = _resolve_maven_binary(build_tool)
    plugin_ver = _pick_cached_dep_plugin_version()
    if not mvn or not plugin_ver:
        return []

    from autoql.thread_limits import with_maven_jvm_env
    env = with_maven_jvm_env(dict(os.environ))
    javac_path, _ = resolve_javac_for_jdk(jdk_major)
    if javac_path and os.path.isabs(javac_path):
        jhome = Path(javac_path).resolve().parent.parent
        if (jhome / 'bin' / 'javac').is_file():
            env['JAVA_HOME'] = str(jhome)

    with tempfile.TemporaryDirectory(prefix='autoql_mvncp_') as tmp:
        out_file = Path(tmp) / 'cp.txt'
        cmd = [mvn]
        if M2_SETTINGS_XML.is_file():
            cmd.extend(['-s', str(M2_SETTINGS_XML)])
        cmd.extend([
            '-o', '-B', '-fae',
            f'org.apache.maven.plugins:maven-dependency-plugin:{plugin_ver}:build-classpath',
            '-DincludeScope=compile',
            f'-Dmdep.outputFile={out_file}',
            '-Dmdep.appendOutput=true',
            '-q',
        ])
        try:
            subprocess.run(
                cmd,
                cwd=str(worktree),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if not out_file.is_file():
            return []
        try:
            raw = out_file.read_text(encoding='utf-8', errors='replace')
        except OSError:
            return []
        jars: set[Path] = set()
        for line in raw.splitlines():
            for entry in line.strip().split(os.pathsep):
                entry = entry.strip()
                if entry.endswith('.jar'):
                    p = Path(entry)
                    if p.is_file():
                        jars.add(p)
        return sorted(jars)


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
    """Parse leading dotted integer components of a Maven/jar version string."""
    m = _VER_PREFIX_RE.match((version_str or '').strip())
    if not m:
        return ()
    return tuple(int(part) for part in m.group(1).split('.'))


def _extract_jar_coords(jar_path: str) -> tuple[list[str], str, str, tuple[int, ...], bool]:
    """Extract (group_parts, artifact_id, version_str, version_tuple, is_m2) from a jar path."""
    norm = jar_path.replace('\\', '/')
    low = norm.lower()
    is_m2 = '/.m2/repository/' in low
    if is_m2:
        rel = [seg for seg in low.split('/.m2/repository/', 1)[1].split('/') if seg]
        if len(rel) >= 4:
            group_parts = rel[:-3]
            artifact_id = rel[-3]
            version_str = rel[-2]
            return group_parts, artifact_id, version_str, _parse_version_tuple(version_str), True

    parts = [seg for seg in low.split('/') if seg]
    stem = Path(low).stem
    # Maven-like layout outside ~/.m2/repository (e.g. custom local cache or synthetic tests):
    # .../<artifact>/<version>/<jar>.jar
    if len(parts) >= 3 and _VER_PREFIX_RE.match(parts[-2]):
        artifact_id = parts[-3]
        version_str = parts[-2]
        group_parts = parts[:-3]
        return group_parts, artifact_id, version_str, _parse_version_tuple(version_str), False

    m = _JAR_FILENAME_VER_RE.match(stem)
    if m:
        version_str = m.group(2)
        return [], m.group(1), version_str, _parse_version_tuple(version_str), False
    return [], stem, '', (), False


def _pick_best_jar(
    jars: list[str],
    preferred_tokens: set[str],
    *,
    qname: str | None = None,
    jar_majors: dict[str, int] | None = None,
    max_bytecode_major: int | None = None,
    preferred_versions: dict[str, set[str]] | None = None,
) -> str | None:
    """Choose the cleanest JDK-compatible jar providing `qname` (preferring repo-declared versions, then newest compatible)."""
    compat = filter_compatible_jars(
        jars, jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
    )
    if not compat:
        return None
    raw_pkg_parts: list[str] = []
    pkg_parts: list[str] = []
    if qname:
        pkg = qname.rsplit('.', 1)[0] if '.' in qname and qname.rsplit('.', 1)[1][:1].isupper() else qname
        raw_pkg_parts = [p.lower() for p in pkg.split('.') if p]
        pkg_parts = [p for p in raw_pkg_parts if p not in ('org', 'com', 'io', 'net', 'java', 'javax', 'apache')]

    def score(j: str) -> tuple[int, int, int, int, int, tuple[int, ...], int, str]:
        low = j.replace('\\', '/').lower()
        name = Path(low).name
        path_tokens = set(re.findall(r'[a-z0-9]+', low))
        group_parts, artifact_id, version_str, version_tuple, is_m2_flag = _extract_jar_coords(j)

        # 1. Package-to-groupId/artifactId affinity (strongest signal: e.g.
        #    javax.servlet.http -> javax/servlet/javax.servlet-api,
        #    org.slf4j -> org/slf4j/slf4j-api,
        #    org.apache.commons.logging -> commons-logging)
        pkg_match = 0
        if raw_pkg_parts and group_parts:
            prefix_len = 0
            for gp, pp in zip(group_parts, raw_pkg_parts):
                if gp == pp:
                    prefix_len += 1
                else:
                    break
            # Require >=2 matching leading segments so generic TLDs ('org', 'com') don't bias.
            if prefix_len >= 2:
                pkg_match += prefix_len * 4

        if pkg_parts:
            matched_parts = sum(1 for tok in pkg_parts if tok in path_tokens or tok in artifact_id)
            pkg_match += matched_parts * 4
            # Extra bonus if artifactId contains joined pkg tokens (e.g. commons-logging, jackson-databind)
            joined_dash = '-'.join(pkg_parts[:2])
            if joined_dash and joined_dash in artifact_id:
                pkg_match += 6
            elif pkg_parts[-1] in artifact_id:
                pkg_match += 3
            if (
                (joined_dash and artifact_id == joined_dash)
                or f'{pkg_parts[0]}-api' in artifact_id
                or (len(pkg_parts) > 1 and f'{pkg_parts[-1]}-api' in artifact_id)
            ):
                pkg_match += 3

        # 2. Penalize unrelated fat/uber/tooling/pre-release bundles
        fat_penalty = 0
        for bad in ('shaded', 'uber', 'fat', 'all', 'bundle', 'bnd', 'elytron', 'test'):
            if bad in path_tokens:
                fat_penalty -= 3
        if _PRERELEASE_RE.search(name):
            fat_penalty -= 3
        # Non-tomcat classes should prefer .m2 over /root/tomcat-build-libs
        is_m2 = 1 if is_m2_flag else 0
        if '/tomcat-build-libs/' in low and 'tomcat' not in (qname or '').lower() and 'catalina' not in (qname or '').lower():
            fat_penalty -= 4

        # 3. Soft preference for versions explicitly declared in the target repo's POM/Gradle
        #    (exact version = 2, same major version = 1, undeclared = 0). Prevents major breaking
        #    API mismatches (e.g. SnakeYAML 1.x vs 2.x) while keeping undeclared/variant APIs modern.
        repo_ver_match = 0
        if preferred_versions and artifact_id in preferred_versions:
            wanted = preferred_versions[artifact_id]
            if version_str and version_str in wanted:
                repo_ver_match = 2
            elif version_tuple:
                for wv in wanted:
                    wt = _parse_version_tuple(wv)
                    if wt and wt[0] == version_tuple[0]:
                        repo_ver_match = max(repo_ver_match, 1)

        # 4. Project token preference (e.g. camel / tomcat / beanutils)
        pref = sum(1 for tok in preferred_tokens if tok in low)

        # 5. Prefer the newest JDK-compatible API version (all candidates in `compat`
        #    already satisfy bytecode_major <= max_bytecode_major), then shorter artifactId
        #    (excluding version digits so e.g. 2.18.3 is never penalized vs 2.3.1).
        shortness = -len(artifact_id)
        return (pkg_match, fat_penalty, is_m2, repo_ver_match, pref, version_tuple, shortness, j)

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
    precomputed_repo_deps: tuple[dict[str, list[str]], dict[str, list[str]]] | None = None,
    preferred_versions: dict[str, set[str]] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    javac_path, jdk_label = resolve_javac_for_jdk(jdk_major)
    max_bytecode_major = jdk_to_bytecode_major(jdk_major if jdk_major is not None else jdk_label)
    if precomputed_worktree is not None:
        class_roots, wt_jars, wt_jar_index = precomputed_worktree
    else:
        class_roots, wt_jars = _discover_worktree_bytecode(worktree)
        wt_jar_index = _index_jar_classes(wt_jars)

    repo_dep_jar_index, repo_dep_pkg_index = precomputed_repo_deps if precomputed_repo_deps is not None else ({}, {})
    if preferred_versions is None and worktree is not None:
        preferred_versions = extract_worktree_declared_versions(worktree)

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
        all_dir_jars = [p for p in parent.iterdir() if p.is_file() and p.name.lower().endswith('.jar')] if parent.is_dir() else []
        if len(group) >= 10 and len(all_dir_jars) == len(group):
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
            if cand in repo_dep_jar_index:
                matches = repo_dep_jar_index[cand]
                chosen = _pick_best_jar(
                    matches, preferred_tokens, qname=cand,
                    jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
                    preferred_versions=preferred_versions,
                )
                if chosen is not None:
                    add_cp(chosen)
                    exact_worktree.append({
                        'type': qname,
                        'source': chosen,
                        'source_kind': 'repo_maven_classpath',
                    })
                    return True
            if cand in extra_jar_index:
                matches = extra_jar_index[cand]
                chosen = _pick_best_jar(
                    matches, preferred_tokens, qname=cand,
                    jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
                    preferred_versions=preferred_versions,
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
                    preferred_versions=preferred_versions,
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
            # Prefer exact Maven classpath packages before global .m2 cache
            repo_pkg_matches = list(repo_dep_pkg_index.get(pkg, []))
            if repo_pkg_matches:
                chosen = _pick_best_jar(
                    repo_pkg_matches, preferred_tokens, qname=pkg,
                    jar_majors=jar_majors, max_bytecode_major=max_bytecode_major,
                    preferred_versions=preferred_versions,
                )
                if chosen is not None:
                    add_cp(chosen)
                    exact_worktree.append({
                        'type': pkg + '.*',
                        'source': chosen,
                        'source_kind': 'repo_maven_classpath',
                    })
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
                    preferred_versions=preferred_versions,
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
        'repo_maven_jar_count': len({j for js in repo_dep_jar_index.values() for j in js}),
        'declared_version_count': len(preferred_versions or {}),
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
    pom_cp_cache: dict[tuple[str, str, str], tuple[dict[str, list[str]], dict[str, list[str]]]] = {}

    for side, wt, jdk_major, build_tool in (
        ('buggy', vul_wt, build_report.get('vul_jdk'), build_report.get('vul_build_tool')),
        ('fixed', fix_wt, build_report.get('fix_jdk'), build_report.get('fix_build_tool')),
    ):
        class_roots, wt_jars = _discover_worktree_bytecode(wt)
        wt_jar_index = _index_jar_classes(wt_jars)
        preferred_versions = extract_worktree_declared_versions(wt)

        pom_hash = _hash_worktree_poms(wt)
        cache_key = (pom_hash or '', str(build_tool or ''), str(jdk_major or ''))
        if pom_hash and cache_key in pom_cp_cache:
            repo_dep_jar_index, repo_dep_pkg_index = pom_cp_cache[cache_key]
        else:
            repo_maven_jars = resolve_maven_worktree_classpath(
                wt, build_tool=build_tool, jdk_major=jdk_major,
            )
            if repo_maven_jars:
                repo_dep_jar_index, repo_majors = _index_jar_classes_with_majors(repo_maven_jars)
                jar_majors.update(repo_majors)
                repo_dep_pkg_index = _build_package_index(repo_dep_jar_index)
            else:
                repo_dep_jar_index, repo_dep_pkg_index = {}, {}
            if pom_hash:
                pom_cp_cache[cache_key] = (repo_dep_jar_index, repo_dep_pkg_index)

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
            precomputed_repo_deps=(repo_dep_jar_index, repo_dep_pkg_index),
            preferred_versions=preferred_versions,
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
            'repo_dep_jar_index': repo_dep_jar_index,
            'repo_dep_pkg_index': repo_dep_pkg_index,
            'preferred_versions': preferred_versions,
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
        precomputed_repo_deps=(
            s_rt.get('repo_dep_jar_index') or {},
            s_rt.get('repo_dep_pkg_index') or {},
        ),
        preferred_versions=s_rt.get('preferred_versions'),
    )
    cp_str = os.pathsep.join(cp_entries)
    variants_dir = Path(env['variants_dir'])
    write_text(variants_dir / f'classpath_{side}.txt', cp_str + '\n')
    with _SEED_DEPS_LOCK:
        env['seed_dependencies'][side] = dep_report
        write_json(variants_dir / 'seed_dependencies.json', dict(env['seed_dependencies']))
    return cp_str, dep_report
