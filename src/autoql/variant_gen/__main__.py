"""CLI for auditing and replaying existing-seed dual-DB verification on autoql_runs."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import sys

from autoql.runtime import Limits

from .historical_runner import (
    audit_historical_runs,
    discover_historical_run_dirs,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        '--runs-root',
        type=Path,
        help='Directory containing historical AutoQL runs (e.g. /root/code_check/autoql_runs)',
    )
    source.add_argument(
        '--run-dir',
        type=Path,
        action='append',
        help='Specific historical run directory (may be passed multiple times)',
    )
    parser.add_argument(
        '--output',
        type=Path,
        required=True,
        help='Output directory for summary JSON, per-case JSONs, and Markdown report',
    )
    parser.add_argument('--seed-buggy-db', type=Path, help='Override existing seed_buggy_db path (single run)')
    parser.add_argument('--seed-fixed-db', type=Path, help='Override existing seed_fixed_db path (single run)')
    parser.add_argument('--seed-buggy-src', type=Path, help='Optional companion seed_buggy_src directory')
    parser.add_argument('--seed-fixed-src', type=Path, help='Optional companion seed_fixed_src directory')
    parser.add_argument('--seed-verification', type=Path, help='Optional companion seed_verification.json')
    parser.add_argument('--seed-target-mapping', type=Path, help='Optional explicit seed_target_mapping.json')
    parser.add_argument('--query', type=Path, help='Override candidate .ql query path (single run)')
    parser.add_argument(
        '--extra-query',
        type=Path,
        help='Optional supplemental static detection .ql query to run on the same 4 DBs if the historical query fails on seeds',
    )
    parser.add_argument(
        '--rerun-original',
        action='store_true',
        help='Re-run CodeQL analysis on original buggy_db and fixed_db instead of reusing historical evaluation.json',
    )
    parser.add_argument('--limits', type=Path, help='Optional JSON overrides for Limits')

    args = parser.parse_args(argv)
    if args.runs_root is not None:
        run_dirs = discover_historical_run_dirs(args.runs_root)
        runs_root = args.runs_root
    else:
        run_dirs = list(args.run_dir)
        runs_root = None

    if len(run_dirs) != 1 and any(
        opt is not None
        for opt in (args.seed_buggy_db, args.seed_fixed_db, args.query, args.extra_query)
    ):
        parser.error('--seed-buggy-db, --seed-fixed-db, --query, and --extra-query apply to a single --run-dir')

    limits = Limits(**json.loads(args.limits.read_text(encoding='utf-8'))) if args.limits else Limits()
    cmd_args = argv if argv is not None else sys.argv[1:]
    rerun_cmd = 'PYTHONPATH=src ' + ' '.join(
        shlex.quote(part) for part in [sys.executable, '-m', 'autoql.variant_gen', *cmd_args]
    )

    summary = audit_historical_runs(
        run_dirs,
        output_dir=args.output,
        runs_root=runs_root,
        rerun_command=rerun_cmd,
        query_override=args.query,
        extra_query=args.extra_query,
        seed_buggy_db=args.seed_buggy_db,
        seed_fixed_db=args.seed_fixed_db,
        seed_buggy_src=args.seed_buggy_src,
        seed_fixed_src=args.seed_fixed_src,
        seed_verification_path=args.seed_verification,
        seed_target_mapping_path=args.seed_target_mapping,
        rerun_original=args.rerun_original,
        limits=limits,
    )
    print(
        json.dumps(
            {
                'output_dir': summary['output_dir'],
                'summary_json': str(Path(summary['output_dir']) / 'seed_alignment_summary.json'),
                'report_md': str(Path(summary['output_dir']) / 'seed_alignment_report.md'),
                'counts': summary['counts'],
                'acceptance': summary['acceptance'],
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
