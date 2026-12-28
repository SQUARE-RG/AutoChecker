#!/usr/bin/env python3
"""Build CodeQL Java databases for latest-commit RQ2 repositories.

Reads per-repository build configurations from ``autoql_data/rq2_build_config.csv``
(keyed by ``repo_key`` = ``<owner>__<repo>``), builds each repository located under
``cves_latex_repo/<repo_key>/<repo_name>`` into ``cves_latex_repo/<repo_key>/codeql-db``,
verifies database finalization and source extraction coverage, and writes per-repo
``build-report.json`` plus updates ``autoql_data/rq2_build_config.csv``.

Policy (Plan B):
- Regular small/medium repos use full production builds (``scope=full``).
- Huge monorepos use curated core production module groups (``scope=core-modules``).
- Never falls back to ``--build-mode=none``; repositories that cannot be genuinely
  compiled are marked ``failed`` or ``skipped`` with diagnostics.

Usage:
    # Dry-run all 35 repos to inspect commands & toolchains
    python3 autoql_scripts/build_latex_dbs.py --all --dry-run

    # Build a single repository by repo_key or CVE
    python3 autoql_scripts/build_latex_dbs.py --repo perwendel__spark
    python3 autoql_scripts/build_latex_dbs.py --cve CVE-2018-9159

    # Build only full-scope (fast small/medium) repos first, resuming completed ones
    python3 autoql_scripts/build_latex_dbs.py --all --scope full --resume

    # Build all remaining repos
    python3 autoql_scripts/build_latex_dbs.py --all --resume
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from xml.sax.saxutils import escape


REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "autoql_data"
DEFAULT_CONFIG_CSV = DATA_DIR / "rq2_build_config.csv"
DEFAULT_COMMITS_CSV = DATA_DIR / "rq2_latest_commits.csv"
DEFAULT_LATEX_ROOT = REPO_ROOT / "cves_latex_repo"
DEP_CONFIGS_PATH = REPO_ROOT / "dep_configs.json"
CODEQL = Path(os.environ.get("CODEQL_BIN", "/opt/codeql-bundle-2.23.3/codeql"))
CODEQL_SEARCH_PATH = CODEQL.parent / "qlpacks"


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_csv_atomic(path: Path, fieldnames: List[str], rows: List[Dict[str, str]]) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def maven_settings_from_environment() -> Optional[str]:
    """Bridge HTTPS_PROXY into Maven settings.xml (matching build_cve_pair_dbs.py)."""
    settings = Path.home() / ".m2" / "settings.xml"
    if settings.is_file():
        return str(settings)
    raw_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not raw_proxy:
        return None
    proxy = urlparse(raw_proxy)
    if not proxy.hostname or not proxy.port:
        return None
    auth = ""
    if proxy.username:
        auth += f"<username>{escape(proxy.username)}</username>"
    if proxy.password:
        auth += f"<password>{escape(proxy.password)}</password>"
    content = (
        '<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:schemaLocation="http://maven.apache.org/SETTINGS/1.0.0 '
        'https://maven.apache.org/xsd/settings-1.0.0.xsd">'
        '<proxies><proxy><id>autoql-environment-proxy</id><active>true</active>'
        f'<protocol>{escape(proxy.scheme or "http")}</protocol>'
        f'<host>{escape(proxy.hostname)}</host><port>{proxy.port}</port>'
        f'{auth}'
        '<nonProxyHosts>localhost|127.0.0.1</nonProxyHosts>'
        '</proxy></proxies></settings>\n'
    )
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(content, encoding="utf-8")
    settings.chmod(0o600)
    return str(settings)


def run_cmd(
    args: List[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    log: Optional[Path] = None,
    timeout: Optional[int] = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    display = shlex.join(args)
    print(f"+ {display}", flush=True)
    try:
        result = subprocess.run(
            args,
            cwd=str(cwd) if cwd else None,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (
            exc.stdout.decode("utf-8", errors="replace") if exc.stdout else ""
        )
        msg = f"{out}\n[TIMEOUT after {timeout}s]\n"
        if log:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(msg, encoding="utf-8")
        return subprocess.CompletedProcess(args=args, returncode=124, stdout=msg)

    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(result.stdout or "", encoding="utf-8")
    if result.stdout:
        for line in result.stdout.splitlines()[-30:]:
            print(line, flush=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {display}")
    return result


def prepare_build_env(
    cfg: Dict[str, str],
    versions: Dict[str, Dict[str, str]],
) -> tuple[Dict[str, str], str]:
    """Configure JAVA_HOME, PATH, and proxy options for the requested toolchain."""
    jdk = (cfg.get("jdk_version") or "").strip()
    java_home = versions.get("jdks", {}).get(jdk)
    if not java_home or not Path(java_home).exists():
        raise LookupError(
            f"JDK {jdk} is required for {cfg['repo_key']} but is not installed in {DEP_CONFIGS_PATH}"
        )

    env = os.environ.copy()
    env["JAVA_HOME"] = java_home.rstrip("/")
    # CodeQL 2.23.3's Kotlin interceptor rejects Kotlin >= 2.2.30 (e.g., 2.4/2.5 in
    # 2026 repos like Retrofit and Spring). Disable Kotlin interception so javac
    # extraction succeeds cleanly for all Java code analyzed by RQ2.
    env.setdefault("CODEQL_EXTRACTOR_JAVA_AGENT_DISABLE_KOTLIN", "true")
    prefixes = [str(Path(java_home) / "bin"), str(CODEQL.parent)]

    build_tool = (cfg.get("build_tool") or "").strip().lower()
    tool_version = (cfg.get("tool_version") or "").strip()

    if build_tool == "maven":
        home = versions.get("mvn", {}).get(tool_version)
        if not home or not Path(home).exists():
            raise LookupError(f"Maven {tool_version} not installed in {DEP_CONFIGS_PATH}")
        prefixes.insert(0, str(Path(home) / "bin"))
    elif build_tool == "gradle":
        home = versions.get("gradle", {}).get(tool_version)
        if not home or not Path(home).exists():
            raise LookupError(f"Gradle {tool_version} not installed in {DEP_CONFIGS_PATH}")
        prefixes.insert(0, str(Path(home) / "bin"))
    elif build_tool == "ant":
        home = versions.get("ant", {}).get(tool_version)
        if not home or not Path(home).exists():
            raise LookupError(f"Ant {tool_version} not installed in {DEP_CONFIGS_PATH}")
        prefixes.insert(0, str(Path(home) / "bin"))
    elif build_tool in {"mvnw", "gradlew"}:
        pass
    else:
        raise ValueError(f"Unsupported build_tool {build_tool!r} for {cfg['repo_key']}")

    raw_proxy = env.get("HTTPS_PROXY") or env.get("https_proxy")
    if raw_proxy:
        proxy = urlparse(raw_proxy)
        if proxy.hostname and proxy.port and not proxy.username and not proxy.password:
            jvm_proxy = (
                f"-Dhttp.proxyHost={proxy.hostname} -Dhttp.proxyPort={proxy.port} "
                f"-Dhttps.proxyHost={proxy.hostname} -Dhttps.proxyPort={proxy.port}"
            )
            if build_tool in {"gradle", "gradlew"} and ".proxyHost=" not in env.get("GRADLE_OPTS", ""):
                env["GRADLE_OPTS"] = f"{env.get('GRADLE_OPTS', '')} {jvm_proxy}".strip()
            if build_tool == "ant" and ".proxyHost=" not in env.get("ANT_OPTS", ""):
                env["ANT_OPTS"] = f"{env.get('ANT_OPTS', '')} {jvm_proxy}".strip()

    env["PATH"] = os.pathsep.join(prefixes + [env.get("PATH", "")])
    return env, f"{build_tool}-{tool_version}"


def enrich_build_command(
    raw_cmd: str,
    build_tool: str,
    maven_settings: Optional[str],
    versions: Dict[str, Dict[str, str]],
) -> List[str]:
    """Inject Maven settings.xml or Gradle local JDK toolchain paths when needed."""
    cmd = shlex.split(raw_cmd)
    if not cmd:
        return cmd

    if build_tool in {"maven", "mvnw"} and maven_settings:
        mvn_idx = next(
            (i for i, a in enumerate(cmd) if Path(a).name in {"mvn", "mvnw"}),
            None,
        )
        if mvn_idx is not None and not any(a in {"-s", "--settings"} for a in cmd[mvn_idx + 1 :]):
            cmd[mvn_idx + 1 : mvn_idx + 1] = ["-s", maven_settings]

    if build_tool in {"gradle", "gradlew"}:
        jdk_paths = [
            p.rstrip("/")
            for p in versions.get("jdks", {}).values()
            if Path(p).exists()
        ]
        if jdk_paths and not any("org.gradle.java.installations.paths=" in a for a in cmd):
            cmd.append(f"-Porg.gradle.java.installations.paths={','.join(sorted(jdk_paths))}")
        if not any("org.gradle.java.installations.auto-download=" in a for a in cmd):
            cmd.append("-Porg.gradle.java.installations.auto-download=false")

    return cmd


def validate_database_metadata(db: Path, expected_sha: str) -> None:
    metadata = db / "codeql-database.yml"
    if not metadata.exists():
        raise RuntimeError(f"database metadata missing: {metadata}")
    text = metadata.read_text(encoding="utf-8", errors="ignore")
    if not re.search(r"(?m)^finalised:\s*true\s*$", text):
        raise RuntimeError(f"database is not finalized: {db}")
    if not re.search(r"(?m)^primaryLanguage:\s*java\s*$", text):
        raise RuntimeError(f"database is not a Java database: {db}")
    match = re.search(r"(?m)^\s+sha:\s*([0-9a-fA-F]{40})\s*$", text)
    actual_sha = match.group(1).lower() if match else None
    if actual_sha != expected_sha.lower():
        raise RuntimeError(
            f"database revision mismatch at {db}: expected {expected_sha}, found {actual_sha!r}"
        )


def database_is_final(db: Path, expected_sha: str) -> bool:
    try:
        validate_database_metadata(db, expected_sha)
        return True
    except RuntimeError:
        return False


def count_extracted_source_files(db: Path, work_dir: Path) -> Dict[str, Any]:
    """Query the finalized CodeQL DB to count distinct extracted source Java/Kotlin files."""
    qldir = work_dir / "verify-extraction"
    qldir.mkdir(parents=True, exist_ok=True)
    (qldir / "qlpack.yml").write_text(
        'name: local/rq2-db-verification\nversion: 0.0.0\n'
        'dependencies:\n  codeql/java-all: "*"\n',
        encoding="utf-8",
    )
    query = qldir / "count_sources.ql"
    query.write_text(
        "import java\n\n"
        "from File f\n"
        "where\n"
        "  exists(RefType t | t.fromSource() and t.getFile() = f) and\n"
        "  (f.getExtension() = \"java\" or f.getExtension() = \"kt\")\n"
        "select f.getRelativePath()\n",
        encoding="utf-8",
    )
    bqrs = qldir / "result.bqrs"
    run_cmd(
        [
            str(CODEQL), "query", "run", str(query),
            "--database", str(db),
            "--search-path", str(CODEQL_SEARCH_PATH),
            "--output", str(bqrs),
        ],
        timeout=300,
    )
    decoded = run_cmd(
        [str(CODEQL), "bqrs", "decode", "--format=csv", str(bqrs)],
        timeout=120,
    ).stdout
    rows = list(csv.reader(decoded.splitlines()))
    paths = sorted({row[0] for row in rows[1:] if row and row[0]})
    test_markers = (
        "/src/test/", "/test/", "/tests/", "/it/", "/integration-test",
        "/examples/", "/example/", "/demo/", "/benchmark/", "/docs/",
    )
    prod_paths = [
        p for p in paths
        if not any(m in f"/{p.lower()}" for m in test_markers)
    ]
    return {
        "extracted_source_files": len(prod_paths) if prod_paths else len(paths),
        "extracted_all_source_files": len(paths),
        "sample_files": (prod_paths or paths)[:10],
    }


def build_single_repo(
    cfg: Dict[str, str],
    latex_root: Path,
    versions: Dict[str, Dict[str, str]],
    maven_settings: Optional[str],
    *,
    resume: bool,
    timeout: int,
    dry_run: bool,
) -> Dict[str, Any]:
    started = time.time()
    repo_key = cfg["repo_key"]
    expected_sha = cfg["latest_commit"]
    repo_group = latex_root / repo_key
    meta_path = repo_group / "latest_repo_meta.json"
    db_dir = repo_group / "codeql-db"
    logs_dir = repo_group / "logs"

    report: Dict[str, Any] = {
        "repo_key": repo_key,
        "repo_url": cfg["repo_url"],
        "latest_commit": expected_sha,
        "cves": [c for c in (cfg.get("cves") or "").split(";") if c],
        "cwes": [c for c in (cfg.get("cwes") or "").split(";") if c],
        "jdk_version": cfg["jdk_version"],
        "build_tool": cfg["build_tool"],
        "tool_version": cfg["tool_version"],
        "scope": cfg["scope"],
        "java_files_total": int(cfg["java_files_total"]) if cfg.get("java_files_total") else 0,
        "status": "started",
        "built_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    if not meta_path.is_file():
        report["status"] = "skipped"
        report["error"] = f"repository not cloned yet (missing {meta_path}); run get_cve_latex_repos.py first"
        report["duration_seconds"] = round(time.time() - started, 2)
        return report

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    repo_dir = Path(meta["repo_dir"])
    report["repo_dir"] = str(repo_dir)
    report["database_dir"] = str(db_dir)

    if not (repo_dir / ".git").exists():
        report["status"] = "skipped"
        report["error"] = f"git repository missing at {repo_dir}"
        report["duration_seconds"] = round(time.time() - started, 2)
        return report

    head_res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
    )
    actual_head = head_res.stdout.strip() if head_res.returncode == 0 else ""
    if actual_head.lower() != expected_sha.lower():
        report["status"] = "failed"
        report["error"] = f"repo HEAD {actual_head!r} != expected latest_commit {expected_sha!r}"
        report["duration_seconds"] = round(time.time() - started, 2)
        return report

    # Check toolchain availability
    try:
        env, tool_label = prepare_build_env(cfg, versions)
    except LookupError as exc:
        report["status"] = "skipped"
        report["error"] = str(exc)
        report["duration_seconds"] = round(time.time() - started, 2)
        print(f"SKIP {repo_key}: {exc}", flush=True)
        return report

    commands: List[tuple[str, List[str]]] = []
    primary = (cfg.get("build_cmd") or "").strip()
    fallback = (cfg.get("fallback_cmd") or "").strip()
    if primary:
        commands.append(
            ("primary", enrich_build_command(primary, cfg["build_tool"], maven_settings, versions))
        )
    if fallback:
        commands.append(
            ("fallback", enrich_build_command(fallback, cfg["build_tool"], maven_settings, versions))
        )

    if not commands:
        report["status"] = "skipped"
        report["error"] = "no build_cmd specified in rq2_build_config.csv"
        report["duration_seconds"] = round(time.time() - started, 2)
        return report

    report["planned_commands"] = [
        {"label": label, "command": shlex.join(cmd)} for label, cmd in commands
    ]

    if dry_run:
        print(f"\n[DRY-RUN] {repo_key} (JDK {cfg['jdk_version']}, {tool_label}, scope={cfg['scope']})")
        print(f"  repo_dir: {repo_dir}")
        for label, cmd in commands:
            print(f"  {label}: {shlex.join(cmd)}")
        report["status"] = "dry-run"
        report["duration_seconds"] = round(time.time() - started, 2)
        return report

    if resume and database_is_final(db_dir, expected_sha):
        print(f"\n===== {repo_key}: reusing finalized database {db_dir} =====", flush=True)
        existing_report_path = repo_group / "build-report.json"
        if existing_report_path.is_file():
            try:
                prev = json.loads(existing_report_path.read_text(encoding="utf-8"))
                for keep_key in ("selected_attempt", "selected_command", "attempts", "built_at_utc"):
                    if keep_key in prev:
                        report[keep_key] = prev[keep_key]
            except Exception:
                pass
        verification = count_extracted_source_files(db_dir, repo_group / "verification")
        extracted = verification["extracted_source_files"]
        total = report["java_files_total"]
        coverage = f"{(100.0 * extracted / total):.1f}%" if total > 0 else "N/A"
        report.update({
            "status": "success",
            "reused": True,
            "java_files_extracted": extracted,
            "coverage": coverage,
            "verification": verification,
            "duration_seconds": round(time.time() - started, 2),
        })
        return report

    attempts: List[Dict[str, Any]] = []
    succeeded_cmd: Optional[str] = None
    succeeded_label: Optional[str] = None

    for idx, (label, cmd) in enumerate(commands):
        print(
            f"\n===== {repo_key}: build attempt {idx} ({label}, JDK {cfg['jdk_version']}, {tool_label}) =====",
            flush=True,
        )
        # Ensure gradle/maven wrapper is executable if used
        if cmd and cmd[0] in {"./gradlew", "./mvnw"}:
            wrapper_path = repo_dir / cmd[0].lstrip("./")
            if wrapper_path.exists():
                wrapper_path.chmod(wrapper_path.stat().st_mode | 0o111)

        # Clean stale partial DB before attempt
        if db_dir.exists():
            shutil.rmtree(db_dir, ignore_errors=True)

        codeql_cmd = [
            str(CODEQL), "database", "create", str(db_dir),
            "--source-root", str(repo_dir),
            "--language", "java",
            "--overwrite",
            "--command", shlex.join(cmd),
        ]
        log_file = logs_dir / f"attempt-{idx}-{label}.log"
        t0 = time.time()
        res = run_cmd(codeql_cmd, cwd=repo_dir, env=env, log=log_file, timeout=timeout, check=False)
        attempt_info: Dict[str, Any] = {
            "attempt": idx,
            "label": label,
            "command": shlex.join(cmd),
            "returncode": res.returncode,
            "duration_seconds": round(time.time() - t0, 2),
            "log": str(log_file),
        }
        if res.returncode == 0:
            try:
                validate_database_metadata(db_dir, expected_sha)
                verification = count_extracted_source_files(db_dir, repo_group / "verification")
                extracted = verification["extracted_source_files"]
                attempt_info["extracted_source_files"] = extracted
                if extracted == 0:
                    raise RuntimeError("CodeQL database finalized with 0 extracted Java/Kotlin source files")
                attempt_info["validation"] = "passed"
                attempts.append(attempt_info)
                succeeded_cmd = shlex.join(cmd)
                succeeded_label = label
                total = report["java_files_total"]
                coverage = f"{(100.0 * extracted / total):.1f}%" if total > 0 else "N/A"
                report.update({
                    "status": "success",
                    "selected_attempt": label,
                    "selected_command": succeeded_cmd,
                    "java_files_extracted": extracted,
                    "coverage": coverage,
                    "verification": verification,
                })
                break
            except Exception as exc:
                attempt_info["validation_error"] = str(exc)
                print(f"  Attempt {idx} ({label}) validation failed: {exc}", flush=True)
        else:
            print(f"  Attempt {idx} ({label}) failed with rc={res.returncode}", flush=True)
        attempts.append(attempt_info)

    report["attempts"] = attempts
    if succeeded_cmd is None:
        if db_dir.exists():
            shutil.rmtree(db_dir, ignore_errors=True)
        report["status"] = "failed"
        summary = ", ".join(
            f"{a['label']}=rc:{a['returncode']}" + (
                f"({a['validation_error']})" if a.get("validation_error") else ""
            )
            for a in attempts
        )
        report["error"] = f"all real-compilation attempts failed ({summary})"

    report["duration_seconds"] = round(time.time() - started, 2)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build CodeQL Java databases for RQ2 latest repositories (Plan B)"
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all", action="store_true", help="Process all repos in rq2_build_config.csv")
    group.add_argument("--repo", type=str, help="Process a single repo_key (e.g., perwendel__spark)")
    group.add_argument("--repos", type=str, help="Process comma-separated repo_keys")
    group.add_argument("--cve", type=str, help="Process the repo for a single CVE")
    group.add_argument("--cves", type=str, help="Process repos for comma-separated CVEs")
    group.add_argument("--cve-file", type=Path, help="Process repos for CVEs in a file")
    group.add_argument("--batch", type=str, help="Process repos for CVEs in a batch (e.g., batch_01+02)")

    parser.add_argument(
        "--scope",
        choices=["full", "core-modules"],
        help="Optional filter by build scope (full or core-modules)",
    )
    parser.add_argument(
        "--only-status",
        type=str,
        help="Optional comma-separated status filter (e.g., pending,failed)",
    )
    parser.add_argument("--config-csv", type=Path, default=DEFAULT_CONFIG_CSV)
    parser.add_argument("--commits-csv", type=Path, default=DEFAULT_COMMITS_CSV)
    parser.add_argument("--root", type=Path, default=DEFAULT_LATEX_ROOT)
    parser.add_argument("--timeout", type=int, default=2700, help="Per-attempt timeout in seconds (default: 2700)")
    parser.add_argument("--resume", action="store_true", help="Reuse finalized existing CodeQL databases")
    parser.add_argument("--dry-run", action="store_true", help="Print planned commands without building")
    parser.add_argument("--no-update-csv", action="store_true", help="Do not write status/coverage back to CSV")

    args = parser.parse_args()

    config_rows = read_csv(args.config_csv)
    fieldnames = list(config_rows[0].keys()) if config_rows else []
    config_by_key = {r["repo_key"]: r for r in config_rows}

    commits_rows = read_csv(args.commits_csv)
    cve_to_key = {r["CVE"].strip(): r["repo_key"].strip() for r in commits_rows if r.get("CVE")}

    selected_keys: List[str] = []
    if args.all:
        selected_keys = [r["repo_key"] for r in config_rows]
    elif args.repo:
        selected_keys = [args.repo.strip()]
    elif args.repos:
        selected_keys = [k.strip() for k in args.repos.split(",") if k.strip()]
    elif args.batch:
        for r in commits_rows:
            if r.get("batch", "").strip() == args.batch and r["repo_key"] not in selected_keys:
                selected_keys.append(r["repo_key"])
    else:
        if args.cve:
            cves = [args.cve.strip()]
        elif args.cves:
            cves = [c.strip() for c in args.cves.split(",") if c.strip()]
        else:
            cves = [
                line.strip()
                for line in args.cve_file.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
        for cve in cves:
            key = cve_to_key.get(cve)
            if not key:
                print(f"Warning: {cve} not found in {args.commits_csv}", file=sys.stderr)
            elif key not in selected_keys:
                selected_keys.append(key)

    # Validate keys & apply optional filters
    valid_keys: List[str] = []
    for k in selected_keys:
        if k not in config_by_key:
            print(f"Warning: {k} not found in {args.config_csv}", file=sys.stderr)
            continue
        row = config_by_key[k]
        if args.scope and row.get("scope") != args.scope:
            continue
        if args.only_status:
            allowed = {s.strip() for s in args.only_status.split(",") if s.strip()}
            if row.get("status", "pending") not in allowed:
                continue
        valid_keys.append(k)

    versions = json.loads(DEP_CONFIGS_PATH.read_text(encoding="utf-8"))
    maven_settings = maven_settings_from_environment()

    print(
        f"Selected {len(valid_keys)} repository(ies) from {args.config_csv} "
        f"(root={args.root}, resume={args.resume}, dry_run={args.dry_run})",
        flush=True,
    )

    overall: List[Dict[str, Any]] = []
    for key in valid_keys:
        row = config_by_key[key]
        rep = build_single_repo(
            row,
            args.root.resolve(),
            versions,
            maven_settings,
            resume=args.resume,
            timeout=args.timeout,
            dry_run=args.dry_run,
        )
        overall.append(rep)

        if not args.dry_run:
            repo_group = args.root.resolve() / key
            repo_group.mkdir(parents=True, exist_ok=True)
            (repo_group / "build-report.json").write_text(
                json.dumps(rep, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            if not args.no_update_csv:
                row["status"] = rep["status"]
                if "java_files_extracted" in rep:
                    row["java_files_extracted"] = str(rep["java_files_extracted"])
                if "coverage" in rep:
                    row["coverage"] = str(rep["coverage"])
                write_csv_atomic(args.config_csv, fieldnames, config_rows)

    if not args.dry_run:
        summary_path = args.root.resolve() / "rq2-build-summary.json"
        summary_path.write_text(
            json.dumps(overall, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"\nSummary report: {summary_path}", flush=True)

    counts = {
        st: sum(1 for r in overall if r["status"] == st)
        for st in ("success", "failed", "skipped", "dry-run")
        if any(r["status"] == st for r in overall)
    }
    print(f"Build results ({len(overall)} total): {counts}", flush=True)
    for r in overall:
        if r["status"] in {"failed", "skipped"}:
            print(f"  - [{r['status']}] {r['repo_key']}: {r.get('error', '')}", flush=True)

    return 0 if not any(r["status"] == "failed" for r in overall) else 1


if __name__ == "__main__":
    raise SystemExit(main())
