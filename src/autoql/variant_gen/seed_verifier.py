"""Simplified two-stage seed build verifier: on-demand isolated javac + dual seed DBs + minimal target checks."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Any

from autoql.runtime import remaining, write_json, write_text

from .schemas import STATUS_SEED_BUILD_FAILED
from .seed_extractor import parse_javac_missing_refs, resolve_classpath_for_sources
from .seed_inputs import (
    compute_seed_version,
    discover_seed_bundle,
    find_seed_buggy_target_intersection,
)

QL_DIR = Path(__file__).resolve().parent / 'ql'
VERIFY_SEED_QL = QL_DIR / 'verify_seed.ql'


def _list_java_files(src_root: Path) -> list[Path]:
    if not src_root.is_dir():
        return []
    return sorted(
        (p for p in src_root.rglob('*.java') if p.is_file()),
        key=lambda p: p.relative_to(src_root).as_posix(),
    )


def _normalized_tree_text(src_root: Path) -> dict[str, str]:
    result = {}
    for path in _list_java_files(src_root):
        rel = path.relative_to(src_root).as_posix()
        text = path.read_text(encoding='utf-8', errors='replace')
        result[rel] = re.sub(r'\s+', '', text)
    return result


def _write_javac_argfile(argfile: Path, classpath: str, classes_dir: Path, java_files: list[Path]) -> None:
    lines = ['-encoding', 'UTF-8']
    if classpath.strip():
        lines.extend(['-cp', classpath.strip()])
    lines.extend(['-d', str(classes_dir)])
    lines.extend(str(p) for p in java_files)
    escaped = []
    for item in lines:
        if any(ch in item for ch in (' ', '\t', '"', "'", '\\')):
            escaped.append('"' + item.replace('\\', '\\\\').replace('"', '\\"') + '"')
        else:
            escaped.append(item)
    write_text(argfile, '\n'.join(escaped) + '\n')


def _compile_side(
    *,
    side: str,
    src_root: Path,
    classes_dir: Path,
    argfile: Path,
    classpath: str,
    javac_path: str,
    timeout: float,
) -> dict[str, Any]:
    java_files = _list_java_files(src_root)
    if not java_files:
        return {
            'side': side,
            'ok': False,
            'error': f'No .java files found under {src_root}',
            'files': [],
            'stdout': '',
            'stderr': '',
        }
    if classes_dir.exists():
        shutil.rmtree(classes_dir)
    classes_dir.mkdir(parents=True, exist_ok=True)
    _write_javac_argfile(argfile, classpath, classes_dir, java_files)
    from autoql.thread_limits import with_javac_jvm_args
    proc = subprocess.run(
        with_javac_jvm_args([javac_path, f'@{argfile}']),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return {
        'side': side,
        'ok': proc.returncode == 0,
        'returncode': proc.returncode,
        'javac_path': javac_path,
        'files': [p.relative_to(src_root).as_posix() for p in java_files],
        'stdout': proc.stdout[-4000:],
        'stderr': proc.stderr[-8000:],
    }


def _create_seed_db(
    *,
    side: str,
    src_root: Path,
    db_dir: Path,
    classes_dir: Path,
    argfile: Path,
    javac_path: str,
    timeout: float,
) -> dict[str, Any]:
    if classes_dir.exists():
        shutil.rmtree(classes_dir)
    classes_dir.mkdir(parents=True, exist_ok=True)
    if db_dir.exists():
        shutil.rmtree(db_dir)
    db_dir.parent.mkdir(parents=True, exist_ok=True)
    from autoql.thread_limits import codeql_jvm_processor_count, with_codeql_jvm_args
    jvm_cpus = codeql_jvm_processor_count()
    javac_jvm_flag = f'-J-XX:ActiveProcessorCount={jvm_cpus} ' if jvm_cpus > 0 else ''
    compile_cmd = f'{shlex.quote(javac_path)} {javac_jvm_flag}{shlex.quote("@" + str(argfile))}'
    proc = subprocess.run(
        with_codeql_jvm_args([
            'codeql', 'database', 'create', str(db_dir),
            '--language=java',
            '--overwrite',
            f'--source-root={src_root}',
            f'--command={compile_cmd}',
            '--threads=2',
            '--ram=2048',
        ]),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return {
        'side': side,
        'ok': proc.returncode == 0 and (db_dir / 'codeql-database.yml').is_file(),
        'returncode': proc.returncode,
        'db_dir': str(db_dir),
        'stdout': proc.stdout[-4000:],
        'stderr': proc.stderr[-8000:],
    }


def _query_seed_buggy_callables(
    *,
    codeql: Any,
    db_dir: Path,
    variants_dir: Path,
) -> list[dict[str, Any]]:
    staged = Path(codeql.pack) / 'verify_seed.ql'
    write_text(staged, VERIFY_SEED_QL.read_text(encoding='utf-8'))
    bqrs = variants_dir / 'verify_seed_buggy.bqrs'
    csv_out = variants_dir / 'verify_seed_buggy.csv'
    codeql.run(
        [
            'codeql', 'query', 'run', str(staged),
            '--database=' + str(db_dir),
            '--output=' + str(bqrs),
            '--threads=2', '--ram=2048',
        ],
        'verify-seed-buggy',
        min(120, codeql.limits.database_run_timeout_seconds),
        strict=True,
    )
    codeql.run(
        ['codeql', 'bqrs', 'decode', str(bqrs), '--format=csv', '--output=' + str(csv_out)],
        'verify-seed-decode-buggy',
        30,
        strict=True,
    )

    callables: list[dict[str, Any]] = []
    with csv_out.open(encoding='utf-8') as handle:
        for row in csv.DictReader(handle):
            callables.append({
                'file': row['file'],
                'class_name': row['class_name'],
                'method': row['method'],
                'signature': row['signature'],
                'start_line': int(row['start_line']),
                'end_line': int(row['end_line']),
                'body_status': row['body_status'],
            })
    return callables


def check_seed_minimal_fidelity(
    *,
    ground_truth: dict[str, Any],
    buggy_callables: list[dict[str, Any]],
    buggy_src_root: Path,
    fixed_src_root: Path,
) -> dict[str, Any]:
    """Minimal build-time checks:
    1. seed_buggy_src and seed_fixed_src differ after whitespace normalization.
    2. Ground-truth targets intersect with seed_buggy_db (at least 1 target matched;
       for function granularity, at least 1 matched target must have a non-trivial body).
    """
    issues: list[str] = []

    if _normalized_tree_text(buggy_src_root) == _normalized_tree_text(fixed_src_root):
        issues.append('seed_buggy_src and seed_fixed_src are identical after whitespace normalization')

    granularity = ground_truth.get('granularity', 'function')
    orig_buggy_targets = ground_truth.get('orig_buggy_targets', [])
    orig_files = ground_truth.get('orig_files', [])

    intersection = find_seed_buggy_target_intersection(
        granularity=granularity,
        orig_buggy_targets=orig_buggy_targets,
        orig_files=orig_files,
        seed_buggy_methods=buggy_callables,
    )

    if not intersection['has_intersection']:
        if granularity == 'function':
            expected = [f"{t.get('class_name')}.{t.get('signature')}" for t in orig_buggy_targets]
        else:
            expected = list(orig_files)
        issues.append(
            'seed_buggy_db has no intersection with ground-truth targets '
            f'(expected at least one of: {expected})'
        )
    elif granularity == 'function':
        non_stub = [
            m for m in intersection['matched_targets']
            if m.get('body_status') not in ('empty', 'null_or_empty_return')
        ]
        if not non_stub:
            issues.append(
                'Matched ground-truth target method(s) in seed_buggy_db have empty/null-return stub bodies: '
                + ', '.join(f"{m['class_name']}.{m['signature']} ({m.get('body_status')})" for m in intersection['matched_targets'])
            )

    return {
        'passed': not issues,
        'issues': issues,
        'summary': {
            'granularity': granularity,
            'buggy_callables': len(buggy_callables),
            'expected_gt_targets': intersection['expected_count'],
            'matched_gt_targets_in_seed_buggy': len(intersection['matched_targets']),
            'matched_targets': intersection['matched_targets'],
        },
    }


class SeedBuildVerifier:
    """Backend for the SeedAgent `verify_seed_build` tool."""

    def __init__(
        self,
        *,
        output_dir: Path | str,
        workspace_dir: Path | str,
        codeql: Any,
        seed_env: dict[str, Any],
        ground_truth: dict[str, Any],
        deadline: float,
    ):
        self.output_dir = Path(output_dir).resolve()
        self.workspace_dir = Path(workspace_dir).resolve()
        self.variants_dir = self.output_dir / 'variants'
        self.variants_dir.mkdir(parents=True, exist_ok=True)
        self.buggy_src = self.workspace_dir / 'work' / 'variants' / 'seed_buggy_src'
        self.fixed_src = self.workspace_dir / 'work' / 'variants' / 'seed_fixed_src'
        self.buggy_src.mkdir(parents=True, exist_ok=True)
        self.fixed_src.mkdir(parents=True, exist_ok=True)
        self.codeql = codeql
        self.seed_env = seed_env
        self.ground_truth = ground_truth
        self.deadline = deadline
        self.last_passed_sha256: str | None = None
        self.build_attempts: list[dict[str, Any]] = []

    def current_source_sha256(self) -> str | None:
        return compute_seed_version(
            None, None, seed_buggy_src=self.buggy_src, seed_fixed_src=self.fixed_src
        ).get('seed_version')

    def _compile_with_ondemand_cp(
        self,
        *,
        side: str,
        src_root: Path,
        classes_dir: Path,
        argfile: Path,
        timeout: float,
    ) -> dict[str, Any]:
        javac_path = self.seed_env['sides'][side]['javac_path']
        cp_str, _ = resolve_classpath_for_sources(
            env=self.seed_env,
            side=side,
            src_root=src_root,
        )
        comp = _compile_side(
            side=side,
            src_root=src_root,
            classes_dir=classes_dir,
            argfile=argfile,
            classpath=cp_str,
            javac_path=javac_path,
            timeout=timeout,
        )
        extra_types: set[str] = set()
        extra_pkgs: set[str] = set()
        for _ in range(3):
            if comp['ok'] or not comp.get('stderr'):
                break
            miss_pkgs, miss_fqns, _ = parse_javac_missing_refs(comp['stderr'])
            new_types = set(miss_fqns) - extra_types
            new_pkgs = set(miss_pkgs) - extra_pkgs
            if not new_types and not new_pkgs:
                break
            extra_types.update(new_types)
            extra_pkgs.update(new_pkgs)
            cp_retry, _ = resolve_classpath_for_sources(
                env=self.seed_env,
                side=side,
                src_root=src_root,
                extra_types=sorted(extra_types),
                extra_packages=sorted(extra_pkgs),
            )
            if cp_retry == cp_str:
                break
            cp_str = cp_retry
            comp = _compile_side(
                side=side,
                src_root=src_root,
                classes_dir=classes_dir,
                argfile=argfile,
                classpath=cp_str,
                javac_path=javac_path,
                timeout=timeout,
            )
        return comp

    def verify_build(self) -> dict[str, Any]:
        attempt_idx = len(self.build_attempts) + 1
        javac_buggy = self.seed_env['sides']['buggy']['javac_path']
        javac_fixed = self.seed_env['sides']['fixed']['javac_path']

        # Stage 1: on-demand classpath resolution + isolated javac compilation
        buggy_argfile = self.variants_dir / 'javac_buggy.args'
        fixed_argfile = self.variants_dir / 'javac_fixed.args'
        buggy_cls = self.variants_dir / 'seed_buggy_classes'
        fixed_cls = self.variants_dir / 'seed_fixed_classes'

        compile_timeout = remaining(self.deadline, 60)
        buggy_comp = self._compile_with_ondemand_cp(
            side='buggy', src_root=self.buggy_src, classes_dir=buggy_cls,
            argfile=buggy_argfile, timeout=compile_timeout,
        )
        fixed_comp = self._compile_with_ondemand_cp(
            side='fixed', src_root=self.fixed_src, classes_dir=fixed_cls,
            argfile=fixed_argfile, timeout=compile_timeout,
        )

        if not buggy_comp['ok'] or not fixed_comp['ok']:
            self.last_passed_sha256 = None
            record = {
                'attempt': attempt_idx,
                'result': 'COMPILE_FAILED',
                'buggy_compile': buggy_comp,
                'fixed_compile': fixed_comp,
            }
            self.build_attempts.append(record)
            write_json(self.variants_dir / 'seed_verification.json', {
                'status': 'compile_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        # Stage 2: create seed_buggy_db & seed_fixed_db in parallel, then minimal buggy target check
        db_timeout = remaining(self.deadline, 180)
        buggy_db_dir = self.variants_dir / 'seed_buggy_db'
        fixed_db_dir = self.variants_dir / 'seed_fixed_db'
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_buggy = pool.submit(
                _create_seed_db,
                side='buggy', src_root=self.buggy_src, db_dir=buggy_db_dir,
                classes_dir=buggy_cls, argfile=buggy_argfile, javac_path=javac_buggy, timeout=db_timeout,
            )
            f_fixed = pool.submit(
                _create_seed_db,
                side='fixed', src_root=self.fixed_src, db_dir=fixed_db_dir,
                classes_dir=fixed_cls, argfile=fixed_argfile, javac_path=javac_fixed, timeout=db_timeout,
            )
            buggy_db_res = f_buggy.result()
            fixed_db_res = f_fixed.result()

        if not buggy_db_res['ok'] or not fixed_db_res['ok']:
            self.last_passed_sha256 = None
            record = {
                'attempt': attempt_idx,
                'result': 'DB_CREATE_FAILED',
                'buggy_db': buggy_db_res,
                'fixed_db': fixed_db_res,
            }
            self.build_attempts.append(record)
            write_json(self.variants_dir / 'seed_verification.json', {
                'status': 'db_create_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        buggy_callables = _query_seed_buggy_callables(
            codeql=self.codeql, db_dir=buggy_db_dir, variants_dir=self.variants_dir)
        fidelity = check_seed_minimal_fidelity(
            ground_truth=self.ground_truth,
            buggy_callables=buggy_callables,
            buggy_src_root=self.buggy_src,
            fixed_src_root=self.fixed_src,
        )

        if not fidelity['passed']:
            self.last_passed_sha256 = None
            record = {
                'attempt': attempt_idx,
                'result': 'FIDELITY_FAILED',
                'fidelity': fidelity,
                'buggy_files': buggy_comp['files'],
                'fixed_files': fixed_comp['files'],
            }
            self.build_attempts.append(record)
            write_json(self.variants_dir / 'seed_verification.json', {
                'status': 'fidelity_failed',
                'build_passed': False,
                'latest_attempt': record,
                'build_attempts': self.build_attempts,
            })
            return record

        version = compute_seed_version(
            buggy_db_dir, fixed_db_dir,
            seed_buggy_src=self.buggy_src, seed_fixed_src=self.fixed_src,
        )
        self.last_passed_sha256 = version['seed_version']
        record = {
            'attempt': attempt_idx,
            'result': 'PASS',
            'seed_sha256': version['seed_version'],
            'seed_version_basis': version['basis'],
            'buggy_files': buggy_comp['files'],
            'fixed_files': fixed_comp['files'],
            'fidelity': fidelity,
        }
        self.build_attempts.append(record)
        write_json(self.variants_dir / 'seed_verification.json', {
            'status': 'PASS',
            'build_passed': True,
            'seed_sha256': version['seed_version'],
            'seed_version_basis': version['basis'],
            'seed_buggy_db': str(buggy_db_dir),
            'seed_fixed_db': str(fixed_db_dir),
            'seed_buggy_src': str(self.buggy_src),
            'seed_fixed_src': str(self.fixed_src),
            'buggy_files': buggy_comp['files'],
            'fixed_files': fixed_comp['files'],
            'fidelity': fidelity,
            'build_attempts': self.build_attempts,
        })
        return record

    def mark_build_failed(self, reason: str) -> None:
        write_json(self.variants_dir / 'seed_verification.json', {
            'status': STATUS_SEED_BUILD_FAILED,
            'build_passed': False,
            'reason': reason,
            'build_attempts': self.build_attempts,
        })

    def current_bundle(self):
        return discover_seed_bundle(
            self.output_dir,
            seed_buggy_db=self.variants_dir / 'seed_buggy_db',
            seed_fixed_db=self.variants_dir / 'seed_fixed_db',
            seed_buggy_src=self.buggy_src,
            seed_fixed_src=self.fixed_src,
            seed_verification_path=self.variants_dir / 'seed_verification.json',
        )
