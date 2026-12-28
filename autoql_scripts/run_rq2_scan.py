#!/usr/bin/env python3
"""Unified RQ2 offline scanner, SARIF parser, and audit-table generator.

Evaluates synthesized queries (``autoql_init``, ``autoql``, ``qlcoder``, ...)
and/or official CodeQL 2.23.3 CWE queries (``official_codeql``) on the latest
built CodeQL databases under ``cves_latex_repo/<repo_key>/codeql-db``.

Design aligns with ``autoql_issta27/eval_plan.md`` (RQ2 & Section 4.4):
- Default 1-to-1 same-repo scanning (``CVE -> repo_key``).
- Uniform CodeQL 2.23.3 execution with per-query wall timeout (default 300s)
  and ``--sarif-add-snippets``.
- Automatic SARIF extraction into:
  1. ``scan_summary.csv`` (per-query / per-repo alert counts & timings)
  2. ``alerts_for_audit.csv`` (dual-reviewer audit sheet with automatic
     ``(file, sink_method)`` deduplication and deterministic 50-alert sampling
     when a query exceeds 50 alerts in a single repository)
  3. ``audit_report.md`` (human-readable Markdown with source context & paths)
- Built-in ``--compare`` mode to produce a side-by-side comparison across
  methods (e.g., ``autoql_init,official_codeql``).

Usage:
    # Scan all collected autoql_init queries (1-to-1 same-repo)
    python3 autoql_scripts/run_rq2_scan.py --method autoql_init

    # Scan official CodeQL CWE queries on the exact same (repo_key, CWE) set
    python3 autoql_scripts/run_rq2_scan.py --method official_codeql \
        --reference-manifest experiment/rq2_eval/queries/autoql_init/manifest.csv

    # Compare methods side-by-side
    python3 autoql_scripts/run_rq2_scan.py --compare autoql_init,official_codeql
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "autoql_data"
DEFAULT_COMMITS_CSV = DATA_DIR / "rq2_latest_commits.csv"
DEFAULT_BUILD_CONFIG_CSV = DATA_DIR / "rq2_build_config.csv"
DEFAULT_LATEX_ROOT = REPO_ROOT / "cves_latex_repo"
DEFAULT_EVAL_ROOT = REPO_ROOT / "experiment" / "rq2_eval"
CODEQL = Path(os.environ.get("CODEQL_BIN", "/opt/codeql-bundle-2.23.3/codeql"))
CODEQL_SEARCH_PATH = CODEQL.parent / "qlpacks"


def normalize_cwe(cwe: str) -> str:
    """Normalize CWE-22 -> CWE-022, CWE-20 -> CWE-020, etc."""
    cwe = (cwe or "").strip().upper()
    m = re.match(r"^CWE-(\d+)$", cwe)
    if not m:
        return cwe
    num = int(m.group(1))
    return f"CWE-{num:03d}"


def find_official_java_cwe_root() -> Path:
    candidates = sorted((CODEQL_SEARCH_PATH / "codeql" / "java-queries").glob("*/Security/CWE"))
    if not candidates:
        raise FileNotFoundError(
            f"Could not locate codeql/java-queries/*/Security/CWE under {CODEQL_SEARCH_PATH}"
        )
    return candidates[-1]


def parse_qldoc_meta(ql_path: Path) -> Dict[str, str]:
    text = ql_path.read_text(encoding="utf-8", errors="ignore")[:2500]
    m = re.search(r"/\*\*(.*?)\*/", text, flags=re.S)
    if not m:
        return {}
    meta: Dict[str, str] = {}
    cur: Optional[str] = None
    for raw in m.group(1).splitlines():
        line = re.sub(r"^\s*\*\s?", "", raw).strip()
        tm = re.match(r"^@([a-zA-Z0-9_.-]+)\s+(.*)$", line)
        if tm:
            cur = tm.group(1).strip()
            meta[cur] = tm.group(2).strip()
        elif cur and line:
            meta[cur] = f"{meta[cur]} {line}".strip()
    return meta


def resolve_official_cwe_queries(cwe_id: str, cwe_root: Path) -> List[Path]:
    """Return official security alert queries (@kind problem/path-problem) for a CWE."""
    norm = normalize_cwe(cwe_id)
    cwe_dir = cwe_root / norm
    if not cwe_dir.is_dir():
        return []
    selected: List[Path] = []
    for ql in sorted(cwe_dir.rglob("*.ql")):
        meta = parse_qldoc_meta(ql)
        kind = meta.get("kind", "").strip()
        prec = meta.get("precision", "").strip().lower()
        if kind not in {"problem", "path-problem"}:
            continue
        # Exclude diagnostic/audit-only low-precision queries (e.g., CWE-020 ExternalAPIs)
        if prec == "low":
            continue
        selected.append(ql)
    return selected


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, fieldnames: List[str], rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def clean_sarif_message(msg: str) -> str:
    """Replace SARIF markdown link placeholders [text](idx) and dedup repeated lines."""
    cleaned = re.sub(r"\[([^\]]+)\]\(\d+\)", r"\1", msg or "").strip()
    seen: List[str] = []
    for line in cleaned.splitlines():
        s = line.strip()
        if s and s not in seen:
            seen.append(s)
    return "\n".join(seen)


_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|protected|private|static|final|synchronized|abstract|native|default|strictfp)\s+)*"
    r"(?:<[^>]+>\s+)?"
    r"(?:[\w$\[\]<>.,?\s]+?\s+)?"
    r"([A-Za-z_$][\w$]*)\s*\([^;{}]*\)\s*(?:throws\s+[\w$.,\s]+)?\s*\{"
)
_CONTROL_KEYWORDS = {"if", "for", "while", "switch", "catch", "synchronized", "try", "else", "do"}


def find_enclosing_method(repo_dir: Optional[Path], rel_file: str, line_no: int) -> str:
    """Best-effort heuristic to find enclosing Java method name for (file, sink_method) dedup."""
    if not repo_dir or not rel_file or line_no <= 0:
        return ""
    src_path = repo_dir / rel_file
    if not src_path.is_file():
        return ""
    try:
        lines = src_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    idx = min(line_no, len(lines)) - 1
    # Walk backwards tracking net brace depth so we only match enclosing scopes
    depth = 0
    for i in range(idx, max(-1, idx - 250), -1):
        line = lines[i]
        # Strip string literals & line comments roughly
        stripped = re.sub(r"//.*", "", line)
        opens = stripped.count("{")
        closes = stripped.count("}")
        if i < idx:
            depth += closes - opens
        if depth <= 0 and opens > 0:
            # Check single-line or 2-line joined signature
            candidate = stripped
            if "(" not in candidate and i > 0:
                candidate = lines[i - 1].strip() + " " + candidate.strip()
            m = _METHOD_RE.match(candidate)
            if m:
                name = m.group(1)
                if name not in _CONTROL_KEYWORDS:
                    return name
    return ""


def read_code_context(repo_dir: Optional[Path], rel_file: str, line_no: int, radius: int = 5) -> str:
    if not repo_dir or not rel_file or line_no <= 0:
        return ""
    src_path = repo_dir / rel_file
    if not src_path.is_file():
        return ""
    try:
        lines = src_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    start = max(1, line_no - radius)
    end = min(len(lines), line_no + radius)
    out = []
    for ln in range(start, end + 1):
        marker = ">>" if ln == line_no else "  "
        out.append(f"{marker} {ln:5d} | {lines[ln - 1]}")
    return "\n".join(out)


def extract_code_flow_summary(result: Dict[str, Any]) -> str:
    """Summarize the first SARIF codeFlow (source -> ... -> sink) if present."""
    flows = result.get("codeFlows") or []
    if not flows:
        return ""
    tfs = (flows[0].get("threadFlows") or [])
    if not tfs:
        return ""
    locs = tfs[0].get("locations") or []
    steps: List[str] = []
    for loc_wrap in locs:
        loc = loc_wrap.get("location") or {}
        ploc = loc.get("physicalLocation") or {}
        uri = (ploc.get("artifactLocation") or {}).get("uri") or ""
        ln = (ploc.get("region") or {}).get("startLine") or 0
        msg = clean_sarif_message((loc.get("message") or {}).get("text") or "")
        short_file = Path(uri).name if uri else "?"
        step = f"{short_file}:{ln}" + (f" ({msg[:45]})" if msg else "")
        steps.append(step)
    if len(steps) <= 6:
        return " -> ".join(steps)
    return " -> ".join(steps[:3] + [f"...({len(steps) - 5} steps)..."] + steps[-2:])


def parse_sarif_alerts(
    sarif_path: Path,
    *,
    method: str,
    cve_id: str,
    cwe_id: str,
    repo_key: str,
    latest_commit: str,
    repo_dir: Optional[Path],
    sample_cap: int = 50,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Parse SARIF results, deduplicate by (file, enclosing_method/line), and sample if >50.

    Returns ``(alert_rows, dedup_count, sampled_count)``.
    """
    data = json.loads(sarif_path.read_text(encoding="utf-8"))
    raw_alerts: List[Dict[str, Any]] = []

    for run in data.get("runs") or []:
        rule_levels: Dict[str, str] = {}
        driver = (run.get("tool") or {}).get("driver") or {}
        for rule in driver.get("rules") or []:
            rid = rule.get("id") or ""
            lvl = (rule.get("defaultConfiguration") or {}).get("level") or ""
            if rid:
                rule_levels[rid] = lvl

        for idx, res in enumerate(run.get("results") or [], start=1):
            rule_id = res.get("ruleId") or ""
            level = res.get("level") or rule_levels.get(rule_id) or "warning"
            msg = clean_sarif_message((res.get("message") or {}).get("text") or "")
            locs = res.get("locations") or []
            uri = ""
            start_line = 0
            end_line = 0
            snippet = ""
            if locs:
                ploc = locs[0].get("physicalLocation") or {}
                uri = (ploc.get("artifactLocation") or {}).get("uri") or ""
                reg = ploc.get("region") or {}
                start_line = int(reg.get("startLine") or 0)
                end_line = int(reg.get("endLine") or start_line)
                snippet = ((reg.get("snippet") or {}).get("text") or "").strip()
                if not snippet:
                    ctx = (ploc.get("contextRegion") or {}).get("snippet") or {}
                    snippet = (ctx.get("text") or "").strip()

            enclosing = find_enclosing_method(repo_dir, uri, start_line)
            # eval_plan.md: deduplicate by (file, sink method); fall back to (file, line)
            dedup_key = f"{uri}::{enclosing}" if enclosing else f"{uri}:{start_line}"
            flow_summary = extract_code_flow_summary(res)

            raw_alerts.append({
                "alert_uid": f"{method}__{cve_id}__{repo_key}__{idx:04d}",
                "method": method,
                "cve_id": cve_id,
                "cwe_id": cwe_id,
                "repo_key": repo_key,
                "latest_commit": latest_commit,
                "rule_id": rule_id,
                "level": level,
                "file": uri,
                "start_line": start_line,
                "end_line": end_line,
                "enclosing_method": enclosing,
                "dedup_key": dedup_key,
                "is_dedup_representative": "false",
                "sampled_for_audit": "false",
                "message": msg,
                "code_flow_summary": flow_summary,
                "snippet": snippet.replace("\r\n", "\n"),
                "reviewer1_verdict": "",
                "reviewer2_verdict": "",
                "final_verdict": "",
                "is_new_vuln": "",
                "vuln_group_id": "",
                "audit_notes": "",
            })

    # Mark first occurrence of each dedup_key as representative
    seen_keys: set[str] = set()
    rep_indices: List[int] = []
    for i, row in enumerate(raw_alerts):
        dk = row["dedup_key"]
        if dk not in seen_keys:
            seen_keys.add(dk)
            row["is_dedup_representative"] = "true"
            rep_indices.append(i)

    # Apply eval_plan.md >50 alert protocol deterministically
    if len(rep_indices) <= sample_cap:
        sampled_indices = rep_indices
    else:
        rng = random.Random(f"{method}:{cve_id}:{repo_key}:rq2-seed-42")
        sampled_indices = sorted(rng.sample(rep_indices, sample_cap))

    for i in sampled_indices:
        raw_alerts[i]["sampled_for_audit"] = "true"

    return raw_alerts, len(rep_indices), len(sampled_indices)


