"""File/function recall only, with no hidden truth sent to synthesis prompts."""
import csv
from pathlib import PurePosixPath, Path
from urllib.parse import unquote, urlparse, urljoin
import re

import yaml


def normalize_uri(uri, source_root, bases=None, base_id=None):
    bases = bases or {}
    if base_id:
        base = bases.get(base_id)
        if base is None:
            if base_id == '%SRCROOT%':
                # CodeQL intentionally omits originalUriBaseIds for portable results.
                base = {'uri': Path(source_root).as_uri().rstrip('/') + '/'}
            else:
                raise ValueError('Unknown SARIF uriBaseId')
        uri = urljoin(base.get('uri', ''), uri)
    parsed = urlparse(uri)
    if parsed.scheme not in ('', 'file'):
        raise ValueError('Unsupported SARIF URI scheme')
    path = unquote(parsed.path).replace('\\', '/')
    root = str(source_root).replace('\\', '/').rstrip('/')
    if path.startswith('/'):
        if not path.startswith(root + '/'):
            raise ValueError('SARIF location outside database source root')
        path = path[len(root) + 1:]
    result = PurePosixPath(path)
    if '..' in result.parts:
        raise ValueError('Unsafe SARIF path')
    return str(result)


def location_points(sarif, source_root):
    for run_index, run in enumerate(sarif.get('runs', [])):
        bases = run.get('originalUriBaseIds', {})
        artifacts = run.get('artifacts', [])
        for result_index, result in enumerate(run.get('results', [])):
            main = result.get('locations', [])
            paths = result.get('codeFlows') or []
            groups = []
            if paths:
                for pi, flow in enumerate(paths):
                    locations = [loc.get('location', {}) for thread in flow.get('threadFlows', [])
                                 for loc in thread.get('locations', [])]
                    groups.append((pi, 'path', locations))
            else:
                groups.append((None, 'primary', main))
            for pi, basis, locations in groups + ([(None, 'primary_auxiliary', main)] if paths else []):
                for loc in locations:
                    physical = loc.get('physicalLocation', {})
                    art = physical.get('artifactLocation', {})
                    if not art.get('uri') and 'index' in art:
                        art = artifacts[art['index']]['location']
                    if not art.get('uri'):
                        continue
                    yield {'result_id': [run_index, result_index], 'path_id': pi, 'basis': basis,
                        'file': normalize_uri(art['uri'], source_root, bases, art.get('uriBaseId')),
                        'line': physical.get('region', {}).get('startLine')}


_SYNTHETIC_INITIALIZERS = frozenset({'<clinit>', '<obinit>'})


def enclosing(point, methods):
    if point['line'] is None:
        raise ValueError('Function evaluation requires a physical location line')
    candidates = [m for m in methods if m['file'] == point['file'] and
                  m['start_line'] <= point['line'] <= m['end_line']]
    if not candidates:
        return None  # Class/field locations legitimately have no enclosing callable.
    candidates.sort(key=lambda m: (m['end_line'] - m['start_line'], m['start_line'], m['end_line']))
    idx = 0
    while idx < len(candidates):
        span = (candidates[idx]['start_line'], candidates[idx]['end_line'])
        tied = []
        while idx < len(candidates) and (candidates[idx]['start_line'], candidates[idx]['end_line']) == span:
            tied.append(candidates[idx])
            idx += 1
        if len(tied) == 1:
            return tied[0]
        # Prefer real callables over compiler-synthesized <clinit>/<obinit> anchored at class headers.
        non_synth = [m for m in tied if m.get('method') not in _SYNTHETIC_INITIALIZERS]
        if len(non_synth) == 1:
            return non_synth[0]
        if not non_synth:
            # All tied callables at this span are synthetic initializers; continue to any outer callable (or None).
            continue
        # If multiple anonymous/lambda callables share one line (e.g., nested lambdas), fall back to outer callable.
        if all(not (m.get('class_name') or '') for m in non_synth):
            continue
        raise ValueError('Ambiguous enclosing callable')
    return None


def method_key(row):
    return (row['file'], row['class_name'], row['signature'])


def _match_methods(methods, file_path, class_name, method_name, signature=None):
    """Match methods by (file, class, method), falling back to top_level_class for nested types."""
    candidates = [m for m in methods if m['file'] == file_path and
                  m['method'] == method_name and
                  (signature is None or m['signature'] == signature)]
    exact = [m for m in candidates if m['class_name'] == class_name]
    if exact:
        return exact
    return [m for m in candidates if m.get('top_level_class') == class_name]


def _target_deleted_in_patch(target, deleted_lines):
    """Check whether a missing target method was deleted in the fix diff.

    Accepts either 100% line deletion or declaration-line deletion with at least
    half the body lines deleted (git Myers diff can align isolated '}' / '} else {'
    lines of a deleted method with adjacent newly inserted blocks).
    """
    lines = set(range(target['start_line'], target['end_line'] + 1))
    if not lines:
        return False
    return lines <= deleted_lines or (
        target['start_line'] in deleted_lines
        and len(lines & deleted_lines) * 2 >= len(lines)
    )


