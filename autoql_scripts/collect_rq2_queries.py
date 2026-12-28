#!/usr/bin/env python3
"""Collect and package verified CodeQL queries for RQ2 scanning.

Extracts verified ``final.ql`` queries from one or more AutoQL batch run
directories (strictly requiring ``final_status == "query_verified"`` and
``evaluation.verified == True`` per ``autoql_issta27/eval_plan.md``), checks
QLDoc metadata (``@kind``, ``@id``), copies them into a self-contained CodeQL
query pack under ``experiment/rq2_eval/queries/<method>/``, and writes
``manifest.csv`` + ``collection_summary.json``.

Usage:
    # Collect Q0 verified queries from batch_01+02
    python3 autoql_scripts/collect_rq2_queries.py \
        --method autoql_init \
        --batch-dir autoql_runs/batch-20261223-042413

    # Merge multiple batch runs into one method pack
    python3 autoql_scripts/collect_rq2_queries.py \
        --method autoql_init \
        --batch-dir autoql_runs/batch-20261223-042413 \
        --batch-dir autoql_runs/batch-20261223-190006
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_COMMITS_CSV = REPO_ROOT / "autoql_data" / "rq2_latest_commits.csv"
DEFAULT_OUTPUT_ROOT = REPO_ROOT / "experiment" / "rq2_eval" / "queries"


def parse_qldoc_metadata(ql_text: str) -> Dict[str, str]:
    """Extract standard QLDoc metadata tags from the leading doc comment."""
    meta: Dict[str, str] = {}
    m = re.search(r"/\*\*(.*?)\*/", ql_text, flags=re.S)
    if not m:
        return meta
    block = m.group(1)
    current_key: Optional[str] = None
    for raw_line in block.splitlines():
        line = re.sub(r"^\s*\*\s?", "", raw_line).strip()
        tag_match = re.match(r"^@([a-zA-Z0-9_.-]+)\s+(.*)$", line)
        if tag_match:
            current_key = tag_match.group(1).strip()
            meta[current_key] = tag_match.group(2).strip()
        elif current_key and line:
            meta[current_key] = f"{meta[current_key]} {line}".strip()
    return meta


def ensure_unique_query_id(ql_text: str, cve_id: str, seen_ids: set[str]) -> tuple[str, str, bool]:
    """Ensure the query has a non-empty unique @id so SARIF output never collides."""
    meta = parse_qldoc_metadata(ql_text)
    qid = meta.get("id", "").strip()
    modified = False

    if not qid:
        new_id = f"autoql/{cve_id.lower()}"
        # Insert @id right before closing */ of leading QLDoc block
        ql_text_new, count = re.subn(
            r"(\n\s*\*/)",
            f"\n * @id {new_id}\\1",
            ql_text,
            count=1,
        )
        if count == 1:
            ql_text = ql_text_new
            qid = new_id
            modified = True
    elif qid in seen_ids:
        new_id = f"{qid}-{cve_id.lower()}"
        ql_text_new, count = re.subn(
            r"(@id\s+)" + re.escape(qid),
            r"\g<1>" + new_id,
            ql_text,
            count=1,
        )
        if count == 1:
            ql_text = ql_text_new
            qid = new_id
            modified = True

    seen_ids.add(qid)
    return ql_text, qid, modified


def load_commits_map(csv_path: Path) -> Dict[str, Dict[str, str]]:
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        return {row["CVE"].strip(): row for row in csv.DictReader(f) if row.get("CVE")}


def discover_run_dirs(batch_dir: Path) -> List[tuple[str, Path]]:
    """Return ordered list of ``(cve_id, run_dir)`` from a batch directory."""
    summary_path = batch_dir / "summary.json"
    found: List[tuple[str, Path]] = []
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        for item in summary.get("results") or []:
            cve = (item.get("cve") or "").strip()
            out_dir = Path(item.get("output_dir") or "")
            if not out_dir.is_dir():
                candidate = batch_dir / "runs" / out_dir.name
                if candidate.is_dir():
                    out_dir = candidate
            if cve and out_dir.is_dir():
                found.append((cve, out_dir))
        if found:
            return found

    runs_dir = batch_dir / "runs"
    if runs_dir.is_dir():
        for child in sorted(runs_dir.iterdir()):
            if not child.is_dir():
                continue
            m = re.search(r"(CVE-\d{4}-\d+)", child.name)
            if m:
                found.append((m.group(1), child))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Collect verified AutoQL queries into a standardized RQ2 CodeQL pack"
    )
    parser.add_argument(
        "--method",
        required=True,
        help="Method label for output pack (e.g., autoql_init, autoql, qlcoder)",
    )
    parser.add_argument(
        "--batch-dir",
        action="append",
        required=True,
        type=Path,
        dest="batch_dirs",
        help="AutoQL batch directory (repeatable; later dirs override earlier for duplicate CVEs)",
    )
    parser.add_argument(
        "--commits-csv",
        type=Path,
        default=DEFAULT_COMMITS_CSV,
        help=f"RQ2 latest-commits CSV (default: {DEFAULT_COMMITS_CSV})",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help=f"Output root directory (default: {DEFAULT_OUTPUT_ROOT})",
    )
    parser.add_argument(
        "--cve-file",
        type=Path,
        help="Optional CVE list file to restrict collection",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Remove existing files in the target method pack before collecting",
    )

    args = parser.parse_args()

    commits_map = load_commits_map(args.commits_csv)
    allowed_cves: Optional[set[str]] = None
    if args.cve_file:
        allowed_cves = {
            line.strip()
            for line in args.cve_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }

    pack_dir = (args.output_root / args.method).resolve()
    if args.clean and pack_dir.exists():
        shutil.rmtree(pack_dir)
    pack_dir.mkdir(parents=True, exist_ok=True)

    # Deduplicate CVEs across batch dirs (later batch_dir wins if same CVE appears twice)
    ordered_runs: Dict[str, Path] = {}
    for bdir in args.batch_dirs:
        bdir_resolved = bdir.resolve()
        if not bdir_resolved.is_dir():
            print(f"Error: batch directory does not exist: {bdir_resolved}", file=sys.stderr)
            return 1
        for cve_id, run_dir in discover_run_dirs(bdir_resolved):
            if allowed_cves is not None and cve_id not in allowed_cves:
                continue
            ordered_runs[cve_id] = run_dir

    manifest_rows: List[Dict[str, str]] = []
    skipped: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()

    for cve_id, run_dir in ordered_runs.items():
        res_path = run_dir / "result.json"
        if not res_path.is_file():
            skipped.append({"cve_id": cve_id, "run_dir": str(run_dir), "reason": "missing result.json"})
            continue

        res = json.loads(res_path.read_text(encoding="utf-8"))
        final_status = str(res.get("final_status") or "")
        ev = res.get("evaluation") or {}
        verified = bool(ev.get("verified"))
        final_ql = run_dir / "final.ql"
        if not final_ql.is_file() and res.get("final_query_path"):
            cand = Path(res["final_query_path"])
            if cand.is_file():
                final_ql = cand

        if final_status != "query_verified" or not verified:
            skipped.append({
                "cve_id": cve_id,
                "run_dir": str(run_dir),
                "reason": f"not verified (final_status={final_status!r}, evaluation.verified={verified})",
            })
            continue

        if not final_ql.is_file():
            skipped.append({
                "cve_id": cve_id,
                "run_dir": str(run_dir),
                "reason": "verified status but final.ql is missing",
            })
            continue

        if cve_id not in commits_map:
            skipped.append({
                "cve_id": cve_id,
                "run_dir": str(run_dir),
                "reason": f"not present in {args.commits_csv.name}",
            })
            continue

        raw_ql = final_ql.read_text(encoding="utf-8")
        meta = parse_qldoc_metadata(raw_ql)
        qkind = meta.get("kind", "").strip()
        if qkind not in {"problem", "path-problem"}:
            skipped.append({
                "cve_id": cve_id,
                "run_dir": str(run_dir),
                "reason": f"unsupported or missing @kind ({qkind!r})",
            })
            continue

        ql_text, qid, id_rewritten = ensure_unique_query_id(raw_ql, cve_id, seen_ids)
        dest_ql = pack_dir / f"{cve_id}.ql"
        dest_ql.write_text(ql_text, encoding="utf-8")

        cinfo = commits_map[cve_id]
        buggy_alerts = (ev.get("buggy") or {}).get("num_results")
        fixed_alerts = (ev.get("fixed") or {}).get("num_results")

        manifest_rows.append({
            "cve_id": cve_id,
            "cwe_id": cinfo["CWE"],
            "repo_key": cinfo["repo_key"],
            "repo_url": cinfo["repo_url"],
            "latest_commit": cinfo["latest_commit"],
            "batch": cinfo["batch"],
            "method": args.method,
            "workflow_stage": str(res.get("workflow_stage") or ""),
            "generation_phase": str(res.get("generation_phase") or ""),
            "gen_attempts": str(res.get("gen_attempts") if res.get("gen_attempts") is not None else ""),
            "query_kind": qkind,
            "query_id": qid,
            "query_name": meta.get("name", ""),
            "orig_buggy_alerts": "" if buggy_alerts is None else str(buggy_alerts),
            "orig_fixed_alerts": "" if fixed_alerts is None else str(fixed_alerts),
            "id_rewritten": str(id_rewritten).lower(),
            "source_run_dir": str(run_dir),
            "source_ql_path": str(final_ql),
            "ql_path": str(dest_ql),
        })

    # Write qlpack.yml for self-contained CodeQL analysis
    pack_name = re.sub(r"[^a-z0-9-]", "-", args.method.lower()).strip("-") or "custom"
    qlpack_path = pack_dir / "qlpack.yml"
    qlpack_path.write_text(
        f"name: autoql/rq2-{pack_name}\n"
        f"version: 0.0.1\n"
        f"dependencies:\n"
        f'  codeql/java-all: "*"\n',
        encoding="utf-8",
    )

    manifest_path = pack_dir / "manifest.csv"
    fieldnames = [
        "cve_id", "cwe_id", "repo_key", "repo_url", "latest_commit", "batch",
        "method", "workflow_stage", "generation_phase", "gen_attempts",
        "query_kind", "query_id", "query_name",
        "orig_buggy_alerts", "orig_fixed_alerts", "id_rewritten",
        "source_run_dir", "source_ql_path", "ql_path",
    ]
    with manifest_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(manifest_rows)

    summary = {
        "method": args.method,
        "collected_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "batch_dirs": [str(b.resolve()) for b in args.batch_dirs],
        "commits_csv": str(args.commits_csv.resolve()),
        "pack_dir": str(pack_dir),
        "manifest_path": str(manifest_path),
        "total_inspected": len(ordered_runs),
        "collected_count": len(manifest_rows),
        "unique_repos": len({r["repo_key"] for r in manifest_rows}),
        "skipped_count": len(skipped),
        "skipped": skipped,
    }
    summary_path = pack_dir / "collection_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"Collected {len(manifest_rows)}/{len(ordered_runs)} verified queries into {pack_dir}")
    print(f"  Unique repos covered: {summary['unique_repos']}")
    print(f"  Manifest: {manifest_path}")
    print(f"  QLPack:   {qlpack_path}")
    if skipped:
        print(f"  Skipped ({len(skipped)}):")
        for s in skipped:
            print(f"    - {s['cve_id']}: {s['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
