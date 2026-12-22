"""Unit tests for AlignmentRouterAgent, frozen VariantSuite gate, and QueryAgent 3-stop-point loop."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

from langchain_core.messages import AIMessage

from autoql.query_agent.graph import run_query
from autoql.query_agent.prompt_renderer import (
    GENERALIZATION_REQUIREMENTS_BLOCK,
    render,
)
from autoql.query_agent.tools import RetrievalContext
from autoql.runtime import Limits
from autoql.variant_gen.alignment_router import (
    AlignmentRouteDecision,
    AlignmentRouterAgent,
    deterministic_query_overfit_check,
    sanitize_route_decision,
)
from autoql.variant_gen.schemas import (
    STATUS_ANCHOR_ALIGNED,
    STATUS_ANCHOR_UNALIGNED_UNDETERMINED,
    SeedBundle,
)
from autoql.variant_gen.variant_gate import VariantGenerationGate


def _make_query_response(tag: str) -> AIMessage:
    return AIMessage(content=f'''```query
/** @name Test-{tag}
 * @description Test query {tag}.
 * @kind problem
 * @problem.severity warning
 * @id autoql/test-{tag}
 */
import java
from Method m where m.fromSource() select m, "Hit-{tag}"
```''')


class FakeLLM:
    def __init__(self, responses):
        self.deadline = time.time() + 120
        self.responses = iter(responses)
        self.calls = 0
        self.seen = []

    def call(self, messages, tools, phase):
        self.calls += 1
        self.seen.append((phase, messages))
        return next(self.responses)


class AlignmentRouterTests(unittest.TestCase):
    def test_deterministic_overfit_check_catches_hardcoding(self):
        self.assertIsNotNone(
            deterministic_query_overfit_check('where m.getFile().getBaseName() = "Request.java"')
        )
        self.assertIsNotNone(
            deterministic_query_overfit_check('where e.getLocation().getStartLine() = 42')
        )
        self.assertIsNotNone(
            deterministic_query_overfit_check('select e, "CVE-2025-48734 detected"')
        )
        self.assertIsNone(
            deterministic_query_overfit_check('from MethodCall mc where mc.getMethod().hasName("getName") select mc, "ok"')
        )

    def test_sanitize_route_decision_enforces_one_way_isolation(self):
        # QL leak in seed_feedback must be stripped
        raw_seed = AlignmentRouteDecision(
            verdict='REGEN_SEED',
            rationale='Seed dropped interface.',
            seed_feedback='Add MethodCall so DataFlow::Node matches getASourceSupertype*()',
            query_feedback='should be cleared',
        )
        clean_seed, warn_seed = sanitize_route_decision(raw_seed)
        self.assertEqual(clean_seed.query_feedback, '')
        self.assertIn('sanitized_ql_leak_from_seed_feedback', warn_seed)
        self.assertNotIn('MethodCall', clean_seed.seed_feedback)

        # Seed path / code leak in query_feedback must be stripped
        raw_query = AlignmentRouteDecision(
            verdict='REPAIR_QUERY',
            rationale='Query overfitted.',
            seed_feedback='should be cleared',
            query_feedback='Look at seed_buggy_src/A.java: ```java class A {}```',
        )
        clean_query, warn_query = sanitize_route_decision(
            raw_query,
            alignment={'seed_buggy': {'target_hit': True}, 'seed_fixed': {'target_hit': True}},
        )
        self.assertEqual(clean_query.seed_feedback, '')
        self.assertIn('sanitized_seed_leak_from_query_feedback', warn_query)
        self.assertNotIn('seed_buggy_src', clean_query.query_feedback)

    def test_router_agent_logs_decisions_and_parses_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            llm = FakeLLM([
                AIMessage(content='```json\n{"verdict":"REGEN_SEED","rationale":"Dropped HttpServletRequest","seed_feedback":"Restore implements HttpServletRequest on Request.","query_feedback":""}\n```')
            ])
            router = AlignmentRouterAgent(llm=llm, output_dir=tmp, spec={'vulnerability_summary': 'Test'})
            res = router.route(
                candidate=1,
                round_index=1,
                query_code='import java\nfrom Method m select m, "x"',
                alignment={'status': STATUS_ANCHOR_UNALIGNED_UNDETERMINED},
            )
            self.assertEqual(res['verdict'], 'REGEN_SEED')
            self.assertIn('HttpServletRequest', res['seed_feedback'])
            self.assertEqual(res['query_feedback'], '')
            lines = (Path(tmp) / 'variants' / 'router_decisions.jsonl').read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])['verdict'], 'REGEN_SEED')


class QueryGeneralizationPromptTests(unittest.TestCase):
    def test_generalization_requirements_injected_into_initial_and_semantic_repair(self):
        spec = {'vulnerability_summary': 'Test vuln', 'evidence': []}
        init_msgs = render(spec, '', '', '(none)', 'initial')
        rep_msgs = render(spec, 'import java', 'failed', '(none)', 'semantic_repair')
        self.assertIn('Dimension 1 — Naming & Local-Syntax Independence', init_msgs[0].content)
        self.assertIn('Dimension 2 — Interprocedural Propagation Awareness', init_msgs[0].content)
        self.assertIn(GENERALIZATION_REQUIREMENTS_BLOCK.strip()[:80], rep_msgs[0].content)


class GeneralizationStopPointTests(unittest.TestCase):
    def _make_compiler(self, root: Path, fail_attempts: set[int] | None = None):
        fail_attempts = fail_attempts or set()

        class Compiler:
            pack = root / 'ql'
            calls = 0

            def compile(self, path, attempt):
                self.calls += 1
                if self.calls in fail_attempts:
                    return {'returncode': 1, 'stderr': 'compile err', 'stdout': ''}
                return {'returncode': 0, 'stderr': '', 'stdout': ''}

            def analyze(self, *args):
                return {'runs': []}, {'returncode': 0}

        return Compiler()

    def test_stop_point_1_all_variants_passed_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-1', buggy_db_path='old', fixed_db_path='new',
            )

            class FakeGate:
                calls = 0

                def evaluate_candidate(self, **kwargs):
                    self.calls += 1
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {'dim1_context_syntax': {'passed': True}}},
                        'passed_variants': 2,
                        'total_applicable_variants': 2,
                        'all_variants_passed': True,
                        'request_semantic_repair': False,
                        'repair_feedback': '',
                    }

            gate = FakeGate()
            llm = FakeLLM([_make_query_response('c1')])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                self._make_compiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                Limits(),
                variant_gate=gate,
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'all_variants_passed')
            self.assertEqual(state['semantic_repairs'], 0)
            self.assertTrue((root / 'target_only_verified.ql').is_file())
            self.assertTrue((root / 'final.ql').is_file())
            self.assertIn('Hit-c1', (root / 'final.ql').read_text(encoding='utf-8'))

    def test_stop_point_2_early_stop_after_two_stagnant_rounds_restores_best_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-2', buggy_db_path='old', fixed_db_path='new',
            )
            # c1: orig PASS, variants 1/2 (best=c1, stagnant=0)
            # c2 (repair 1): orig PASS, variants 1/2 (no gain -> best=c1, stagnant=1)
            # c3 (repair 2): orig FAIL (regressed! -> best=c1, stagnant=2 -> STOP POINT 2!)
            orig_evals = iter([
                {'verified': True},
                {'verified': True},
                {'verified': False, 'fixed_target_status': 'disappeared', 'buggy': {'hit_function': False, 'num_results': 0}, 'fixed': {'num_results': 0}},
            ])

            class FakeGate:
                def evaluate_candidate(self, **kwargs):
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': 1,
                        'total_applicable_variants': 2,
                        'all_variants_passed': False,
                        'request_semantic_repair': True,
                        'repair_feedback': 'Fix Dim 2',
                    }

            llm = FakeLLM([_make_query_response('c1'), _make_query_response('c2'), _make_query_response('c3')])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                self._make_compiler(root),
                SimpleNamespace(evaluate=lambda *a: next(orig_evals), granularity='function'),
                Limits(),
                variant_gate=FakeGate(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'early_stop_stagnation')
            self.assertEqual(state['stagnant_rounds'], 2)
            self.assertEqual(state['semantic_repairs'], 2)
            # Final output must restore c1 (best_query), NOT c3!
            self.assertIn('Hit-c1', (root / 'final.ql').read_text(encoding='utf-8'))
            # Repair #2 (for c3) must have been prompted with c1 (best_query) as repair base
            self.assertIn('Hit-c1', llm.seen[2][1][1].content)

    def test_stop_point_3_max_5_repairs_with_best_vs_without_best(self):
        # Case A: monotonically improving up to repair 5 (0/6 -> 1/6 -> ... -> 5/6) hits Stop Point 3 with best_query
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-3A', buggy_db_path='old', fixed_db_path='new',
            )
            scores = iter([0, 1, 2, 3, 4, 5])

            class RisingGate:
                def evaluate_candidate(self, **kwargs):
                    s = next(scores)
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': s,
                        'total_applicable_variants': 6,
                        'all_variants_passed': False,
                        'request_semantic_repair': True,
                        'repair_feedback': f'Score {s}/6, keep improving',
                    }

            gen_limits = Limits(
                max_semantic_repairs=5,
                max_query_attempts=9,
                generalization_max_semantic_repairs=5,
                generalization_max_query_attempts=9,
            )
            llm = FakeLLM([_make_query_response(f'c{i}') for i in range(1, 7)])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                RetrievalContext(root, gen_limits),
                self._make_compiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                gen_limits,
                variant_gate=RisingGate(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'max_semantic_repairs_reached')
            self.assertEqual(state['semantic_repairs'], 5)
            self.assertEqual(state['best_query']['passed_variants'], 5)
            self.assertIn('Hit-c6', (root / 'final.ql').read_text(encoding='utf-8'))

        # Case B: 5 repairs NEVER pass original repo hard baseline -> budget_exhausted, no final.ql
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-3B', buggy_db_path='old', fixed_db_path='new',
            )
            fail_eval = {
                'verified': False, 'fixed_target_status': 'disappeared',
                'buggy': {'hit_function': False, 'num_results': 0},
                'fixed': {'num_results': 0},
            }

            class UnusedGate:
                def evaluate_candidate(self, **kwargs):
                    raise AssertionError('Gate must not run if original repo failed')

            gen_limits = Limits(
                max_semantic_repairs=5,
                max_query_attempts=9,
                generalization_max_semantic_repairs=5,
                generalization_max_query_attempts=9,
            )
            llm = FakeLLM([_make_query_response(f'f{i}') for i in range(1, 7)])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                RetrievalContext(root, gen_limits),
                self._make_compiler(root),
                SimpleNamespace(evaluate=lambda *a: fail_eval, granularity='function'),
                gen_limits,
                variant_gate=UnusedGate(),
            )
            self.assertEqual(state['final_status'], 'budget_exhausted')
            self.assertEqual(state['stop_reason'], 'budget_exhausted')
            self.assertEqual(state['semantic_repairs'], 5)
            self.assertFalse((root / 'final.ql').exists())

    def test_compile_exhaustion_preserves_existing_best_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-4', buggy_db_path='old', fixed_db_path='new',
            )

            class PartialGate:
                def evaluate_candidate(self, **kwargs):
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': 1,
                        'total_applicable_variants': 2,
                        'all_variants_passed': False,
                        'request_semantic_repair': True,
                        'repair_feedback': 'Fix Dim 2',
                    }

            # Attempt 1 compiles & gets 1/2 (best_query=c1); attempts 2,3,4,5 fail compile -> exhaust compile_repairs
            llm = FakeLLM([_make_query_response(f'c{i}') for i in range(1, 6)])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                self._make_compiler(root, fail_attempts={2, 3, 4, 5}),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                Limits(),
                variant_gate=PartialGate(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'compile_budget_exhausted_fallback')
            self.assertIn('Hit-c1', (root / 'final.ql').read_text(encoding='utf-8'))

    def test_independent_stage1_and_stage2_budgets_and_llm_phases(self):
        # Stage 1 uses ALL 3 compile repairs + 1 semantic repair (5 candidates) to produce Q0.
        # Stage 2 must STILL have its own fresh compile (3) and semantic (4) budgets and use
        # the separate 'query_generalization' LLM phase!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-2STAGE', buggy_db_path='old', fixed_db_path='new',
            )
            # Attempts 1,2,3 fail compile in Stage 1; attempt 4 compiles but fails orig repo;
            # attempt 5 compiles & passes orig repo (Q0!) -> transitions to Stage 2!
            # Stage 2: attempt 6 fails compile (uses Stage 2 compile_repair #1),
            # attempt 7 compiles & passes all variants!
            orig_evals = iter([
                {'verified': False, 'fixed_target_status': 'disappeared', 'buggy': {'hit_function': False, 'num_results': 0}, 'fixed': {'num_results': 0}},
                {'verified': True},
                {'verified': True},
            ])
            gate_scores = iter([(2, False), (5, True)])

            class TwoStageGate:
                def evaluate_candidate(self, **kwargs):
                    score, done = next(gate_scores)
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': score,
                        'total_applicable_variants': 5,
                        'all_variants_passed': done,
                        'request_semantic_repair': not done,
                        'repair_feedback': '' if done else 'Generalize sink.',
                    }

            llm = FakeLLM([_make_query_response(f'c{i}') for i in range(1, 8)])
            limits = Limits()
            self.assertEqual(
                (limits.max_compile_repairs, limits.max_semantic_repairs, limits.max_query_attempts, limits.max_query_model_calls),
                (3, 3, 7, 100),
            )
            self.assertEqual(
                (limits.generalization_max_compile_repairs, limits.generalization_max_semantic_repairs, limits.generalization_max_query_attempts, limits.generalization_max_query_model_calls),
                (3, 4, 7, 100),
            )
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                RetrievalContext(root, limits),
                self._make_compiler(root, fail_attempts={1, 2, 3, 6}),
                SimpleNamespace(evaluate=lambda *a: next(orig_evals), granularity='function'),
                limits,
                variant_gate=TwoStageGate(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'all_variants_passed')
            self.assertEqual(state['q0_candidate'], 5)
            self.assertEqual(state['candidate_count'], 7)
            self.assertEqual(state['gen_attempts'], 2)
            self.assertEqual(state['gen_semantic_repairs'], 1)
            self.assertEqual(state['gen_compile_repairs'], 1)
            self.assertIn('Hit-c5', (root / 'target_only_verified.ql').read_text(encoding='utf-8'))
            self.assertIn('Hit-c7', (root / 'final.ql').read_text(encoding='utf-8'))
            phases = [entry[0] for entry in llm.seen]
            self.assertEqual(phases[:5], ['query'] * 5)
            self.assertEqual(phases[5:], ['query_generalization'] * 2)

    def test_gate_router_regen_seed_then_locks_seed_and_variant_suite_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            counters = {'seed_build': 0, 'seed_regen': 0, 'router': 0, 'suite_build': 0, 'suite_eval': 0}

            def _make_fake_db_dir(name: str) -> str:
                d = root / 'variants' / name
                (d / 'db-java').mkdir(parents=True, exist_ok=True)
                (d / 'codeql-database.yml').write_text(
                    'primaryLanguage: java\nfinalised: true\nsourceLocationPrefix: ' + str(root) + '\n',
                    encoding='utf-8',
                )
                return str(d)

            b_db = _make_fake_db_dir('seed_buggy_db')
            f_db = _make_fake_db_dir('seed_fixed_db')
            b_src = root / 'seed_buggy_src'
            f_src = root / 'seed_fixed_src'
            b_src.mkdir(parents=True, exist_ok=True)
            f_src.mkdir(parents=True, exist_ok=True)
            (b_src / 'A.java').write_text('class A { void f() {} }', encoding='utf-8')
            (f_src / 'A.java').write_text('class A { void f() { int x = 1; } }', encoding='utf-8')

            bundle = SeedBundle(
                seed_buggy_db=b_db, seed_fixed_db=f_db,
                seed_buggy_src=str(b_src), seed_fixed_src=str(f_src),
                buggy_db_meta={'valid': True}, fixed_db_meta={'valid': True},
                seed_version='sha-fixed-version', seed_version_basis='seed_src_sha256',
            )

            def seed_builder():
                counters['seed_build'] += 1
                return bundle, []

            def seed_regenerator(**kwargs):
                counters['seed_regen'] += 1
                return bundle, []

            def router(**kwargs):
                counters['router'] += 1
                return {'verdict': 'REGEN_SEED', 'rationale': 'Missing supertype', 'seed_feedback': 'Restore supertype'}

            def suite_builder(seed_lock):
                counters['suite_build'] += 1
                return {'active_dimensions': ['dim1_context_syntax'], 'dimensions': {}}

            def suite_evaluator(**kwargs):
                counters['suite_eval'] += 1
                return {
                    'passed_variants': 1 if counters['suite_eval'] == 1 else 2,
                    'total_applicable_variants': 2,
                    'all_variants_passed': counters['suite_eval'] >= 2,
                    'request_semantic_repair': counters['suite_eval'] < 2,
                    'feedback': 'Improve Dim 2' if counters['suite_eval'] == 1 else '',
                    'dimensions': {},
                }

            gate = VariantGenerationGate(
                output_dir=root,
                codeql=None,
                evaluator=SimpleNamespace(granularity='function', targets=[], files=set()),
                limits=Limits(),
                seed_builder=seed_builder,
                seed_regenerator=seed_regenerator,
                alignment_router=router,
                variant_suite_builder=suite_builder,
                variant_suite_evaluator=suite_evaluator,
            )

            # Mock verifier: first verify unaligned, second (after regen) aligned, third (c2 on locked seed) aligned
            from autoql.variant_gen.seed_inputs import compute_seed_version
            real_ver = compute_seed_version(b_db, f_db, seed_buggy_src=b_src, seed_fixed_src=f_src)['seed_version']
            verify_calls = iter([
                {'status': STATUS_ANCHOR_UNALIGNED_UNDETERMINED, 'anchor_aligned': False, 'seed_buggy': {'target_hit': False, 'total_alerts': 0}, 'seed_fixed': {'target_hit': False, 'total_alerts': 0}, 'seed_version': real_ver},
                {'status': STATUS_ANCHOR_ALIGNED, 'anchor_aligned': True, 'seed_version': real_ver, 'seed_version_basis': 'seed_src_sha256', 'seed_buggy_db': b_db, 'seed_fixed_db': f_db, 'seed_buggy_src': str(b_src), 'seed_fixed_src': str(f_src), 'query_sha256': 'q1', 'target_mapping': {}},
                {'status': STATUS_ANCHOR_ALIGNED, 'anchor_aligned': True, 'seed_version': real_ver, 'seed_version_basis': 'seed_src_sha256', 'seed_buggy_db': b_db, 'seed_fixed_db': f_db, 'seed_buggy_src': str(b_src), 'seed_fixed_src': str(f_src), 'query_sha256': 'q2', 'target_mapping': {}},
            ])
            gate.verifier.verify = lambda **kw: next(verify_calls)

            qpath = root / 'q.ql'
            qpath.write_text('import java\nfrom Method m select m, "x"', encoding='utf-8')

            out1 = gate.evaluate_candidate(
                candidate=1, query_path=qpath, query_code='q1', original_evaluation={'verified': True}
            )
            self.assertTrue(out1['anchor_aligned'])
            self.assertEqual(counters['router'], 1)
            self.assertEqual(counters['seed_regen'], 1)
            self.assertEqual(counters['suite_build'], 1)
            self.assertEqual(counters['suite_eval'], 1)
            self.assertTrue(out1['request_semantic_repair'])

            # Second candidate must REUSE locked seed & locked variant suite without rebuilding either!
            out2 = gate.evaluate_candidate(
                candidate=2, query_path=qpath, query_code='q2',
                original_evaluation={'verified': True},
                current_lock=out1['seed_lock'],
                current_suite_lock=out1['variant_suite_lock'],
            )
            self.assertTrue(out2['anchor_aligned'])
            self.assertEqual(counters['suite_build'], 1)  # NEVER rebuilt!
            self.assertEqual(counters['seed_regen'], 1)   # NEVER regenerated!
            self.assertEqual(counters['suite_eval'], 2)
            self.assertTrue(out2['all_variants_passed'])
            self.assertFalse(out2['request_semantic_repair'])

    def test_wall_budget_exhausted_falls_back_to_best_query(self):
        from autoql.runtime import BudgetExceeded

        class TimeoutOnSecondLLM:
            def __init__(self):
                self.deadline = time.time() + 600
                self.n = 0

            def call(self, phase, messages, tools=None):
                self.n += 1
                if self.n == 1:
                    return _make_query_response('c1')
                raise BudgetExceeded('Task wall-clock budget exhausted during LLM request')

        class FakeGate:
            def evaluate_candidate(self, **kwargs):
                return {
                    'status': STATUS_ANCHOR_ALIGNED,
                    'anchor_aligned': True,
                    'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                    'seed_lock': {'locked': True, 'seed_version': 'v1'},
                    'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                    'variant_generation': {'entered': True},
                    'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                    'passed_variants': 1,
                    'total_applicable_variants': 2,
                    'all_variants_passed': False,
                    'request_semantic_repair': True,
                    'repair_feedback': 'Fix Dim 2',
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-WALL', buggy_db_path='old', fixed_db_path='new',
            )
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                TimeoutOnSecondLLM(),
                RetrievalContext(root, Limits()),
                self._make_compiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                Limits(max_semantic_repairs=5, max_query_attempts=9),
                variant_gate=FakeGate(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'wall_budget_exhausted_fallback')
            self.assertIn('Hit-c1', (root / 'final.ql').read_text(encoding='utf-8'))
            self.assertTrue((root / 'generalization_summary.json').is_file())


if __name__ == '__main__':
    unittest.main()