class Evaluator:
    def __init__(self, task, buggy_methods, fixed_methods):
        self.task = task
        self.methods = {'buggy': buggy_methods, 'fixed': fixed_methods}
        with (Path(task.dataset_dir) / 'fix_info.csv').open() as handle:
            self.truth = [r for r in csv.DictReader(handle) if r['cve_id'] == task.cve_id]
        if not self.truth:
            raise ValueError('Missing method-level ground truth')
        self.files = {r['file'] for r in self.truth}
        self.granularity = 'function' if all(r.get('method') for r in self.truth) else 'file'
        self.targets = []
        self.fixed_targets = []
        self.mapping_unknown = False
        self.deleted = []
        if self.granularity == 'function':
            seen_specs = set()
            seen_targets = set()
            seen_fixed = set()
            seen_deleted = set()
            for row in self.truth:
                # Legacy signatures are source declarations. Only explicit CodeQL
                # signatures select individual overloads for scoring.
                declaration = row.get('signature') or ''
                signature = declaration[len('codeql:'):] if declaration.startswith('codeql:') else None
                spec = (row['file'], row['class'], row['method'], signature)
                if spec in seen_specs:
                    continue
                seen_specs.add(spec)
                candidates = _match_methods(buggy_methods, *spec)
                if not candidates:
                    raise ValueError(
                        f'Ground truth cannot be resolved to an extracted function: '
                        f'{row["file"]}:{row["class"]}.{row["method"]}'
                    )
                for target in candidates:
                    tkey = method_key(target)
                    if tkey not in seen_targets:
                        seen_targets.add(tkey)
                        self.targets.append(target)
                fixed_matches = _match_methods(fixed_methods, *spec)
                if fixed_matches:
                    for fm in fixed_matches:
                        fkey = method_key(fm)
                        if fkey not in seen_fixed:
                            seen_fixed.add(fkey)
                            self.fixed_targets.append(fm)
                else:
                    # Conservatively reject possible moves; verify actual removal in Git patch.
                    from autoql.task_loader import git
                    patch = git(Path(task.repo_path), 'diff', '--unified=0', task.buggy_commit,
                                task.fix_commit, '--', row['file'])
                    # When Git deletes a named type's source file, an anonymous
                    # override in another file alone is not evidence of a move.
                    named_type_file_deleted = all(t['class_name'] for t in candidates) and bool(
                        re.search(r'^deleted file mode ', patch, re.M)
                    )
                    similar = [m for m in fixed_methods if m['method'] == row['method'] and
                               (m['class_name'] or not named_type_file_deleted)]
                    if all(not t['class_name'] for t in candidates):
                        # Anonymous overrides are anchored to their enclosing type.
                        # Overrides in unrelated types do not indicate a move.
                        similar = [m for m in similar if m['file'] == row['file'] or
                                   m.get('top_level_class') == row['class']]
                    deleted_lines = set()
                    for start, length in re.findall(r'^@@ -(\d+)(?:,(\d+))? \+[^\n]+@@', patch, re.M):
                        a, n = int(start), int(length or 1)
                        deleted_lines.update(range(a, a + n))
                    if not similar and all(
                        _target_deleted_in_patch(t, deleted_lines)
                        for t in candidates
                    ):
                        for target in candidates:
                            dkey = method_key(target)
                            if dkey not in seen_deleted:
                                seen_deleted.add(dkey)
                                self.deleted.append(target)
                    else:
                        self.mapping_unknown = True

    def hits(self, data, side):
        db = self.task.buggy_db_path if side == 'buggy' else self.task.fixed_db_path
        root = yaml.safe_load((Path(db) / 'codeql-database.yml').read_text())['sourceLocationPrefix']
        targets = self.targets if side == 'buggy' else self.fixed_targets
        keys = {method_key(t) for t in targets}
        hits = []
        for point in location_points(data, root):
            function_hit = False
            if self.granularity == 'function' and point['file'] in {t['file'] for t in targets}:
                method = enclosing(point, self.methods[side])
                function_hit = method is not None and method_key(method) in keys
            if point['file'] in self.files or function_hit:
                hits.append({**point, 'file_hit': point['file'] in self.files, 'function_hit': function_hit})
        counted = [p for p in hits if p['basis'] != 'primary_auxiliary']
        return {'hit_file': any(p['file_hit'] for p in counted),
                'hit_function': any(p['function_hit'] for p in counted), 'hits': hits,
                'num_results': sum(len(r.get('results', [])) for r in data.get('runs', []))}

    def evaluate(self, buggy, fixed):
        old, new = self.hits(buggy, 'buggy'), self.hits(fixed, 'fixed')
        key = 'hit_function' if self.granularity == 'function' else 'hit_file'
        status = 'unresolved' if self.mapping_unknown else ('still_present' if new[key] else
                 ('target_deleted' if self.deleted and not self.fixed_targets else 'disappeared'))
        return {'evaluation_granularity': self.granularity, 'buggy': old, 'fixed': new,
                'fixed_target_status': status, 'verified': old[key] and status in ('disappeared', 'target_deleted'),
                'manual_review': 'pending', 'deleted_targets': self.deleted}
