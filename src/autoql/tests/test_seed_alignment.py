"""Unit and real-CodeQL integration tests for existing-seed dual-DB verification and gating."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage

from autoql import run_patch
from autoql.query_agent.codeql import CodeQL
from autoql.query_agent.evaluator import Evaluator
from autoql.query_agent.graph import run_query
from autoql.query_agent.tools import RetrievalContext
from autoql.runtime import Limits
from autoql.variant_gen import (
    FOUR_DIMENSIONS,
    NOT_EVALUATED,
    STATUS_ANCHOR_ALIGNED,
    STATUS_ANCHOR_UNALIGNED_UNDETERMINED,
    STATUS_ORIGINAL_NOT_VERIFIED,
    STATUS_SEED_BUILD_FAILED,
    STATUS_SEED_INPUTS_MISSING,
    STATUS_SEED_LOCK_MISMATCH,
    STATUS_SEED_QUERY_EXEC_FAILED,
    SeedAlignmentVerifier,
    SeedBundle,
    VariantGenerationGate,
    audit_historical_run,
    compute_seed_version,
    discover_seed_bundle,
    evaluate_seed_pair_sarif,
    evaluate_seed_side_sarif,
    load_historical_run_inputs,
    map_seed_targets,
)

SAMPLE_QUERY = '''```query
/** @name Test
 * @description Test query.
 * @kind problem
 * @problem.severity warning
 * @id autoql/test-seed
 */
import java
from Method m where m.fromSource() select m, "Test"
```'''


def _write_fake_db(db_dir: Path, source_root: str, *, finalised: bool = True, language: str = 'java', sha: str | None = None) -> Path:
    db_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f'sourceLocationPrefix: {source_root}',
        f'primaryLanguage: {language}',
        f'finalised: {"true" if finalised else "false"}',
    ]
    if sha:
        lines.extend(['creationMetadata:', f'  sha: {sha}'])
    (db_dir / 'codeql-database.yml').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return db_dir


def _sarif_problem(locations: list[tuple[str, int, str]]) -> dict:
    return {
        'runs': [{
            'results': [
                {
                    'message': {'text': msg},
                    'locations': [{
                        'physicalLocation': {
                            'artifactLocation': {'uri': uri, 'uriBaseId': '%SRCROOT%'},
                            'region': {'startLine': line},
                        }
                    }],
                }
                for uri, line, msg in locations
            ]
        }]
    }


def _sarif_path_problem(path_locs: list[tuple[str, int]], primary_loc: tuple[str, int], msg: str = 'flow') -> dict:
    return {
        'runs': [{
            'results': [{
                'message': {'text': msg},
                'locations': [{
                    'physicalLocation': {
                        'artifactLocation': {'uri': primary_loc[0], 'uriBaseId': '%SRCROOT%'},
                        'region': {'startLine': primary_loc[1]},
                    }
                }],
                'codeFlows': [{
                    'threadFlows': [{
                        'locations': [
                            {
                                'location': {
                                    'physicalLocation': {
                                        'artifactLocation': {'uri': uri, 'uriBaseId': '%SRCROOT%'},
                                        'region': {'startLine': line},
                                    }
                                }
                            }
                            for uri, line in path_locs
                        ]
                    }]
                }],
            }]
        }]
    }


class FakeLLM:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0

    @property
    def deadline(self):
        return time.time() + 120

    def call(self, messages, tools, phase):
        self.calls += 1
        return next(self.responses)


class SeedTargetMappingTests(unittest.TestCase):
    def test_package_relative_suffix_and_shifted_lines_map_cleanly(self):
        orig_target = {
            'file': 'one-java-agent-plugin/src/main/java/com/alibaba/oneagent/utils/IOUtils.java',
            'class_name': 'IOUtils',
            'method': 'unzip',
            'signature': 'unzip(java.lang.String,java.lang.String)',
            'start_line': 106,
            'end_line': 161,
        }
        seed_buggy = [{
            'file': 'com/alibaba/oneagent/utils/IOUtils.java',
            'class_name': 'IOUtils',
            'method': 'unzip',
            'signature': 'unzip(java.lang.String,java.lang.String)',
            'start_line': 8,
            'end_line': 24,
        }]
        seed_fixed = [{
            'file': 'com/alibaba/oneagent/utils/IOUtils.java',
            'class_name': 'IOUtils',
            'method': 'unzip',
            'signature': 'unzip(java.lang.String,java.lang.String)',
            'start_line': 8,
            'end_line': 29,
        }]
        mapping, missing = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[orig_target, orig_target],  # duplicate rows deduplicated
            orig_fixed_targets=[orig_target],
            orig_deleted_targets=[],
            seed_buggy_methods=seed_buggy,
            seed_fixed_methods=seed_fixed,
        )
        self.assertTrue(mapping['complete'])
        self.assertEqual(missing, [])
        self.assertEqual(len(mapping['buggy']['matched_targets']), 1)
        self.assertEqual(mapping['buggy']['matched_targets'][0]['file_match_kind'], 'source_root_suffix')
        self.assertEqual(mapping['buggy']['matched_targets'][0]['start_line'], 8)
        self.assertEqual(mapping['fixed']['status'], 'complete')

    def test_target_deleted_on_fixed_is_valid_while_missing_non_deleted_fails_closed(self):
        orig_target = {
            'file': 'module/src/main/java/com/example/Util.java',
            'class_name': 'Util',
            'method': 'unzip',
            'signature': 'unzip(java.lang.String)',
            'start_line': 50,
            'end_line': 80,
        }
        seed_buggy = [{
            'file': 'com/example/Util.java',
            'class_name': 'Util',
            'method': 'unzip',
            'signature': 'unzip(java.lang.String)',
            'start_line': 5,
            'end_line': 18,
        }]
        seed_fixed_without_unzip = [{
            'file': 'com/example/Util.java',
            'class_name': 'Util',
            'method': 'other',
            'signature': 'other()',
            'start_line': 5,
            'end_line': 8,
        }]
        # Deleted in original fix -> valid target_deleted
        mapping_del, miss_del = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[orig_target],
            orig_fixed_targets=[],
            orig_deleted_targets=[orig_target],
            seed_buggy_methods=seed_buggy,
            seed_fixed_methods=seed_fixed_without_unzip,
        )
        self.assertTrue(mapping_del['complete'])
        self.assertEqual(mapping_del['fixed']['status'], 'target_deleted')
        self.assertEqual(miss_del, [])

        # NOT deleted in original fix -> must fail closed!
        mapping_missing, miss_missing = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[orig_target],
            orig_fixed_targets=[orig_target],
            orig_deleted_targets=[],
            seed_buggy_methods=seed_buggy,
            seed_fixed_methods=seed_fixed_without_unzip,
        )
        self.assertFalse(mapping_missing['complete'])
        self.assertEqual(mapping_missing['fixed']['status'], 'missing')
        self.assertIn('missing_seed_fixed_target_mapping', [m['code'] for m in miss_missing])

    def test_same_file_overloads_match_together_while_multi_file_ambiguity_fails_closed(self):
        # Aligned with Evaluator & V2 verifier: all same-name overloads in the matched
        # (file, class_name, method) are included together as the target set.
        orig_target = {
            'file': 'src/main/java/p/A.java',
            'class_name': 'A',
            'method': 'run',
            'signature': 'run(com.foo.Custom)',
            'start_line': 10,
            'end_line': 20,
        }
        seed_methods = [
            {'file': 'p/A.java', 'class_name': 'A', 'method': 'run', 'signature': 'run(int)', 'start_line': 5, 'end_line': 10},
            {'file': 'p/A.java', 'class_name': 'A', 'method': 'run', 'signature': 'run(java.lang.String)', 'start_line': 12, 'end_line': 18},
        ]
        mapping, missing = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[orig_target],
            orig_fixed_targets=[orig_target],
            orig_deleted_targets=[],
            seed_buggy_methods=seed_methods,
            seed_fixed_methods=seed_methods,
        )
        self.assertTrue(mapping['complete'], missing)
        self.assertEqual(missing, [])
        self.assertEqual(mapping['buggy']['status'], 'complete')
        self.assertEqual(len(mapping['buggy']['matched_targets']), 2)
        self.assertEqual(len(mapping['fixed']['matched_targets']), 2)

        # Genuine multi-file ambiguity (two distinct seed files tie at same priority) still fails closed.
        multi_file_seed = [
            {'file': 'x/A.java', 'class_name': 'A', 'method': 'run', 'signature': 'run(int)', 'start_line': 5, 'end_line': 10},
            {'file': 'y/A.java', 'class_name': 'A', 'method': 'run', 'signature': 'run(java.lang.String)', 'start_line': 12, 'end_line': 18},
        ]
        amb_mapping, amb_missing = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[orig_target],
            orig_fixed_targets=[orig_target],
            orig_deleted_targets=[],
            seed_buggy_methods=multi_file_seed,
            seed_fixed_methods=multi_file_seed,
        )
        self.assertFalse(amb_mapping['complete'])
        self.assertEqual(amb_mapping['buggy']['status'], 'ambiguous')
        self.assertIn('ambiguous_seed_buggy_target_mapping', [m['code'] for m in amb_missing])

    def test_omitted_sibling_overload_in_minimized_seed_maps_cleanly(self):
        # Regression: when original repo has 3 overloaded constructors/methods and minimized seed
        # keeps 2 overloads while omitting the 3rd, (file, class_name, method) grouping maps the
        # kept overloads cleanly without ambiguity or spurious unresolved errors.
        orig_targets = [
            {
                'file': 'src/main/java/spark/resource/ClassPathResource.java',
                'class_name': 'ClassPathResource',
                'method': 'ClassPathResource',
                'signature': 'ClassPathResource(java.lang.String)',
                'start_line': 50,
                'end_line': 55,
            },
            {
                'file': 'src/main/java/spark/resource/ClassPathResource.java',
                'class_name': 'ClassPathResource',
                'method': 'ClassPathResource',
                'signature': 'ClassPathResource(java.lang.String,java.lang.ClassLoader)',
                'start_line': 65,
                'end_line': 75,
            },
            {
                'file': 'src/main/java/spark/resource/ClassPathResource.java',
                'class_name': 'ClassPathResource',
                'method': 'ClassPathResource',
                'signature': 'ClassPathResource(java.lang.String,java.lang.ClassLoader,java.lang.Class)',
                'start_line': 90,
                'end_line': 98,
            },
        ]
        seed_methods = [
            {
                'file': 'spark/resource/ClassPathResource.java',
                'class_name': 'ClassPathResource',
                'method': 'ClassPathResource',
                'signature': 'ClassPathResource(java.lang.String)',
                'start_line': 32,
                'end_line': 34,
            },
            {
                'file': 'spark/resource/ClassPathResource.java',
                'class_name': 'ClassPathResource',
                'method': 'ClassPathResource',
                'signature': 'ClassPathResource(java.lang.String,java.lang.ClassLoader)',
                'start_line': 45,
                'end_line': 53,
            },
        ]
        mapping, missing = map_seed_targets(
            granularity='function',
            orig_buggy_targets=orig_targets,
            orig_fixed_targets=orig_targets,
            orig_deleted_targets=[],
            seed_buggy_methods=seed_methods,
            seed_fixed_methods=seed_methods,
        )
        self.assertTrue(mapping['complete'])
        self.assertEqual(missing, [])
        self.assertEqual(mapping['buggy']['status'], 'complete')
        self.assertEqual(len(mapping['buggy']['matched_targets']), 2)
        self.assertEqual(mapping['buggy']['unresolved_targets'], [])
        self.assertEqual(mapping['buggy']['ambiguous_targets'], [])
        self.assertEqual(mapping['fixed']['status'], 'complete')
        self.assertEqual(len(mapping['fixed']['matched_targets']), 2)


class SeedSarifEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.methods = [
            {'file': 'com/example/Foo.java', 'class_name': 'Foo', 'method': 'vuln',
             'signature': 'vuln(java.lang.String)', 'start_line': 10, 'end_line': 20},
            {'file': 'com/example/Foo.java', 'class_name': 'Foo', 'method': 'helper',
             'signature': 'helper(java.lang.String)', 'start_line': 25, 'end_line': 35},
        ]
        self.mapped_targets = [{
            'seed_file': 'com/example/Foo.java',
            'class_name': 'Foo',
            'method': 'vuln',
            'signature': 'vuln(java.lang.String)',
        }]

    def test_boundary_only_buggy_non_target_alert_is_not_aligned(self):
        """Design doc boundary case 1: 1 non-target alert on seed_buggy_db must NOT count as target_hit."""
        buggy_sarif = _sarif_problem([('com/example/Foo.java', 30, 'alert in helper')])
        fixed_sarif = _sarif_problem([])
        b_eval = evaluate_seed_side_sarif(
            buggy_sarif, source_root='/seed/buggy', methods=self.methods,
            mapped_targets=self.mapped_targets, granularity='function', side='buggy',
        )
        f_eval = evaluate_seed_side_sarif(
            fixed_sarif, source_root='/seed/fixed', methods=self.methods,
            mapped_targets=self.mapped_targets, granularity='function', side='fixed',
        )
        verdict = evaluate_seed_pair_sarif(b_eval, f_eval)
        self.assertEqual(b_eval['total_alerts'], 1)
        self.assertFalse(b_eval['target_hit'])
        self.assertEqual(b_eval['target_alert_count'], 0)
        self.assertEqual(b_eval['non_target_alert_count'], 1)
        self.assertEqual(b_eval['target_status'], 'missed')
        self.assertFalse(verdict['anchor_aligned'])
        self.assertEqual(verdict['status'], STATUS_ANCHOR_UNALIGNED_UNDETERMINED)
        self.assertEqual(verdict['misalignment_reason'], 'seed_buggy_target_missed')

    def test_boundary_only_fixed_non_target_alert_is_separately_recorded_and_distinguished(self):
        """Design doc boundary case 2: fixed target disappears while 1 non-target helper alert remains."""
        buggy_sarif = _sarif_problem([('com/example/Foo.java', 15, 'vuln hit')])
        fixed_sarif = _sarif_problem([('com/example/Foo.java', 30, 'non-target helper hit')])
        b_eval = evaluate_seed_side_sarif(
            buggy_sarif, source_root='/seed/buggy', methods=self.methods,
            mapped_targets=self.mapped_targets, granularity='function', side='buggy',
        )
        f_eval = evaluate_seed_side_sarif(
            fixed_sarif, source_root='/seed/fixed', methods=self.methods,
            mapped_targets=self.mapped_targets, granularity='function', side='fixed',
        )
        verdict = evaluate_seed_pair_sarif(b_eval, f_eval)
        self.assertTrue(b_eval['target_hit'])
        self.assertFalse(f_eval['target_hit'])
        self.assertEqual(f_eval['target_status'], 'disappeared')
        self.assertEqual(f_eval['total_alerts'], 1)
        self.assertEqual(f_eval['target_alert_count'], 0)
        self.assertEqual(f_eval['non_target_alert_count'], 1)
        self.assertTrue(verdict['anchor_aligned'])
        self.assertEqual(verdict['status'], STATUS_ANCHOR_ALIGNED)
        self.assertEqual(verdict['non_target_alerts']['fixed_non_target_alert_count'], 1)
        self.assertTrue(verdict['non_target_alerts']['has_non_target_alerts'])

    def test_fixed_target_still_present_is_unaligned(self):
        buggy_sarif = _sarif_problem([('com/example/Foo.java', 15, 'vuln hit')])
        fixed_sarif = _sarif_problem([('com/example/Foo.java', 16, 'still hits target')])
        b_eval = evaluate_seed_side_sarif(
            buggy_sarif, source_root='/seed/buggy', methods=self.methods,
            mapped_targets=self.mapped_targets, granularity='function', side='buggy',
        )
        f_eval = evaluate_seed_side_sarif(
            fixed_sarif, source_root='/seed/fixed', methods=self.methods,
            mapped_targets=self.mapped_targets, granularity='function', side='fixed',
        )
        verdict = evaluate_seed_pair_sarif(b_eval, f_eval)
        self.assertTrue(f_eval['target_hit'])
        self.assertEqual(f_eval['target_status'], 'still_present')
        self.assertFalse(verdict['anchor_aligned'])
        self.assertEqual(verdict['misalignment_reason'], 'seed_fixed_target_still_present')

    def test_path_problem_uses_path_points_not_primary_auxiliary(self):
        # Primary location is inside target (line 15), but path points are all in helper (line 30).
        # Consistent with evaluator.py, primary_auxiliary does not count as target hit.
        sarif = _sarif_path_problem([('com/example/Foo.java', 30)], ('com/example/Foo.java', 15))
        res = evaluate_seed_side_sarif(
            sarif, source_root='/seed/buggy', methods=self.methods,
            mapped_targets=self.mapped_targets, granularity='function', side='buggy',
        )
        self.assertFalse(res['target_hit'])
        self.assertEqual(res['non_target_alert_count'], 1)


class SeedGateAndGraphTests(unittest.TestCase):
    def _make_seed_fixture(self, root: Path, buggy_code: str = 'class Foo { void vuln() {} }\n', fixed_code: str = 'class Foo { void vuln() {} }\n'):
        seed_buggy_src = root / 'workspace' / 'work' / 'variants' / 'seed_buggy_src' / 'com' / 'example'
        seed_fixed_src = root / 'workspace' / 'work' / 'variants' / 'seed_fixed_src' / 'com' / 'example'
        seed_buggy_src.mkdir(parents=True, exist_ok=True)
        seed_fixed_src.mkdir(parents=True, exist_ok=True)
        (seed_buggy_src / 'Foo.java').write_text(buggy_code, encoding='utf-8')
        (seed_fixed_src / 'Foo.java').write_text(fixed_code, encoding='utf-8')
        b_db = _write_fake_db(root / 'variants' / 'seed_buggy_db', str(root / 'workspace' / 'work' / 'variants' / 'seed_buggy_src'))
        f_db = _write_fake_db(root / 'variants' / 'seed_fixed_db', str(root / 'workspace' / 'work' / 'variants' / 'seed_fixed_src'))
        return b_db, f_db

    def _evaluator(self):
        target = {
            'file': 'mod/src/main/java/com/example/Foo.java',
            'class_name': 'Foo',
            'method': 'vuln',
            'signature': 'vuln()',
            'start_line': 50,
            'end_line': 60,
        }
        return SimpleNamespace(
            granularity='function',
            mapping_unknown=False,
            targets=[target],
            fixed_targets=[target],
            deleted=[],
            files={target['file']},
            evaluate=lambda old, new: {
                'evaluation_granularity': 'function',
                'buggy': {'hit_file': True, 'hit_function': True, 'num_results': 1},
                'fixed': {'hit_file': False, 'hit_function': False, 'num_results': 0},
                'fixed_target_status': 'disappeared',
                'verified': True,
            },
        )

    def _seed_methods(self):
        return [
            {'file': 'com/example/Foo.java', 'class_name': 'Foo', 'method': 'vuln',
             'signature': 'vuln()', 'start_line': 5, 'end_line': 15},
            {'file': 'com/example/Foo.java', 'class_name': 'Foo', 'method': 'helper',
             'signature': 'helper()', 'start_line': 20, 'end_line': 30},
        ]

    def test_original_failure_never_runs_seed_dbs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_seed_fixture(root)
            seed_calls = []

            class FakeCodeQL:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, db, query, side, attempt):
                    return {'runs': []}, {'returncode': 0}
                def structure_to(self, *args, **kwargs):
                    seed_calls.append(('structure', args))
                    return self._seed_methods()
                def analyze_to(self, db, query, sarif_path, label):
                    seed_calls.append(('analyze', db, label))
                    return {'runs': []}, {'sarif': str(sarif_path), 'returncode': 0}

            evaluator = self._evaluator()
            evaluator.evaluate = lambda old, new: {
                'evaluation_granularity': 'function',
                'buggy': {'hit_file': False, 'hit_function': False, 'num_results': 0},
                'fixed': {'hit_file': False, 'hit_function': False, 'num_results': 0},
                'fixed_target_status': 'disappeared',
                'verified': False,
            }
            gate = VariantGenerationGate(output_dir=root, codeql=FakeCodeQL(), evaluator=evaluator, limits=Limits())
            task = SimpleNamespace(output_dir=str(root), buggy_commit='a' * 40, fix_commit='b' * 40,
                                   buggy_db_path='orig_b', fixed_db_path='orig_f', cve_id='CVE-2025-0001')
            state = run_query(
                task, {'vulnerability_summary': 'Test.', 'evidence': []},
                FakeLLM([AIMessage(content=SAMPLE_QUERY)] * 4),
                RetrievalContext(root, Limits()), FakeCodeQL(), evaluator, Limits(),
                variant_gate=gate,
            )
            self.assertEqual(state['final_status'], 'budget_exhausted')
            self.assertEqual(seed_calls, [])
            self.assertFalse((root / 'variants' / 'seed_lock.json').exists())

    def test_unaligned_seed_preserves_original_verdict_and_marks_four_dim_not_evaluated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_seed_fixture(root)
            methods = self._seed_methods()
            variant_calls = []

            class FakeCodeQL:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, db, query, side, attempt):
                    return {'runs': []}, {'returncode': 0}
                def structure_to(self, db, side, **kwargs):
                    return methods
                def analyze_to(self, db, query, sarif_path, label):
                    # Seed buggy only hits non-target helper; fixed has 0 alerts -> unaligned!
                    if 'seed-buggy' in label:
                        return _sarif_problem([('com/example/Foo.java', 25, 'helper only')]), {'sarif': str(sarif_path), 'returncode': 0}
                    return _sarif_problem([]), {'sarif': str(sarif_path), 'returncode': 0}

            codeql = FakeCodeQL()
            evaluator = self._evaluator()
            gate = VariantGenerationGate(
                output_dir=root, codeql=codeql, evaluator=evaluator, limits=Limits(),
                variant_generator=lambda **kw: variant_calls.append(kw) or {},
            )
            task = SimpleNamespace(output_dir=str(root), buggy_commit='a' * 40, fix_commit='b' * 40,
                                   buggy_db_path='orig_b', fixed_db_path='orig_f', cve_id='CVE-2025-0001')
            state = run_query(
                task, {'vulnerability_summary': 'Test.', 'evidence': []},
                FakeLLM([AIMessage(content=SAMPLE_QUERY)]),
                RetrievalContext(root, Limits()), codeql, evaluator, Limits(),
                variant_gate=gate,
            )
            # Preserves original query_verified verdict and final.ql!
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertTrue((root / 'final.ql').is_file())
            self.assertTrue(state['evaluation']['verified'])
            # Did NOT lock seed, did NOT enter variant generation, 4-dim marked not_evaluated
            self.assertEqual(state['seed_alignment']['status'], STATUS_ANCHOR_UNALIGNED_UNDETERMINED)
            self.assertEqual(state['seed_alignment']['misalignment_reason'], 'seed_buggy_target_missed')
            self.assertEqual(state['seed_alignment']['seed_buggy']['non_target_alert_count'], 1)
            self.assertFalse(state['variant_generation']['entered'])
            self.assertEqual(variant_calls, [])
            self.assertFalse((root / 'variants' / 'seed_lock.json').exists())
            self.assertEqual(state['four_dim_evaluation']['status'], NOT_EVALUATED)
            for dim in FOUR_DIMENSIONS:
                self.assertEqual(state['four_dim_evaluation']['dimensions'][dim], NOT_EVALUATED)

    def test_seed_exec_failure_is_separated_from_target_misalignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_seed_fixture(root)
            methods = self._seed_methods()

            class FakeCodeQL:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, db, query, side, attempt):
                    return {'runs': []}, {'returncode': 0}
                def structure_to(self, db, side, **kwargs):
                    return methods
                def analyze_to(self, db, query, sarif_path, label):
                    raise subprocess.TimeoutExpired(['codeql'], 30)

            codeql = FakeCodeQL()
            evaluator = self._evaluator()
            gate = VariantGenerationGate(output_dir=root, codeql=codeql, evaluator=evaluator, limits=Limits())
            task = SimpleNamespace(output_dir=str(root), buggy_commit='a' * 40, fix_commit='b' * 40,
                                   buggy_db_path='orig_b', fixed_db_path='orig_f', cve_id='CVE-2025-0001')
            state = run_query(
                task, {'vulnerability_summary': 'Test.', 'evidence': []},
                FakeLLM([AIMessage(content=SAMPLE_QUERY)]),
                RetrievalContext(root, Limits()), codeql, evaluator, Limits(),
                variant_gate=gate,
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['seed_alignment']['status'], STATUS_SEED_QUERY_EXEC_FAILED)
            self.assertEqual(state['seed_alignment']['exec_error']['error_type'], 'TimeoutExpired')
            self.assertFalse(state['variant_generation']['entered'])
            self.assertEqual(state['four_dim_evaluation']['status'], NOT_EVALUATED)
            self.assertEqual(state['four_dim_evaluation']['reason'], STATUS_SEED_QUERY_EXEC_FAILED)

    def test_seed_build_failed_blocks_variant_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_seed_fixture(root)
            (root / 'variants' / 'seed_verification.json').write_text(
                json.dumps({'status': STATUS_SEED_BUILD_FAILED, 'build_passed': False}), encoding='utf-8'
            )
            evaluator = self._evaluator()
            gate = VariantGenerationGate(output_dir=root, codeql=SimpleNamespace(), evaluator=evaluator, limits=Limits())
            qfile = root / 'q.ql'
            qfile.write_text('import java\nselect 1\n', encoding='utf-8')
            outcome = gate.evaluate_candidate(
                candidate=1, query_path=qfile, query_code=qfile.read_text(),
                original_evaluation=evaluator.evaluate(None, None),
            )
            self.assertEqual(outcome['status'], STATUS_SEED_BUILD_FAILED)
            self.assertFalse(outcome['variant_generation']['entered'])
            self.assertEqual(outcome['four_dim_evaluation']['status'], NOT_EVALUATED)

    def test_anchor_aligned_locks_seed_and_subsequent_candidate_reuses_locked_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_seed_fixture(root)
            methods = self._seed_methods()
            vg_calls = []

            class FakeCodeQL:
                pack = root / 'ql'
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, db, query, side, attempt):
                    return {'runs': []}, {'returncode': 0}
                def structure_to(self, db, side, **kwargs):
                    return methods
                def analyze_to(self, db, query, sarif_path, label):
                    if 'seed-buggy' in label:
                        return _sarif_problem([('com/example/Foo.java', 10, 'target hit')]), {'sarif': str(sarif_path), 'returncode': 0}
                    return _sarif_problem([]), {'sarif': str(sarif_path), 'returncode': 0}

            def variant_gen(**kw):
                vg_calls.append(kw)
                if kw['candidate'] == 1:
                    return {
                        'status': 'needs_repair',
                        'request_semantic_repair': True,
                        'feedback': 'Dim-1 failed on variant',
                        'four_dim_evaluation': {'status': 'failed', 'dimensions': {'dim1_context_syntax': 'failed'}},
                    }
                return {
                    'status': 'passed',
                    'request_semantic_repair': False,
                    'four_dim_evaluation': {'status': 'passed', 'dimensions': {d: 'passed' for d in FOUR_DIMENSIONS}},
                }

            codeql = FakeCodeQL()
            evaluator = self._evaluator()
            gate = VariantGenerationGate(
                output_dir=root, codeql=codeql, evaluator=evaluator, limits=Limits(),
                variant_generator=variant_gen,
            )
            task = SimpleNamespace(output_dir=str(root), buggy_commit='a' * 40, fix_commit='b' * 40,
                                   buggy_db_path='orig_b', fixed_db_path='orig_f', cve_id='CVE-2025-0001')
            state = run_query(
                task, {'vulnerability_summary': 'Test.', 'evidence': []},
                FakeLLM([AIMessage(content=SAMPLE_QUERY), AIMessage(content=SAMPLE_QUERY)]),
                RetrievalContext(root, Limits()), codeql, evaluator, Limits(),
                variant_gate=gate,
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['candidate_count'], 2)
            self.assertEqual(len(vg_calls), 2)
            self.assertFalse(vg_calls[0]['reused_locked_seed'])
            self.assertTrue(vg_calls[1]['reused_locked_seed'])
            self.assertEqual(vg_calls[0]['seed_lock']['seed_version'], vg_calls[1]['seed_lock']['seed_version'])
            self.assertTrue((root / 'variants' / 'seed_lock.json').is_file())
            lock_json = json.loads((root / 'variants' / 'seed_lock.json').read_text(encoding='utf-8'))
            self.assertEqual(lock_json['locked_by_candidate'], 1)

            # Mutating the locked seed source must fail closed on a 3rd candidate
            (root / 'workspace' / 'work' / 'variants' / 'seed_buggy_src' / 'com' / 'example' / 'Foo.java').write_text(
                'class Foo { void vuln() { int mutated = 1; } }\n', encoding='utf-8'
            )
            q3 = root / 'ql' / 'candidate-2.ql'
            third = gate.evaluate_candidate(
                candidate=3, query_path=q3, query_code=q3.read_text(),
                original_evaluation=evaluator.evaluate(None, None),
            )
            self.assertEqual(third['status'], STATUS_SEED_LOCK_MISMATCH)
            self.assertFalse(third['variant_generation']['entered'])
            self.assertEqual(third['four_dim_evaluation']['status'], NOT_EVALUATED)

    def test_bounded_semantic_regeneration_hides_query_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_seed_fixture(root)
            methods = self._seed_methods()
            prompts_seen = []
            secret_marker = 'SECRET_CANDIDATE_QL_PREDICATE_XYZ'

            class FakeCodeQL:
                def structure_to(self, db, side, **kwargs):
                    return methods
                def analyze_to(self, db, query, sarif_path, label):
                    # Align only on regen 2
                    if 'regen-2' in label and 'seed-buggy' in label:
                        return _sarif_problem([('com/example/Foo.java', 10, 'hit')]), {'sarif': str(sarif_path), 'returncode': 0}
                    return _sarif_problem([]), {'sarif': str(sarif_path), 'returncode': 0}

            def regenerator(*, regen_index, prompt, prior_alignment):
                prompts_seen.append(prompt)
                self.assertNotIn(secret_marker, prompt)
                (root / 'workspace' / 'work' / 'variants' / 'seed_buggy_src' / 'com' / 'example' / 'Foo.java').write_text(
                    f'class Foo {{ void vuln() {{ int v = {regen_index}; }} }}\n', encoding='utf-8'
                )
                return discover_seed_bundle(root)

            evaluator = self._evaluator()
            gate = VariantGenerationGate(
                output_dir=root, codeql=FakeCodeQL(), evaluator=evaluator,
                limits=Limits(seed_semantic_max_regens=2),
                seed_regenerator=regenerator,
            )
            qfile = root / 'candidate.ql'
            qfile.write_text(f'// {secret_marker}\nimport java\nselect 1\n', encoding='utf-8')
            outcome = gate.evaluate_candidate(
                candidate=1, query_path=qfile, query_code=qfile.read_text(),
                original_evaluation=evaluator.evaluate(None, None),
            )
            self.assertEqual(len(prompts_seen), 2)
            self.assertEqual(outcome['status'], STATUS_ANCHOR_ALIGNED)
            self.assertEqual(outcome['regen_count'], 2)
            self.assertTrue(outcome['variant_generation']['entered'])
            self.assertTrue((root / 'variants' / 'seed_lock.json').is_file())

    def test_run_patch_enable_seed_gate_records_missing_inputs_without_breaking_analysis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / 'run'
            task = SimpleNamespace(
                output_dir=str(output), workspace=str(output / 'workspace'),
                buggy_db_path='/db/buggy', fixed_db_path='/db/fixed',
                buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-2022-25842', input_kind='cve',
                dataset_dir=str(root / 'data'), repo_path=str(root / 'repo'),
                fix_commit_message='fix', diff_path=str(output / 'patch.diff'),
            )

            def fake_load_task(*args, **kwargs):
                output.mkdir(parents=True)
                return task

            class FakeCodeQL:
                def __init__(self, actual_output, limits, deadline):
                    self.java_pack = Path('/packs/java-all')
                    self.pack = Path(actual_output) / 'ql'
                def structure(self, database, side):
                    return [{'file': 'A.java', 'class_name': 'A', 'method': 'm', 'signature': 'm()', 'start_line': 1, 'end_line': 5}]
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            class FakeEvaluator:
                granularity = 'function'
                mapping_unknown = False
                deleted = []
                targets = [{'file': 'A.java', 'class_name': 'A', 'method': 'm', 'signature': 'm()', 'start_line': 1, 'end_line': 5}]
                fixed_targets = targets
                files = {'A.java'}
                def __init__(self, actual_task, buggy, fixed):
                    self.task = actual_task
                def evaluate(self, old, new):
                    return {'verified': True, 'fixed_target_status': 'disappeared', 'buggy': {'hit_function': True, 'num_results': 1}, 'fixed': {'hit_function': False, 'num_results': 0}}

            class FakeLLM:
                deadline = time.time() + 120
                def __init__(self, *args):
                    pass
                def call(self, messages, tools, phase):
                    return AIMessage(content=SAMPLE_QUERY)
                def close(self):
                    pass

            class FakeAnalysis:
                def __init__(self, *args):
                    pass
                def run(self):
                    return {
                        'vulnerability_summary': 'Unsafe.',
                        'evidence': [{'id': 'E1', 'revision': 'buggy', 'file': 'A.java', 'start_line': 1, 'end_line': 1, 'code': 'x();\n'}],
                    }

            argv = [
                'autoql.run_patch', '--cve', 'CVE-2022-25842',
                '--run-mode', 'full', '--root', str(root),
                '--output', str(output), '--enable-seed-gate',
            ]
            with (patch.object(sys, 'argv', argv),
                  patch('autoql.run_patch.load_task', side_effect=fake_load_task),
                  patch('autoql.run_patch.validate_codeql_databases', return_value=[{'side': 'buggy'}, {'side': 'fixed'}]),
                  patch('autoql.query_agent.codeql.CodeQL', FakeCodeQL),
                  patch('autoql.query_agent.evaluator.Evaluator', FakeEvaluator),
                  patch('autoql.llm.StreamingLLM', FakeLLM),
                  patch('autoql.analysis_agent.agent.AnalysisAgent', FakeAnalysis),
                  patch('autoql.analysis_agent.evidence_registry.EvidenceRegistry', lambda t: object()),
                  patch('autoql.analysis_agent.vulnerability_metadata.load_vulnerability_metadata', return_value=None)):
                self.assertEqual(run_patch.main(), 0)

            res = json.loads((output / 'result.json').read_text(encoding='utf-8'))
            self.assertEqual(res['final_status'], 'query_verified')
            self.assertEqual(res['seed_alignment']['status'], STATUS_SEED_INPUTS_MISSING)
            self.assertFalse(res['variant_generation']['entered'])
            self.assertEqual(res['four_dim_evaluation']['status'], NOT_EVALUATED)


class HistoricalInputAuditTests(unittest.TestCase):
    def test_missing_inputs_and_supplemental_query_are_recorded_explicitly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_dir = root / 'run-missing'
            run_dir.mkdir()
            inputs = load_historical_run_inputs(run_dir)
            codes = {m['code'] for m in inputs['missing_items']}
            self.assertIn('missing_manifest', codes)
            self.assertIn('missing_vuln_spec', codes)
            self.assertIn('missing_candidate_query', codes)
            self.assertIn('missing_original_evaluation_report', codes)
            self.assertIn('missing_seed_buggy_db', codes)
            self.assertIn('missing_seed_fixed_db', codes)
            self.assertIn('missing_seed_target_mapping', codes)

    def test_file_granularity_and_explicit_target_mapping(self):
        seed_buggy = [
            {'file': 'com/example/Foo.java', 'class_name': 'Foo', 'method': 'vuln',
             'signature': 'vuln()', 'start_line': 5, 'end_line': 15},
        ]
        seed_fixed = [
            {'file': 'com/example/Foo.java', 'class_name': 'Foo', 'method': 'vuln',
             'signature': 'vuln()', 'start_line': 5, 'end_line': 18},
        ]
        file_map, file_miss = map_seed_targets(
            granularity='file',
            orig_buggy_targets=[],
            orig_fixed_targets=[],
            orig_deleted_targets=[],
            seed_buggy_methods=seed_buggy,
            seed_fixed_methods=seed_fixed,
            orig_files=['mod/src/main/java/com/example/Foo.java'],
        )
        self.assertTrue(file_map['complete'])
        self.assertEqual(file_miss, [])

        explicit = {
            'buggy': [{'seed_file': 'com/example/Foo.java', 'class_name': 'Foo', 'signature': 'vuln()'}],
            'fixed': [{'seed_file': 'com/example/Foo.java', 'class_name': 'Foo', 'signature': 'vuln()'}],
        }
        exp_map, exp_miss = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[],
            orig_fixed_targets=[],
            orig_deleted_targets=[],
            seed_buggy_methods=seed_buggy,
            seed_fixed_methods=seed_fixed,
            explicit_mapping=explicit,
        )
        self.assertTrue(exp_map['complete'])
        self.assertEqual(exp_miss, [])
        self.assertEqual(exp_map['buggy']['mapping_source'], 'explicit')

        bad_explicit = {
            'buggy': [{'seed_file': 'com/example/Foo.java', 'class_name': 'Foo', 'signature': 'missing()'}],
            'fixed': [{'seed_file': 'com/example/Foo.java', 'class_name': 'Foo', 'signature': 'vuln()'}],
        }
        bad_map, bad_miss = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[],
            orig_fixed_targets=[],
            orig_deleted_targets=[],
            seed_buggy_methods=seed_buggy,
            seed_fixed_methods=seed_fixed,
            explicit_mapping=bad_explicit,
        )
        self.assertFalse(bad_map['complete'])
        self.assertIn('missing_seed_buggy_target_mapping', [m['code'] for m in bad_miss])


@unittest.skipUnless(
    os.environ.get('SEED_ALIGNMENT_INTEGRATION') == '1'
    and shutil.which('codeql')
    and shutil.which('javac'),
    'Set SEED_ALIGNMENT_INTEGRATION=1 with codeql and javac on PATH for real CLI tests',
)
class RealCodeQLSeedAlignmentIntegrationTests(unittest.TestCase):
    """End-to-end verification using real javac + CodeQL 2.23.3 on isolated temporary fixture DBs.

    Note: These are synthetic temporary test fixtures verifying the real CodeQL execution path;
    they are NOT historical seeds from autoql_runs.
    """

    @classmethod
    def _create_java_db(cls, src_root: Path, db_dir: Path, classes_dir: Path) -> Path:
        db_dir.parent.mkdir(parents=True, exist_ok=True)
        classes_dir.mkdir(parents=True, exist_ok=True)
        java_files = sorted(str(p) for p in src_root.rglob('*.java'))
        cmd_str = f"javac -d {classes_dir} {' '.join(java_files)}"
        proc = subprocess.run(
            [
                'codeql', 'database', 'create', str(db_dir),
                '--language=java',
                f'--source-root={src_root}',
                f'--command={cmd_str}',
                '--threads=2',
                '--ram=2048',
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            raise RuntimeError(f'codeql database create failed:\n{proc.stdout}\n{proc.stderr}')
        return db_dir

    def test_real_codeql_four_db_aligned_vs_seed_unaligned_and_nontarget_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Original full-style repo paths (module/src/main/java/...)
            orig_buggy_src = root / 'orig_buggy_src'
            orig_fixed_src = root / 'orig_fixed_src'
            for base in (orig_buggy_src, orig_fixed_src):
                (base / 'mod' / 'src' / 'main' / 'java' / 'com' / 'example').mkdir(parents=True)

            orig_buggy_java = (
                'package com.example;\n'
                'import java.io.File;\n'
                'import java.util.zip.ZipEntry;\n'
                'public class ArchiveUtil {\n'
                '    // Padding lines to prove line numbers differ between original and seed\n'
                '    private static final String HEADER = "v1";\n'
                '    public String helperName(ZipEntry e) {\n'
                '        return e.getName();\n'
                '    }\n'
                '    public File extract(ZipEntry entry, File dir) {\n'
                '        String name = entry.getName();\n'
                '        return new File(dir, name);\n'
                '    }\n'
                '}\n'
            )
            orig_fixed_java = (
                'package com.example;\n'
                'import java.io.File;\n'
                'import java.util.zip.ZipEntry;\n'
                'public class ArchiveUtil {\n'
                '    private static final String HEADER = "v1";\n'
                '    public String helperName(ZipEntry e) {\n'
                '        return e.getName();\n'
                '    }\n'
                '    public File extract(ZipEntry entry, File dir) {\n'
                '        String safe = new File(entry.getName()).getName();\n'
                '        return new File(dir, safe);\n'
                '    }\n'
                '}\n'
            )
            (orig_buggy_src / 'mod/src/main/java/com/example/ArchiveUtil.java').write_text(orig_buggy_java, encoding='utf-8')
            (orig_fixed_src / 'mod/src/main/java/com/example/ArchiveUtil.java').write_text(orig_fixed_java, encoding='utf-8')

            # Package-relative seed source trees (com/example/ArchiveUtil.java)
            seed_buggy_src = root / 'seed_buggy_src'
            seed_fixed_src = root / 'seed_fixed_src'
            seed_broken_buggy_src = root / 'seed_broken_buggy_src'
            for base in (seed_buggy_src, seed_fixed_src, seed_broken_buggy_src):
                (base / 'com' / 'example').mkdir(parents=True)

            seed_buggy_java = (
                'package com.example;\n'
                'import java.io.File;\n'
                'import java.util.zip.ZipEntry;\n'
                'public class ArchiveUtil {\n'
                '    public File extract(ZipEntry entry, File dir) {\n'
                '        return new File(dir, entry.getName());\n'
                '    }\n'
                '    public File symmetricHelper(ZipEntry entry, File dir) {\n'
                '        return new File(dir, entry.getName());\n'
                '    }\n'
                '}\n'
            )
            seed_fixed_java = (
                'package com.example;\n'
                'import java.io.File;\n'
                'import java.util.zip.ZipEntry;\n'
                'public class ArchiveUtil {\n'
                '    public File extract(ZipEntry entry, File dir) {\n'
                '        String safe = new File(entry.getName()).getName();\n'
                '        return new File(dir, safe);\n'
                '    }\n'
                '    public File symmetricHelper(ZipEntry entry, File dir) {\n'
                '        return new File(dir, entry.getName());\n'
                '    }\n'
                '}\n'
            )
            # Misaligned seed: extract() lost the vulnerable ZipEntry.getName() -> File sink flow
            seed_broken_java = (
                'package com.example;\n'
                'import java.io.File;\n'
                'import java.util.zip.ZipEntry;\n'
                'public class ArchiveUtil {\n'
                '    public File extract(ZipEntry entry, File dir) {\n'
                '        return new File(dir, "fixed-literal.txt");\n'
                '    }\n'
                '}\n'
            )
            (seed_buggy_src / 'com/example/ArchiveUtil.java').write_text(seed_buggy_java, encoding='utf-8')
            (seed_fixed_src / 'com/example/ArchiveUtil.java').write_text(seed_fixed_java, encoding='utf-8')
            (seed_broken_buggy_src / 'com/example/ArchiveUtil.java').write_text(seed_broken_java, encoding='utf-8')

            orig_buggy_db = self._create_java_db(orig_buggy_src, root / 'dbs/orig_buggy_db', root / 'cls/ob')
            orig_fixed_db = self._create_java_db(orig_fixed_src, root / 'dbs/orig_fixed_db', root / 'cls/of')
            seed_buggy_db = self._create_java_db(seed_buggy_src, root / 'dbs/seed_buggy_db', root / 'cls/sb')
            seed_fixed_db = self._create_java_db(seed_fixed_src, root / 'dbs/seed_fixed_db', root / 'cls/sf')
            seed_broken_db = self._create_java_db(seed_broken_buggy_src, root / 'dbs/seed_broken_db', root / 'cls/sbr')

            dataset_dir = root / 'dataset'
            dataset_dir.mkdir()
            (dataset_dir / 'fix_info.csv').write_text(
                'cve_id,commit,file,class,method,method_start\n'
                'CVE-2099-0001,deadbeef,mod/src/main/java/com/example/ArchiveUtil.java,ArchiveUtil,extract,\n',
                encoding='utf-8',
            )

            # Real Zip-Slip static detection query
            zip_slip_ql = (
                '/**\n'
                ' * @name Zip entry name flows into File constructor\n'
                ' * @description Detects unguarded ZipEntry.getName() passed directly to new File(dir, name).\n'
                ' * @kind problem\n'
                ' * @problem.severity error\n'
                ' * @id autoql/test-real-zipslip\n'
                ' */\n'
                'import java\n'
                'import semmle.code.java.dataflow.TaintTracking\n'
                '\n'
                'module Cfg implements DataFlow::ConfigSig {\n'
                '  predicate isSource(DataFlow::Node src) {\n'
                '    exists(MethodCall mc |\n'
                '      mc = src.asExpr() and\n'
                '      mc.getMethod().hasName("getName") and\n'
                '      mc.getMethod().getDeclaringType().hasQualifiedName("java.util.zip", "ZipEntry")\n'
                '    )\n'
                '  }\n'
                '  predicate isSink(DataFlow::Node sink) {\n'
                '    exists(ClassInstanceExpr cie |\n'
                '      cie.getConstructedType().hasQualifiedName("java.io", "File") and\n'
                '      cie.getNumArgument() = 2 and\n'
                '      sink.asExpr() = cie.getArgument(1)\n'
                '    )\n'
                '  }\n'
                '  predicate isBarrier(DataFlow::Node node) {\n'
                '    exists(MethodCall mc |\n'
                '      mc = node.asExpr() and\n'
                '      mc.getMethod().hasName("getName") and\n'
                '      mc.getMethod().getDeclaringType().hasQualifiedName("java.io", "File")\n'
                '    )\n'
                '  }\n'
                '}\n'
                'module Flow = TaintTracking::Global<Cfg>;\n'
                'from DataFlow::Node s, DataFlow::Node t\n'
                'where Flow::flow(s, t)\n'
                'select t, "ZipEntry name reaches File constructor without basename check."\n'
            )

            # Prepare Case 1 output (4-DB aligned + symmetric helper non-target alert + lock + reuse)
            out1 = root / 'run1'
            out1.mkdir()
            limits = Limits()
            deadline = time.time() + 300
            codeql1 = CodeQL(out1, limits, deadline)
            task1 = SimpleNamespace(
                output_dir=str(out1),
                cve_id='CVE-2099-0001',
                dataset_dir=str(dataset_dir),
                repo_path=str(root),
                buggy_commit='a' * 40,
                fix_commit='b' * 40,
                buggy_db_path=str(orig_buggy_db),
                fixed_db_path=str(orig_fixed_db),
            )
            orig_buggy_methods = codeql1.structure(str(orig_buggy_db), 'buggy')
            orig_fixed_methods = codeql1.structure(str(orig_fixed_db), 'fixed')
            evaluator1 = Evaluator(task1, orig_buggy_methods, orig_fixed_methods)

            q1_path = codeql1.pack / 'candidate-1.ql'
            q1_path.write_text(zip_slip_ql, encoding='utf-8')
            self.assertEqual(codeql1.compile(str(q1_path), 1)['returncode'], 0)
            old_s, _ = codeql1.analyze(str(orig_buggy_db), str(q1_path), 'buggy', 1)
            new_s, _ = codeql1.analyze(str(orig_fixed_db), str(q1_path), 'fixed', 1)
            orig_eval = evaluator1.evaluate(old_s, new_s)
            self.assertTrue(orig_eval['verified'])

            gate1 = VariantGenerationGate(
                output_dir=out1,
                codeql=codeql1,
                evaluator=evaluator1,
                limits=limits,
                task=task1,
                seed_buggy_db=seed_buggy_db,
                seed_fixed_db=seed_fixed_db,
                seed_buggy_src=seed_buggy_src,
                seed_fixed_src=seed_fixed_src,
            )
            res1 = gate1.evaluate_candidate(
                candidate=1,
                query_path=q1_path,
                query_code=zip_slip_ql,
                original_evaluation=orig_eval,
            )
            self.assertEqual(res1['status'], STATUS_ANCHOR_ALIGNED)
            self.assertTrue(res1['anchor_aligned'])
            self.assertTrue(res1['variant_generation']['entered'])
            self.assertFalse(res1['variant_generation']['reused_locked_seed'])
            # Verify target vs non-target separation on real CodeQL SARIF!
            self.assertTrue(res1['seed_alignment']['seed_buggy']['target_hit'])
            self.assertEqual(res1['seed_alignment']['seed_buggy']['target_alert_count'], 1)
            self.assertEqual(res1['seed_alignment']['seed_buggy']['non_target_alert_count'], 1)
            self.assertFalse(res1['seed_alignment']['seed_fixed']['target_hit'])
            self.assertEqual(res1['seed_alignment']['seed_fixed']['target_status'], 'disappeared')
            self.assertEqual(res1['seed_alignment']['seed_fixed']['target_alert_count'], 0)
            self.assertEqual(res1['seed_alignment']['seed_fixed']['non_target_alert_count'], 1)
            self.assertTrue((out1 / 'variants' / 'seed_lock.json').is_file())

            # Candidate 2 reuses the exact locked seed version
            res1_c2 = gate1.evaluate_candidate(
                candidate=2,
                query_path=q1_path,
                query_code=zip_slip_ql,
                original_evaluation=orig_eval,
            )
            self.assertEqual(res1_c2['status'], STATUS_ANCHOR_ALIGNED)
            self.assertTrue(res1_c2['variant_generation']['reused_locked_seed'])
            self.assertEqual(
                res1_c2['seed_lock']['seed_version'],
                res1['seed_lock']['seed_version'],
            )

            # Case 2: Original passes (verified=True), but seed_broken_db misses target -> unaligned & gated
            out2 = root / 'run2'
            out2.mkdir()
            codeql2 = CodeQL(out2, limits, deadline)
            q2_path = codeql2.pack / 'candidate-1.ql'
            q2_path.write_text(zip_slip_ql, encoding='utf-8')
            gate2 = VariantGenerationGate(
                output_dir=out2,
                codeql=codeql2,
                evaluator=evaluator1,
                limits=limits,
                task=task1,
                seed_buggy_db=seed_broken_db,
                seed_fixed_db=seed_fixed_db,
                seed_buggy_src=seed_broken_buggy_src,
                seed_fixed_src=seed_fixed_src,
            )
            res2 = gate2.evaluate_candidate(
                candidate=1,
                query_path=q2_path,
                query_code=zip_slip_ql,
                original_evaluation=orig_eval,
            )
            self.assertTrue(res2['original_verified'])
            self.assertEqual(res2['status'], STATUS_ANCHOR_UNALIGNED_UNDETERMINED)
            self.assertFalse(res2['anchor_aligned'])
            self.assertEqual(res2['seed_alignment']['misalignment_reason'], 'seed_buggy_target_missed')
            self.assertFalse(res2['variant_generation']['entered'])
            self.assertFalse((out2 / 'variants' / 'seed_lock.json').exists())
            self.assertEqual(res2['four_dim_evaluation']['status'], NOT_EVALUATED)

            # Case 3: Historical runner with a poor historical query (overfit to orig variable name)
            # + supplemental static detection query on the exact same 4 DBs -> supplemental aligns!
            hist_run = root / 'hist_run'
            hist_run.mkdir()
            (hist_run / 'manifest.json').write_text(json.dumps({
                'task_id': 'patch-test',
                'language': 'java',
                'repo_path': str(root),
                'buggy_commit': 'a' * 40,
                'fix_commit': 'b' * 40,
                'fix_commit_message': 'fix',
                'diff_path': str(hist_run / 'patch.diff'),
                'buggy_db_path': str(orig_buggy_db),
                'fixed_db_path': str(orig_fixed_db),
                'output_dir': str(hist_run),
                'workspace': str(hist_run / 'workspace'),
                'cve_id': 'CVE-2099-0001',
                'dataset_dir': str(dataset_dir),
                'input_kind': 'cve',
            }), encoding='utf-8')
            (hist_run / 'vuln_spec.json').write_text(json.dumps({
                'vulnerability_summary': 'Zip entry name passed directly to File constructor.',
                'evidence': [{
                    'id': 'E1',
                    'revision': 'buggy',
                    'file': 'mod/src/main/java/com/example/ArchiveUtil.java',
                    'start_line': 10,
                    'end_line': 12,
                    'code': '    public File extract(ZipEntry entry, File dir) {\n        String name = entry.getName();\n        return new File(dir, name);\n',
                }],
            }), encoding='utf-8')
            (hist_run / 'result.json').write_text(json.dumps({'final_status': 'query_verified'}), encoding='utf-8')
            shutil.copyfile(out1 / 'buggy-structure.csv', hist_run / 'buggy-structure.csv')
            shutil.copyfile(out1 / 'fixed-structure.csv', hist_run / 'fixed-structure.csv')

            # Historical query overfit to local variable `name` (present in orig_buggy, absent in seed_buggy!)
            overfit_ql = (
                '/**\n'
                ' * @name Overfit local var query\n'
                ' * @description Overfits to local variable named `name`.\n'
                ' * @kind problem\n'
                ' * @problem.severity warning\n'
                ' * @id autoql/test-overfit\n'
                ' */\n'
                'import java\n'
                'from LocalVariableDeclExpr v, ClassInstanceExpr cie\n'
                'where v.getName() = "name" and cie.getConstructedType().hasQualifiedName("java.io", "File")\n'
                '  and cie.getAnArgument().(VarAccess).getVariable() = v.getVariable()\n'
                'select cie, "Overfit match on variable name."\n'
            )
            (hist_run / 'final.ql').write_text(overfit_ql, encoding='utf-8')
            extra_ql_path = root / 'supplemental.ql'
            extra_ql_path.write_text(zip_slip_ql, encoding='utf-8')

            audit_out = root / 'audit_out'
            case_rep = audit_historical_run(
                hist_run,
                output_dir=audit_out,
                seed_buggy_db=seed_buggy_db,
                seed_fixed_db=seed_fixed_db,
                seed_buggy_src=seed_buggy_src,
                seed_fixed_src=seed_fixed_src,
                extra_query=extra_ql_path,
                rerun_original=True,
                limits=limits,
            )
            # Overfit historical query passed original 2 DBs, failed seed alignment!
            self.assertTrue(case_rep['primary_result']['original_verified'])
            self.assertEqual(case_rep['primary_result']['status'], STATUS_ANCHOR_UNALIGNED_UNDETERMINED)
            self.assertFalse(case_rep['primary_result']['variant_generation']['entered'])
            self.assertEqual(case_rep['primary_result']['four_dim_evaluation']['status'], NOT_EVALUATED)
            # Supplemental query ran on the exact same 4 DBs and achieved anchor_aligned!
            self.assertIsNotNone(case_rep['supplemental_query_result'])
            self.assertTrue(case_rep['supplemental_query_result']['original_verified'])
            self.assertEqual(case_rep['supplemental_query_result']['status'], STATUS_ANCHOR_ALIGNED)
            self.assertTrue(case_rep['supplemental_query_result']['variant_generation']['entered'])
            self.assertEqual(case_rep['final_status'], STATUS_ANCHOR_ALIGNED)


class SimplifiedSeedPipelineTests(unittest.TestCase):
    def test_pick_best_jar_prefers_package_matching_official_jars(self):
        from autoql.variant_gen.seed_extractor import _pick_best_jar

        logging_jars = [
            '/root/.m2/repository/org/wildfly/security/wildfly-elytron/2.6.0.Final/wildfly-elytron-2.6.0.Final.jar',
            '/root/.m2/repository/commons-logging/commons-logging/1.3.4/commons-logging-1.3.4.jar',
        ]
        chosen_log = _pick_best_jar(logging_jars, {'commons-beanutils'}, qname='org.apache.commons.logging.Log')
        self.assertIn('commons-logging-1.3.4.jar', chosen_log)

        slf4j_jars = [
            '/root/tomcat-build-libs/bnd-7.1.0/biz.aQute.bnd-7.1.0.jar',
            '/root/.m2/repository/org/slf4j/slf4j-api/2.0.16/slf4j-api-2.0.16.jar',
            '/root/.m2/repository/org/slf4j/slf4j-simple/2.0.16/slf4j-simple-2.0.16.jar',
        ]
        chosen_slf4j = _pick_best_jar(slf4j_jars, {'camel'}, qname='org.slf4j.Logger')
        self.assertIn('slf4j-api-2.0.16.jar', chosen_slf4j)

    def test_extract_source_imports_and_javac_missing_refs(self):
        from autoql.variant_gen.seed_extractor import extract_source_imports, parse_javac_missing_refs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg_dir = root / 'org' / 'example'
            pkg_dir.mkdir(parents=True)
            (pkg_dir / 'Demo.java').write_text(
                'package org.example;\n'
                'import java.util.List;\n'
                'import io.undertow.server.HttpServerExchange;\n'
                'import static org.apache.camel.support.http.HttpUtil.determineResponseCode;\n'
                'import org.slf4j.*;\n'
                'import org.example.LocalHelper;\n'
                'public class Demo {}\n',
                encoding='utf-8',
            )
            (pkg_dir / 'LocalHelper.java').write_text(
                'package org.example;\npublic class LocalHelper {}\n',
                encoding='utf-8',
            )
            exact, wildcards, locals_set = extract_source_imports(root)
            self.assertEqual(exact, [
                'io.undertow.server.HttpServerExchange',
                'org.apache.camel.support.http.HttpUtil',
            ])
            self.assertEqual(wildcards, ['org.slf4j'])
            self.assertIn('org.example.LocalHelper', locals_set)

        stderr = (
            'Foo.java:3: error: package io.undertow.predicate does not exist\n'
            'Foo.java:9: error: cannot access org.xnio.channels.StreamSourceChannel\n'
            '  class file for org.xnio.channels.StreamSourceChannel not found\n'
        )
        pkgs, fqns, _ = parse_javac_missing_refs(stderr)
        self.assertEqual(pkgs, ['io.undertow.predicate'])
        self.assertEqual(fqns, ['org.xnio.channels.StreamSourceChannel'])

    def test_minimal_fidelity_requires_single_target_intersection_and_diff(self):
        from autoql.variant_gen.seed_verifier import check_seed_minimal_fidelity

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            b_src = root / 'buggy'
            f_src = root / 'fixed'
            (b_src / 'p').mkdir(parents=True)
            (f_src / 'p').mkdir(parents=True)
            (b_src / 'p' / 'A.java').write_text('package p; class A { void f() { int x = 1; } }\n', encoding='utf-8')
            (f_src / 'p' / 'A.java').write_text('package p; class A { void f() { int x = 2; } }\n', encoding='utf-8')

            gt = {
                'granularity': 'function',
                'orig_buggy_targets': [
                    {'file': 'src/main/java/p/A.java', 'class_name': 'A', 'method': 'f', 'signature': 'f(java.lang.String)'},
                    {'file': 'src/main/java/p/B.java', 'class_name': 'B', 'method': 'g', 'signature': 'g()'},
                ],
                'orig_files': ['src/main/java/p/A.java', 'src/main/java/p/B.java'],
            }
            # Only 1 of 2 ground-truth targets present, and signature simplified f() -> matches via class+method fallback!
            buggy_callables = [{
                'file': 'p/A.java', 'class_name': 'A', 'method': 'f', 'signature': 'f()',
                'start_line': 1, 'end_line': 1, 'body_status': 'non_trivial',
            }]
            res = check_seed_minimal_fidelity(
                ground_truth=gt, buggy_callables=buggy_callables,
                buggy_src_root=b_src, fixed_src_root=f_src,
            )
            self.assertTrue(res['passed'], res)
            self.assertEqual(res['summary']['matched_gt_targets_in_seed_buggy'], 1)

            # Empty stub body fails
            stub_callables = [{
                'file': 'p/A.java', 'class_name': 'A', 'method': 'f', 'signature': 'f()',
                'start_line': 1, 'end_line': 1, 'body_status': 'null_or_empty_return',
            }]
            res_stub = check_seed_minimal_fidelity(
                ground_truth=gt, buggy_callables=stub_callables,
                buggy_src_root=b_src, fixed_src_root=f_src,
            )
            self.assertFalse(res_stub['passed'])

            # Identical buggy & fixed fails
            (f_src / 'p' / 'A.java').write_text((b_src / 'p' / 'A.java').read_text(encoding='utf-8'), encoding='utf-8')
            res_same = check_seed_minimal_fidelity(
                ground_truth=gt, buggy_callables=buggy_callables,
                buggy_src_root=b_src, fixed_src_root=f_src,
            )
            self.assertFalse(res_same['passed'])

    def test_cross_file_class_and_method_fallback_in_map_seed_targets(self):
        orig_target = {
            'file': 'module/src/main/java/org/example/Request.java',
            'class_name': 'Request',
            'method': 'parseParts',
            'signature': 'parseParts(boolean)',
            'start_line': 100,
            'end_line': 200,
        }
        # Slightly altered relative path AND simplified signature -> degrades to class_name + method
        seed_methods = [{
            'file': 'seed/Request.java',
            'class_name': 'Request',
            'method': 'parseParts',
            'signature': 'parseParts()',
            'start_line': 10,
            'end_line': 40,
        }]
        mapping, missing = map_seed_targets(
            granularity='function',
            orig_buggy_targets=[orig_target],
            orig_fixed_targets=[orig_target],
            orig_deleted_targets=[],
            seed_buggy_methods=seed_methods,
            seed_fixed_methods=seed_methods,
        )
        self.assertTrue(mapping['complete'], missing)
        self.assertEqual(mapping['buggy']['matched_targets'][0]['file_match_kind'], 'class_only_fallback')
        self.assertEqual(mapping['buggy']['matched_targets'][0]['callable_match_kind'], 'class_and_method_fallback')


if __name__ == '__main__':
    unittest.main()
