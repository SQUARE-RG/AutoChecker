import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace


class BatchRunnerTests(unittest.TestCase):
    def test_child_command_passes_full_run_mode(self):
        script = Path(__file__).resolve().parents[3] / 'autoql_scripts' / 'run_autoql_batch.py'
        namespace = runpy.run_path(str(script))
        args = SimpleNamespace(
            python=Path('/usr/bin/python3'), run_mode='full', root=Path('/repo'),
            dataset=None, limits=None, enable_seed_gate=False,
            enable_generalization=True, variant_mode='v2', variant_dimensions=None)
        command = namespace['child_command'](args, 'CVE-2025-27531', Path('/batch/run'))
        self.assertEqual(command[command.index('--run-mode') + 1], 'full')
        self.assertIn('--enable-generalization', command)
        self.assertEqual(command[command.index('--variant-mode') + 1], 'v2')

    def test_variant_gate_records_disjoint_stage2_and_stage3_timing_spans(self):
        from autoql.timing import CURRENT, TimingRecorder
        from autoql.variant_gen.schemas import STATUS_ANCHOR_ALIGNED, SeedBundle
        from autoql.variant_gen.seed_inputs import compute_seed_version
        from autoql.variant_gen.variant_gate import VariantGenerationGate

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s_bug = root / 'seed_buggy_db'
            s_fix = root / 'seed_fixed_db'
            for d in (s_bug, s_fix):
                (d / 'db-java').mkdir(parents=True)
                (d / 'codeql-database.yml').write_text(
                    'primaryLanguage: java\nfinalised: true\nsourceLocationPrefix: /src\n',
                    encoding='utf-8',
                )
            ql = root / 'q.ql'
            ql.write_text('import java\nselect 1\n', encoding='utf-8')
            ver_info = compute_seed_version(s_bug, s_fix)

            bundle = SeedBundle(
                seed_buggy_db=str(s_bug),
                seed_fixed_db=str(s_fix),
                buggy_db_meta={'ready': True},
                fixed_db_meta={'ready': True},
                build_status='ok',
                seed_version=ver_info['seed_version'],
                seed_version_basis=ver_info.get('basis', 'test'),
            )
            gate = VariantGenerationGate(
                output_dir=root,
                codeql=None,
                evaluator=None,
                seed_builder=lambda: (bundle, []),
                variant_suite_builder=lambda lock: {'suite_id': 'v2'},
                variant_suite_evaluator=lambda **kw: {
                    'passed_variants': 4, 'total_applicable_variants': 4,
                    'passed_tn_variants': 2, 'total_tn_variants': 2,
                    'all_variants_passed': True, 'request_semantic_repair': False,
                },
            )
            gate.verifier.verify = lambda **kw: {
                'status': STATUS_ANCHOR_ALIGNED,
                'anchor_aligned': True,
                'original_verified': True,
                'seed_executed': True,
                'seed_version': ver_info['seed_version'],
                'seed_version_basis': ver_info.get('basis', 'test'),
                'seed_buggy_db': str(s_bug),
                'seed_fixed_db': str(s_fix),
                'query_sha256': 'abc',
                'target_mapping': {},
            }

            recorder = TimingRecorder()
            recorder.attach(root)
            tok = CURRENT.set(recorder)
            try:
                with recorder.span('refinement', 'stage'):
                    # First call: Case 2 (seed_build + seed_align_check + variant_build + variant_eval)
                    out1 = gate.evaluate_candidate(
                        candidate=1, query_path=ql, query_code='import java\nselect 1\n',
                        original_evaluation={'verified': True},
                    )
                    # Second call: Case 1 (locked seed -> stage3.seed_eval + stage3.variant_eval)
                    gate.evaluate_candidate(
                        candidate=2, query_path=ql, query_code='import java\nselect 1\n',
                        original_evaluation={'verified': True},
                        current_lock=out1['seed_lock'],
                        current_suite_lock=out1['variant_suite_lock'],
                    )
            finally:
                CURRENT.reset(tok)

            summary = json.loads((root / 'timing_summary.json').read_text(encoding='utf-8'))
            bd = summary['breakdown']
            self.assertEqual(bd['stage2.seed_build']['calls'], 1)
            self.assertEqual(bd['stage2.seed_align_check']['calls'], 1)
            self.assertEqual(bd['stage2.variant_build']['calls'], 1)
            self.assertEqual(bd['stage3.seed_eval']['calls'], 1)
            self.assertEqual(bd['stage3.variant_eval']['calls'], 2)

    def test_aggregate_rq3_normalizes_autoql_and_qlcoder_consistently(self):
        script = Path(__file__).resolve().parents[3] / 'autoql_scripts' / 'aggregate_rq3.py'
        mod = runpy.run_path(str(script))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Synthetic full AutoQL run with explicit stage2.* spans
            aq_run = root / 'aq_run'
            aq_run.mkdir()
            (aq_run / 'manifest.json').write_text(json.dumps({
                'cve_id': 'CVE-2022-25842', 'cwe_id': 'CWE-022',
            }))
            (aq_run / 'result.json').write_text(json.dumps({
                'final_status': 'query_verified', 'stop_reason': 'all_variants_passed',
                'candidate_count': 2, 'q0_candidate': 1,
            }))
            (aq_run / 'target_only_verified.ql').write_text('import java\nselect 1\n')
            (aq_run / 'final.ql').write_text('import java\nselect 1\n')
            (aq_run / 'budget.json').write_text(json.dumps({
                'logical_calls': {
                    'analysis': 2, 'query': 4, 'seed': 3, 'router': 1,
                    'variant_planner': 1, 'variant_v2_buggy': 5, 'variant_critic': 1,
                    'query_generalization': 3,
                },
                'deadline': None,
            }))
            usage_rows = [
                {'phase': 'analysis', 'logical_call_id': 'analysis-001', 'configured_model': 'deepseek-v4.1-flash-261214-ark', 'status': 'success', 'duration_seconds': 5.0, 'cost': 0.01, 'usage': {'input_tokens': 1000, 'output_tokens': 100, 'total_tokens': 1100, 'input_token_details': {'cache_read': 500}, 'output_token_details': {'reasoning': 20}}},
                {'phase': 'query', 'logical_call_id': 'query-001', 'configured_model': 'deepseek-v4.1-flash-261214-ark', 'status': 'success', 'duration_seconds': 25.0, 'cost': 0.10, 'usage': {'input_tokens': 5000, 'output_tokens': 1000, 'total_tokens': 6000, 'input_token_details': {'cache_read': 4000}, 'output_token_details': {'reasoning': 800}}},
                {'phase': 'variant_v2_buggy', 'logical_call_id': 'variant_v2_buggy-001', 'configured_model': 'deepseek-v4.1-flash-261214-ark', 'status': 'success', 'duration_seconds': 40.0, 'cost': 0.20, 'usage': {'input_tokens': 8000, 'output_tokens': 2000, 'total_tokens': 10000, 'input_token_details': {'cache_read': 6000}, 'output_token_details': {'reasoning': 1500}}},
                {'phase': 'query_generalization', 'logical_call_id': 'query_generalization-001', 'configured_model': 'deepseek-v4.1-flash-261214-ark', 'status': 'success', 'duration_seconds': 30.0, 'cost': 0.15, 'usage': {'input_tokens': 6000, 'output_tokens': 1500, 'total_tokens': 7500, 'input_token_details': {'cache_read': 5000}, 'output_token_details': {'reasoning': 1200}}},
            ]
            (aq_run / 'usage.jsonl').write_text('\n'.join(json.dumps(r) for r in usage_rows) + '\n')
            (aq_run / 'timing_summary.json').write_text(json.dumps({
                'wall_seconds': 200.0,
                'measured_active_seconds': 200.0,
                'measurement_complete': True,
                'breakdown': {
                    'refinement': {'duration_seconds': 140.0},
                    'stage2.seed_build': {'duration_seconds': 30.0},
                    'stage2.variant_build': {'duration_seconds': 50.0},
                },
            }))

            # 2) Synthetic QLCoder run with non-overlapping Claude CLI tokens
            ql_run = root / 'ql_agent_CVE-2022-25842_20261228'
            ql_run.mkdir()
            (ql_run / 'iterative_metadata.json').write_text(json.dumps({
                'analysis_metadata': {
                    'cve_id': 'CVE-2022-25842',
                    'total_iterations': 2,
                    'success': True,
                    'duration_seconds': 150.0,
                    'iterations': [
                        {'iteration': 1, 'success': False, 'query_path': 'iter-1.ql'},
                        {'iteration': 2, 'success': True, 'query_path': 'iter-2.ql'},
                    ],
                },
            }))
            (ql_run / 'phase1_metrics.json').write_text(json.dumps({
                'api_usage': {
                    'total_input_tokens': 1000,
                    'total_cache_read_tokens': 4000,
                    'total_cache_creation_tokens': 500,
                    'total_output_tokens': 500,
                    'parsing_errors': [],
                },
            }))
            (ql_run / 'phase1_output.txt').write_text(json.dumps({
                'type': 'result', 'num_turns': 6, 'duration_ms': 30000,
                'modelUsage': {'deepseek-v4.1-flash-ark': {'canonicalModel': 'deepseek-v4.1-flash-ark'}},
            }) + '\n')
            (ql_run / 'phase3_iter_1_metrics.json').write_text(json.dumps({
                'api_usage': {
                    'total_input_tokens': 2000,
                    'total_cache_read_tokens': 6000,
                    'total_cache_creation_tokens': 0,
                    'total_output_tokens': 1000,
                    'parsing_errors': [],
                },
            }))
            (ql_run / 'phase3_iter_1_output.txt').write_text(json.dumps({
                'type': 'result', 'num_turns': 10, 'duration_ms': 60000,
            }) + '\n')

            out_dir = root / 'rq3_out'
            rc = mod['main']([
                '--autoql-dir', str(aq_run),
                '--qlcoder-dir', str(ql_run),
                '--usd-rate', '7.20',
                '--output-dir', str(out_dir),
            ])
            self.assertEqual(rc, 0)
            recs = [json.loads(l) for l in (out_dir / 'rq3_summary.jsonl').read_text().splitlines()]
            by_tool = {r['tool']: r for r in recs}
            self.assertEqual(set(by_tool.keys()), {'autoql_init', 'autoql', 'qlcoder'})

            # AutoQL stage wall times sum strictly to total (60 + 80 + 60 = 200)
            aq_st = by_tool['autoql']['timing']['by_stage_sec']
            self.assertAlmostEqual(aq_st['stage1'], 60.0)
            self.assertAlmostEqual(aq_st['stage2'], 80.0)
            self.assertAlmostEqual(aq_st['stage3'], 60.0)
            self.assertAlmostEqual(by_tool['autoql_init']['timing']['total_wall_time_sec'], 60.0)
            self.assertAlmostEqual(by_tool['autoql_init']['usage']['total']['cost_cny'], 0.11)
            self.assertAlmostEqual(by_tool['autoql']['usage']['total']['cost_cny'], 0.46)

            # QLCoder inclusive token conversion:
            # phase1: input = 1000+4000+500 = 5500, cached = 4000, out = 500, total = 6000
            # phase3: input = 2000+6000+0   = 8000, cached = 6000, out = 1000, total = 9000
            ql_tot = by_tool['qlcoder']['usage']['total']
            self.assertEqual(ql_tot['llm_calls'], 16)
            self.assertEqual(ql_tot['known_input_tokens'], 13500)
            self.assertEqual(ql_tot['known_cached_tokens'], 10000)
            self.assertEqual(ql_tot['known_output_tokens'], 1500)
            self.assertEqual(ql_tot['known_total_tokens'], 15000)
            # Cost CNY = (10000*0.04 + 3500*2.0 + 1500*8.0)/1e6 = (400 + 7000 + 12000)/1e6 = 0.0194
            self.assertAlmostEqual(ql_tot['cost_cny'], 0.0194, places=6)
            self.assertTrue((out_dir / 'rq3_table8.md').is_file())
            self.assertTrue((out_dir / 'rq3_table8.tex').is_file())
            self.assertTrue((out_dir / 'rq3_per_cve.csv').is_file())

    def test_failure_and_exclusion_do_not_stop_later_cves(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cve_file = root / 'cve.txt'
            cve_file.write_text(
                '# selected cases\n'
                'CVE-2022-25842\n'
                'CVE-2022-32287  # excluded\n'
                'CVE-2021-30181\n'
                'CVE-2022-25842\n')
            batch = root / 'batch'
            script = Path(__file__).resolve().parents[3] / 'autoql_scripts' / 'run_autoql_batch.py'
            result = subprocess.run([
                sys.executable, str(script), str(cve_file),
                '--exclude', 'CVE-2022-32287',
                '--python', '/bin/false',
                '--output', str(batch),
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            summary = json.loads((batch / 'summary.json').read_text())
            self.assertEqual(summary['requested_count'], 3)
            self.assertEqual(summary['excluded'], ['CVE-2022-32287'])
            self.assertEqual([item['cve'] for item in summary['results']], [
                'CVE-2022-25842', 'CVE-2021-30181'])
            self.assertEqual([item['status'] for item in summary['results']], [
                'failed', 'failed'])


if __name__ == '__main__':
    unittest.main()
