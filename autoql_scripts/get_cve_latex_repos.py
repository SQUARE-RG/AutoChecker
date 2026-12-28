#!/usr/bin/env python3
"""
Clone the latest default-branch commit of each unique CVE repository for RQ2.

Reads ``autoql_data/rq2_latest_commits.csv``, deduplicates CVEs by ``repo_key``
(``<owner>__<repo>``), and performs a shallow single-commit clone (``--depth=1``)
of ``latest_commit`` into ``cves_latex_repo/<repo_key>/<repo_name>``.

Usage:
    # Clone all unique repositories in rq2_latest_commits.csv
    python3 autoql_scripts/get_cve_latex_repos.py --all

    # Clone repositories corresponding to specific CVE(s)
    python3 autoql_scripts/get_cve_latex_repos.py --cve CVE-2018-9159
    python3 autoql_scripts/get_cve_latex_repos.py --cves CVE-2018-9159,CVE-2016-9177
    python3 autoql_scripts/get_cve_latex_repos.py --cve-file autoql_data/run_batch_cve/batch_01+02.txt

    # Clone repositories for a specific batch or repo_key(s)
    python3 autoql_scripts/get_cve_latex_repos.py --batch batch_01+02
    python3 autoql_scripts/get_cve_latex_repos.py --repo apache__tomcat

    # Clone with parallel workers
    python3 autoql_scripts/get_cve_latex_repos.py --all --jobs 4

    # Force re-clone even if the target directory already exists
    python3 autoql_scripts/get_cve_latex_repos.py --repo apache__tomcat --force
"""

from __future__ import annotations

import argparse
import csv
import json
import selectors
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CSV_PATH = REPO_ROOT / "autoql_data" / "rq2_latest_commits.csv"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "cves_latex_repo"


def stream_git_command(
    cmd: Sequence[str],
    cwd: Optional[Path] = None,
    prefix: str = "",
    check: bool = True,
    quiet: bool = False,
) -> subprocess.CompletedProcess:
    """Run a git command, optionally streaming progress output live."""
    if quiet:
        result = subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
        )
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                returncode=result.returncode,
                cmd=list(cmd),
                output=result.stdout,
                stderr=result.stderr,
            )
        return result

    process = subprocess.Popen(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=0,
    )

    selector = selectors.DefaultSelector()
    buffers: Dict[str, str] = {}

    if process.stdout is not None:
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        buffers["stdout"] = ""
    if process.stderr is not None:
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        buffers["stderr"] = ""

    stdout_chunks: List[str] = []
    stderr_chunks: List[str] = []

    while selector.get_map():
        for key, _ in selector.select():
            stream = key.fileobj
            stream_name = key.data
            chunk = stream.read(1)

            if chunk == "":
                remaining = buffers[stream_name]
                if remaining:
                    line = f"{prefix}{remaining}" if prefix else remaining
                    print(line, flush=True)
                    if stream_name == "stdout":
                        stdout_chunks.append(remaining)
                    else:
                        stderr_chunks.append(remaining)
                selector.unregister(stream)
                stream.close()
                continue

            buffers[stream_name] += chunk

            if chunk in ("\n", "\r"):
                text = buffers[stream_name].rstrip("\r\n")
                if text:
                    line = f"{prefix}{text}" if prefix else text
                    print(line, flush=True)
                    if stream_name == "stdout":
                        stdout_chunks.append(text + "\n")
                    else:
                        stderr_chunks.append(text + "\n")
                buffers[stream_name] = ""

    returncode = process.wait()
    stdout_text = "".join(stdout_chunks)
    stderr_text = "".join(stderr_chunks)

    if check and returncode != 0:
        raise subprocess.CalledProcessError(
            returncode=returncode,
            cmd=list(cmd),
            output=stdout_text,
            stderr=stderr_text,
        )

    return subprocess.CompletedProcess(
        args=list(cmd),
        returncode=returncode,
        stdout=stdout_text,
        stderr=stderr_text,
    )


