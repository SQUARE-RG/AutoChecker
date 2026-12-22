"""Input discovery, seed validation, fingerprinting, and seed target mapping."""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any
import zipfile

import yaml

from autoql.analysis_agent.schemas import VulnerabilitySpec
from autoql.query_agent.evaluator import Evaluator, method_key
from autoql.task_loader import PatchTask

from .schemas import SeedBundle, STATUS_SEED_BUILD_FAILED, missing_item

JAVA_SOURCE_ROOT_MARKERS = (
    '/src/main/java/',
    '/src/test/java/',
    '/src/java/',
    '/java/',
    '/src/',
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode('utf-8'))


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def read_json_file(path: Path) -> tuple[Any | None, str | None]:
    if not path.is_file():
        return None, 'missing'
    try:
        return json.loads(path.read_text(encoding='utf-8')), None
    except (OSError, json.JSONDecodeError) as exc:
        return None, f'{type(exc).__name__}: {exc}'


def load_structure_csv(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding='utf-8') as handle:
        rows = list(csv.DictReader(handle))
    parsed = []
    for row in rows:
        parsed.append({
            **row,
            'start_line': int(row['start_line']),
            'end_line': int(row['end_line']),
        })
    return parsed


def validate_codeql_database_dir(
    db_path: Path | str | None,
    *,
    label: str,
    missing_code: str,
    invalid_code: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Validate that a directory is a finalized Java CodeQL database."""
    if not db_path:
        return None, [missing_item(missing_code, f'Missing {label} path')]
    path = Path(db_path)
    if not path.is_dir():
        return None, [
            missing_item(
                missing_code,
                f'Missing {label} directory: {path}',
                path=str(path),
            )
        ]
    metadata_path = path / 'codeql-database.yml'
    if not metadata_path.is_file():
        return None, [
            missing_item(
                invalid_code,
                f'Missing codeql-database.yml in {label}: {metadata_path}',
                path=str(metadata_path),
            )
        ]
    try:
        metadata = yaml.safe_load(metadata_path.read_text(encoding='utf-8'))
    except (OSError, yaml.YAMLError) as exc:
        return None, [
            missing_item(
                invalid_code,
                f'Failed to parse {label} metadata: {exc}',
                path=str(metadata_path),
            )
        ]
    if not isinstance(metadata, dict):
        return None, [
            missing_item(
                invalid_code,
                f'Invalid {label} metadata format (expected mapping)',
                path=str(metadata_path),
            )
        ]
    if metadata.get('finalised') is not True:
        return None, [
            missing_item(
                invalid_code,
                f'{label} is not finalized: {path}',
                path=str(path),
                finalised=metadata.get('finalised'),
            )
        ]
    if metadata.get('primaryLanguage') != 'java':
        return None, [
            missing_item(
                invalid_code,
                f'{label} primaryLanguage is not java: {metadata.get("primaryLanguage")!r}',
                path=str(path),
                primary_language=metadata.get('primaryLanguage'),
            )
        ]
    source_prefix = metadata.get('sourceLocationPrefix')
    if not isinstance(source_prefix, str) or not source_prefix.strip():
        return None, [
            missing_item(
                invalid_code,
                f'{label} missing sourceLocationPrefix: {metadata_path}',
                path=str(metadata_path),
            )
        ]
    creation = metadata.get('creationMetadata')
    return {
        'label': label,
        'path': str(path.resolve()),
        'source_location_prefix': source_prefix,
        'primary_language': metadata.get('primaryLanguage'),
        'finalised': True,
        'revision': creation.get('sha') if isinstance(creation, dict) else None,
        'baseline_lines_of_code': metadata.get('baselineLinesOfCode'),
    }, []


def _hash_java_tree(root: Path) -> tuple[str, int] | None:
    if not root.is_dir():
        return None
    files = sorted(
        (p for p in root.rglob('*.java') if p.is_file()),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    if not files:
        return None
    h = hashlib.sha256()
    for file_path in files:
        rel = file_path.relative_to(root).as_posix()
        data = file_path.read_bytes()
        h.update(rel.encode('utf-8'))
        h.update(b'\0')
        h.update(str(len(data)).encode('ascii'))
        h.update(b'\0')
        h.update(data)
        h.update(b'\n')
    return h.hexdigest(), len(files)


def _hash_db_src_zip(db_path: Path) -> tuple[str, int] | None:
    zip_path = db_path / 'src.zip'
    if not zip_path.is_file():
        return None
    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            names = sorted(info.filename for info in zf.infolist() if not info.is_dir())
            if not names:
                return None
            h = hashlib.sha256()
            for name in names:
                data = zf.read(name)
                h.update(name.encode('utf-8'))
                h.update(b'\0')
                h.update(str(len(data)).encode('ascii'))
                h.update(b'\0')
                h.update(data)
                h.update(b'\n')
            return h.hexdigest(), len(names)
    except (OSError, zipfile.BadZipFile):
        return None


def compute_seed_version(
    seed_buggy_db: Path | str | None,
    seed_fixed_db: Path | str | None,
    *,
    seed_buggy_src: Path | str | None = None,
    seed_fixed_src: Path | str | None = None,
    seed_verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a deterministic fingerprint for the current (seed_buggy, seed_fixed) pair."""
    buggy_src = Path(seed_buggy_src) if seed_buggy_src else None
    fixed_src = Path(seed_fixed_src) if seed_fixed_src else None
    buggy_src_hash = _hash_java_tree(buggy_src) if buggy_src else None
    fixed_src_hash = _hash_java_tree(fixed_src) if fixed_src else None

    details: dict[str, Any] = {}
    if buggy_src_hash is not None and fixed_src_hash is not None:
        combined = sha256_text(f'buggy:{buggy_src_hash[0]}\nfixed:{fixed_src_hash[0]}\n')
        details = {
            'buggy_src_sha256': buggy_src_hash[0],
            'buggy_src_files': buggy_src_hash[1],
            'fixed_src_sha256': fixed_src_hash[0],
            'fixed_src_files': fixed_src_hash[1],
        }
        basis = 'seed_src_sha256'
    elif seed_buggy_db and seed_fixed_db:
        b_path, f_path = Path(seed_buggy_db), Path(seed_fixed_db)
        b_zip = _hash_db_src_zip(b_path)
        f_zip = _hash_db_src_zip(f_path)
        if b_zip is not None and f_zip is not None:
            combined = sha256_text(f'buggy_zip:{b_zip[0]}\nfixed_zip:{f_zip[0]}\n')
            details = {
                'buggy_src_zip_sha256': b_zip[0],
                'buggy_src_zip_files': b_zip[1],
                'fixed_src_zip_sha256': f_zip[0],
                'fixed_src_zip_files': f_zip[1],
            }
            basis = 'seed_db_src_zip_sha256'
        else:
            meta_blobs = []
            for side, dbp in (('buggy', b_path), ('fixed', f_path)):
                yml = dbp / 'codeql-database.yml'
                text = yml.read_text(encoding='utf-8') if yml.is_file() else ''
                meta_blobs.append(f'{side}:{dbp.resolve()}:{sha256_text(text)}')
            combined = sha256_text('\n'.join(meta_blobs) + '\n')
            details = {'metadata_fingerprints': meta_blobs}
            basis = 'seed_db_metadata_sha256'
    else:
        return {'seed_version': None, 'basis': None, 'details': {}}

    if isinstance(seed_verification, dict):
        recorded = seed_verification.get('seed_sha256') or seed_verification.get('source_sha256')
        if recorded:
            details['recorded_verification_sha256'] = recorded
            details['recorded_verification_sha256_matches'] = (recorded == combined)
    return {'seed_version': combined, 'basis': basis, 'details': details}


def discover_seed_bundle(
    run_dir: Path,
    *,
    seed_buggy_db: Path | str | None = None,
    seed_fixed_db: Path | str | None = None,
    seed_buggy_src: Path | str | None = None,
    seed_fixed_src: Path | str | None = None,
    seed_verification_path: Path | str | None = None,
    seed_target_mapping_path: Path | str | None = None,
) -> tuple[SeedBundle, list[dict[str, Any]]]:
    """Discover and validate existing seed DBs and companion files for a run."""
    run_dir = Path(run_dir)
    default_variants = run_dir / 'variants'
    default_work_variants = run_dir / 'workspace' / 'work' / 'variants'

    buggy_db = Path(seed_buggy_db) if seed_buggy_db else default_variants / 'seed_buggy_db'
    fixed_db = Path(seed_fixed_db) if seed_fixed_db else default_variants / 'seed_fixed_db'
    buggy_src = Path(seed_buggy_src) if seed_buggy_src else default_work_variants / 'seed_buggy_src'
    fixed_src = Path(seed_fixed_src) if seed_fixed_src else default_work_variants / 'seed_fixed_src'
    ver_path = Path(seed_verification_path) if seed_verification_path else default_variants / 'seed_verification.json'
    map_path = Path(seed_target_mapping_path) if seed_target_mapping_path else default_variants / 'seed_target_mapping.json'

    missing: list[dict[str, Any]] = []
    seed_verification, ver_err = read_json_file(ver_path)
    if ver_err and ver_err != 'missing':
        missing.append(missing_item('invalid_seed_verification', f'Invalid seed_verification.json: {ver_err}', path=str(ver_path)))

    explicit_mapping, map_err = read_json_file(map_path)
    if map_err and map_err != 'missing':
        missing.append(missing_item('invalid_seed_target_mapping', f'Invalid seed_target_mapping.json: {map_err}', path=str(map_path)))
    elif explicit_mapping is None and isinstance(seed_verification, dict):
        if isinstance(seed_verification.get('target_mapping'), dict):
            explicit_mapping = seed_verification.get('target_mapping')

    build_status = 'unknown'
    if isinstance(seed_verification, dict):
        raw_status = str(seed_verification.get('status') or seed_verification.get('build_status') or '').strip()
        if raw_status == STATUS_SEED_BUILD_FAILED or seed_verification.get('build_passed') is False:
            build_status = STATUS_SEED_BUILD_FAILED
        elif raw_status:
            build_status = raw_status

    buggy_meta, b_missing = validate_codeql_database_dir(
        buggy_db,
        label='seed_buggy_db',
        missing_code='missing_seed_buggy_db',
        invalid_code='invalid_seed_buggy_db',
    )
    fixed_meta, f_missing = validate_codeql_database_dir(
        fixed_db,
        label='seed_fixed_db',
        missing_code='missing_seed_fixed_db',
        invalid_code='invalid_seed_fixed_db',
    )
    missing.extend(b_missing)
    missing.extend(f_missing)

    version = compute_seed_version(
        buggy_db if buggy_meta else None,
        fixed_db if fixed_meta else None,
        seed_buggy_src=buggy_src if buggy_src.is_dir() else None,
        seed_fixed_src=fixed_src if fixed_src.is_dir() else None,
        seed_verification=seed_verification if isinstance(seed_verification, dict) else None,
    )

    bundle = SeedBundle(
        seed_buggy_db=str(buggy_db.resolve()) if buggy_db.exists() else str(buggy_db),
        seed_fixed_db=str(fixed_db.resolve()) if fixed_db.exists() else str(fixed_db),
        seed_buggy_src=str(buggy_src.resolve()) if buggy_src.is_dir() else None,
        seed_fixed_src=str(fixed_src.resolve()) if fixed_src.is_dir() else None,
        seed_verification_path=str(ver_path.resolve()) if ver_path.is_file() else None,
        seed_target_mapping_path=str(map_path.resolve()) if map_path.is_file() else None,
        buggy_db_meta=buggy_meta,
        fixed_db_meta=fixed_meta,
        seed_verification=seed_verification if isinstance(seed_verification, dict) else None,
        explicit_target_mapping=explicit_mapping if isinstance(explicit_mapping, dict) else None,
        build_status=build_status,
        seed_version=version['seed_version'],
        seed_version_basis=version['basis'],
        version_details=version['details'],
    )
    return bundle, missing


def _dedupe_targets(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    unique = []
    for target in targets:
        key = method_key(target)
        if key in seen:
            continue
        seen.add(key)
        unique.append(dict(target))
    return unique


def _normalize_signature(signature: str) -> str:
    """Normalize type names inside a CodeQL method signature for fallback matching."""
    match = re.fullmatch(r'\s*([^(]+)\((.*)\)\s*', signature or '')
    if not match:
        return (signature or '').strip()
    name = match.group(1).strip()
    params_raw = match.group(2).strip()
    if not params_raw:
        return f'{name}()'
    params = []
    for part in params_raw.split(','):
        cleaned = part.strip()
        # Strip package qualification (e.g. java.lang.String -> String) while keeping array brackets
        cleaned = re.sub(r'(?:[A-Za-z_]\w*\.)+([A-Za-z_]\w*)', r'\1', cleaned)
        params.append(cleaned)
    return f'{name}({",".join(params)})'


def _match_seed_file_priority(orig_file: str, seed_file: str) -> tuple[int, str] | None:
    """Return (priority, match_kind) if seed_file corresponds to orig_file, else None.

    Lower priority integer means stronger match:
      1: exact relative path match
      2: standard Java source-root suffix match (e.g. module/src/main/java/a/b/C.java -> a/b/C.java)
      3: package-directory suffix match (seed_file has package dir and orig_file ends with '/' + seed_file)
      4: basename-only match (only accepted if unambiguous among seed classes)
    """
    orig = str(PurePosixPath(orig_file.replace('\\', '/')))
    seed = str(PurePosixPath(seed_file.replace('\\', '/')))
    if seed == orig:
        return 1, 'exact_path'
    if orig.endswith('/' + seed):
        prefix = orig[: len(orig) - len(seed)]
        pref_with_slash = '/' + prefix.lstrip('/')
        if any(pref_with_slash.endswith(marker) for marker in JAVA_SOURCE_ROOT_MARKERS):
            return 2, 'source_root_suffix'
        if '/' in seed:
            return 3, 'package_suffix'
        return 4, 'basename_fallback'
    if seed.endswith('/' + orig):
        return 3, 'wrapped_orig_suffix'
    if '/' not in seed and orig.rsplit('/', 1)[-1] == seed:
        return 4, 'basename_fallback'
    return None


def _group_targets_by_method(targets: list[dict[str, Any]]) -> list[tuple[tuple[str, str, str], list[dict[str, Any]]]]:
    """Group original targets by (file, class_name, method) preserving first-seen order."""
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    order: list[tuple[str, str, str]] = []
    for t in targets:
        spec = (str(t.get('file') or ''), str(t.get('class_name') or ''), str(t.get('method') or ''))
        if spec not in grouped:
            grouped[spec] = []
            order.append(spec)
        grouped[spec].append(t)
    return [(spec, grouped[spec]) for spec in order]


def _resolve_method_group(
    group_targets: list[dict[str, Any]],
    seed_methods: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]]:
    """Resolve one (file, class_name, method) ground-truth group onto seed callables.

    Aligned with `Evaluator` and V2 `resolve_variant_target`: matches by
    `(file, class_name, method)` and includes all same-name overloads in the
    matched file (failing closed only on genuine multi-file ambiguity).
    """
    rep = group_targets[0]
    orig_file = rep.get('file', '')
    orig_cls = rep.get('class_name', '')
    orig_meth = rep.get('method', '')

    orig_by_sig = {t.get('signature'): t for t in group_targets if t.get('signature')}
    orig_by_norm = {
        _normalize_signature(t.get('signature', '')): t
        for t in group_targets
        if t.get('signature')
    }

    def _class_matches(row: dict[str, Any]) -> bool:
        if row.get('class_name') == orig_cls:
            return True
        tlc = row.get('top_level_class')
        return bool(tlc and tlc == orig_cls)

    class_method_rows = [
        row for row in seed_methods
        if row.get('method') == orig_meth and _class_matches(row)
    ]
    if not class_method_rows:
        return [], 'missing', []

    tiered: list[tuple[int, str, dict[str, Any]]] = []
    for row in class_method_rows:
        file_match = _match_seed_file_priority(orig_file, row['file'])
        if file_match is not None:
            priority, file_kind = file_match
            tiered.append((priority, file_kind, row))

    is_cross_file = False
    if tiered:
        best_priority = min(item[0] for item in tiered)
        pool = [(file_kind, row) for prio, file_kind, row in tiered if prio == best_priority]
    else:
        is_cross_file = True
        pool = [('class_only_fallback', row) for row in class_method_rows]

    # Genuine multi-file ambiguity: >1 distinct seed file tied at the same best priority
    distinct_files = {row['file'] for _, row in pool}
    if len(distinct_files) > 1:
        return [], 'ambiguous', [row for _, row in pool]

    mapped: list[dict[str, Any]] = []
    seen_seed_keys: set[tuple[Any, Any, Any]] = set()
    for file_kind, row in pool:
        skey = (row.get('file'), row.get('class_name'), row.get('signature'))
        if skey in seen_seed_keys:
            continue
        seen_seed_keys.add(skey)
        sig = row.get('signature', '')
        norm_sig = _normalize_signature(sig)
        if sig in orig_by_sig:
            orig_ref = orig_by_sig[sig]
            callable_kind = 'exact_signature'
        elif norm_sig in orig_by_norm:
            orig_ref = orig_by_norm[norm_sig]
            callable_kind = 'normalized_signature'
        else:
            orig_ref = rep
            callable_kind = 'class_and_method_fallback' if is_cross_file else 'class_and_method_overload'
        mapped.append(_mapped_record(orig_ref, row, file_kind, callable_kind))

    return mapped, 'matched', []


def find_seed_buggy_target_intersection(
    *,
    granularity: str,
    orig_buggy_targets: list[dict[str, Any]],
    orig_files: set[str] | list[str] | None,
    seed_buggy_methods: list[dict[str, Any]],
) -> dict[str, Any]:
    """Check whether seed_buggy_db intersects with at least one ground-truth target."""
    if granularity == 'file':
        expected_files = sorted(set(orig_files or []))
        seed_files = sorted({m['file'] for m in seed_buggy_methods if m.get('file')})
        matched_files = []
        for ofile in expected_files:
            for sfile in seed_files:
                prio = _match_seed_file_priority(ofile, sfile)
                if prio is not None:
                    matched_files.append({
                        'orig_file': ofile,
                        'seed_file': sfile,
                        'file_match_kind': prio[1],
                        'callable_match_kind': 'file',
                    })
                    break
        return {
            'granularity': 'file',
            'has_intersection': bool(matched_files),
            'matched_targets': matched_files,
            'expected_count': len(expected_files),
        }

    unique_buggy = _dedupe_targets(orig_buggy_targets)
    groups = _group_targets_by_method(unique_buggy)
    matched: list[dict[str, Any]] = []
    seen_seed_keys: set[tuple[Any, Any, Any]] = set()
    rows_by_key = {
        (r.get('file'), r.get('class_name'), r.get('signature')): r
        for r in seed_buggy_methods
    }
    for _spec, group_targets in groups:
        records, outcome, _cands = _resolve_method_group(group_targets, seed_buggy_methods)
        if outcome == 'matched':
            for rec in records:
                skey = (rec['seed_file'], rec['class_name'], rec['signature'])
                if skey in seen_seed_keys:
                    continue
                seen_seed_keys.add(skey)
                row = rows_by_key.get(skey)
                if row and 'body_status' in row:
                    rec = {**rec, 'body_status': row['body_status']}
                matched.append(rec)

    return {
        'granularity': 'function',
        'has_intersection': bool(matched),
        'matched_targets': matched,
        'expected_count': len(groups),
    }


def _mapped_record(
    orig_target: dict[str, Any],
    seed_row: dict[str, Any],
    file_match_kind: str,
    callable_match_kind: str,
) -> dict[str, Any]:
    return {
        'orig_file': orig_target['file'],
        'orig_class_name': orig_target['class_name'],
        'orig_method': orig_target['method'],
        'orig_signature': orig_target['signature'],
        'seed_file': seed_row['file'],
        'class_name': seed_row['class_name'],
        'method': seed_row['method'],
        'signature': seed_row['signature'],
        'start_line': seed_row['start_line'],
        'end_line': seed_row['end_line'],
        'file_match_kind': file_match_kind,
        'callable_match_kind': callable_match_kind,
    }


def _resolve_explicit_side(
    explicit_entries: list[dict[str, Any]],
    seed_methods: list[dict[str, Any]],
    granularity: str,
    side: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    matched = []
    unresolved = []
    ambiguous = []
    missing = []
    if granularity == 'file':
        seed_files = sorted({m['file'] for m in seed_methods})
        for entry in explicit_entries:
            seed_file = entry.get('seed_file') or entry.get('file')
            if seed_file in seed_files:
                matched.append({
                    'orig_file': entry.get('orig_file') or seed_file,
                    'seed_file': seed_file,
                    'file_match_kind': 'explicit',
                    'callable_match_kind': 'file',
                })
            else:
                unresolved.append(entry)
                missing.append(missing_item(
                    f'missing_seed_{side}_target_mapping',
                    f'Explicit seed {side} target file not found in database: {seed_file}',
                    entry=entry,
                ))
    else:
        for entry in explicit_entries:
            seed_file = entry.get('seed_file') or entry.get('file')
            cls = entry.get('class_name') or entry.get('class')
            sig = entry.get('signature')
            meth = entry.get('method')
            cands = [
                m for m in seed_methods
                if m['file'] == seed_file and (not cls or m['class_name'] == cls)
                and ((sig and m['signature'] == sig) or (not sig and meth and m['method'] == meth))
            ]
            if len(cands) == 1:
                row = cands[0]
                matched.append({
                    'orig_file': entry.get('orig_file') or seed_file,
                    'orig_class_name': entry.get('orig_class_name') or row['class_name'],
                    'orig_method': entry.get('orig_method') or row['method'],
                    'orig_signature': entry.get('orig_signature') or row['signature'],
                    'seed_file': row['file'],
                    'class_name': row['class_name'],
                    'method': row['method'],
                    'signature': row['signature'],
                    'start_line': row['start_line'],
                    'end_line': row['end_line'],
                    'file_match_kind': 'explicit',
                    'callable_match_kind': 'explicit',
                })
            elif len(cands) > 1:
                ambiguous.append({'target': entry, 'candidates': cands})
                missing.append(missing_item(
                    f'ambiguous_seed_{side}_target_mapping',
                    f'Explicit seed {side} target matched multiple callables',
                    entry=entry,
                ))
            else:
                unresolved.append(entry)
                missing.append(missing_item(
                    f'missing_seed_{side}_target_mapping',
                    f'Explicit seed {side} target not found in database',
                    entry=entry,
                ))
    status = 'ambiguous' if ambiguous else ('missing' if unresolved or not matched else 'complete')
    return {
        'side': side,
        'granularity': granularity,
        'mapping_source': 'explicit',
        'status': status,
        'matched_targets': matched,
        'unresolved_targets': unresolved,
        'ambiguous_targets': ambiguous,
        'deleted_targets': [],
    }, missing


def map_seed_targets(
    *,
    granularity: str,
    orig_buggy_targets: list[dict[str, Any]],
    orig_fixed_targets: list[dict[str, Any]],
    orig_deleted_targets: list[dict[str, Any]],
    seed_buggy_methods: list[dict[str, Any]],
    seed_fixed_methods: list[dict[str, Any]],
    orig_files: set[str] | list[str] | None = None,
    explicit_mapping: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Map original ground-truth targets onto seed_buggy_db and seed_fixed_db.

    Fail-closed rules:
    - seed_buggy_db must map at least one original target unambiguously.
    - Every target mapped on seed_buggy_db that was NOT deleted in the original fix
      must also map unambiguously on seed_fixed_db (preventing false alignment).
    - If a target WAS deleted in the original fix and is absent in seed_fixed_db,
      record it under fixed.deleted_targets with status='target_deleted'.
    """
    missing: list[dict[str, Any]] = []

    if isinstance(explicit_mapping, dict) and (
        isinstance(explicit_mapping.get('buggy'), list)
        and isinstance(explicit_mapping.get('fixed'), list)
    ):
        b_side, b_miss = _resolve_explicit_side(
            explicit_mapping['buggy'], seed_buggy_methods, granularity, 'buggy')
        if explicit_mapping.get('fixed_target_deleted') and not explicit_mapping['fixed']:
            f_side = {
                'side': 'fixed',
                'granularity': granularity,
                'mapping_source': 'explicit',
                'status': 'target_deleted',
                'matched_targets': [],
                'unresolved_targets': [],
                'ambiguous_targets': [],
                'deleted_targets': list(explicit_mapping.get('deleted_targets', [])),
            }
            f_miss = []
        else:
            f_side, f_miss = _resolve_explicit_side(
                explicit_mapping['fixed'], seed_fixed_methods, granularity, 'fixed')
        missing.extend(b_miss)
        missing.extend(f_miss)
        complete = (
            b_side['status'] == 'complete'
            and f_side['status'] in ('complete', 'target_deleted')
            and not missing
        )
        return {
            'granularity': granularity,
            'complete': complete,
            'buggy': b_side,
            'fixed': f_side,
        }, missing

    if granularity == 'file':
        expected_files = sorted(set(orig_files or []))
        if not expected_files:
            missing.append(missing_item(
                'missing_original_target_mapping',
                'No original target files available for file-level seed mapping',
            ))
            empty = {
                'granularity': 'file',
                'complete': False,
                'buggy': {'side': 'buggy', 'status': 'missing', 'matched_targets': [], 'unresolved_targets': [], 'ambiguous_targets': [], 'deleted_targets': []},
                'fixed': {'side': 'fixed', 'status': 'missing', 'matched_targets': [], 'unresolved_targets': [], 'ambiguous_targets': [], 'deleted_targets': []},
            }
            return empty, missing

        def _map_files(methods: list[dict[str, Any]], side: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            seed_files = sorted({m['file'] for m in methods})
            matched_f, unresolved_f, ambiguous_f, miss_f = [], [], [], []
            for ofile in expected_files:
                matches = []
                for sfile in seed_files:
                    prio = _match_seed_file_priority(ofile, sfile)
                    if prio is not None:
                        matches.append((prio[0], prio[1], sfile))
                if not matches:
                    unresolved_f.append({'orig_file': ofile})
                    continue
                best = min(m[0] for m in matches)
                best_matches = [(mk, sf) for pr, mk, sf in matches if pr == best]
                if len(best_matches) == 1:
                    mk, sf = best_matches[0]
                    matched_f.append({
                        'orig_file': ofile,
                        'seed_file': sf,
                        'file_match_kind': mk,
                        'callable_match_kind': 'file',
                    })
                else:
                    ambiguous_f.append({'orig_file': ofile, 'candidates': [sf for _, sf in best_matches]})
                    miss_f.append(missing_item(
                        f'ambiguous_seed_{side}_target_mapping',
                        f'Ambiguous seed {side} file mapping for {ofile}',
                        orig_file=ofile,
                        candidates=[sf for _, sf in best_matches],
                    ))
            if ambiguous_f:
                status = 'ambiguous'
            elif not matched_f:
                status = 'missing'
                miss_f.append(missing_item(
                    f'missing_seed_{side}_target_mapping',
                    f'No target files mapped in seed_{side}_db',
                    expected_files=expected_files,
                ))
            elif unresolved_f:
                status = 'partial'
            else:
                status = 'complete'
            return {
                'side': side,
                'granularity': 'file',
                'mapping_source': 'auto_from_original_truth',
                'status': status,
                'matched_targets': matched_f,
                'unresolved_targets': unresolved_f,
                'ambiguous_targets': ambiguous_f,
                'deleted_targets': [],
            }, miss_f

        b_side, b_miss = _map_files(seed_buggy_methods, 'buggy')
        f_side, f_miss = _map_files(seed_fixed_methods, 'fixed')
        missing.extend(b_miss)
        missing.extend(f_miss)
        # Ensure every file mapped on buggy is also mapped on fixed
        mapped_buggy_orig_files = {t['orig_file'] for t in b_side['matched_targets']}
        mapped_fixed_orig_files = {t['orig_file'] for t in f_side['matched_targets']}
        missing_fixed_files = sorted(mapped_buggy_orig_files - mapped_fixed_orig_files)
        if missing_fixed_files:
            f_side['status'] = 'missing'
            missing.append(missing_item(
                'missing_seed_fixed_target_mapping',
                f'Mapped buggy target file(s) missing in seed_fixed_db: {missing_fixed_files}',
                missing_files=missing_fixed_files,
            ))
        complete = (
            b_side['status'] in ('complete', 'partial')
            and bool(b_side['matched_targets'])
            and f_side['status'] in ('complete', 'partial')
            and not missing
        )
        return {
            'granularity': 'file',
            'complete': complete,
            'buggy': b_side,
            'fixed': f_side,
        }, missing

    # Function-level granularity: match by (file, class_name, method), matching all
    # same-name overloads in the resolved seed file (aligned with Evaluator & V2 verifier).
    unique_buggy = _dedupe_targets(orig_buggy_targets)
    unique_fixed = _dedupe_targets(orig_fixed_targets)
    unique_deleted = _dedupe_targets(orig_deleted_targets)
    deleted_keys = {method_key(t) for t in unique_deleted}
    fixed_groups_by_spec = dict(_group_targets_by_method(unique_fixed))

    if not unique_buggy:
        missing.append(missing_item(
            'missing_original_target_mapping',
            'No original ground-truth target callables available for seed target mapping',
        ))
        return {
            'granularity': 'function',
            'complete': False,
            'buggy': {'side': 'buggy', 'granularity': 'function', 'mapping_source': 'auto_from_original_truth', 'status': 'missing', 'matched_targets': [], 'unresolved_targets': [], 'ambiguous_targets': [], 'deleted_targets': []},
            'fixed': {'side': 'fixed', 'granularity': 'function', 'mapping_source': 'auto_from_original_truth', 'status': 'missing', 'matched_targets': [], 'unresolved_targets': [], 'ambiguous_targets': [], 'deleted_targets': []},
        }, missing

    buggy_groups = _group_targets_by_method(unique_buggy)
    buggy_matched: list[dict[str, Any]] = []
    buggy_matched_specs: list[tuple[tuple[str, str, str], list[dict[str, Any]]]] = []
    buggy_unresolved: list[dict[str, Any]] = []
    buggy_ambiguous: list[dict[str, Any]] = []
    seen_buggy_keys: set[tuple[Any, Any, Any]] = set()

    for spec, group_targets in buggy_groups:
        records, outcome, cands = _resolve_method_group(group_targets, seed_buggy_methods)
        if outcome == 'matched' and records:
            buggy_matched_specs.append((spec, group_targets))
            for rec in records:
                skey = (rec['seed_file'], rec['class_name'], rec['signature'])
                if skey not in seen_buggy_keys:
                    seen_buggy_keys.add(skey)
                    buggy_matched.append(rec)
        elif outcome == 'ambiguous':
            rep = group_targets[0]
            buggy_ambiguous.append({'target': rep, 'candidates': cands})
            missing.append(missing_item(
                'ambiguous_seed_buggy_target_mapping',
                f'Target {rep["class_name"]}.{rep["method"]} matched multiple files in seed_buggy_db',
                target=rep,
                candidate_count=len(cands),
            ))
        else:
            buggy_unresolved.extend(group_targets)

    if buggy_ambiguous:
        buggy_status = 'ambiguous'
    elif not buggy_matched:
        buggy_status = 'missing'
        missing.append(missing_item(
            'missing_seed_buggy_target_mapping',
            'Could not map any original vulnerable target callable into seed_buggy_db',
            unresolved_targets=buggy_unresolved,
        ))
    elif buggy_unresolved:
        buggy_status = 'partial'
    else:
        buggy_status = 'complete'

    buggy_side = {
        'side': 'buggy',
        'granularity': 'function',
        'mapping_source': 'auto_from_original_truth',
        'status': buggy_status,
        'matched_targets': buggy_matched,
        'unresolved_targets': buggy_unresolved,
        'ambiguous_targets': buggy_ambiguous,
        'deleted_targets': [],
    }

    # Map fixed targets corresponding to all mapped buggy (file, class_name, method) specs
    fixed_matched: list[dict[str, Any]] = []
    fixed_unresolved: list[dict[str, Any]] = []
    fixed_ambiguous: list[dict[str, Any]] = []
    fixed_deleted: list[dict[str, Any]] = []
    seen_fixed_keys: set[tuple[Any, Any, Any]] = set()

    expected_fixed_specs = buggy_matched_specs if buggy_matched_specs else buggy_groups
    for spec, orig_group in expected_fixed_specs:
        fixed_group = fixed_groups_by_spec.get(spec, orig_group)
        records, outcome, cands = _resolve_method_group(fixed_group, seed_fixed_methods)
        group_deleted = all(method_key(t) in deleted_keys for t in orig_group)
        if outcome == 'matched' and records:
            for rec in records:
                skey = (rec['seed_file'], rec['class_name'], rec['signature'])
                if skey not in seen_fixed_keys:
                    seen_fixed_keys.add(skey)
                    fixed_matched.append(rec)
        elif outcome == 'ambiguous':
            rep = fixed_group[0]
            fixed_ambiguous.append({'target': rep, 'candidates': cands})
            missing.append(missing_item(
                'ambiguous_seed_fixed_target_mapping',
                f'Target {rep["class_name"]}.{rep["method"]} matched multiple files in seed_fixed_db',
                target=rep,
                candidate_count=len(cands),
            ))
        elif group_deleted:
            fixed_deleted.extend(orig_group)
        else:
            rep = fixed_group[0]
            fixed_unresolved.extend(fixed_group)
            missing.append(missing_item(
                'missing_seed_fixed_target_mapping',
                f'Non-deleted target {rep["class_name"]}.{rep["method"]} missing in seed_fixed_db',
                target=rep,
            ))

    if fixed_ambiguous:
        fixed_status = 'ambiguous'
    elif fixed_unresolved:
        fixed_status = 'missing'
    elif fixed_deleted and not fixed_matched:
        fixed_status = 'target_deleted'
    elif fixed_matched:
        fixed_status = 'complete'
    else:
        fixed_status = 'missing'
        missing.append(missing_item(
            'missing_seed_fixed_target_mapping',
            'No target callables mapped in seed_fixed_db',
        ))

    fixed_side = {
        'side': 'fixed',
        'granularity': 'function',
        'mapping_source': 'auto_from_original_truth',
        'status': fixed_status,
        'matched_targets': fixed_matched,
        'unresolved_targets': fixed_unresolved,
        'ambiguous_targets': fixed_ambiguous,
        'deleted_targets': fixed_deleted,
    }

    complete = (
        buggy_status in ('complete', 'partial')
        and bool(buggy_matched)
        and fixed_status in ('complete', 'target_deleted')
        and not buggy_ambiguous
        and not fixed_ambiguous
        and not fixed_unresolved
    )
    return {
        'granularity': 'function',
        'complete': complete,
        'buggy': buggy_side,
        'fixed': fixed_side,
    }, missing


def _select_historical_candidates(run_dir: Path, result_data: dict[str, Any] | None) -> list[dict[str, Any]]:
    """List all historical attempt candidates and their differential evaluation reports."""
    candidates: list[dict[str, Any]] = []
    attempts_dir = run_dir / 'attempts'
    if attempts_dir.is_dir():
        attempt_dirs = []
        for entry in attempts_dir.iterdir():
            if entry.is_dir() and entry.name.isdigit():
                attempt_dirs.append((int(entry.name), entry))
        for attempt_num, adir in sorted(attempt_dirs):
            q_path = adir / 'query.ql'
            eval_path = adir / 'evaluation.json'
            eval_data, eval_err = read_json_file(eval_path)
            candidates.append({
                'attempt': attempt_num,
                'query_path': str(q_path.resolve()) if q_path.is_file() else None,
                'query_sha256': sha256_file(q_path) if q_path.is_file() else None,
                'evaluation_path': str(eval_path.resolve()) if eval_path.is_file() else None,
                'evaluation_error': eval_err if eval_err != 'missing' else None,
                'evaluation': eval_data if isinstance(eval_data, dict) else None,
                'buggy_sarif': str((adir / 'buggy.sarif').resolve()) if (adir / 'buggy.sarif').is_file() else None,
                'fixed_sarif': str((adir / 'fixed.sarif').resolve()) if (adir / 'fixed.sarif').is_file() else None,
            })
    return candidates


def load_historical_run_inputs(
    run_dir: Path | str,
    *,
    query_override: Path | str | None = None,
    seed_buggy_db: Path | str | None = None,
    seed_fixed_db: Path | str | None = None,
    seed_buggy_src: Path | str | None = None,
    seed_fixed_src: Path | str | None = None,
    seed_verification_path: Path | str | None = None,
    seed_target_mapping_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load and validate all inputs from an autoql_runs historical run directory.

    Explicitly records every missing database, vuln_spec, candidate query,
    original differential evaluation report, or target mapping.
    """
    run_path = Path(run_dir).resolve()
    missing: list[dict[str, Any]] = []

    manifest, manifest_err = read_json_file(run_path / 'manifest.json')
    task: PatchTask | None = None
    if manifest_err:
        missing.append(missing_item(
            'missing_manifest' if manifest_err == 'missing' else 'invalid_manifest',
            f'manifest.json {manifest_err}',
            path=str(run_path / 'manifest.json'),
        ))
    elif isinstance(manifest, dict):
        try:
            task = PatchTask(**{k: v for k, v in manifest.items() if k in PatchTask.__dataclass_fields__})
        except TypeError as exc:
            missing.append(missing_item('invalid_manifest', f'Manifest fields invalid: {exc}', path=str(run_path / 'manifest.json')))

    # vuln_spec.json (validated against AnalysisAgent's VulnerabilitySpec without modifying AnalysisAgent)
    spec_path = run_path / 'vuln_spec.json'
    spec_raw, spec_err = read_json_file(spec_path)
    vuln_spec: dict[str, Any] | None = None
    if spec_err:
        missing.append(missing_item(
            'missing_vuln_spec' if spec_err == 'missing' else 'invalid_vuln_spec',
            f'vuln_spec.json {spec_err}',
            path=str(spec_path),
        ))
    else:
        try:
            vuln_spec = VulnerabilitySpec.model_validate(spec_raw).model_dump()
        except Exception as exc:
            missing.append(missing_item(
                'invalid_vuln_spec',
                f'vuln_spec.json failed schema validation: {exc}',
                path=str(spec_path),
            ))

    result_data, result_err = read_json_file(run_path / 'result.json')
    preflight_data, _ = read_json_file(run_path / 'preflight.json')

    # Original databases validation
    orig_buggy_meta, orig_b_miss = validate_codeql_database_dir(
        task.buggy_db_path if task else None,
        label='original_buggy_db',
        missing_code='missing_original_buggy_db',
        invalid_code='invalid_original_buggy_db',
    )
    orig_fixed_meta, orig_f_miss = validate_codeql_database_dir(
        task.fixed_db_path if task else None,
        label='original_fixed_db',
        missing_code='missing_original_fixed_db',
        invalid_code='invalid_original_fixed_db',
    )
    missing.extend(orig_b_miss)
    missing.extend(orig_f_miss)

    # Candidate query & original differential report selection
    candidates = _select_historical_candidates(run_path, result_data if isinstance(result_data, dict) else None)
    final_ql = run_path / 'final.ql'
    final_sha = sha256_file(final_ql) if final_ql.is_file() else None

    selected_query_path: str | None = None
    selected_query_sha256: str | None = None
    selected_attempt: int | None = None
    original_evaluation: dict[str, Any] | None = None
    original_evaluation_path: str | None = None
    query_source = 'none'

    if query_override is not None:
        qpath = Path(query_override).resolve()
        if not qpath.is_file():
            missing.append(missing_item('missing_candidate_query', f'Override query not found: {qpath}', path=str(qpath)))
        else:
            selected_query_path = str(qpath)
            selected_query_sha256 = sha256_file(qpath)
            query_source = 'override'
            # Reuse historical evaluation only if an attempt has the exact same sha256
            for cand in reversed(candidates):
                if cand['query_sha256'] == selected_query_sha256 and isinstance(cand['evaluation'], dict):
                    selected_attempt = cand['attempt']
                    original_evaluation = cand['evaluation']
                    original_evaluation_path = cand['evaluation_path']
                    break
    else:
        if final_ql.is_file():
            selected_query_path = str(final_ql.resolve())
            selected_query_sha256 = final_sha
            query_source = 'final.ql'
            for cand in reversed(candidates):
                if cand['query_sha256'] == final_sha and isinstance(cand['evaluation'], dict):
                    selected_attempt = cand['attempt']
                    original_evaluation = cand['evaluation']
                    original_evaluation_path = cand['evaluation_path']
                    break
            if original_evaluation is None and isinstance(result_data, dict) and isinstance(result_data.get('evaluation'), dict):
                original_evaluation = result_data['evaluation']
                original_evaluation_path = str((run_path / 'result.json').resolve())
                selected_attempt = result_data.get('attempt') or result_data.get('candidate_count')
        else:
            # Prefer latest attempt with an evaluation.json, else latest attempt with query.ql
            evaluated = [c for c in candidates if c['query_path'] and isinstance(c['evaluation'], dict)]
            with_query = [c for c in candidates if c['query_path']]
            chosen = evaluated[-1] if evaluated else (with_query[-1] if with_query else None)
            if chosen is not None:
                selected_query_path = chosen['query_path']
                selected_query_sha256 = chosen['query_sha256']
                selected_attempt = chosen['attempt']
                original_evaluation = chosen['evaluation']
                original_evaluation_path = chosen['evaluation_path']
                query_source = f'attempts/{chosen["attempt"]}/query.ql'

    if selected_query_path is None:
        missing.append(missing_item('missing_candidate_query', 'No candidate .ql query found in historical run', run_dir=str(run_path)))
    if original_evaluation is None:
        missing.append(missing_item(
            'missing_original_evaluation_report',
            'No original (buggy_db, fixed_db) differential evaluation report found for selected candidate query',
            run_dir=str(run_path),
            query_source=query_source,
        ))
    else:
        required_eval_keys = ('verified', 'buggy', 'fixed', 'fixed_target_status')
        absent = [k for k in required_eval_keys if k not in original_evaluation]
        if absent:
            missing.append(missing_item(
                'invalid_original_evaluation_report',
                f'Original evaluation report missing required keys: {absent}',
                path=original_evaluation_path,
            ))

    # Original ground-truth targets via existing Evaluator + structure CSVs
    orig_targets_info: dict[str, Any] = {
        'available': False,
        'granularity': None,
        'mapping_unknown': None,
        'buggy_targets': [],
        'fixed_targets': [],
        'deleted_targets': [],
        'files': [],
        'error': None,
    }
    buggy_csv = run_path / 'buggy-structure.csv'
    fixed_csv = run_path / 'fixed-structure.csv'
    if task is not None and buggy_csv.is_file() and fixed_csv.is_file():
        try:
            buggy_methods = load_structure_csv(buggy_csv)
            fixed_methods = load_structure_csv(fixed_csv)
            evaluator = Evaluator(task, buggy_methods, fixed_methods)
            orig_targets_info = {
                'available': True,
                'granularity': evaluator.granularity,
                'mapping_unknown': evaluator.mapping_unknown,
                'buggy_targets': _dedupe_targets(evaluator.targets),
                'fixed_targets': _dedupe_targets(evaluator.fixed_targets),
                'deleted_targets': _dedupe_targets(evaluator.deleted),
                'files': sorted(evaluator.files),
                'error': None,
            }
            if evaluator.mapping_unknown:
                missing.append(missing_item(
                    'unresolved_original_fixed_target_mapping',
                    f'Original Evaluator could not map fixed target(s) for {task.cve_id}',
                    cve_id=task.cve_id,
                ))
        except Exception as exc:
            orig_targets_info['error'] = f'{type(exc).__name__}: {exc}'
            missing.append(missing_item(
                'missing_original_target_mapping',
                f'Original Evaluator failed to resolve targets: {exc}',
                cve_id=task.cve_id,
            ))
    else:
        missing.append(missing_item(
            'missing_original_structure',
            'Missing buggy-structure.csv or fixed-structure.csv for original target resolution',
            buggy_structure_exists=buggy_csv.is_file(),
            fixed_structure_exists=fixed_csv.is_file(),
        ))

    # Existing seed databases discovery
    seed_bundle, seed_missing = discover_seed_bundle(
        run_path,
        seed_buggy_db=seed_buggy_db,
        seed_fixed_db=seed_fixed_db,
        seed_buggy_src=seed_buggy_src,
        seed_fixed_src=seed_fixed_src,
        seed_verification_path=seed_verification_path,
        seed_target_mapping_path=seed_target_mapping_path,
    )
    missing.extend(seed_missing)
    if not seed_bundle.databases_ready:
        missing.append(missing_item(
            'missing_seed_target_mapping',
            'Cannot resolve seed target mapping because seed_buggy_db and/or seed_fixed_db are missing or invalid',
        ))

    return {
        'run_dir': str(run_path),
        'cve_id': task.cve_id if task else (manifest.get('cve_id') if isinstance(manifest, dict) else None),
        'task': task,
        'manifest': manifest if isinstance(manifest, dict) else None,
        'result_final_status': result_data.get('final_status') if isinstance(result_data, dict) else None,
        'result_error': result_err if result_err != 'missing' else None,
        'preflight': preflight_data if isinstance(preflight_data, dict) else None,
        'vuln_spec_path': str(spec_path.resolve()) if spec_path.is_file() else None,
        'vuln_spec_present': vuln_spec is not None,
        'vuln_spec': vuln_spec,
        'original_buggy_db': orig_buggy_meta,
        'original_fixed_db': orig_fixed_meta,
        'original_targets': orig_targets_info,
        'candidates': candidates,
        'selected_candidate': {
            'source': query_source,
            'attempt': selected_attempt,
            'query_path': selected_query_path,
            'query_sha256': selected_query_sha256,
            'original_evaluation_path': original_evaluation_path,
            'original_evaluation': original_evaluation,
        },
        'seed_bundle': seed_bundle,
        'missing_items': missing,
    }
