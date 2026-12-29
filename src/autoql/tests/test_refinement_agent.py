"""Unit tests for independent Stage 3 RefinementAgent and KV-Cache-preserving tool loop."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

from langchain_core.messages import AIMessage

from autoql.query_agent.graph import run_query
from autoql.query_agent.tools import RetrievalContext
from autoql.refinement_agent import (
    render_refinement,
    run_refinement,
    summarize_rejected_attempt,
)
from autoql.runtime import Limits
from autoql.variant_gen.schemas import STATUS_ANCHOR_ALIGNED


def _ql(body_extra: str = '', tag: str = 'base') -> str:
    return (
        f'/**\n * @name Test-{tag}\n * @description Test {tag}.\n'
        f' * @kind problem\n * @problem.severity warning\n * @id autoql/test-{tag}\n */\n'
        'import java\n'
        f'{body_extra}\n'
        f'from Method m where m.fromSource() select m, "Hit-{tag}"\n'
    )


def _msg_ql(body_extra: str = '', tag: str = 'base') -> AIMessage:
    return AIMessage(content=f'```query\n{_ql(body_extra, tag)}```')


class RecordingLLM:
    def __init__(self, responses):
        self.deadline = time.time() + 120
        self.responses = iter(responses)
        self.calls = 0
        self.seen = []
        self.seen_tools = []
        self.seen_phases = []

    def call(self, messages, tools, phase):
        self.calls += 1
        self.seen.append(messages)
        self.seen_tools.append([t.name for t in tools])
        self.seen_phases.append(phase)
        return next(self.responses)


class StubCompiler:
    def __init__(self, root: Path, fail_attempts: set[int] | None = None):
        self.pack = root / 'ql'
        self.fail_attempts = fail_attempts or set()
        self.calls = 0

    def compile(self, path, attempt):
        self.calls += 1
        if self.calls in self.fail_attempts:
            return {'returncode': 1, 'stderr': 'compile err', 'stdout': ''}
        return {'returncode': 0, 'stderr': '', 'stdout': ''}

    def analyze(self, *args):
        return {'runs': []}, {'returncode': 0}


class RefinementPromptAndMemoryTests(unittest.TestCase):
    def test_refinement_prompt_is_lean_and_omits_raw_evidence_unless_regressed(self):
        spec = {
            'vulnerability_summary': 'Reflected callback reaches HTTP response without allow-list.',
            'evidence': [{
                'id': 'E1', 'revision': 'buggy', 'file': 'AgentServlet.java',
                'start_line': 10, 'end_line': 11,
                'code': 'String cb = req.getParameter("callback");\nout.write(cb);\n',
            }],
        }
        msgs = render_refinement(
            spec, _ql(tag='q0'), '- [B2 | FAIL (FN)] inverted guard', '(none)',
            'semantic_repair', include_full_evidence=False,
        )
        self.assertIn('Stage 3 RefinementAgent', msgs[0].content)
        self.assertIn('Prefer surgical `edit_query` patches', msgs[0].content)
        self.assertIn('Dimension 1 — Naming & Local-Syntax Independence', msgs[0].content)
        self.assertIn('REFINEMENT PHASE:\nrefinement_repair', msgs[1].content)
        self.assertIn('Reflected callback reaches HTTP response', msgs[1].content)
        self.assertIn('Hit-q0', msgs[1].content)
        # Raw original-repo source snippets are omitted on normal variant refinement
        self.assertNotIn('ORIGINAL REPOSITORY EVIDENCE', msgs[1].content)
        self.assertNotIn('req.getParameter', msgs[1].content)

        # When original repo regressed, include_full_evidence=True restores original evidence
        reg_msgs = render_refinement(
            spec, _ql(tag='q0'), 'Original repo failed', '(none)',
            'semantic_repair', include_full_evidence=True,
        )
        self.assertIn('ORIGINAL REPOSITORY EVIDENCE', reg_msgs[1].content)
        self.assertIn('req.getParameter', reg_msgs[1].content)

    def test_summarize_rejected_attempt_captures_diff_predicates_and_failed_strategies(self):
        base = _ql('private predicate isSource(Expr e) { e.fromSource() }', tag='c2')
        rej = _ql(
            'private predicate isSource(Expr e) { e.fromSource() }\n'
            'private predicate customGuard(Expr e) { e.fromSource() }',
            tag='c3',
        )
        fb = (
            'GENERALIZATION VARIANT EVALUATION (6/8 passed).\n'
            '- [B2 | FAIL (FN) | Unbound Guard] broken branch.\n'
            '- [B3 | FAIL (FP) | Over-specialized Fix] regex helper.\n'
        )
        summary = summarize_rejected_attempt(
            candidate=3,
            base_candidate=2,
            base_code=base,
            rejected_code=rej,
            outcome='stagnated_variants',
            reason='Score remained 6/8.',
            passed_variants=6,
            total_applicable_variants=8,
            passed_tn_variants=2,
            total_tn_variants=3,
            feedback=fb,
        )
        self.assertEqual(summary['candidate'], 3)
        self.assertEqual(summary['base_candidate'], 2)
        self.assertIn('predicate customGuard', summary['added_symbols'])
        self.assertEqual(summary['failed_strategies'], ['B2', 'B3'])
        self.assertGreater(summary['lines_added'], 0)


class RefinementAgentLoopTests(unittest.TestCase):
    def test_rollback_injects_rejected_attempt_memory_and_never_sends_identical_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-MEM', buggy_db_path='old', fixed_db_path='new',
            )
            fb_b2_b3 = (
                'GENERALIZATION VARIANT EVALUATION (6/8 passed: TP 4/5, TN 2/3).\n'
                '- [B2 | FAIL (FN) | Unbound Guard] inverted guard.\n'
                '- [B3 | FAIL (FP) | Over-specialized Fix] regex helper.\n'
            )
            # c1 (Q0): 5/8 -> c2: 6/8 (best!) -> c3: 6/8 (stagnant=1, rollback to c2!)
            # -> c4: 8/8 (all passed!)
            outcomes = iter([
                (5, 8, 2, 3, False, '- [S1 | FAIL (FN)] missing header.\n' + fb_b2_b3),
                (6, 8, 2, 3, False, fb_b2_b3),
                (6, 8, 2, 3, False, fb_b2_b3),
                (8, 8, 3, 3, True, ''),
            ])

            class Gate:
                def evaluate_candidate(self, **kwargs):
                    pv, tv, ptn, ttn, done, fb = next(outcomes)
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': pv,
                        'total_applicable_variants': tv,
                        'passed_tn_variants': ptn,
                        'total_tn_variants': ttn,
                        'all_variants_passed': done,
                        'request_semantic_repair': not done,
                        'repair_feedback': fb,
                    }

            llm = RecordingLLM([
                _msg_ql('', tag='c1'),
                _msg_ql('private predicate headerSrc(Expr e) { e.fromSource() }', tag='c2'),
                _msg_ql(
                    'private predicate headerSrc(Expr e) { e.fromSource() }\n'
                    'private predicate brokenGuardAttempt(Expr e) { e.fromSource() }',
                    tag='c3',
                ),
                _msg_ql(
                    'private predicate headerSrc(Expr e) { e.fromSource() }\n'
                    'private predicate cleanBarrierGuard(Expr e) { e.fromSource() }',
                    tag='c4',
                ),
            ])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test XSS', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                StubCompiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                Limits(),
                variant_gate=Gate(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'all_variants_passed')
            self.assertEqual(state['rejected_attempts'], [])  # cleared upon new best c4!
            self.assertEqual(llm.seen_phases, ['query', 'query_generalization', 'query_generalization', 'query_generalization'])

            # Stage 1 has get_evidence_ast; normal Stage 3 variant attempts do NOT!
            self.assertIn('get_evidence_ast', llm.seen_tools[0])
            self.assertNotIn('get_evidence_ast', llm.seen_tools[1])
            self.assertNotIn('get_evidence_ast', llm.seen_tools[2])
            self.assertNotIn('get_evidence_ast', llm.seen_tools[3])

            # Crucially: Attempt 4 prompt (llm.seen[3]) MUST NOT be identical to Attempt 3 (llm.seen[2])!
            prompt_att3 = llm.seen[2][1].content
            prompt_att4 = llm.seen[3][1].content
            self.assertNotEqual(prompt_att3, prompt_att4)
            self.assertIn('Hit-c2', prompt_att4)  # rolled back to best c2
            self.assertIn('PREVIOUS REJECTED ATTEMPT(S)', prompt_att4)
            self.assertIn('Candidate 3 (edited from candidate 2): stagnated_variants', prompt_att4)
            self.assertIn('still_failed=B2,B3', prompt_att4)
            self.assertIn('predicate brokenGuardAttempt', prompt_att4)

    def test_rollback_on_regressed_score_keeps_feedback_aligned_with_best_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-REGRESS-SCORE', buggy_db_path='old', fixed_db_path='new',
            )
            fb_best = '- [B2 | FAIL (FN)] inverted guard.\n'
            fb_worse = '- [S1 | FAIL (FN)] missing header.\n- [B2 | FAIL (FN)] inverted guard.\n'
            outcomes = iter([
                (7, 8, 3, 3, False, fb_best),
                (5, 8, 2, 3, False, fb_worse),  # regressed score -> roll back to c1!
                (8, 8, 3, 3, True, ''),
            ])

            class Gate:
                def evaluate_candidate(self, **kwargs):
                    pv, tv, ptn, ttn, done, fb = next(outcomes)
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': pv,
                        'total_applicable_variants': tv,
                        'passed_tn_variants': ptn,
                        'total_tn_variants': ttn,
                        'all_variants_passed': done,
                        'request_semantic_repair': not done,
                        'repair_feedback': fb,
                    }

            llm = RecordingLLM([_msg_ql('', tag='c1'), _msg_ql('', tag='c2'), _msg_ql('', tag='c3')])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                StubCompiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                Limits(),
                variant_gate=Gate(),
            )
            self.assertEqual(state['stop_reason'], 'all_variants_passed')
            att3_prompt = llm.seen[2][1].content
            # GENERALIZATION FEEDBACK matches best c1 (only B2), NOT regressed c2's S1!
            gen_fb_section = att3_prompt.split('GENERALIZATION FEEDBACK:\n', 1)[1].split('PREVIOUS REJECTED', 1)[0]
            self.assertIn('[B2 | FAIL (FN)]', gen_fb_section)
            self.assertNotIn('[S1 | FAIL (FN)]', gen_fb_section)
            # While PREVIOUS REJECTED ATTEMPT(S) records c2's regression on S1,B2
            self.assertIn('still_failed=S1,B2', att3_prompt)

    def test_stage3_fixed_tools_kv_cache_soft_refusal_and_edit_query_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-S3-CACHE', buggy_db_path='old', fixed_db_path='new',
            )
            q0_code = _ql('private predicate helper(Expr e) { e.fromSource() }', tag='q0')
            q0_path = root / 'ql' / 'candidate-1.ql'
            q0_path.parent.mkdir(parents=True, exist_ok=True)
            q0_path.write_text(q0_code, encoding='utf-8')

            search_calls = []
            limits = Limits(refinement_model_calls_per_attempt=4)  # reserve=2, close_at=2
            retrieval = RetrievalContext(root, limits)
            retrieval.search = lambda q: (search_calls.append(q) or '### Search: ok\nguard docs')

            gate_calls = {'n': 0}

            class Gate:
                def evaluate_candidate(self, **kwargs):
                    gate_calls['n'] += 1
                    passed = gate_calls['n'] >= 2
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': 8 if passed else 6,
                        'total_applicable_variants': 8,
                        'passed_tn_variants': 3 if passed else 2,
                        'total_tn_variants': 3,
                        'all_variants_passed': passed,
                        'request_semantic_repair': not passed,
                        'repair_feedback': '' if passed else '- [B2 | FAIL (FN)] broken guard.\n',
                    }

            llm = RecordingLLM([
                # Turn 0 (calls->1): 1 retrieval turn left -> countdown watermark!
                AIMessage(content='', tool_calls=[{'id': 's1', 'name': 'search_docs', 'args': {'queries': ['BarrierGuard']}}]),
                # Turn 1 (calls->2): last open retrieval turn
                AIMessage(content='', tool_calls=[{'id': 's2', 'name': 'search_docs', 'args': {'queries': ['Guard controls']}}]),
                # Turn 2 (calls=2 >= close_at=2): search_docs MUST be soft-refused without touching backend!
                AIMessage(content='', tool_calls=[{'id': 's3', 'name': 'search_docs', 'args': {'queries': ['blocked']}}]),
                # Turn 3 (final turn): surgical edit_query -> auto-extracted!
                AIMessage(content='', tool_calls=[{
                    'id': 'e1', 'name': 'edit_query',
                    'args': {'old_string': 'Hit-q0', 'new_string': 'Hit-qstar'},
                }]),
            ])

            initial = {
                'candidate_count': 1,
                'attempt': 1,
                'q0_candidate': 1,
                'workflow_stage': 'generalization',
                'resume_from_q0_mode': True,
                'query_code': q0_code,
                'query_path': str(q0_path),
                'target_only_verified_path': str(root / 'target_only_verified.ql'),
                'route': 'compile',
            }
            state = run_refinement(
                task,
                {'vulnerability_summary': 'Test', 'evidence': []},
                llm,
                retrieval,
                StubCompiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                limits,
                variant_gate=Gate(),
                initial=initial,
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'all_variants_passed')
            self.assertIn('Hit-qstar', (root / 'final.ql').read_text(encoding='utf-8'))
            # KV-Cache invariant: identical tool list across all 4 Stage 3 turns, and no get_evidence_ast
            self.assertEqual(len(llm.seen_tools), 4)
            self.assertTrue(all(t == llm.seen_tools[0] for t in llm.seen_tools))
            self.assertNotIn('get_evidence_ast', llm.seen_tools[0])
            self.assertIn('search_docs', llm.seen_tools[2])
            # Only 2 retrieval calls hit backend; Turn 2 was soft-refused
            self.assertEqual(len(search_calls), 2)
            self.assertIn('1 retrieval turn(s) remaining', llm.seen[1][-1].content)
            self.assertTrue(any('Tool `search_docs` was not executed' in str(m.content) for m in llm.seen[3]))

    def test_stage3_enables_ast_tool_and_evidence_only_after_original_repo_regression(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-ORIG-REG', buggy_db_path='old', fixed_db_path='new',
            )
            spec = {
                'vulnerability_summary': 'Test vuln',
                'evidence': [{
                    'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                    'start_line': 1, 'end_line': 1, 'code': 'sink(x);\n',
                }],
            }
            orig_evals = iter([
                {'verified': True},   # c1 (Q0) passes orig
                {'verified': False, 'fixed_target_status': 'disappeared', 'buggy': {'hit_function': False, 'num_results': 0}, 'fixed': {'num_results': 0}},  # c2 regresses orig!
                {'verified': True},   # c3 recovers orig & passes all variants
            ])
            gate_calls = {'n': 0}

            class Gate:
                def evaluate_candidate(self, **kwargs):
                    gate_calls['n'] += 1
                    done = gate_calls['n'] >= 2
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': 8 if done else 6,
                        'total_applicable_variants': 8,
                        'passed_tn_variants': 3 if done else 2,
                        'total_tn_variants': 3,
                        'all_variants_passed': done,
                        'request_semantic_repair': not done,
                        'repair_feedback': '' if done else '- [B2 | FAIL (FN)] guard.\n',
                    }

            llm = RecordingLLM([_msg_ql('', tag='c1'), _msg_ql('', tag='c2'), _msg_ql('', tag='c3')])
            state = run_query(
                task, spec, llm, RetrievalContext(root, Limits()),
                StubCompiler(root),
                SimpleNamespace(evaluate=lambda *a: next(orig_evals), granularity='function'),
                Limits(), variant_gate=Gate(),
            )
            self.assertEqual(state['stop_reason'], 'all_variants_passed')
            # Attempt 2 (normal Stage 3 variant repair): no AST tool, no raw evidence
            self.assertNotIn('get_evidence_ast', llm.seen_tools[1])
            self.assertNotIn('ORIGINAL REPOSITORY EVIDENCE', llm.seen[1][1].content)
            # Attempt 3 (after c2 regressed on original repo): AST tool + original evidence enabled + rejected memory!
            self.assertIn('get_evidence_ast', llm.seen_tools[2])
            self.assertIn('ORIGINAL REPOSITORY EVIDENCE', llm.seen[2][1].content)
            self.assertIn('orig_repo_regressed', llm.seen[2][1].content)

    def test_stage1_and_stage3_budget_defaults_aligned(self):
        lim = Limits()
        self.assertEqual(lim.query_model_calls_per_attempt, 14)
        self.assertEqual(lim.refinement_model_calls_per_attempt, 14)
        self.assertEqual(lim.max_query_attempts, 7)
        self.assertEqual(lim.max_compile_repairs, 3)
        self.assertEqual(lim.max_semantic_repairs, 3)
        self.assertEqual(lim.generalization_max_query_attempts, 7)
        self.assertEqual(lim.generalization_max_compile_repairs, 3)
        self.assertEqual(lim.generalization_max_semantic_repairs, 4)
        self.assertEqual(lim.variant_max_active_strategies, 0)
        self.assertEqual(lim.task_wall_timeout_seconds, 0)
        self.assertEqual(lim.generalization_task_wall_timeout_seconds, 0)

    def test_stage2_budget_exceeded_on_first_q0_entry_falls_back_cleanly_to_q0(self):
        from autoql.runtime import BudgetExceeded

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-S2-FALLBACK', buggy_db_path='old', fixed_db_path='new',
            )

            class ExplodingGate:
                def evaluate_candidate(self, **kwargs):
                    raise BudgetExceeded('seed model-call limit')

            llm = RecordingLLM([_msg_ql('', tag='q0_safe')])
            state = run_query(
                task,
                {'vulnerability_summary': 'Test vuln', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                StubCompiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                Limits(),
                variant_gate=ExplodingGate(),
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'wall_budget_exhausted_fallback')
            self.assertTrue((root / 'target_only_verified.ql').is_file())
            self.assertTrue((root / 'final.ql').is_file())
            self.assertIn('Hit-q0_safe', (root / 'final.ql').read_text(encoding='utf-8'))
            self.assertTrue((state.get('evaluation') or {}).get('verified'))

    def test_stage3_analyze_metadata_error_routes_to_compile_repair(self):
        from autoql.query_agent.codeql import QueryMetadataAnalysisError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-TEST-S3-META', buggy_db_path='old', fixed_db_path='new',
            )

            class MetadataErrorCompiler(StubCompiler):
                def __init__(self, r):
                    super().__init__(r)
                    self.analyze_calls = 0
                def analyze(self, *args):
                    self.analyze_calls += 1
                    if self.analyze_calls == 1:
                        raise QueryMetadataAnalysisError(
                            'CodeQL query metadata/result-pattern error: [INVALID_RESULT_PATTERNS]'
                        )
                    return {'runs': []}, {'returncode': 0}

            class PassingGate:
                def evaluate_candidate(self, **kwargs):
                    return {
                        'status': STATUS_ANCHOR_ALIGNED,
                        'anchor_aligned': True,
                        'seed_alignment': {'status': STATUS_ANCHOR_ALIGNED, 'anchor_aligned': True},
                        'seed_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_suite_lock': {'locked': True, 'seed_version': 'v1'},
                        'variant_generation': {'entered': True, 'status': 'completed'},
                        'four_dim_evaluation': {'status': 'evaluated', 'dimensions': {}},
                        'passed_variants': 4,
                        'total_applicable_variants': 4,
                        'passed_tn_variants': 1,
                        'total_tn_variants': 1,
                        'all_variants_passed': True,
                        'request_semantic_repair': False,
                        'repair_feedback': '',
                    }

            seed_state = {
                'candidate_count': 1,
                'q0_candidate': 1,
                'query_code': _ql(tag='q0'),
                'query_path': str(root / 'ql' / 'candidate-1.ql'),
                'last_compilable_query': _ql(tag='q0'),
                'evaluation': {'verified': True, 'buggy': {'num_results': 1}, 'fixed': {'num_results': 0}},
                'baseline_orig_non_target_alerts': 0,
                'best_query': {
                    'candidate': 1,
                    'query_code': _ql(tag='q0'),
                    'query_path': str(root / 'ql' / 'candidate-1.ql'),
                    'anchor_aligned': True,
                    'passed_variants': 2,
                    'total_applicable_variants': 4,
                    'passed_tn_variants': 1,
                    'total_tn_variants': 1,
                    'orig_non_target_alerts': 0,
                },
                'seed_lock': {'locked': True, 'seed_version': 'v1'},
                'variant_suite_lock': {'locked': True},
                'generation_phase': 'semantic_repair',
                'feedback': 'GENERALIZATION VARIANT EVALUATION (2/4 passed).',
                'history': ['Candidate 1: Q0'],
                'route': 'prep',
            }
            llm = RecordingLLM([_msg_ql(tag='bad_meta'), _msg_ql(tag='fixed_meta')])
            state = run_refinement(
                task,
                {'vulnerability_summary': 'Test vuln', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                MetadataErrorCompiler(root),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}, granularity='function'),
                Limits(),
                PassingGate(),
                seed_state,
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertEqual(state['stop_reason'], 'all_variants_passed')
            self.assertEqual(state['gen_compile_repairs'], 1)
            self.assertIn('INVALID_RESULT_PATTERNS', llm.seen[1][1].content)


if __name__ == '__main__':
    unittest.main()
