import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

from autoql import run_patch


class RunModeTests(unittest.TestCase):
    def test_analysis_mode_does_not_validate_or_open_databases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / 'run'
            task = SimpleNamespace(
                output_dir=str(output), workspace=str(output / 'workspace'),
                buggy_db_path='/missing/buggy', fixed_db_path='/missing/fixed',
                buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-2022-25842', input_kind='cve',
                dataset_dir=str(root / 'data'), repo_path=str(root / 'repo'),
                fix_commit_message='fix', diff_path=str(output / 'patch.diff'))

            def load_task(*args, **kwargs):
                output.mkdir(parents=True)
                return task

            class FakeLLM:
                def __init__(self, *args):
                    pass
                def close(self):
                    pass

            class FakeAnalysis:
                def __init__(self, *args):
                    pass
                def run(self, additional_request=''):
                    return {
                        'vulnerability_summary': 'Unsafe operation.',
                        'evidence': [{
                            'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                            'start_line': 1, 'end_line': 1,
                            'code': 'unsafe();\n',
                        }],
                    }

            argv = [
                'autoql.run_patch', '--cve', 'CVE-2022-25842',
                '--run-mode', 'analysis', '--root', str(root),
                '--output', str(output),
            ]
            with (patch.object(sys, 'argv', argv),
                  patch('autoql.run_patch.load_task', side_effect=load_task),
                  patch('autoql.run_patch.validate_codeql_databases',
                        side_effect=AssertionError('analysis touched databases')),
                  patch('autoql.llm.StreamingLLM', FakeLLM),
                  patch('autoql.analysis_agent.agent.AnalysisAgent', FakeAnalysis),
                  patch('autoql.analysis_agent.evidence_registry.EvidenceRegistry',
                        lambda actual_task: object()),
                  patch('autoql.analysis_agent.vulnerability_metadata.load_vulnerability_metadata',
                        return_value=None)):
                self.assertEqual(run_patch.main(), 0)

            result = json.loads((output / 'result.json').read_text())
            self.assertEqual(result['final_status'], 'analysis_completed')
            self.assertFalse((output / 'preflight.json').exists())

    def test_full_mode_connects_analysis_preflight_and_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / 'run'
            calls = {'structure': [], 'query': 0}

            task = SimpleNamespace(
                output_dir=str(output), workspace=str(output / 'workspace'),
                buggy_db_path='/db/buggy', fixed_db_path='/db/fixed',
                buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-2022-25842', input_kind='cve',
                dataset_dir=str(root / 'data'), repo_path=str(root / 'repo'),
                fix_commit_message='fix', diff_path=str(output / 'patch.diff'))

            def load_task(*args, **kwargs):
                output.mkdir(parents=True)
                return task

            class FakeCodeQL:
                def __init__(self, actual_output, limits, deadline):
                    self.java_pack = Path('/packs/java-all')
                def structure(self, database, side):
                    calls['structure'].append((database, side))
                    return [{'file': 'A.java', 'class_name': 'A',
                             'method': 'm', 'signature': 'm()',
                             'start_line': 1, 'end_line': 2}]

            class FakeEvaluator:
                granularity = 'function'
                mapping_unknown = False
                deleted = []
                def __init__(self, actual_task, buggy, fixed):
                    self.task = actual_task

            class FakeLLM:
                def __init__(self, *args):
                    pass
                def close(self):
                    pass

            spec = {
                'vulnerability_summary': 'Input reaches a sensitive operation.',
                'evidence': [{
                    'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                    'start_line': 1, 'end_line': 1, 'code': 'sink(input);\n',
                }],
            }
            updated_spec = {
                'vulnerability_summary': spec['vulnerability_summary'],
                'evidence': spec['evidence'] + [{
                    'id': 'E2', 'revision': 'buggy', 'file': 'B.java',
                    'start_line': 2, 'end_line': 2,
                    'code': 'source(input);\n',
                }],
            }

            class FakeAnalysis:
                def __init__(self, *args):
                    pass
                def run(self, additional_request=''):
                    return spec
                def refresh_evidence(self, current_spec, reason, request_index):
                    self_test.assertEqual(current_spec, spec)
                    self_test.assertEqual(reason, 'Add the buggy source caller.')
                    self_test.assertEqual(request_index, 1)
                    calls['refresh'] = calls.get('refresh', 0) + 1
                    return updated_spec

            class FakeRetrieval:
                def __init__(self, actual_output, limits):
                    self.output = actual_output

            def run_query(actual_task, actual_spec, llm, retrieval,
                          codeql, evaluator, limits, initial):
                calls['query'] += 1
                self.assertIsInstance(retrieval, FakeRetrieval)
                self.assertEqual(initial['candidate_count'], 0)
                self.assertEqual(initial['attempt'], 0)
                self.assertEqual(initial['generation_phase'], 'initial')
                if calls['query'] == 1:
                    self.assertEqual(actual_spec, spec)
                    self.assertEqual(initial['evidence_request_count'], 0)
                    return {
                        **initial,
                        'final_status': 'needs_evidence', 'route': 'finish',
                        'feedback': 'Add the buggy source caller.',
                        'evidence_request': {
                            'status': 'needs_evidence',
                            'reason': 'Add the buggy source caller.',
                        },
                    }
                self.assertEqual(actual_spec, updated_spec)
                self.assertEqual(initial['evidence_request_count'], 1)
                return {
                    'final_status': 'query_verified', 'route': 'finish',
                    'candidate_count': 1, 'attempt': 1,
                    'final_query_path': str(output / 'final.ql'),
                }

            self_test = self

            argv = [
                'autoql.run_patch', '--cve', 'CVE-2022-25842',
                '--run-mode', 'full', '--root', str(root),
                '--output', str(output),
            ]
            with (patch.object(sys, 'argv', argv),
                  patch('autoql.run_patch.load_task', side_effect=load_task),
                  patch('autoql.run_patch.validate_codeql_databases',
                        return_value=[{'side': 'buggy'}, {'side': 'fixed'}]),
                  patch('autoql.query_agent.codeql.CodeQL', FakeCodeQL),
                  patch('autoql.query_agent.evaluator.Evaluator', FakeEvaluator),
                  patch('autoql.llm.StreamingLLM', FakeLLM),
                  patch('autoql.analysis_agent.agent.AnalysisAgent', FakeAnalysis),
                  patch('autoql.analysis_agent.evidence_registry.EvidenceRegistry',
                        lambda actual_task: object()),
                  patch('autoql.analysis_agent.vulnerability_metadata.load_vulnerability_metadata',
                        return_value=None),
                  patch('autoql.query_agent.tools.RetrievalContext', FakeRetrieval),
                  patch('autoql.query_agent.graph.run_query', side_effect=run_query)):
                self.assertEqual(run_patch.main(), 0)

            self.assertEqual(calls['structure'], [
                ('/db/buggy', 'buggy'), ('/db/fixed', 'fixed')])
            self.assertEqual(calls['query'], 2)
            self.assertEqual(calls['refresh'], 1)
            self.assertEqual(
                json.loads((output / 'result.json').read_text())['final_status'],
                'query_verified')
            self.assertEqual(
                json.loads((output / 'run_control.json').read_text())['run_mode'],
                'full')
            self.assertEqual(
                json.loads((output / 'vuln_spec.json').read_text()),
                updated_spec)
            request = json.loads(
                (output / 'evidence_requests/1/request.json').read_text())
            self.assertEqual(request['status'], 'completed')

    def test_resume_from_q0_skips_analysis_and_seeds_stage2_generalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q0_dir = root / 'q0_run'
            q0_dir.mkdir(parents=True)
            output = root / 'gen_run'
            q0_code = (
                '/**\n * @name Q0 Test\n * @kind problem\n * @id autoql/q0\n */\n'
                'import java\nfrom Method m where m.fromSource() select m, "Q0"\n'
            )
            spec = {
                'vulnerability_summary': 'Input reaches a sensitive operation.',
                'evidence': [{
                    'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                    'start_line': 1, 'end_line': 1, 'code': 'sink(input);\n',
                }],
            }
            (q0_dir / 'vuln_spec.json').write_text(json.dumps(spec), encoding='utf-8')
            (q0_dir / 'final.ql').write_text(q0_code, encoding='utf-8')
            (q0_dir / 'manifest.json').write_text(
                json.dumps({'cve_id': 'CVE-2022-25842', 'fix_commit': 'b' * 40}),
                encoding='utf-8',
            )
            (q0_dir / 'retrieval_cache.json').write_text(
                json.dumps({'asExpr': {'answer': 'doc', 'doc_ids': ['1'], 'summary': 'doc'}}),
                encoding='utf-8',
            )
            (q0_dir / 'evidence_ast').mkdir(parents=True, exist_ok=True)
            (q0_dir / 'evidence_ast' / 'E1-full.txt').write_text(
                'Evidence AST: E1\n└── [Method] f\n', encoding='utf-8'
            )

            task = SimpleNamespace(
                output_dir=str(output), workspace=str(output / 'workspace'),
                buggy_db_path='/db/buggy', fixed_db_path='/db/fixed',
                buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-2022-25842', input_kind='cve',
                dataset_dir=str(root / 'data'), repo_path=str(root / 'repo'),
                fix_commit_message='fix', diff_path=str(output / 'patch.diff'))

            def load_task(*args, **kwargs):
                output.mkdir(parents=True)
                return task

            class FakeCodeQL:
                def __init__(self, actual_output, limits, deadline):
                    self.java_pack = Path('/packs/java-all')
                    self.pack = Path(actual_output) / 'ql'
                    self.pack.mkdir(parents=True, exist_ok=True)
                def structure(self, database, side):
                    return [{'file': 'A.java', 'class_name': 'A',
                             'method': 'm', 'signature': 'm()',
                             'start_line': 1, 'end_line': 2}]

            class FakeEvaluator:
                granularity = 'function'
                mapping_unknown = False
                deleted = []
                def __init__(self, actual_task, buggy, fixed):
                    self.task = actual_task

            class FakeLLM:
                def __init__(self, *args):
                    pass
                def close(self):
                    pass

            captured = {}

            def fake_run_query(actual_task, actual_spec, llm, retrieval,
                               codeql, evaluator, limits, initial, variant_gate=None):
                captured['spec'] = actual_spec
                captured['initial'] = initial
                captured['limits'] = limits
                captured['variant_gate'] = variant_gate
                captured['retrieval_entries'] = dict(retrieval.entries)
                return {
                    **initial,
                    'final_status': 'query_verified',
                    'stop_reason': 'all_variants_passed',
                    'route': 'finish',
                    'final_query_path': str(output / 'final.ql'),
                }

            argv = [
                'autoql.run_patch', '--cve', 'CVE-2022-25842',
                '--run-mode', 'full',
                '--enable-generalization', '--variant-mode', 'v2',
                '--resume-from-q0', str(q0_dir),
                '--root', str(root),
                '--output', str(output),
            ]
            with (patch.object(sys, 'argv', argv),
                  patch('autoql.run_patch.load_task', side_effect=load_task),
                  patch('autoql.run_patch.validate_codeql_databases',
                        return_value=[{'side': 'buggy'}, {'side': 'fixed'}]),
                  patch('autoql.query_agent.codeql.CodeQL', FakeCodeQL),
                  patch('autoql.query_agent.evaluator.Evaluator', FakeEvaluator),
                  patch('autoql.llm.StreamingLLM', FakeLLM),
                  patch('autoql.analysis_agent.agent.AnalysisAgent',
                        side_effect=AssertionError('AnalysisAgent must not run on --resume-from-q0')),
                  patch('autoql.variant_gen.orchestrator.build_full_generalization_gate',
                        return_value=SimpleNamespace(kind='fake_gate')),
                  patch('autoql.query_agent.graph.run_query', side_effect=fake_run_query)):
                self.assertEqual(run_patch.main(), 0)

            self.assertEqual(captured['spec'], spec)
            self.assertIn('asExpr', captured['retrieval_entries'])
            init = captured['initial']
            self.assertEqual(init['route'], 'compile')
            self.assertEqual(init['workflow_stage'], 'generalization')
            self.assertTrue(init['resume_from_q0_mode'])
            self.assertEqual(init['candidate_count'], 1)
            self.assertEqual(init['gen_attempts'], 0)
            self.assertEqual(init['gen_semantic_repairs'], 0)
            self.assertTrue((output / 'target_only_verified.ql').is_file())
            self.assertTrue((output / 'ql' / 'candidate-1.ql').is_file())
            self.assertTrue((output / 'q0_source_metadata.json').is_file())
            self.assertTrue((output / 'evidence_ast' / 'E1-full.txt').is_file())
            # Stage 1 limits remain untouched even with --enable-generalization
            self.assertEqual(captured['limits'].max_semantic_repairs, 3)
            self.assertEqual(captured['limits'].max_query_attempts, 7)
            self.assertEqual(captured['limits'].generalization_max_semantic_repairs, 4)
            self.assertEqual(captured['limits'].generalization_max_query_attempts, 7)

            # CVE mismatch on --resume-from-q0 fails closed
            with self.assertRaisesRegex(ValueError, 'CVE mismatch'):
                run_patch._resolve_q0_source(q0_dir, cve='CVE-9999-0001')

    def test_resume_from_q0_fails_closed_when_supplied_q0_does_not_verify(self):
        from autoql.query_agent.graph import run_query
        from autoql.query_agent.tools import RetrievalContext
        from autoql.runtime import Limits
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q0_code = (
                '/**\n * @name Q0 Test\n * @kind problem\n * @id autoql/q0\n */\n'
                'import java\nfrom Method m where m.fromSource() select m, "Q0"\n'
            )
            qpath = root / 'ql' / 'candidate-1.ql'
            qpath.parent.mkdir(parents=True, exist_ok=True)
            qpath.write_text(q0_code, encoding='utf-8')
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-BADQ0', buggy_db_path='old', fixed_db_path='new',
            )

            class Compiler:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            class NeverCallLLM:
                deadline = time.time() + 60
                def call(self, *args):
                    raise AssertionError('LLM must not be called when supplied Q0 fails verification')

            fail_eval = {
                'verified': False, 'fixed_target_status': 'disappeared',
                'buggy': {'hit_function': False, 'num_results': 0},
                'fixed': {'num_results': 0},
            }
            initial = {
                'candidate_count': 1, 'attempt': 1, 'q0_candidate': 1,
                'workflow_stage': 'generalization', 'resume_from_q0_mode': True,
                'query_code': q0_code, 'query_path': str(qpath),
                'target_only_verified_path': str(root / 'target_only_verified.ql'),
                'route': 'compile',
            }
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                NeverCallLLM(),
                RetrievalContext(root, Limits()),
                Compiler(),
                SimpleNamespace(evaluate=lambda *a: fail_eval, granularity='function'),
                Limits(),
                initial=initial,
                variant_gate=SimpleNamespace(),
            )
            self.assertEqual(state['final_status'], 'needs_review')
            self.assertEqual(state['stop_reason'], 'resume_q0_not_verified')


if __name__ == '__main__':
    unittest.main()
