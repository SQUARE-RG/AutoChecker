from pathlib import Path
import json
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest

from langchain_core.messages import AIMessage
from autoql.runtime import Limits
from autoql.query_agent.graph import run_query
from autoql.query_agent.tools import RetrievalContext

QUERY = '''query_code:
```query
/** @name Test
 * @description Test query.
 * @kind problem
 * @problem.severity warning
 * @id autoql/test
 */
import java
from Method m where m.fromSource() select m, "Test"
```'''

NEEDS_EVIDENCE = '''```json
{"status":"needs_evidence","reason":"Add the buggy caller that supplies the sink argument."}
```'''


class FakeLLM:
    deadline = time.time() + 60
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0
        self.seen = []
        self.seen_tools = []
    def call(self, messages, tools, phase):
        self.calls += 1
        self.seen.append(messages)
        self.seen_tools.append([t.name for t in tools])
        return next(self.responses)


class GraphTests(unittest.TestCase):
    def test_initial_generation_can_request_evidence_without_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = SimpleNamespace(output_dir=tmp)
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                FakeLLM([AIMessage(content=NEEDS_EVIDENCE)]),
                RetrievalContext(Path(tmp), Limits()), None, None, Limits())
            self.assertEqual(result['final_status'], 'needs_evidence')
            self.assertEqual(result['candidate_count'], 0)
            self.assertEqual(result['attempt'], 0)
            self.assertEqual(result['evidence_request']['status'],
                             'needs_evidence')
            self.assertIn('buggy caller', result['evidence_request']['reason'])

    def test_fourth_initial_evidence_request_is_not_forwarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = SimpleNamespace(output_dir=tmp)
            initial = {
                'candidate_count': 0, 'attempt': 0,
                'compile_repairs': 0, 'semantic_repairs': 0,
                'evidence_request_count': 3, 'history': [],
                'query_code': '', 'generation_phase': 'initial',
                'route': 'prep',
            }
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                FakeLLM([AIMessage(content=NEEDS_EVIDENCE)]),
                RetrievalContext(Path(tmp), Limits()), None, None, Limits(),
                initial)
            self.assertEqual(result['final_status'], 'needs_review')
            self.assertEqual(result['candidate_count'], 0)
            self.assertNotIn('evidence_request', result)

    def test_semantic_repair_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(output_dir=tmp, buggy_commit='oldcommit',
                fix_commit='newcommit', cve_id='private-label',
                buggy_db_path='old', fixed_db_path='new')
            class Compiler:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}
            evaluation = {'verified': False, 'fixed_target_status': 'disappeared',
                'buggy': {'hit_function': False, 'num_results': 0},
                'fixed': {'num_results': 0}}
            llm = FakeLLM([AIMessage(content=QUERY)] * 4)
            state = run_query(task, {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, Limits()), Compiler(),
                SimpleNamespace(evaluate=lambda *args: evaluation, granularity='function'), Limits())
            self.assertEqual(state['final_status'], 'budget_exhausted')
            self.assertEqual(state['semantic_repairs'], 3)
            self.assertEqual(state['attempt'], 4)
            self.assertFalse((root / 'final.ql').exists())

    def test_database_failure_cannot_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(output_dir=tmp, buggy_commit='oldcommit',
                fix_commit='newcommit', cve_id='private-label',
                buggy_db_path='old', fixed_db_path='new')
            class Compiler:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    raise RuntimeError('Database execution failed')
            def should_not_evaluate(*args):
                self.fail('Execution failure must not be evaluated as zero findings')
            with self.assertRaisesRegex(RuntimeError, 'Database execution failed'):
                run_query(task, {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                    FakeLLM([AIMessage(content=QUERY)]), RetrievalContext(root, Limits()),
                    Compiler(), SimpleNamespace(evaluate=should_not_evaluate), Limits())
            self.assertFalse((root / 'final.ql').exists())

    def test_compile_repair_and_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')
            class Compiler:
                pack = root / 'ql'
                calls = 0
                def compile(self, path, attempt):
                    self.calls += 1
                    return {
                        'returncode': int(self.calls == 1),
                        'stderr': 'type error',
                        'stdout': 'compiler note' if self.calls == 1 else '',
                    }
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}
            evaluator = SimpleNamespace(evaluate=lambda *args: {'verified': True})
            llm = FakeLLM([AIMessage(content=QUERY), AIMessage(content=QUERY)])
            spec = {'vulnerability_summary': 'Unsafe operation.', 'evidence': []}
            result = run_query(task, spec, llm, RetrievalContext(root, Limits()), Compiler(), evaluator, Limits())
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(result['compile_repairs'], 1)
            self.assertEqual(result['attempt'], 2)
            self.assertTrue((root / 'final.ql').exists())
            self.assertEqual(result['final_query_path'], str(root / 'final.ql'))
            self.assertEqual(result['feedback'], '')
            self.assertEqual(json.loads((root / 'attempts/1/vuln_spec.json').read_text()), spec)
            repair_prompt = llm.seen[1][1].content
            self.assertIn(
                'COMPILER DIAGNOSTICS:\ntype error\n\ncompiler note',
                repair_prompt)
            self.assertNotIn('"returncode"', repair_prompt)

    def test_compile_repair_cannot_request_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit',
                fix_commit='newcommit', cve_id='private-label',
                buggy_db_path='old', fixed_db_path='new')

            class Compiler:
                pack = root / 'ql'
                calls = 0

                def compile(self, *args):
                    self.calls += 1
                    return {
                        'returncode': int(self.calls == 1),
                        'stderr': 'type error' if self.calls == 1 else '',
                        'stdout': '',
                    }

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            llm = FakeLLM([
                AIMessage(content=QUERY),
                AIMessage(content=NEEDS_EVIDENCE),
                AIMessage(content=QUERY),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, Limits()), Compiler(),
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                Limits())
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(result['candidate_count'], 2)
            self.assertEqual(result['compile_repairs'], 1)
            self.assertEqual(result['evidence_request_count'], 0)
            self.assertIn(
                'needs_evidence is not allowed during compile_repair',
                llm.seen[2][-1].content)

    def test_parse_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = SimpleNamespace(output_dir=tmp)
            limits = Limits(query_parse_retries=1)
            llm = FakeLLM([AIMessage(content='invalid'), AIMessage(content='invalid')])
            result = run_query(task, {'vulnerability_summary': 'Unsafe operation.', 'evidence': []}, llm,
                RetrievalContext(Path(tmp), limits), None, None, limits)
            self.assertEqual(result['final_status'], 'budget_exhausted')
            self.assertEqual(llm.calls, 2)

    def test_semantic_repair_that_breaks_compilation_enters_compile_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit',
                fix_commit='newcommit', cve_id='private-label',
                buggy_db_path='old', fixed_db_path='new')

            class Compiler:
                pack = root / 'ql'
                calls = 0

                def compile(self, path, candidate):
                    self.calls += 1
                    return {
                        'returncode': int(self.calls == 2),
                        'stderr': 'type error' if self.calls == 2 else '',
                        'stdout': '',
                    }

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            evaluations = iter([
                {
                    'verified': False,
                    'fixed_target_status': 'disappeared',
                    'buggy': {'hit_function': False, 'num_results': 0},
                    'fixed': {'num_results': 0},
                },
                {'verified': True},
            ])
            evaluator = SimpleNamespace(
                evaluate=lambda *args: next(evaluations),
                granularity='function')
            llm = FakeLLM([AIMessage(content=QUERY)] * 3)
            compiler = Compiler()
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, Limits()), compiler, evaluator,
                Limits())

            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(result['candidate_count'], 3)
            self.assertEqual(result['attempt'], 3)
            self.assertEqual(result['semantic_repairs'], 1)
            self.assertEqual(result['compile_repairs'], 1)
            self.assertEqual(compiler.calls, 3)
            phases = [messages[1].content for messages in llm.seen]
            self.assertIn('QUERY GENERATION PHASE:\ninitial', phases[0])
            self.assertIn('QUERY GENERATION PHASE:\nsemantic_repair', phases[1])
            self.assertIn('VERIFICATION FEEDBACK:\nFULL QUERY RESULTS', phases[1])
            report = root / 'attempts/1/semantic_report.txt'
            self.assertTrue(report.is_file())
            self.assertIn('Buggy database:', report.read_text())
            self.assertIn('QUERY GENERATION PHASE:\ncompile_repair', phases[2])

    def test_write_query_and_edit_query_compile_repair_flow(self):
        raw_v1 = (
            '/**\n * @name Test\n * @kind problem\n * @id autoql/test\n */\n'
            'import java\n'
            'from Method m where m.badPred() select m, "Test"\n'
        )
        forbidden = (
            '/**\n * @name Bad\n * @kind problem\n * @id autoql/bad\n */\n'
            'import java\nimport semmle.code.java.security.ZipSlipQuery\n'
            'from Method m select m, "Bad"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            class Compiler:
                pack = root / 'ql'
                calls = 0

                def compile(self, path, attempt):
                    self.calls += 1
                    text = Path(path).read_text(encoding='utf-8')
                    if 'badPred' in text:
                        return {'returncode': 1, 'stderr': 'ERROR: badPred unresolved at line 7', 'stdout': ''}
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            llm = FakeLLM([
                # Initial: first try forbidden import (rejected by write_query), then write valid v1
                AIMessage(content='', tool_calls=[{'id': 't1', 'name': 'write_query', 'args': {'query_code': forbidden}}]),
                AIMessage(content='', tool_calls=[{'id': 't2', 'name': 'write_query', 'args': {'query_code': raw_v1}}]),
                AIMessage(content='SUBMIT'),
                # compile_repair: inspect line 7 via read_query, patch via edit_query, reply SUBMIT
                AIMessage(content='', tool_calls=[{'id': 't3', 'name': 'read_query', 'args': {'start_line': 5, 'end_line': 8}}]),
                AIMessage(content='', tool_calls=[{'id': 't4', 'name': 'edit_query', 'args': {'old_string': 'm.badPred()', 'new_string': 'm.fromSource()'}}]),
                AIMessage(content='SUBMIT'),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, Limits()), Compiler(),
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                Limits())
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(result['candidate_count'], 2)
            self.assertEqual(result['compile_repairs'], 1)
            self.assertIn('m.fromSource()', (root / 'final.ql').read_text(encoding='utf-8'))
            self.assertNotIn('badPred', (root / 'final.ql').read_text(encoding='utf-8'))

    def test_independent_parse_retry_after_retrieval_budget_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            class Compiler:
                pack = root / 'ql'

                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            limits = Limits(
                query_model_calls_per_attempt=3,
                query_parse_retries=1,
            )
            llm = FakeLLM([
                # Call 1 (calls=0 < retrieval_close_at=1): retrieval tool call
                AIMessage(content='', tool_calls=[{'id': 'r1', 'name': 'get_evidence_ast', 'args': {'evidence_ids': ['E1']}}]),
                # Call 2 (calls=1, retrieval closed): emits malformed response
                AIMessage(content='oops no fenced block'),
                # Call 3 (calls=2, final call in unified 3-call attempt budget): recovers cleanly!
                AIMessage(content=QUERY),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, limits), Compiler(),
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                limits)
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(llm.calls, 3)

    def test_verify_timeout_without_best_query_enters_semantic_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            class SlowThenFastCompiler:
                pack = root / 'ql'

                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, db, path, side, attempt):
                    if attempt == 1:
                        raise subprocess.TimeoutExpired(['codeql', 'database', 'analyze'], 300)
                    return {'runs': []}, {'returncode': 0}

            llm = FakeLLM([AIMessage(content=QUERY), AIMessage(content=QUERY)])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, Limits()), SlowThenFastCompiler(),
                SimpleNamespace(evaluate=lambda *args: {'verified': True}, granularity='function'),
                Limits())
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(result['candidate_count'], 2)
            self.assertEqual(result['semantic_repairs'], 1)
            timeout_fb = root / 'attempts/1/timeout_feedback.txt'
            self.assertTrue(timeout_fb.is_file())
            self.assertIn('Query Execution Timeout', timeout_fb.read_text(encoding='utf-8'))
            self.assertIn('Query Execution Timeout', llm.seen[1][1].content)

    def test_raw_dsml_tool_markup_triggers_parse_retry_without_submitting_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            bad_ql = QUERY.strip().removeprefix('```query').removesuffix('```').strip().replace(
                'm.fromSource()', 'badPred()')

            class CountingCompiler:
                pack = root / 'ql'
                compile_calls = 0

                def compile(self, query_path, attempt):
                    self.compile_calls += 1
                    text = Path(query_path).read_text(encoding='utf-8')
                    if 'badPred()' in text:
                        return {'returncode': 1, 'stderr': 'ERROR: badPred unresolved', 'stdout': ''}
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            compiler = CountingCompiler()
            llm = FakeLLM([
                AIMessage(content='', tool_calls=[{
                    'id': 'w1', 'name': 'write_query', 'args': {'query_code': bad_ql},
                }]),
                # Malformed DSML tool call emitted as plain text while draft_modified is True
                AIMessage(
                    content=(
                        'I still need to fix badPred() before submitting.\n\n'
                        '<｜｜DSML｜｜ calls>\n'
                        '<｜｜DSML｜｜ invoke name="edit_query">\n'
                        '<｜｜DSML｜｜ parameter name="old_string" string="true">badPred()</｜｜DSML｜｜ parameter>\n'
                        '<｜｜DSML｜｜ parameter name="new_string" string="true">m.fromSource()</｜｜DSML｜｜ parameter>\n'
                        '</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>'
                    ),
                ),
                # On parse_retry, model issues a real structured edit_query call
                AIMessage(content='', tool_calls=[{
                    'id': 'e1', 'name': 'edit_query',
                    'args': {'old_string': 'badPred()', 'new_string': 'm.fromSource()'},
                }]),
                AIMessage(content='SUBMIT'),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, Limits()), compiler,
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                Limits())
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(compiler.compile_calls, 1)
            self.assertEqual(result['candidate_count'], 1)
            self.assertEqual(result['compile_repairs'], 0)
            self.assertIn('m.fromSource()', (root / 'final.ql').read_text(encoding='utf-8'))
            self.assertNotIn('badPred()', (root / 'final.ql').read_text(encoding='utf-8'))

    def test_last_attempt_call_keeps_draft_tools_and_submits_final_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            bad_ql = QUERY.strip().removeprefix('query_code:').strip().removeprefix('```query').removesuffix('```').strip().replace(
                'm.fromSource()', 'badPred()')

            class CountingCompiler:
                pack = root / 'ql'
                compile_calls = 0

                def compile(self, query_path, attempt):
                    self.compile_calls += 1
                    text = Path(query_path).read_text(encoding='utf-8')
                    if 'badPred()' in text:
                        return {'returncode': 1, 'stderr': 'ERROR: badPred unresolved', 'stdout': ''}
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            limits = Limits(
                query_model_calls_per_attempt=3,
                query_parse_retries=1,
            )
            compiler = CountingCompiler()
            llm = FakeLLM([
                # Call 1 (calls=0): retrieval
                AIMessage(content='', tool_calls=[{'id': 'r1', 'name': 'get_evidence_ast', 'args': {'evidence_ids': ['E1']}}]),
                # Call 2 (calls=1, retrieval closed): initial write_query with badPred()
                AIMessage(content='', tool_calls=[{'id': 'w1', 'name': 'write_query', 'args': {'query_code': bad_ql}}]),
                # Call 3 (calls=2, FINAL call == max_attempt_model_calls - 1): edit_query MUST still be available!
                AIMessage(content='', tool_calls=[{'id': 'e1', 'name': 'edit_query', 'args': {'old_string': 'badPred()', 'new_string': 'm.fromSource()'}}]),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, limits), compiler,
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                limits)
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(compiler.compile_calls, 1)
            self.assertIn('edit_query', llm.seen_tools[-1])
            self.assertIn('write_query', llm.seen_tools[-1])
            self.assertIn('m.fromSource()', (root / 'final.ql').read_text(encoding='utf-8'))

    def test_dsml_at_exhausted_calls_falls_back_to_modified_draft_instead_of_aborting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            bad_ql = QUERY.strip().removeprefix('query_code:').strip().removeprefix('```query').removesuffix('```').strip().replace(
                'm.fromSource()', 'badPred()')

            class CountingCompiler:
                pack = root / 'ql'
                compile_calls = 0

                def compile(self, query_path, attempt):
                    self.compile_calls += 1
                    text = Path(query_path).read_text(encoding='utf-8')
                    if 'badPred()' in text:
                        return {'returncode': 1, 'stderr': 'ERROR: badPred unresolved', 'stdout': ''}
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            limits = Limits(
                query_model_calls_per_attempt=2,
                query_parse_retries=1,
            )
            compiler = CountingCompiler()
            llm = FakeLLM([
                # Attempt 1 Call 1 (calls=0): saves draft.ql with badPred()
                AIMessage(content='', tool_calls=[{'id': 'w1', 'name': 'write_query', 'args': {'query_code': bad_ql}}]),
                # Attempt 1 Call 2 (calls=1, FINAL call): model emits raw DSML instead of structured tool call
                AIMessage(content='<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="edit_query"></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>'),
                # Should NOT abort with budget_exhausted — should compile draft.ql and enter compile_repair!
                AIMessage(content='', tool_calls=[{'id': 'e2', 'name': 'edit_query', 'args': {'old_string': 'badPred()', 'new_string': 'm.fromSource()'}}]),
                AIMessage(content='SUBMIT'),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, limits), compiler,
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                limits)
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(compiler.compile_calls, 2)
            self.assertEqual(result['compile_repairs'], 1)
            self.assertIn('m.fromSource()', (root / 'final.ql').read_text(encoding='utf-8'))

    def test_unified_per_attempt_budget_allows_unrestricted_batched_tools_until_final_two_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            ql = QUERY.strip().removeprefix('query_code:').strip().removeprefix('```query').removesuffix('```').strip()

            class Compiler:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            # Even with query_tool_calls_per_attempt=1 (legacy field), batched tool calls are
            # NOT rejected; only the unified query_model_calls_per_attempt=4 counts.
            limits = Limits(query_model_calls_per_attempt=4, query_tool_calls_per_attempt=1)
            llm = FakeLLM([
                # Call 1 (calls=0 < retrieval_close_at=2): 3 batched retrieval calls all execute!
                AIMessage(content='', tool_calls=[
                    {'id': 'r1', 'name': 'get_evidence_ast', 'args': {'evidence_ids': ['E1']}},
                    {'id': 'r2', 'name': 'get_evidence_ast', 'args': {'evidence_ids': ['E1']}},
                    {'id': 'r3', 'name': 'get_evidence_ast', 'args': {'evidence_ids': ['E1']}},
                ]),
                # Call 2 (calls=1 < retrieval_close_at=2): retrieval STILL available
                AIMessage(content='', tool_calls=[
                    {'id': 'w1', 'name': 'write_query', 'args': {'query_code': ql}},
                ]),
                # Call 3 (calls=2 >= retrieval_close_at=2): retrieval closed, draft tools still open
                AIMessage(content='SUBMIT'),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, limits), Compiler(),
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                limits)
            self.assertEqual(result['final_status'], 'query_verified')
            # Task 5 KV-Cache invariant: tools schema stays identical on every turn
            self.assertEqual(llm.seen_tools[0], llm.seen_tools[1])
            self.assertEqual(llm.seen_tools[0], llm.seen_tools[2])
            self.assertIn('search_docs', llm.seen_tools[2])
            self.assertIn('edit_query', llm.seen_tools[2])
            self.assertIn('Retrieval phase closed', llm.seen[2][-1].content)
            self.assertEqual(result['retrieval_tool_calls'], 3)

    def test_default_attempt_reserves_five_turns_for_write_check_fix_recheck_submit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            bad_ql = QUERY.strip().removeprefix('query_code:').strip().removeprefix('```query').removesuffix('```').strip().replace(
                'm.fromSource()', 'badPred()')

            class CountingCompiler:
                pack = root / 'ql'
                compile_calls = 0

                def compile(self, query_path, attempt):
                    self.compile_calls += 1
                    text = Path(query_path).read_text(encoding='utf-8')
                    if 'badPred()' in text:
                        return {'returncode': 2, 'stderr': 'ERROR: badPred unresolved', 'stdout': ''}
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            class StubLsp:
                checks = 0

                def check(self, draft_path, code):
                    self.checks += 1
                    if 'badPred()' in code:
                        return {
                            'ok': False, 'backend': 'lsp', 'elapsed_ms': 200,
                            'errors': [{'line': 7, 'col': 23, 'message': 'badPred() cannot be resolved'}],
                            'warnings': [],
                        }
                    return {'ok': True, 'backend': 'lsp', 'elapsed_ms': 150, 'errors': [], 'warnings': []}

            limits = Limits()  # default query_model_calls_per_attempt=14 -> retrieval_close_at=9
            compiler = CountingCompiler()
            lsp = StubLsp()
            # 9 retrieval calls (turns 1..9), then retrieval closes leaving 5 turns (turns 10..14):
            # turn 10 write_query -> turn 11 check_query -> turn 12 edit_query -> turn 13 check_query -> turn 14 SUBMIT
            responses = [
                AIMessage(content='', tool_calls=[{'id': f'r{i}', 'name': 'get_evidence_ast', 'args': {'evidence_ids': ['E1']}}])
                for i in range(9)
            ] + [
                AIMessage(content='', tool_calls=[{'id': 'w1', 'name': 'write_query', 'args': {'query_code': bad_ql}}]),
                AIMessage(content='', tool_calls=[{'id': 'c1', 'name': 'check_query', 'args': {}}]),
                AIMessage(content='', tool_calls=[{'id': 'e1', 'name': 'edit_query', 'args': {'old_string': 'badPred()', 'new_string': 'm.fromSource()'}}]),
                AIMessage(content='', tool_calls=[{'id': 'c2', 'name': 'check_query', 'args': {}}]),
                AIMessage(content='SUBMIT'),
            ]
            llm = FakeLLM(responses)
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, RetrievalContext(root, limits), compiler,
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                limits, lsp_client=lsp)
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(result['candidate_count'], 1)
            self.assertEqual(result['compile_repairs'], 0)
            self.assertEqual(compiler.compile_calls, 1)
            self.assertEqual(lsp.checks, 2)
            # KV-Cache invariant: tool list never mutates across retrieval or close-out turns,
            # while Turn 10 (index 9) closes retrieval via reminder + runtime soft-refusal.
            self.assertTrue(all(t == llm.seen_tools[0] for t in llm.seen_tools))
            self.assertIn('search_docs', llm.seen_tools[9])
            self.assertIn('5 turn(s) remaining', llm.seen[9][-1].content)
            self.assertIn('4 turn(s) remaining', llm.seen[10][-1].content)

    def test_stage1_fixed_tools_soft_refuses_retrieval_after_closeout_and_emits_countdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            ql = QUERY.strip().removeprefix('query_code:').strip().removeprefix('```query').removesuffix('```').strip()

            class Compiler:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            search_calls = []
            retrieval = RetrievalContext(root, Limits(query_model_calls_per_attempt=5))
            retrieval.search = lambda q: (search_calls.append(q) or '### Search: ok\ndoc content')

            # max_calls=5 -> draft_reserve=2 -> retrieval_close_at=3 (turns 0,1,2 open; turns 3,4 closed)
            limits = Limits(query_model_calls_per_attempt=5)
            llm = FakeLLM([
                # Turn 0 (calls->1): 2 retrieval turns left -> countdown watermark!
                AIMessage(content='', tool_calls=[{'id': 's1', 'name': 'search_docs', 'args': {'queries': ['q1']}}]),
                # Turn 1 (calls->2): 1 retrieval turn left -> countdown watermark!
                AIMessage(content='', tool_calls=[{'id': 's2', 'name': 'search_docs', 'args': {'queries': ['q2']}}]),
                # Turn 2 (calls->3): 0 retrieval turns left (last open retrieval turn)
                AIMessage(content='', tool_calls=[{'id': 's3', 'name': 'search_docs', 'args': {'queries': ['q3']}}]),
                # Turn 3 (calls=3 >= retrieval_close_at=3): model disobeys and tries search_docs -> soft-refused!
                AIMessage(content='', tool_calls=[{'id': 's4', 'name': 'search_docs', 'args': {'queries': ['q4_blocked']}}]),
                # Turn 4 (calls=4, final turn): model writes draft.ql -> auto-extracted & compiled!
                AIMessage(content='', tool_calls=[{'id': 'w1', 'name': 'write_query', 'args': {'query_code': ql}}]),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm, retrieval, Compiler(),
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                limits)
            self.assertEqual(result['final_status'], 'query_verified')
            # Exact same tool schema passed on all 5 turns (preserves KV-Cache prefix)
            self.assertEqual(len(llm.seen_tools), 5)
            self.assertTrue(all(t == llm.seen_tools[0] for t in llm.seen_tools))
            # Only the 3 open retrieval calls hit the backend; Turn 3's search_docs was soft-refused!
            self.assertEqual(len(search_calls), 3)
            self.assertEqual(result['retrieval_tool_calls'], 3)
            # Countdown watermarks appeared after turns 0 and 1
            self.assertIn('2 retrieval turn(s) remaining', llm.seen[1][-1].content)
            self.assertIn('1 retrieval turn(s) remaining', llm.seen[2][-1].content)
            # Turn 3's tool response was a soft-refusal (turn 4 saw ToolMessage + close-out HumanMessage)
            soft_refusal_msgs = [m.content for m in llm.seen[4] if 'was not executed' in str(m.content)]
            self.assertEqual(len(soft_refusal_msgs), 1)
            self.assertIn('Tool `search_docs` was not executed', soft_refusal_msgs[0])

    def test_fatal_compile_metadata_warning_routes_to_compile_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(output_dir=tmp, buggy_commit='oldcommit',
                fix_commit='newcommit', cve_id='private-label',
                buggy_db_path='old', fixed_db_path='new')

            class WarningCompiler:
                pack = root / 'ql'
                def __init__(self):
                    self.compile_calls = 0
                    self.analyze_calls = 0
                def compile(self, *args):
                    self.compile_calls += 1
                    if self.compile_calls == 1:
                        return {
                            'returncode': 0,
                            'stdout': '',
                            'stderr': (
                                "WARNING: A problem query must define precisely one query clause. (candidate-1.ql:1,1-13,4)\n"
                                "WARNING: unused predicate 'isSanitizer' (candidate-1.ql:185,13-24)\n"
                            ),
                        }
                    # Harmless warnings alone must still pass compilation
                    return {
                        'returncode': 0,
                        'stdout': '',
                        'stderr': "WARNING: unused predicate 'helper' (candidate-2.ql:10,1-15)\n",
                    }
                def analyze(self, *args):
                    self.analyze_calls += 1
                    return {'runs': []}, {'returncode': 0}

            compiler = WarningCompiler()
            llm = FakeLLM([AIMessage(content=QUERY), AIMessage(content=QUERY)])
            state = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                compiler,
                SimpleNamespace(evaluate=lambda *args: {'verified': True}, granularity='function'),
                Limits(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(compiler.compile_calls, 2)
            self.assertEqual(compiler.analyze_calls, 2)  # only candidate 2 analyzed (buggy + fixed)
            self.assertEqual(state['compile_repairs'], 1)
            self.assertIn('Query Metadata / Result-Pattern Error', llm.seen[1][1].content)

    def test_analyze_metadata_error_routes_to_compile_repair_not_infra_crash(self):
        from autoql.query_agent.codeql import (
            QueryMetadataAnalysisError,
            is_query_metadata_analysis_error,
        )

        self.assertTrue(is_query_metadata_analysis_error(
            'A fatal error occurred: Could not process query metadata ... [INVALID_RESULT_PATTERNS]'
        ))
        self.assertFalse(is_query_metadata_analysis_error('Database execution failed: OOM'))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(output_dir=tmp, buggy_commit='oldcommit',
                fix_commit='newcommit', cve_id='private-label',
                buggy_db_path='old', fixed_db_path='new')

            class MetadataFailAnalyzeCompiler:
                pack = root / 'ql'
                def __init__(self):
                    self.analyze_calls = 0
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    self.analyze_calls += 1
                    if self.analyze_calls == 1:
                        raise QueryMetadataAnalysisError(
                            'CodeQL query metadata/result-pattern error: [INVALID_RESULT_PATTERNS]'
                        )
                    return {'runs': []}, {'returncode': 0}

            compiler = MetadataFailAnalyzeCompiler()
            llm = FakeLLM([AIMessage(content=QUERY), AIMessage(content=QUERY)])
            state = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                compiler,
                SimpleNamespace(evaluate=lambda *args: {'verified': True}, granularity='function'),
                Limits(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['compile_repairs'], 1)
            self.assertIn('INVALID_RESULT_PATTERNS', llm.seen[1][1].content)


if __name__ == '__main__':
    unittest.main()
