"""Tests for centralized thread limits, CodeQL JVM flags, and EAGAIN retry guards."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage

from autoql.query_agent.codeql import CodeQL
from autoql.query_agent.graph import run_query
from autoql.query_agent.tools import RetrievalContext
from autoql.runtime import Limits
from autoql.thread_limits import (
    CODEQL_JVM_PROCESSOR_COUNT,
    COMPUTE_NUM_THREADS,
    RUST_WORKER_THREADS,
    configure_process_thread_limits,
    is_transient_resource_error,
    with_codeql_jvm_args,
    with_javac_jvm_args,
    with_maven_jvm_env,
)


QUERY = '''```query
/** @name Test
 * @description Test query.
 * @kind problem
 * @problem.severity warning
 * @id autoql/test
 */
import java
from Method m where m.fromSource() select m, "Test"
```'''


class ThreadLimitsTests(unittest.TestCase):
    def test_configure_process_thread_limits_sets_defaults_and_respects_overrides(self):
        env = {'OMP_NUM_THREADS': '2', 'AUTOQL_CODEQL_JVM_CPUS': '4'}
        applied = configure_process_thread_limits(env)
        self.assertEqual(applied['OMP_NUM_THREADS'], '2')
        self.assertEqual(applied['AUTOQL_CODEQL_JVM_CPUS'], '4')
        self.assertEqual(applied['OPENBLAS_NUM_THREADS'], str(COMPUTE_NUM_THREADS))
        self.assertEqual(applied['MKL_NUM_THREADS'], str(COMPUTE_NUM_THREADS))
        self.assertEqual(applied['RAYON_NUM_THREADS'], str(RUST_WORKER_THREADS))
        self.assertEqual(applied['TOKIO_WORKER_THREADS'], str(RUST_WORKER_THREADS))
        self.assertEqual(applied['TOKENIZERS_PARALLELISM'], 'false')

    def test_with_codeql_jvm_args_injects_safely_and_handles_separator(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AUTOQL_CODEQL_JVM_CPUS', None)
            cmd = with_codeql_jvm_args(['codeql', 'query', 'compile', '--check-only', 'q.ql'])
            self.assertIn(f'-J-XX:ActiveProcessorCount={CODEQL_JVM_PROCESSOR_COUNT}', cmd)

            # Respects '--' separator so build command arguments are untouched.
            cmd_sep = with_codeql_jvm_args(['/opt/codeql/codeql', 'database', 'create', 'db', '--', 'mvn', 'compile'])
            flag = f'-J-XX:ActiveProcessorCount={CODEQL_JVM_PROCESSOR_COUNT}'
            self.assertEqual(cmd_sep.index(flag), cmd_sep.index('--') - 1)

            # No duplicate injection.
            self.assertEqual(with_codeql_jvm_args(cmd).count(flag), 1)

            # Non-codeql commands are untouched.
            git_cmd = ['git', 'status']
            self.assertEqual(with_codeql_jvm_args(git_cmd), git_cmd)

        # Env override works, and 0 disables injection.
        with patch.dict(os.environ, {'AUTOQL_CODEQL_JVM_CPUS': '4'}):
            self.assertIn('-J-XX:ActiveProcessorCount=4', with_codeql_jvm_args(['codeql', 'resolve', 'qlpacks']))
        with patch.dict(os.environ, {'AUTOQL_CODEQL_JVM_CPUS': '0'}):
            self.assertEqual(with_codeql_jvm_args(['codeql', 'resolve', 'qlpacks']), ['codeql', 'resolve', 'qlpacks'])

    def test_javac_and_maven_jvm_helpers(self):
        with patch.dict(os.environ, {'AUTOQL_CODEQL_JVM_CPUS': '6'}):
            self.assertEqual(
                with_javac_jvm_args(['/usr/bin/javac', '@args.txt']),
                ['/usr/bin/javac', '-J-XX:ActiveProcessorCount=6', '@args.txt'],
            )
            self.assertEqual(with_javac_jvm_args(['python3', 'x.py']), ['python3', 'x.py'])
            env = with_maven_jvm_env({'MAVEN_OPTS': '-Xmx2g'})
            self.assertEqual(env['MAVEN_OPTS'], '-Xmx2g -XX:ActiveProcessorCount=6')
            # No duplicate flag.
            self.assertEqual(with_maven_jvm_env(env)['MAVEN_OPTS'], '-Xmx2g -XX:ActiveProcessorCount=6')

    def test_is_transient_resource_error_classification(self):
        self.assertTrue(is_transient_resource_error('/opt/codeql/codeql: 11: Cannot fork'))
        self.assertTrue(is_transient_resource_error('Failed to start thread "GC Thread#1" - pthread_create failed (EAGAIN)'))
        self.assertTrue(is_transient_resource_error('Cannot create VM thread. Out of system resources.'))
        self.assertFalse(is_transient_resource_error('ERROR: getOperator() cannot be resolved for type Expr::BinaryExpr'))
        self.assertFalse(is_transient_resource_error(''))

    def test_codeql_run_retries_blocking_io_and_eagain_without_retrying_syntax_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = object.__new__(CodeQL)
            runner.output = Path(tmp)
            runner.limits = Limits()
            runner.deadline = time.time() + 60

            class FakeProc:
                def __init__(self, rc, out, err):
                    self.pid = 12345
                    self.returncode = rc
                    self._out = out
                    self._err = err
                def communicate(self, timeout=None):
                    return self._out, self._err

            # 1. BlockingIOError -> EAGAIN output -> success on 3rd attempt
            outcomes = iter([
                BlockingIOError(errno.EAGAIN, 'Resource temporarily unavailable'),
                FakeProc(1, 'pthread_create failed (EAGAIN)', ''),
                FakeProc(0, 'ok', ''),
            ])
            seen_cmds = []

            def fake_popen(args, **kwargs):
                seen_cmds.append(args)
                nxt = next(outcomes)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

            with patch('autoql.query_agent.codeql.subprocess.Popen', side_effect=fake_popen), \
                 patch('autoql.query_agent.codeql.time.sleep') as mock_sleep:
                res = runner.run(['codeql', 'query', 'compile', '--check-only', 'q.ql'], 'compile-1', 30)

            self.assertEqual(res['returncode'], 0)
            self.assertEqual(res.get('retries'), 2)
            self.assertEqual(mock_sleep.call_count, 2)
            self.assertTrue(any('-J-XX:ActiveProcessorCount=' in a for a in seen_cmds[0]))
            saved = json.loads((Path(tmp) / 'codeql_logs' / 'compile-1.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['retries'], 2)

            # 2. Normal QL syntax error must NOT be retried
            syntax_calls = []
            def fake_syntax_popen(args, **kwargs):
                syntax_calls.append(args)
                return FakeProc(2, '', 'ERROR: unresolved predicate foo')

            with patch('autoql.query_agent.codeql.subprocess.Popen', side_effect=fake_syntax_popen), \
                 patch('autoql.query_agent.codeql.time.sleep') as mock_sleep2:
                res2 = runner.run(['codeql', 'query', 'compile', '--check-only', 'q.ql'], 'compile-2', 30)

            self.assertEqual(res2['returncode'], 2)
            self.assertEqual(len(syntax_calls), 1)
            self.assertEqual(mock_sleep2.call_count, 0)

    def test_compile_node_raises_infra_error_instead_of_burning_compile_repair_on_eagain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            class EnvFailingCompiler:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 2, 'stdout': '', 'stderr': '/opt/codeql/codeql: 11: Cannot fork\n'}
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            class FakeLLM:
                deadline = time.time() + 60
                calls = 0
                def call(self, messages, tools, phase):
                    self.calls += 1
                    return AIMessage(content=QUERY)

            llm = FakeLLM()
            with self.assertRaisesRegex(RuntimeError, 'OS resource exhaustion'):
                run_query(
                    task,
                    {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                    llm,
                    RetrievalContext(root, Limits()),
                    EnvFailingCompiler(),
                    SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                    Limits(),
                )
            # Only 1 model call (never entered compile_repair on 'Cannot fork').
            self.assertEqual(llm.calls, 1)


if __name__ == '__main__':
    unittest.main()