def build_scan_jobs(
    method: str,
    *,
    eval_root: Path,
    commits_csv: Path,
    reference_manifest: Optional[Path],
    batch: Optional[str],
    cve_file: Optional[Path],
    cves_filter: Optional[List[str]],
) -> List[Dict[str, Any]]:
    """Build ordered list of 1-to-1 same-repo scan jobs."""
    commits_rows = read_csv(commits_csv)
    commits_by_cve = {r["CVE"].strip(): r for r in commits_rows if r.get("CVE")}

    allowed_cves: Optional[set[str]] = None
    if cves_filter:
        allowed_cves = set(cves_filter)
    elif cve_file:
        allowed_cves = {
            line.strip()
            for line in cve_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
    elif batch:
        allowed_cves = {
            r["CVE"].strip() for r in commits_rows if r.get("batch", "").strip() == batch
        }

    jobs: List[Dict[str, Any]] = []

    if method != "official_codeql":
        manifest_path = eval_root / "queries" / method / "manifest.csv"
        if not manifest_path.is_file():
            raise FileNotFoundError(
                f"Manifest not found for method {method!r}: {manifest_path}; "
                "run autoql_scripts/collect_rq2_queries.py first."
            )
        for row in read_csv(manifest_path):
            cve_id = row["cve_id"].strip()
            if allowed_cves is not None and cve_id not in allowed_cves:
                continue
            jobs.append({
                "scan_id": f"{cve_id}__{row['repo_key']}",
                "cve_id": cve_id,
                "cwe_id": row["cwe_id"],
                "repo_key": row["repo_key"],
                "latest_commit": row["latest_commit"],
                "query_label": row.get("query_id") or Path(row["ql_path"]).name,
                "ql_targets": [Path(row["ql_path"])],
            })
        return jobs

    # official_codeql: determine target (CVE, CWE, repo_key) items
    cwe_root = find_official_java_cwe_root()
    source_items: List[Dict[str, str]] = []
    if reference_manifest:
        for row in read_csv(reference_manifest):
            cve_id = row["cve_id"].strip()
            if allowed_cves is not None and cve_id not in allowed_cves:
                continue
            source_items.append({
                "cve_id": cve_id,
                "cwe_id": row["cwe_id"].strip(),
                "repo_key": row["repo_key"].strip(),
                "latest_commit": row["latest_commit"].strip(),
            })
    else:
        for r in commits_rows:
            cve_id = r["CVE"].strip()
            if allowed_cves is not None and cve_id not in allowed_cves:
                continue
            source_items.append({
                "cve_id": cve_id,
                "cwe_id": r["CWE"].strip(),
                "repo_key": r["repo_key"].strip(),
                "latest_commit": r["latest_commit"].strip(),
            })

    # Deduplicate by (repo_key, normalized_cwe) so identical official queries are
    # never run twice on the same repository.
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in source_items:
        norm_cwe = normalize_cwe(item["cwe_id"])
        gk = (item["repo_key"], norm_cwe)
        if gk not in grouped:
            grouped[gk] = {
                "repo_key": item["repo_key"],
                "cwe_id": norm_cwe,
                "latest_commit": item["latest_commit"],
                "cves": [item["cve_id"]],
            }
        else:
            if item["cve_id"] not in grouped[gk]["cves"]:
                grouped[gk]["cves"].append(item["cve_id"])

    for (repo_key, norm_cwe), g in grouped.items():
        ql_files = resolve_official_cwe_queries(norm_cwe, cwe_root)
        cves_joined = ";".join(g["cves"])
        jobs.append({
            "scan_id": f"{norm_cwe}__{repo_key}",
            "cve_id": cves_joined,
            "cwe_id": norm_cwe,
            "repo_key": repo_key,
            "latest_commit": g["latest_commit"],
            "query_label": (
                f"{norm_cwe} ({len(ql_files)} official queries: "
                + ", ".join(p.stem for p in ql_files) + ")"
            ) if ql_files else f"{norm_cwe} (none)",
            "ql_targets": ql_files,
        })
    return jobs


AUDIT_COLUMNS = [
    "reviewer1_verdict",
    "reviewer2_verdict",
    "final_verdict",
    "is_new_vuln",
    "vuln_group_id",
    "audit_notes",
]


def summarize_audit_rows(
    alert_rows: List[Dict[str, Any]],
) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], Dict[str, int]]:
    """Aggregate audit verdicts into per-(repo_key, norm_cwe) and overall counts.

    Confirmed / new vulnerabilities are deduplicated by ``vuln_group_id`` (falling
    back to ``dedup_key`` if ``vuln_group_id`` is blank) per ``eval_plan.md``.
    """
    per_task_confirmed: Dict[Tuple[str, str], set[str]] = {}
    per_task_new: Dict[Tuple[str, str], set[str]] = {}
    per_task_audited: Dict[Tuple[str, str], int] = {}
    total_confirmed: set[str] = set()
    total_new: set[str] = set()
    sampled_audited = 0
    sampled_total = 0

    for a in alert_rows:
        key = (a.get("repo_key", ""), normalize_cwe(a.get("cwe_id", "")))
        verdict = (a.get("final_verdict") or "").strip().upper()
        is_sampled = str(a.get("sampled_for_audit", "")).strip().lower() == "true"
        if is_sampled:
            sampled_total += 1
            if verdict:
                sampled_audited += 1
                per_task_audited[key] = per_task_audited.get(key, 0) + 1
        if verdict == "TP":
            gid = (a.get("vuln_group_id") or "").strip() or (
                f"{key[0]}::{a.get('dedup_key') or a.get('alert_uid')}"
            )
            per_task_confirmed.setdefault(key, set()).add(gid)
            total_confirmed.add(gid)
            if str(a.get("is_new_vuln", "")).strip().lower() in {"true", "yes", "1"}:
                per_task_new.setdefault(key, set()).add(gid)
                total_new.add(gid)

    per_task: Dict[Tuple[str, str], Dict[str, Any]] = {}
    all_keys = set(per_task_confirmed) | set(per_task_new) | set(per_task_audited)
    for k in all_keys:
        per_task[k] = {
            "audited_sampled": per_task_audited.get(k, 0),
            "confirmed_vulns": len(per_task_confirmed.get(k, set())),
            "new_vulns": len(per_task_new.get(k, set())),
        }

    overall = {
        "sampled_total": sampled_total,
        "sampled_audited": sampled_audited,
        "confirmed_vulns": len(total_confirmed),
        "new_vulns": len(total_new),
    }
    return per_task, overall


