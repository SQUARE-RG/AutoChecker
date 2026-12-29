"""Program-owned CodeQL execution and extraction. Queries never execute shell."""
import csv
import json
from pathlib import Path
import re
import subprocess
import os
import signal
import time

from autoql.runtime import command, remaining, write_json, write_text
from autoql.thread_limits import (
    TRANSIENT_RESOURCE_RETRY_DELAYS,
    is_transient_resource_error,
    with_codeql_jvm_args,
)
from autoql.timing import timed


class QueryMetadataAnalysisError(RuntimeError):
    """Raised when `codeql database analyze` fails due to query metadata/result-pattern errors."""


_QUERY_METADATA_ANALYSIS_ERROR_RE = re.compile(
    r'INVALID_RESULT_PATTERNS'
    r'|Could not process query metadata'
    r'|Expected result pattern\(s\) are not present'
    r'|A (?:path-)?problem query must (?:define|have)\b'
    r'|The (?:select clause|result pattern) of a (?:path-)?problem query\b'
    r'|Invalid query metadata\b',
    re.IGNORECASE,
)


def is_query_metadata_analysis_error(stderr: str) -> bool:
    """Return True if CodeQL analyze failed because of the query's own metadata/select shape."""
    return bool(stderr and _QUERY_METADATA_ANALYSIS_ERROR_RE.search(stderr))


STRUCTURE_QUERY = '''import java

string topLevelClassName(RefType t) {
  exists(RefType top |
    top = t.getEnclosingType*() and
    not exists(top.getEnclosingType()) and
    result = top.getName()
  )
}

from Callable c
where c.fromSource()
select c.getFile().getRelativePath() as file,
       c.getDeclaringType().getName() as class_name,
       topLevelClassName(c.getDeclaringType()) as top_level_class,
       c.getName() as method,
       c.getSignature() as signature,
       c.getLocation().getStartLine() as start_line,
       c.getBody().getLocation().getEndLine() as end_line
'''


class CodeQL:
    def __init__(self, output, limits, deadline):
        self.output, self.limits, self.deadline = Path(output), limits, deadline
        packs = json.loads(command(['codeql', 'resolve', 'qlpacks', '--format=json']))
        self.java_pack = Path(packs['codeql/java-all'][0])
        self.query_pack = Path(packs['codeql/java-queries'][0])
        self.pack = self.output / 'ql'
        write_text(self.pack / 'qlpack.yml', 'name: autoql/generated\nversion: 0.0.1\ndependencies:\n  codeql/java-all: "' + self.java_pack.name + '"\n')
        self.run(['codeql', 'pack', 'install', str(self.pack)], 'pack-install', 120, strict=True)

    @timed(lambda self, args, label, *a, **kw: 'codeql.' + label)
    def run(self, args, label, timeout, strict=False):
        effective_args = with_codeql_jvm_args(args)
        delays = TRANSIENT_RESOURCE_RETRY_DELAYS
        value = None
        for attempt in range(len(delays) + 1):
            try:
                process = subprocess.Popen(
                    effective_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, start_new_session=True,
                )
            except BlockingIOError:
                if attempt < len(delays):
                    sleep_s = min(delays[attempt], remaining(self.deadline, delays[attempt]))
                    time.sleep(sleep_s)
                    continue
                raise
            try:
                stdout, stderr = process.communicate(timeout=remaining(self.deadline, timeout))
            except BaseException:
                os.killpg(process.pid, signal.SIGKILL)
                stdout, stderr = process.communicate()
                write_json(self.output / 'codeql_logs' / (label + '.json'),
                    {'returncode': process.returncode, 'stdout': stdout, 'stderr': stderr, 'interrupted': True})
                raise
            value = {'returncode': process.returncode, 'stdout': stdout, 'stderr': stderr}
            if attempt > 0:
                value['retries'] = attempt
            if (
                process.returncode != 0
                and attempt < len(delays)
                and is_transient_resource_error(stdout + '\n' + stderr)
            ):
                sleep_s = min(delays[attempt], remaining(self.deadline, delays[attempt]))
                time.sleep(sleep_s)
                continue
            break
        write_json(self.output / 'codeql_logs' / (label + '.json'), value)
        if strict and value['returncode']:
            stderr_tail = value['stderr'][-5000:]
            if is_query_metadata_analysis_error(stderr_tail):
                raise QueryMetadataAnalysisError(
                    'CodeQL query metadata/result-pattern error: ' + stderr_tail
                )
            raise RuntimeError('CodeQL infrastructure/extraction failure: ' + stderr_tail)
        return value

    def compile(self, query, attempt):
        return self.run(['codeql', 'query', 'compile', '--check-only', '--threads=2', '--ram=4096', str(query)],
            f'compile-{attempt}', self.limits.compile_timeout_seconds)

    def analyze_to(self, db, query, sarif_path, label, strict=True):
        sarif = Path(sarif_path)
        sarif.parent.mkdir(parents=True, exist_ok=True)
        result = self.run(['codeql', 'database', 'analyze', str(db), str(query),
            '--format=sarifv2.1.0', '--output=' + str(sarif), '--rerun', '--threads=2', '--ram=4096'],
            label, self.limits.database_run_timeout_seconds, strict=strict)
        data = json.loads(sarif.read_text(encoding='utf-8'))
        if 'runs' not in data:
            raise ValueError('Invalid SARIF')
        return data, {'sarif': str(sarif), 'returncode': result['returncode']}

    def analyze(self, db, query, side, attempt):
        sarif = self.output / 'attempts' / str(attempt) / f'{side}.sarif'
        return self.analyze_to(db, query, sarif, f'analyze-{attempt}-{side}', strict=True)

    def structure_to(self, db, side, bqrs_path=None, csv_path=None):
        query = self.pack / 'structure.ql'
        write_text(query, STRUCTURE_QUERY)
        bqrs = Path(bqrs_path) if bqrs_path else self.output / f'{side}-structure.bqrs'
        target = Path(csv_path) if csv_path else self.output / f'{side}-structure.csv'
        bqrs.parent.mkdir(parents=True, exist_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.run(['codeql', 'query', 'run', str(query), '--database=' + str(db),
            '--output=' + str(bqrs), '--threads=2', '--ram=4096'],
            'structure-' + side, self.limits.database_run_timeout_seconds, strict=True)
        self.run(['codeql', 'bqrs', 'decode', str(bqrs), '--format=csv', '--output=' + str(target)],
            'structure-decode-' + side, 30, strict=True)
        with target.open(encoding='utf-8') as handle:
            rows = list(csv.DictReader(handle))
        if not rows:
            raise ValueError('Database contains no extracted callable bodies')
        for row in rows:
            row['start_line'], row['end_line'] = int(row['start_line']), int(row['end_line'])
        return rows

    def structure(self, db, side):
        return self.structure_to(db, side)
