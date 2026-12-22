#!/usr/bin/env python3
"""One-way sync from /root/code_check/autoql_issta27 to /root/JiLQ-AutoQL.

Preserves destination's .git, .gitignore, and build/ directory; excludes
temporary LaTeX artifacts and acmart-primary/. Supports --dry-run (-n).
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

DEFAULT_SRC = Path('/root/code_check/autoql_issta27')
DEFAULT_DST = Path('/root/JiLQ-AutoQL')

# Top-level entries preserved in destination (never overwritten or deleted)
EXCLUDED_TOP_DIRS: frozenset[str] = frozenset({
    '.git',
    'build',
    'acmart-primary',
    '.vscode',
    '.idea',
})
EXCLUDED_TOP_FILES: frozenset[str] = frozenset({
    '.gitignore',
})

# Patterns ignored anywhere in the tree
EXCLUDED_GLOBS: tuple[str, ...] = (
    '.DS_Store',
    'Thumbs.db',
    '*.aux',
    '*.bbl',
    '*.blg',
    '*.fdb_latexmk',
    '*.fls',
    '*.log',
    '*.out',
    '*.synctex.gz',
    '*.toc',
    '*.lof',
    '*.lot',
    '*.nav',
    '*.snm',
    '*.vrb',
)


def is_excluded(rel_path: Path) -> bool:
    parts = rel_path.parts
    if not parts:
        return True
    if parts[0] in EXCLUDED_TOP_DIRS:
        return True
    if len(parts) == 1 and parts[0] in EXCLUDED_TOP_FILES:
        return True
    name = parts[-1]
    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDED_GLOBS)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def collect_files(root: Path) -> dict[Path, Path]:
    files: dict[Path, Path] = {}
    for p in sorted(root.rglob('*')):
        rel = p.relative_to(root)
        if is_excluded(rel):
            continue
        if p.is_file() or p.is_symlink():
            files[rel] = p
    return files


def prune_empty_dirs(root: Path, dry_run: bool) -> None:
    dirs = sorted(
        (p for p in root.rglob('*') if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for d in dirs:
        rel = d.relative_to(root)
        if is_excluded(rel):
            continue
        if not any(d.iterdir()):
            print(f'[RMDIR]  {rel}')
            if not dry_run:
                d.rmdir()


def sync(src: Path, dst: Path, dry_run: bool) -> int:
    if not src.is_dir():
        print(f'Error: source directory does not exist: {src}', file=sys.stderr)
        return 1
    if not dst.is_dir():
        print(f'Error: destination directory does not exist: {dst}', file=sys.stderr)
        return 1
    if not (dst / '.git').exists():
        print(f'Error: destination is not a git repository (missing .git): {dst}', file=sys.stderr)
        return 1

    src_files = collect_files(src)
    dst_files = collect_files(dst)

    added = 0
    updated = 0
    deleted = 0

    for rel, src_path in src_files.items():
        dst_path = dst / rel
        if rel not in dst_files:
            print(f'[ADD]    {rel}')
            added += 1
            if not dry_run:
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_path, dst_path)
        elif sha256_file(src_path) != sha256_file(dst_path):
            print(f'[UPDATE] {rel}')
            updated += 1
            if not dry_run:
                shutil.copy2(src_path, dst_path)

    for rel, dst_path in dst_files.items():
        if rel not in src_files:
            print(f'[DELETE] {rel}')
            deleted += 1
            if not dry_run:
                dst_path.unlink()

    prune_empty_dirs(dst, dry_run=dry_run)

    mode = 'DRY-RUN' if dry_run else 'SYNCED'
    print(f'\n[{mode}] {src} -> {dst}')
    print(f'Summary: +{added} added, ~{updated} updated, -{deleted} deleted')

    if not dry_run:
        print(f'\nGit status in {dst}:')
        subprocess.run(['git', '-C', str(dst), 'status', '--short'], check=False)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description='One-way sync paper files from autoql_issta27 to JiLQ-AutoQL.'
    )
    parser.add_argument(
        '-n', '--dry-run', action='store_true',
        help='Preview changes without modifying destination files.',
    )
    parser.add_argument('--src', type=Path, default=DEFAULT_SRC)
    parser.add_argument('--dst', type=Path, default=DEFAULT_DST)
    args = parser.parse_args()
    return sync(args.src.resolve(), args.dst.resolve(), dry_run=args.dry_run)


if __name__ == '__main__':
    raise SystemExit(main())