def write_audit_markdown(
    out_md: Path,
    *,
    method: str,
    summary_rows: List[Dict[str, Any]],
    all_alerts: List[Dict[str, Any]],
    latex_root: Path,
) -> None:
    """Render a concise human-readable Markdown audit report with code context."""
    per_task_audit, overall_audit = summarize_audit_rows(all_alerts)
    has_audit = overall_audit["sampled_audited"] > 0

    lines: List[str] = [
        f"# RQ2 Latest-Repo Scan & Audit Report (`{method}`)",
        "",
        f"- Generated (UTC): `{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}`",
        f"- Total scan tasks: `{len(summary_rows)}`",
        f"- Total raw alerts: `{sum(int(r['total_alerts']) for r in summary_rows if str(r['total_alerts']).isdigit())}`",
        f"- Total deduplicated locations: `{sum(int(r['dedup_locations']) for r in summary_rows if str(r['dedup_locations']).isdigit())}`",
        f"- Sampled for audit: `{sum(int(r['sampled_count']) for r in summary_rows if str(r['sampled_count']).isdigit())}`",
    ]
    if has_audit:
        lines.extend([
            f"- Audited sampled alerts: `{overall_audit['sampled_audited']} / {overall_audit['sampled_total']}`",
            f"- Confirmed Vulns (unique groups): `{overall_audit['confirmed_vulns']}`",
            f"- New Vulns (unique groups): `{overall_audit['new_vulns']}`",
        ])

    lines.extend([
        "",
        "## Summary Table",
        "",
        "| Repo | CVE(s) | CWE | Status | Time (s) | Raw Alerts | Dedup Locs | Sampled | Confirmed | New |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])

    for r in summary_rows:
        ak = (r["repo_key"], normalize_cwe(r["cwe_id"]))
        t_audit = per_task_audit.get(ak)
        sampled_cnt = int(r["sampled_count"] or 0)
        if sampled_cnt == 0:
            conf_cell = "0"
            new_cell = "0"
        elif t_audit and t_audit["audited_sampled"] > 0:
            conf_cell = str(t_audit["confirmed_vulns"])
            new_cell = str(t_audit["new_vulns"])
        else:
            conf_cell = "-"
            new_cell = "-"
        lines.append(
            f"| `{r['repo_key']}` | `{r['cve_id']}` | `{r['cwe_id']}` | `{r['status']}` | "
            f"{r['elapsed_sec']} | {r['total_alerts']} | {r['dedup_locations']} | "
            f"{r['sampled_count']} | {conf_cell} | {new_cell} |"
        )

    lines.extend(["", "## Sampled Alerts for Security Audit", ""])

    by_task: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for a in all_alerts:
        if a["sampled_for_audit"] != "true":
            continue
        by_task.setdefault((a["repo_key"], a["cve_id"]), []).append(a)

    if not by_task:
        lines.append("_No alerts triggered across the scanned repositories._")
    else:
        for r in summary_rows:
            key = (r["repo_key"], r["cve_id"])
            alerts = by_task.get(key)
            if not alerts:
                continue
            meta_path = latex_root / r["repo_key"] / "latest_repo_meta.json"
            repo_dir = (
                Path(json.loads(meta_path.read_text(encoding="utf-8"))["repo_dir"])
                if meta_path.is_file()
                else None
            )
            lines.append(
                f"### `{r['repo_key']}` — `{r['cve_id']}` (`{r['cwe_id']}`) "
                f"[{r['total_alerts']} raw / {r['dedup_locations']} dedup / {len(alerts)} shown]"
            )
            lines.append("")
            for i, a in enumerate(alerts, start=1):
                loc_str = f"`{a['file']}:{a['start_line']}`"
                if a["enclosing_method"]:
                    loc_str += f" in `{a['enclosing_method']}()`"
                lines.append(f"#### {i}. `{a['alert_uid']}` — {loc_str}")
                lines.append(f"- **Rule**: `{a['rule_id']}` (`{a['level']}`)")
                verdict = (a.get("final_verdict") or "").strip()
                if verdict:
                    parts = [f"**`{verdict}`**"]
                    gid = (a.get("vuln_group_id") or "").strip()
                    if gid:
                        parts.append(f"group=`{gid}`")
                    is_new = (a.get("is_new_vuln") or "").strip()
                    if is_new:
                        parts.append(f"new=`{is_new}`")
                    r1 = (a.get("reviewer1_verdict") or "").strip()
                    r2 = (a.get("reviewer2_verdict") or "").strip()
                    parts.append(f"R1=`{r1 or '-'}` / R2=`{r2 or 'pending'}`")
                    lines.append(f"- **Audit Verdict**: {' | '.join(parts)}")
                    notes = (a.get("audit_notes") or "").strip()
                    if notes:
                        lines.append(f"- **Audit Notes**: {notes}")
                lines.append(f"- **Message**: {a['message']}")
                if a["code_flow_summary"]:
                    lines.append(f"- **Flow**: `{a['code_flow_summary']}`")
                ctx = read_code_context(repo_dir, a["file"], int(a["start_line"] or 0), radius=5)
                if ctx:
                    lines.append("```java")
                    lines.append(ctx)
                    lines.append("```")
                elif a["snippet"]:
                    lines.append("```java")
                    lines.append(a["snippet"])
                    lines.append("```")
                lines.append("")

    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_comparison(methods: List[str], eval_root: Path) -> int:
    """Build side-by-side comparison table across scanned methods."""
    scans_root = eval_root / "scans"
    per_method: Dict[str, Dict[Tuple[str, str], Dict[str, str]]] = {}
    per_method_audit: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {}
    overall_audit_by_method: Dict[str, Dict[str, int]] = {}
    all_keys: List[Tuple[str, str]] = []

    for m in methods:
        sp = scans_root / m / "scan_summary.csv"
        if not sp.is_file():
            print(f"Error: scan_summary.csv not found for method {m!r}: {sp}", file=sys.stderr)
            return 1
        rows = read_csv(sp)
        per_method[m] = {}
        for r in rows:
            k = (r["repo_key"], normalize_cwe(r["cwe_id"]))
            per_method[m][k] = r
            if k not in all_keys:
                all_keys.append(k)
        ap = scans_root / m / "alerts_for_audit.csv"
        alert_rows = read_csv(ap) if ap.is_file() else []
        t_map, ov = summarize_audit_rows(alert_rows)
        per_method_audit[m] = t_map
        overall_audit_by_method[m] = ov

    fieldnames = ["repo_key", "cwe_id", "cves"]
    for m in methods:
        fieldnames.extend([
            f"{m}_status",
            f"{m}_raw_alerts",
            f"{m}_dedup_locs",
            f"{m}_confirmed_vulns",
            f"{m}_new_vulns",
            f"{m}_elapsed_sec",
        ])

    comp_rows: List[Dict[str, Any]] = []
    totals: Dict[str, Dict[str, int]] = {
        m: {"repos_ok": 0, "raw_alerts": 0, "dedup_locs": 0} for m in methods
    }

    for repo_key, norm_cwe in all_keys:
        cves_seen: List[str] = []
        for m in methods:
            r = per_method[m].get((repo_key, norm_cwe))
            if r:
                for c in r["cve_id"].split(";"):
                    c = c.strip()
                    if c and c not in cves_seen:
                        cves_seen.append(c)
        out_row: Dict[str, Any] = {
            "repo_key": repo_key,
            "cwe_id": norm_cwe,
            "cves": ";".join(cves_seen),
        }
        for m in methods:
            r = per_method[m].get((repo_key, norm_cwe))
            if r:
                out_row[f"{m}_status"] = r["status"]
                out_row[f"{m}_raw_alerts"] = r["total_alerts"]
                out_row[f"{m}_dedup_locs"] = r["dedup_locations"]
                out_row[f"{m}_elapsed_sec"] = r["elapsed_sec"]
                sampled_cnt = int(r.get("sampled_count") or 0)
                ta = per_method_audit[m].get((repo_key, norm_cwe))
                if sampled_cnt == 0:
                    out_row[f"{m}_confirmed_vulns"] = 0
                    out_row[f"{m}_new_vulns"] = 0
                elif ta and ta["audited_sampled"] > 0:
                    out_row[f"{m}_confirmed_vulns"] = ta["confirmed_vulns"]
                    out_row[f"{m}_new_vulns"] = ta["new_vulns"]
                else:
                    out_row[f"{m}_confirmed_vulns"] = ""
                    out_row[f"{m}_new_vulns"] = ""
                if r["status"] == "ok":
                    totals[m]["repos_ok"] += 1
                    totals[m]["raw_alerts"] += int(r["total_alerts"] or 0)
                    totals[m]["dedup_locs"] += int(r["dedup_locations"] or 0)
            else:
                out_row[f"{m}_status"] = "missing"
                out_row[f"{m}_raw_alerts"] = ""
                out_row[f"{m}_dedup_locs"] = ""
                out_row[f"{m}_confirmed_vulns"] = ""
                out_row[f"{m}_new_vulns"] = ""
                out_row[f"{m}_elapsed_sec"] = ""
        comp_rows.append(out_row)

    out_csv = scans_root / "comparison_summary.csv"
    write_csv(out_csv, fieldnames, comp_rows)

    print(f"\n=== RQ2 Side-by-Side Comparison ({' vs '.join(methods)}) ===")
    header = f"{'repo_key':34s} | {'CWE':7s} | {'CVE(s)':16s}"
    for m in methods:
        header += f" | {m + ' (raw/dedup/conf/new)':>28s}"
    print(header)
    print("-" * len(header))
    for row in comp_rows:
        line = f"{row['repo_key']:34s} | {row['cwe_id']:7s} | {row['cves'][:16]:16s}"
        for m in methods:
            st = row[f"{m}_status"]
            if st == "ok":
                cf = row[f"{m}_confirmed_vulns"]
                nw = row[f"{m}_new_vulns"]
                cf_s = str(cf) if cf != "" else "-"
                nw_s = str(nw) if nw != "" else "-"
                val = f"{row[f'{m}_raw_alerts']}/{row[f'{m}_dedup_locs']}/{cf_s}/{nw_s}"
            else:
                val = f"[{st}]"
            line += f" | {val:>28s}"
        print(line)
    print("-" * len(header))
    tot_line = f"{'TOTAL (ok tasks)':34s} | {'-':7s} | {'-':16s}"
    for m in methods:
        t = totals[m]
        ov = overall_audit_by_method[m]
        cf_s = str(ov["confirmed_vulns"]) if (ov["sampled_audited"] > 0 or ov["sampled_total"] == 0) else "-"
        nw_s = str(ov["new_vulns"]) if (ov["sampled_audited"] > 0 or ov["sampled_total"] == 0) else "-"
        cell = f"{t['raw_alerts']}/{t['dedup_locs']}/{cf_s}/{nw_s} ({t['repos_ok']} ok)"
        tot_line += f" | {cell:>28s}"
    print(tot_line)
    print(f"\nSaved comparison CSV: {out_csv}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run RQ2 CodeQL scans on latest-version repositories and generate audit sheets"
    )
    parser.add_argument(
        "--method",
        type=str,
        help="Method to scan (e.g., autoql_init, autoql, qlcoder, official_codeql)",
    )
    parser.add_argument(
        "--compare",
        type=str,
        help="Comma-separated methods to compare side-by-side (e.g., autoql_init,official_codeql)",
    )
    parser.add_argument(
        "--reference-manifest",
        type=Path,
        help="For official_codeql: scan exact same (repo_key, CWE) targets as this manifest.csv",
    )
    parser.add_argument("--batch", type=str, help="Optional batch filter (e.g., batch_01+02)")
    parser.add_argument("--cve-file", type=Path, help="Optional CVE list file filter")
    parser.add_argument("--cves", type=str, help="Optional comma-separated CVE list filter")
    parser.add_argument("--commits-csv", type=Path, default=DEFAULT_COMMITS_CSV)
    parser.add_argument("--build-config-csv", type=Path, default=DEFAULT_BUILD_CONFIG_CSV)
    parser.add_argument("--latex-root", type=Path, default=DEFAULT_LATEX_ROOT)
    parser.add_argument("--eval-root", type=Path, default=DEFAULT_EVAL_ROOT)
    parser.add_argument("--timeout", type=int, default=300, help="Per-scan timeout in seconds (default: 300)")
    parser.add_argument("--ram", type=int, default=8192, help="CodeQL --ram in MB (default: 8192)")
    parser.add_argument("--threads", type=int, default=0, help="CodeQL --threads (default: 0 = all cores)")
    parser.add_argument("--sample-cap", type=int, default=50, help="Audit sampling cap per (query, repo) (default: 50)")
    parser.add_argument("--resume", action="store_true", help="Reuse existing SARIF files when present")
    parser.add_argument("--dry-run", action="store_true", help="Show planned scan jobs without executing")

    args = parser.parse_args()

    if args.compare and not args.method:
        methods = [m.strip() for m in args.compare.split(",") if m.strip()]
        return run_comparison(methods, args.eval_root.resolve())

    if not args.method:
        parser.error("Either --method or --compare is required")

    cves_filter = [c.strip() for c in args.cves.split(",") if c.strip()] if args.cves else None
    jobs = build_scan_jobs(
        args.method,
        eval_root=args.eval_root.resolve(),
        commits_csv=args.commits_csv.resolve(),
        reference_manifest=args.reference_manifest.resolve() if args.reference_manifest else None,
        batch=args.batch,
        cve_file=args.cve_file.resolve() if args.cve_file else None,
        cves_filter=cves_filter,
    )

    out_dir = args.eval_root.resolve() / "scans" / args.method
    sarif_dir = out_dir / "sarif"
    logs_dir = out_dir / "logs"

    print(f"Prepared {len(jobs)} RQ2 scan task(s) for method={args.method!r} -> {out_dir}", flush=True)
    if args.dry_run:
        for j in jobs:
            db = args.latex_root / j["repo_key"] / "codeql-db"
            print(
                f"  [DRY-RUN] {j['scan_id']:48s} | db_ok={db.is_dir()} | "
                f"targets={[p.name for p in j['ql_targets']]}"
            )
        return 0

    sarif_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    # Preserve prior elapsed_sec (on --resume) and any manual audit annotations
    prior_elapsed: Dict[Tuple[str, str], float] = {}
    prev_summary_csv = out_dir / "scan_summary.csv"
    if prev_summary_csv.is_file():
        for pr in read_csv(prev_summary_csv):
            try:
                val = float(pr.get("elapsed_sec") or 0.0)
            except ValueError:
                val = 0.0
            if val > 0:
                prior_elapsed[(pr.get("repo_key", ""), pr.get("cve_id", ""))] = val

    prior_audits: Dict[str, Dict[str, str]] = {}
    prev_audit_csv = out_dir / "alerts_for_audit.csv"
    if prev_audit_csv.is_file():
        for pa in read_csv(prev_audit_csv):
            uid = (pa.get("alert_uid") or "").strip()
            if uid and any((pa.get(c) or "").strip() for c in AUDIT_COLUMNS):
                prior_audits[uid] = {c: pa.get(c, "") for c in AUDIT_COLUMNS}

    summary_rows: List[Dict[str, Any]] = []
    all_alerts: List[Dict[str, Any]] = []

    for idx, job in enumerate(jobs, start=1):
        scan_id = job["scan_id"]
        repo_key = job["repo_key"]
        db_dir = args.latex_root.resolve() / repo_key / "codeql-db"
        meta_path = args.latex_root.resolve() / repo_key / "latest_repo_meta.json"
        repo_dir = (
            Path(json.loads(meta_path.read_text(encoding="utf-8"))["repo_dir"])
            if meta_path.is_file()
            else None
        )
        sarif_path = sarif_dir / f"{scan_id}.sarif"
        log_path = logs_dir / f"{scan_id}.log"

        print(
            f"\n[{idx}/{len(jobs)}] Scanning {repo_key} for {job['cve_id']} ({job['cwe_id']})...",
            flush=True,
        )

        row_base: Dict[str, Any] = {
            "method": args.method,
            "cve_id": job["cve_id"],
            "cwe_id": job["cwe_id"],
            "repo_key": repo_key,
            "latest_commit": job["latest_commit"],
            "query_label": job["query_label"],
            "status": "",
            "elapsed_sec": 0.0,
            "total_alerts": 0,
            "dedup_locations": 0,
            "sampled_count": 0,
            "sarif_path": str(sarif_path),
            "error": "",
        }

        if not job["ql_targets"]:
            row_base["status"] = "no_official_query"
            row_base["sarif_path"] = ""
            row_base["error"] = f"No official CodeQL security alert queries for {job['cwe_id']}"
            print(f"  -> {row_base['status']}: {row_base['error']}", flush=True)
            summary_rows.append(row_base)
            continue

        if not (db_dir / "codeql-database.yml").is_file():
            row_base["status"] = "missing_db"
            row_base["sarif_path"] = ""
            row_base["error"] = f"Database not built yet: {db_dir}"
            print(f"  -> {row_base['status']}: {row_base['error']}", flush=True)
            summary_rows.append(row_base)
            continue

        t0 = time.time()
        reused = False
        if args.resume and sarif_path.is_file() and sarif_path.stat().st_size > 0:
            reused = True
            rc = 0
            elapsed = prior_elapsed.get((repo_key, job["cve_id"]), 0.0)
            print(f"  Reusing existing SARIF: {sarif_path}", flush=True)
        else:
            cmd = [
                str(CODEQL), "database", "analyze", str(db_dir),
                *[str(p) for p in job["ql_targets"]],
                "--format=sarif-latest",
                "--sarif-add-snippets",
                "--rerun",
                f"--search-path={CODEQL_SEARCH_PATH}",
                f"--threads={args.threads}",
                f"--ram={args.ram}",
                f"--output={sarif_path}",
            ]
            print(f"  + {shlex.join(cmd)}", flush=True)
            try:
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=args.timeout,
                )
                rc = proc.returncode
                elapsed = round(time.time() - t0, 2)
                log_path.write_text(proc.stdout or "", encoding="utf-8")
            except subprocess.TimeoutExpired as exc:
                rc = 124
                elapsed = round(time.time() - t0, 2)
                out_txt = exc.stdout if isinstance(exc.stdout, str) else (
                    exc.stdout.decode("utf-8", errors="replace") if exc.stdout else ""
                )
                log_path.write_text(f"{out_txt}\n[TIMEOUT after {args.timeout}s]\n", encoding="utf-8")

        row_base["elapsed_sec"] = elapsed

        if rc == 124:
            row_base["status"] = "timeout"
            row_base["error"] = f"Timed out after {args.timeout}s (see {log_path})"
            if sarif_path.exists():
                sarif_path.unlink()
            print(f"  -> TIMEOUT after {elapsed}s", flush=True)
        elif rc != 0 or not sarif_path.is_file():
            row_base["status"] = "error"
            tail = ""
            if log_path.is_file():
                err_lines = [l for l in log_path.read_text(encoding="utf-8", errors="ignore").splitlines() if "ERROR" in l or "fatal" in l.lower()]
                tail = " | ".join(err_lines[-3:])[:260]
            row_base["error"] = f"codeql rc={rc}" + (f": {tail}" if tail else "")
            print(f"  -> ERROR: {row_base['error']}", flush=True)
        else:
            alerts, dedup_cnt, sampled_cnt = parse_sarif_alerts(
                sarif_path,
                method=args.method,
                cve_id=job["cve_id"],
                cwe_id=job["cwe_id"],
                repo_key=repo_key,
                latest_commit=job["latest_commit"],
                repo_dir=repo_dir,
                sample_cap=args.sample_cap,
            )
            for a in alerts:
                saved = prior_audits.get(a["alert_uid"])
                if saved:
                    for col in AUDIT_COLUMNS:
                        a[col] = saved[col]
            all_alerts.extend(alerts)
            row_base["status"] = "ok"
            row_base["total_alerts"] = len(alerts)
            row_base["dedup_locations"] = dedup_cnt
            row_base["sampled_count"] = sampled_cnt
            print(
                f"  -> OK ({'reused' if reused else f'{elapsed}s'}): "
                f"raw_alerts={len(alerts)}, dedup_locations={dedup_cnt}, sampled={sampled_cnt}",
                flush=True,
            )

        summary_rows.append(row_base)

    summary_fields = [
        "method", "cve_id", "cwe_id", "repo_key", "latest_commit", "query_label",
        "status", "elapsed_sec", "total_alerts", "dedup_locations", "sampled_count",
        "sarif_path", "error",
    ]
    summary_csv = out_dir / "scan_summary.csv"
    write_csv(summary_csv, summary_fields, summary_rows)

    audit_fields = [
        "alert_uid", "method", "cve_id", "cwe_id", "repo_key", "latest_commit",
        "rule_id", "level", "file", "start_line", "end_line", "enclosing_method",
        "dedup_key", "is_dedup_representative", "sampled_for_audit",
        "message", "code_flow_summary", "snippet",
        "reviewer1_verdict", "reviewer2_verdict", "final_verdict",
        "is_new_vuln", "vuln_group_id", "audit_notes",
    ]
    audit_csv = out_dir / "alerts_for_audit.csv"
    write_csv(audit_csv, audit_fields, all_alerts)

    audit_md = out_dir / "audit_report.md"
    write_audit_markdown(
        audit_md,
        method=args.method,
        summary_rows=summary_rows,
        all_alerts=all_alerts,
        latex_root=args.latex_root.resolve(),
    )

    _, overall_audit = summarize_audit_rows(all_alerts)
    meta_out = {
        "method": args.method,
        "scanned_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "codeql_bin": str(CODEQL),
        "timeout_sec": args.timeout,
        "sample_cap": args.sample_cap,
        "tasks_total": len(summary_rows),
        "tasks_ok": sum(1 for r in summary_rows if r["status"] == "ok"),
        "total_raw_alerts": sum(int(r["total_alerts"]) for r in summary_rows),
        "total_dedup_locations": sum(int(r["dedup_locations"]) for r in summary_rows),
        "total_sampled_for_audit": sum(int(r["sampled_count"]) for r in summary_rows),
        "audited_sampled": overall_audit["sampled_audited"],
        "confirmed_vulns": overall_audit["confirmed_vulns"],
        "new_vulns": overall_audit["new_vulns"],
        "summary_csv": str(summary_csv),
        "audit_csv": str(audit_csv),
        "audit_md": str(audit_md),
    }
    (out_dir / "scan_metadata.json").write_text(
        json.dumps(meta_out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    print("\n" + "=" * 68)
    print(f"Scan finished for {args.method}: {meta_out['tasks_ok']}/{meta_out['tasks_total']} OK")
    print(
        f"  Raw alerts: {meta_out['total_raw_alerts']} | "
        f"Dedup locations: {meta_out['total_dedup_locations']} | "
        f"Sampled for audit: {meta_out['total_sampled_for_audit']}"
    )
    print(f"  Summary CSV:  {summary_csv}")
    print(f"  Audit CSV:    {audit_csv}")
    print(f"  Audit Report: {audit_md}")

    if args.compare:
        methods = [m.strip() for m in args.compare.split(",") if m.strip()]
        return run_comparison(methods, args.eval_root.resolve())

    return 0 if meta_out["tasks_ok"] == meta_out["tasks_total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