def canonical_remote(url: str) -> str:
    """Normalize a GitHub remote URL for comparison."""
    return url.strip().rstrip("/").removesuffix(".git").lower()


def derive_repo_key_and_name(repo_url: str, explicit_key: str = "") -> tuple[str, str]:
    """Return ``(repo_key, repo_name)`` for a repository URL."""
    cleaned = repo_url.strip().rstrip("/").removesuffix(".git")
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Cannot extract owner/repo from URL: {repo_url!r}")
    owner, repo_name = parts[-2], parts[-1]
    repo_key = explicit_key.strip() or f"{owner}__{repo_name}"
    return repo_key, repo_name


def load_latest_commits_csv(
    csv_path: Path,
) -> tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Load CSV and aggregate CVEs by ``repo_key``.

    Returns:
        ``(repos_by_key, cve_to_repo_key)``
    """
    repos: Dict[str, Dict[str, Any]] = {}
    cve_to_repo: Dict[str, str] = {}

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        required = {"CWE", "CVE", "latest_commit", "repo_url"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(
                f"CSV {csv_path} is missing required column(s): {', '.join(sorted(missing))}"
            )

        for row in reader:
            cve_id = (row.get("CVE") or "").strip()
            if not cve_id:
                continue
            repo_url = (row.get("repo_url") or "").strip()
            latest_commit = (row.get("latest_commit") or "").strip()
            repo_key, repo_name = derive_repo_key_and_name(
                repo_url, row.get("repo_key") or ""
            )

            cve_to_repo[cve_id] = repo_key
            cve_entry = {
                "cve_id": cve_id,
                "cwe_id": (row.get("CWE") or "").strip(),
                "buggy_commit": (row.get("buggy_commit") or "").strip(),
                "fix_commit": (row.get("fix_commit") or "").strip(),
                "batch": (row.get("batch") or "").strip(),
            }

            if repo_key not in repos:
                repos[repo_key] = {
                    "repo_key": repo_key,
                    "repo_name": repo_name,
                    "repo_url": repo_url,
                    "default_branch": (row.get("default_branch") or "").strip(),
                    "latest_commit": latest_commit,
                    "latest_commit_date": (row.get("latest_commit_date") or "").strip(),
                    "notes": (row.get("notes") or "").strip(),
                    "cves": [cve_entry],
                    "batches": [cve_entry["batch"]] if cve_entry["batch"] else [],
                }
            else:
                existing = repos[repo_key]
                if existing["latest_commit"] != latest_commit:
                    raise ValueError(
                        f"Conflicting latest_commit for {repo_key}: "
                        f"{existing['latest_commit']} vs {latest_commit} ({cve_id})"
                    )
                if canonical_remote(existing["repo_url"]) != canonical_remote(repo_url):
                    raise ValueError(
                        f"Conflicting repo_url for {repo_key}: "
                        f"{existing['repo_url']} vs {repo_url} ({cve_id})"
                    )
                existing["cves"].append(cve_entry)
                if cve_entry["batch"] and cve_entry["batch"] not in existing["batches"]:
                    existing["batches"].append(cve_entry["batch"])

    return repos, cve_to_repo


def git_rev_parse(repo_dir: Path, rev: str) -> Optional[str]:
    """Return resolved commit SHA or None if unavailable."""
    res = subprocess.run(
        ["git", "rev-parse", f"{rev}^{{commit}}"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def git_remote_url(repo_dir: Path) -> Optional[str]:
    """Return origin remote URL or None."""
    res = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout.strip()


def is_repo_at_commit(repo_dir: Path, repo_url: str, expected_commit: str) -> bool:
    """Return True if repo_dir is already a valid checkout at expected_commit."""
    if not (repo_dir / ".git").exists():
        return False
    head = git_rev_parse(repo_dir, "HEAD")
    if head != expected_commit:
        return False
    origin = git_remote_url(repo_dir)
    if not origin or canonical_remote(origin) != canonical_remote(repo_url):
        return False
    return True


def clone_single_commit(
    repo_url: str,
    target_commit: str,
    dest_dir: Path,
    default_branch: str = "",
    quiet: bool = False,
) -> bool:
    """Shallow-clone ONLY ``target_commit`` into ``dest_dir``.

    Clones into a sibling temporary directory first and atomically renames on
    success so interrupted downloads never leave a broken repository directory.
    """
    tmp_dir = dest_dir.parent / f".{dest_dir.name}.tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        subprocess.run(
            ["git", "init", "-q"],
            cwd=str(tmp_dir),
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "remote", "add", "origin", repo_url],
            cwd=str(tmp_dir),
            check=True,
            capture_output=True,
            text=True,
        )

        # Primary path: shallow single-commit fetch by exact SHA.
        fetched = False
        try:
            stream_git_command(
                [
                    "git", "fetch",
                    "--depth=1",
                    "--no-tags",
                    "--progress",
                    "origin",
                    target_commit,
                ],
                cwd=tmp_dir,
                prefix=f"    [fetch {target_commit[:12]}] ",
                quiet=quiet,
            )
            fetched = git_rev_parse(tmp_dir, target_commit) == target_commit
        except subprocess.CalledProcessError as e:
            if not quiet:
                print(
                    f"  Warning: direct depth-1 SHA fetch failed ({(e.stderr or '').strip() or e}); "
                    "trying branch fallback...",
                    flush=True,
                )

        # Fallback 1: depth-1 fetch of default branch.
        if not fetched and default_branch:
            try:
                stream_git_command(
                    [
                        "git", "fetch",
                        "--depth=1",
                        "--no-tags",
                        "--progress",
                        "origin",
                        default_branch,
                    ],
                    cwd=tmp_dir,
                    prefix=f"    [fetch {default_branch}] ",
                    quiet=quiet,
                )
                fetched = git_rev_parse(tmp_dir, target_commit) == target_commit
            except subprocess.CalledProcessError as e:
                if not quiet:
                    print(
                        f"  Warning: depth-1 branch fetch failed: {(e.stderr or '').strip() or e}",
                        flush=True,
                    )

        # Fallback 2: blobless fetch of default branch.
        if not fetched:
            ref_target = default_branch or "HEAD"
            if not quiet:
                print(f"  Falling back to blobless fetch of {ref_target}...", flush=True)
            stream_git_command(
                [
                    "git", "fetch",
                    "--filter=blob:none",
                    "--no-tags",
                    "--progress",
                    "origin",
                    ref_target,
                ],
                cwd=tmp_dir,
                prefix="    [fetch-fallback] ",
                quiet=quiet,
            )
            fetched = git_rev_parse(tmp_dir, target_commit) == target_commit

        if not fetched:
            print(f"  Error: target commit {target_commit} unavailable in {repo_url}", flush=True)
            return False

        stream_git_command(
            ["git", "checkout", "--detach", "--progress", target_commit],
            cwd=tmp_dir,
            prefix="    [checkout] ",
            quiet=quiet,
        )

        checked_out = git_rev_parse(tmp_dir, "HEAD")
        if checked_out != target_commit:
            print(
                f"  Error: checked out HEAD {checked_out} does not match expected {target_commit}",
                flush=True,
            )
            return False

        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        tmp_dir.rename(dest_dir)
        return True

    except subprocess.CalledProcessError as e:
        print(f"  Error cloning {repo_url}@{target_commit[:12]}: {e.stderr or e}", flush=True)
        return False
    except Exception as e:
        print(f"  Error cloning {repo_url}@{target_commit[:12]}: {e}", flush=True)
        return False
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def write_repo_metadata(repo_group_dir: Path, repo_info: Dict[str, Any], repo_dir: Path) -> None:
    """Write reproducibility metadata alongside the cloned repository."""
    meta = {
        "repo_key": repo_info["repo_key"],
        "repo_name": repo_info["repo_name"],
        "repo_url": repo_info["repo_url"],
        "default_branch": repo_info["default_branch"],
        "latest_commit": repo_info["latest_commit"],
        "latest_commit_date": repo_info["latest_commit_date"],
        "notes": repo_info["notes"],
        "batches": repo_info["batches"],
        "cves": repo_info["cves"],
        "repo_dir": str(repo_dir),
        "cloned_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    meta_path = repo_group_dir / "latest_repo_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def process_repo(
    repo_key: str,
    repo_info: Dict[str, Any],
    output_dir: Path,
    force: bool = False,
    quiet: bool = False,
) -> tuple[str, bool, str]:
    """Clone only the latest commit for a single repository into output_dir/<repo_key>/<repo_name>."""
    cve_ids = [c["cve_id"] for c in repo_info["cves"]]
    repo_url = repo_info["repo_url"]
    latest_commit = repo_info["latest_commit"]
    repo_name = repo_info["repo_name"]
    default_branch = repo_info["default_branch"]

    if not quiet:
        print(f"\nProcessing {repo_key} (CVEs: {', '.join(cve_ids)})...", flush=True)

    if not repo_url:
        return repo_key, False, "missing repo_url"
    if not latest_commit:
        return repo_key, False, "missing latest_commit"

    repo_group_dir = output_dir / repo_key
    repo_group_dir.mkdir(parents=True, exist_ok=True)
    repo_dir = repo_group_dir / repo_name

    if not force and is_repo_at_commit(repo_dir, repo_url, latest_commit):
        write_repo_metadata(repo_group_dir, repo_info, repo_dir)
        msg = f"already complete @ {latest_commit[:12]}"
        if not quiet:
            print(f"  Already complete: {repo_dir} @ {latest_commit[:12]}", flush=True)
        return repo_key, True, msg

    if repo_dir.exists() and not force:
        current_head = git_rev_parse(repo_dir, "HEAD")
        current_origin = git_remote_url(repo_dir)
        msg = (
            f"existing repo mismatch (found {current_origin}@{current_head}, "
            f"expected {repo_url}@{latest_commit[:12]}); pass --force to re-clone"
        )
        print(f"  [{repo_key}] {msg}", flush=True)
        return repo_key, False, msg

    if not quiet:
        print(
            f"  Cloning {repo_url} @ {latest_commit[:12]} (depth=1) into {repo_dir}...",
            flush=True,
        )
    ok = clone_single_commit(
        repo_url=repo_url,
        target_commit=latest_commit,
        dest_dir=repo_dir,
        default_branch=default_branch,
        quiet=quiet,
    )
    if not ok:
        return repo_key, False, "clone/fetch/checkout failed"

    write_repo_metadata(repo_group_dir, repo_info, repo_dir)
    if not quiet:
        print(f"  Complete: {repo_dir} @ {latest_commit[:12]}", flush=True)
    return repo_key, True, f"cloned @ {latest_commit[:12]}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Shallow-clone the latest commit for each unique CVE repository into "
            "cves_latex_repo/<owner>__<repo>/"
        )
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--all",
        action="store_true",
        help="Clone all unique repositories in the CSV",
    )
    group.add_argument(
        "--repo",
        type=str,
        help="Clone a single repository by repo_key (e.g., apache__tomcat)",
    )
    group.add_argument(
        "--repos",
        type=str,
        help="Clone multiple repositories by comma-separated repo_keys",
    )
    group.add_argument(
        "--cve",
        type=str,
        help="Clone the repository for a single CVE (e.g., CVE-2018-9159)",
    )
    group.add_argument(
        "--cves",
        type=str,
        help="Clone repositories for comma-separated CVEs",
    )
    group.add_argument(
        "--cve-file",
        type=str,
        help="Clone repositories for CVEs listed in a file (one CVE ID per line)",
    )
    group.add_argument(
        "--batch",
        type=str,
        help="Clone repositories for all CVEs matching the given batch in the CSV",
    )

    parser.add_argument(
        "--csv",
        type=Path,
        default=DEFAULT_CSV_PATH,
        help=f"Path to latest-commits CSV (default: {DEFAULT_CSV_PATH})",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Base directory for cloned repositories (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=1,
        help="Number of concurrent clones (default: 1; >1 switches to compact progress logs)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-clone repository even if it already exists",
    )

    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be >= 1")

    print(f"Loading latest commits CSV: {args.csv}", flush=True)
    repos_by_key, cve_to_repo = load_latest_commits_csv(args.csv)
    print(
        f"Loaded {len(cve_to_repo)} CVEs mapped to {len(repos_by_key)} unique repositories",
        flush=True,
    )

    requested_keys: List[str] = []
    missing_items: List[str] = []

    if args.all:
        requested_keys = list(repos_by_key.keys())
    elif args.repo:
        key = args.repo.strip()
        if key in repos_by_key:
            requested_keys = [key]
        else:
            missing_items.append(key)
    elif args.repos:
        for key in (x.strip() for x in args.repos.split(",") if x.strip()):
            if key in repos_by_key:
                if key not in requested_keys:
                    requested_keys.append(key)
            else:
                missing_items.append(key)
    elif args.batch:
        requested_keys = [
            k for k, info in repos_by_key.items() if args.batch in info["batches"]
        ]
        if not requested_keys:
            print(f"Error: No repositories found for batch {args.batch!r}", flush=True)
            return 1
    else:
        if args.cve:
            cves = [args.cve.strip()]
        elif args.cves:
            cves = [c.strip() for c in args.cves.split(",") if c.strip()]
        else:
            with open(args.cve_file, "r", encoding="utf-8") as f:
                cves = [
                    line.strip()
                    for line in f
                    if line.strip() and not line.strip().startswith("#")
                ]
        for cve in cves:
            key = cve_to_repo.get(cve)
            if key is None:
                missing_items.append(cve)
            elif key not in requested_keys:
                requested_keys.append(key)

    for item in missing_items:
        print(f"Warning: {item} not found in {args.csv}", flush=True)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"\nWill process {len(requested_keys)} unique repository(ies) -> {args.output_dir}"
        + (f" (jobs={args.jobs})" if args.jobs > 1 else ""),
        flush=True,
    )
    if args.force:
        print("Force mode enabled - will re-clone existing repositories", flush=True)

    results: Dict[str, tuple[bool, str]] = {}
    if args.jobs == 1:
        for key in requested_keys:
            k, ok, msg = process_repo(
                key, repos_by_key[key], args.output_dir, force=args.force, quiet=False
            )
            results[k] = (ok, msg)
    else:
        with ThreadPoolExecutor(max_workers=args.jobs) as executor:
            futures = {
                executor.submit(
                    process_repo,
                    key,
                    repos_by_key[key],
                    args.output_dir,
                    args.force,
                    True,
                ): key
                for key in requested_keys
            }
            done_count = 0
            total = len(futures)
            for fut in as_completed(futures):
                done_count += 1
                k, ok, msg = fut.result()
                results[k] = (ok, msg)
                status = "OK" if ok else "FAIL"
                cves_str = ",".join(c["cve_id"] for c in repos_by_key[k]["cves"])
                print(
                    f"  [{done_count:2d}/{total}] {status:4s} {k:42s} ({msg}) [{cves_str}]",
                    flush=True,
                )

    successful = sum(1 for ok, _ in results.values() if ok)
    failed_keys = [k for k, (ok, _) in results.items() if not ok]

    print("\n" + "=" * 60)
    print("Summary:")
    print(f"  Total repositories processed: {len(results)}")
    print(f"  Successful: {successful}")
    print(f"  Failed: {len(failed_keys)}")
    if missing_items:
        print(f"  Missing from CSV: {len(missing_items)} ({', '.join(missing_items)})")

    if failed_keys:
        print("\nFailed repositories:")
        for k in failed_keys:
            print(f"  - {k}: {results[k][1]}")

    return 0 if (not failed_keys and not missing_items) else 1


if __name__ == "__main__":
    sys.exit(main())
