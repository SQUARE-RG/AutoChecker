"""Unit tests for VariantAgent (Dimension 1), VariantBuildVerifier, and Dimension 1 evaluator."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from autoql.variant_gen.variant_agent import VariantWorkspaceBackend, stage_seed_sources_readonly
from autoql.variant_gen.variant_evaluator import classify_dim1_pair, classify_variant_pair
from autoql.variant_gen.variant_prompts import (
    VariantGroundTruth,
    render_variant_dim1_user_prompt,
    render_variant_user_prompt,
)
from autoql.variant_gen.variant_verifier import check_dim1_fidelity, check_dim2_fidelity, resolve_variant_target


class VariantAgentDim1UnitTests(unittest.TestCase):
    def test_workspace_backend_restricts_writes_to_v1_java(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'seed_buggy').mkdir(parents=True)
            (root / 'work' / 'variants' / 'v1_buggy_src').mkdir(parents=True)
            (root / 'work' / 'variants' / 'v1_fixed_src').mkdir(parents=True)
            backend = VariantWorkspaceBackend(root_dir=str(root), virtual_mode=True)

            denied_seed = backend.write('/seed_buggy/Foo.java', 'class Foo {}')
            self.assertIsNotNone(denied_seed.error)
            denied_non_java = backend.write('/work/variants/v1_buggy_src/readme.txt', 'hi')
            self.assertIsNotNone(denied_non_java.error)
            denied_traversal = backend.write('/work/variants/v1_buggy_src/../escape.java', 'class X {}')
            self.assertIsNotNone(denied_traversal.error)

            ok_buggy = backend.write('/work/variants/v1_buggy_src/pkg/BarV1.java', 'package pkg;\nclass BarV1 {}\n')
            self.assertIsNone(ok_buggy.error)
            ok_fixed = backend.write('/work/variants/v1_fixed_src/pkg/BarV1.java', 'package pkg;\nclass BarV1 {}\n')
            self.assertIsNone(ok_fixed.error)

    def test_user_prompt_takes_only_summary_and_seed_paths(self):
        prompt = render_variant_dim1_user_prompt(
            vulnerability_summary='Zip Slip in IOUtils.unzip',
            seed_buggy_files=['com/example/IOUtils.java'],
            seed_fixed_files=['com/example/IOUtils.java'],
        )
        self.assertIn('Zip Slip in IOUtils.unzip', prompt)
        self.assertIn('/seed_buggy/com/example/IOUtils.java', prompt)
        self.assertIn('/seed_fixed/com/example/IOUtils.java', prompt)
        self.assertNotIn('"evidence"', prompt)

    def test_check_dim1_fidelity_passes_for_renamed_plan_a_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = root / 'seed_buggy'
            sf = root / 'seed_fixed'
            vb = root / 'v1_buggy'
            vf = root / 'v1_fixed'
            for d in (sb, sf, vb, vf):
                (d / 'com' / 'demo').mkdir(parents=True)

            (sb / 'com' / 'demo' / 'IOUtils.java').write_text(
                'package com.demo;\npublic class IOUtils { void unzip(String s) { System.out.println(s); } }\n',
                encoding='utf-8',
            )
            (sf / 'com' / 'demo' / 'IOUtils.java').write_text(
                'package com.demo;\npublic class IOUtils { void unzip(String s) { if (s != null) System.out.println(s); } }\n',
                encoding='utf-8',
            )
            (vb / 'com' / 'demo' / 'ArchiveHelperV1.java').write_text(
                'package com.demo;\npublic class ArchiveHelperV1 { void extractAll(String path) { String p = path; System.out.println(p); } }\n',
                encoding='utf-8',
            )
            (vf / 'com' / 'demo' / 'ArchiveHelperV1.java').write_text(
                'package com.demo;\npublic class ArchiveHelperV1 { void extractAll(String path) { String p = path; if (p != null) System.out.println(p); } }\n',
                encoding='utf-8',
            )

            gt = VariantGroundTruth.model_validate({
                'dimension': 'dim1_context_syntax',
                'variant_id': 'v1_rename_and_reformat',
                'granularity': 'function',
                'buggy': {
                    'expected_alert': True,
                    'target_deleted': False,
                    'targets': [{'file': 'com/demo/ArchiveHelperV1.java', 'class_name': 'ArchiveHelperV1', 'method': 'extractAll'}],
                },
                'fixed': {
                    'expected_alert': False,
                    'target_deleted': False,
                    'targets': [{'file': 'com/demo/ArchiveHelperV1.java', 'class_name': 'ArchiveHelperV1', 'method': 'extractAll'}],
                },
            })
            callables = [{
                'file': 'com/demo/ArchiveHelperV1.java',
                'class_name': 'ArchiveHelperV1',
                'method': 'extractAll',
                'signature': 'extractAll(java.lang.String)',
                'start_line': 2,
                'end_line': 2,
                'body_status': 'non_trivial',
            }]

            res = check_dim1_fidelity(
                ground_truth=gt,
                buggy_callables=callables,
                fixed_callables=callables,
                v1_buggy_src=vb,
                v1_fixed_src=vf,
                seed_buggy_src=sb,
                seed_fixed_src=sf,
                orig_target_classes={'IOUtils'},
            )
            self.assertTrue(res['passed'], res['issues'])
            self.assertEqual(res['resolved_ground_truth']['buggy']['targets'][0]['signature'], 'extractAll(java.lang.String)')

    def test_check_dim1_fidelity_rejects_unrenamed_class_and_wrong_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = root / 'seed_buggy'
            sf = root / 'seed_fixed'
            vb = root / 'v1_buggy'
            vf = root / 'v1_fixed'
            for d in (sb, sf):
                (d / 'com' / 'demo').mkdir(parents=True)
            for d in (vb, vf):
                (d / 'other' / 'pkg').mkdir(parents=True)

            (sb / 'com' / 'demo' / 'IOUtils.java').write_text('package com.demo;\nclass IOUtils {}\n', encoding='utf-8')
            (sf / 'com' / 'demo' / 'IOUtils.java').write_text('package com.demo;\nclass IOUtils { int x; }\n', encoding='utf-8')
            (vb / 'other' / 'pkg' / 'IOUtils.java').write_text('package other.pkg;\nclass IOUtils { void a() {} }\n', encoding='utf-8')
            (vf / 'other' / 'pkg' / 'IOUtils.java').write_text('package other.pkg;\nclass IOUtils { void a() { int y = 1; } }\n', encoding='utf-8')

            gt = VariantGroundTruth.model_validate({
                'buggy': {
                    'expected_alert': True,
                    'targets': [{'file': 'other/pkg/IOUtils.java', 'class_name': 'IOUtils', 'method': 'a'}],
                },
                'fixed': {
                    'expected_alert': False,
                    'targets': [{'file': 'other/pkg/IOUtils.java', 'class_name': 'IOUtils', 'method': 'a'}],
                },
            })
            callables = [{
                'file': 'other/pkg/IOUtils.java',
                'class_name': 'IOUtils',
                'method': 'a',
                'signature': 'a()',
                'start_line': 2,
                'end_line': 2,
                'body_status': 'non_trivial',
            }]

            res = check_dim1_fidelity(
                ground_truth=gt,
                buggy_callables=callables,
                fixed_callables=callables,
                v1_buggy_src=vb,
                v1_fixed_src=vf,
                seed_buggy_src=sb,
                seed_fixed_src=sf,
                orig_target_classes={'IOUtils'},
            )
            self.assertFalse(res['passed'])
            joined = ' '.join(res['issues'])
            self.assertIn('Plan A', joined)
            self.assertIn('not renamed', joined)

    def test_check_dim1_fidelity_pure_deletion_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb, sf, vb, vf = root / 'sb', root / 'sf', root / 'vb', root / 'vf'
            for d in (sb, sf, vb, vf):
                (d / 'com' / 'demo').mkdir(parents=True)
            (sb / 'com' / 'demo' / 'IOUtils.java').write_text('package com.demo;\nclass IOUtils { void unzip() { int a = 1; } }\n', encoding='utf-8')
            (sf / 'com' / 'demo' / 'IOUtils.java').write_text('package com.demo;\nclass IOUtils {}\n', encoding='utf-8')
            (vb / 'com' / 'demo' / 'ArchV1.java').write_text('package com.demo;\nclass ArchV1 { void extract() { int a = 1; } }\n', encoding='utf-8')
            (vf / 'com' / 'demo' / 'ArchV1.java').write_text('package com.demo;\nclass ArchV1 {}\n', encoding='utf-8')

            gt = VariantGroundTruth.model_validate({
                'buggy': {
                    'expected_alert': True,
                    'targets': [{'file': 'com/demo/ArchV1.java', 'class_name': 'ArchV1', 'method': 'extract'}],
                },
                'fixed': {
                    'expected_alert': False,
                    'target_deleted': True,
                    'targets': [],
                },
            })
            buggy_callables = [{
                'file': 'com/demo/ArchV1.java',
                'class_name': 'ArchV1',
                'method': 'extract',
                'signature': 'extract()',
                'start_line': 2,
                'end_line': 2,
                'body_status': 'non_trivial',
            }]
            res = check_dim1_fidelity(
                ground_truth=gt,
                buggy_callables=buggy_callables,
                fixed_callables=[],
                v1_buggy_src=vb,
                v1_fixed_src=vf,
                seed_buggy_src=sb,
                seed_fixed_src=sf,
                orig_target_classes={'IOUtils'},
            )
            self.assertTrue(res['passed'], res['issues'])

    def test_classify_dim1_four_quadrants(self):
        def _side(hit: bool, total: int | None = None, non_target: int = 0):
            return {
                'target_hit': hit,
                'total_alerts': (1 if hit else 0) if total is None else total,
                'non_target_alert_count': non_target,
            }

        self.assertTrue(classify_dim1_pair(_side(True), _side(False))['passed'])
        self.assertEqual(classify_dim1_pair(_side(False), _side(False))['failure_reason'], 'dim1_buggy_overfit')
        self.assertEqual(classify_dim1_pair(_side(True), _side(True))['failure_reason'], 'dim1_fixed_overfit_or_too_broad')
        self.assertEqual(classify_dim1_pair(_side(False), _side(True))['failure_reason'], 'dim1_inverted_logic')
        # For target_deleted=True, any alert on v1_fixed counts as fixed_hit
        del_fail = classify_dim1_pair(_side(True), _side(False, total=1, non_target=1), fixed_target_deleted=True)
        self.assertFalse(del_fail['passed'])
        self.assertEqual(del_fail['failure_reason'], 'dim1_fixed_overfit_or_too_broad')

    def test_stage_seed_sources_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = root / 'orig_sb'
            sf = root / 'orig_sf'
            ws = root / 'ws'
            (sb / 'p').mkdir(parents=True)
            (sf / 'p').mkdir(parents=True)
            (sb / 'p' / 'A.java').write_text('package p; class A {}', encoding='utf-8')
            (sf / 'p' / 'A.java').write_text('package p; class A { int x; }', encoding='utf-8')
            bf, ff = stage_seed_sources_readonly(workspace_dir=ws, seed_buggy_src=sb, seed_fixed_src=sf)
            self.assertEqual(bf, ['p/A.java'])
            self.assertEqual(ff, ['p/A.java'])
            self.assertTrue((ws / 'seed_buggy' / 'p' / 'A.java').is_file())

    def test_v2_workspace_backend_isolates_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'work' / 'variants' / 'v2_buggy_src').mkdir(parents=True)
            (root / 'work' / 'variants' / 'v2_fixed_src').mkdir(parents=True)
            backend = VariantWorkspaceBackend(root_dir=str(root), virtual_mode=True, prefix='v2')
            self.assertIsNotNone(backend.write('/work/variants/v1_buggy_src/A.java', 'class A {}').error)
            self.assertIsNone(backend.write('/work/variants/v2_buggy_src/p/A.java', 'package p;\nclass A {}\n').error)
            self.assertIsNone(backend.write('/work/variants/v2_fixed_src/p/A.java', 'package p;\nclass A {}\n').error)

    def test_check_dim2_fidelity_passes_with_new_interproc_helper_and_original_class(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb, sf, vb, vf = root / 'sb', root / 'sf', root / 'vb', root / 'vf'
            for d in (sb, sf, vb, vf):
                (d / 'com' / 'demo').mkdir(parents=True)
            (sb / 'com' / 'demo' / 'Filter.java').write_text(
                'package com.demo;\nclass Filter { void init() { setOut(); } }\n', encoding='utf-8')
            (sf / 'com' / 'demo' / 'Filter.java').write_text(
                'package com.demo;\nclass Filter { void init() { setOut(); setIn(); } }\n', encoding='utf-8')
            (vb / 'com' / 'demo' / 'Filter.java').write_text(
                'package com.demo;\nclass Filter { void init() { setupOutbound(); } private void setupOutbound() { setOut(); } }\n',
                encoding='utf-8',
            )
            (vf / 'com' / 'demo' / 'Filter.java').write_text(
                'package com.demo;\nclass Filter { void init() { setupOutbound(); setupInbound(); } private void setupOutbound() { setOut(); } private void setupInbound() { setIn(); } }\n',
                encoding='utf-8',
            )

            gt = VariantGroundTruth.model_validate({
                'dimension': 'dim2_interproc_dependency',
                'variant_id': 'v2_cross_function',
                'granularity': 'function',
                'buggy': {
                    'expected_alert': True,
                    'targets': [
                        {'file': 'com/demo/Filter.java', 'class_name': 'Filter', 'method': 'init'},
                        {'file': 'com/demo/Filter.java', 'class_name': 'Filter', 'method': 'setupOutbound'},
                    ],
                },
                'fixed': {
                    'expected_alert': False,
                    'targets': [
                        {'file': 'com/demo/Filter.java', 'class_name': 'Filter', 'method': 'init'},
                        {'file': 'com/demo/Filter.java', 'class_name': 'Filter', 'method': 'setupOutbound'},
                    ],
                },
            })
            callables = [
                {'file': 'com/demo/Filter.java', 'class_name': 'Filter', 'method': 'init', 'signature': 'init()', 'start_line': 2, 'end_line': 2, 'body_status': 'non_trivial'},
                {'file': 'com/demo/Filter.java', 'class_name': 'Filter', 'method': 'setupOutbound', 'signature': 'setupOutbound()', 'start_line': 2, 'end_line': 2, 'body_status': 'non_trivial'},
            ]
            edges = [{'caller_class': 'Filter', 'caller_method': 'init', 'callee_class': 'Filter', 'callee_method': 'setupOutbound'}]

            res = check_dim2_fidelity(
                ground_truth=gt,
                buggy_callables=callables,
                fixed_callables=callables,
                buggy_call_edges=edges,
                v2_buggy_src=vb,
                v2_fixed_src=vf,
                seed_buggy_src=sb,
                seed_fixed_src=sf,
                orig_target_classes={'Filter'},
            )
            self.assertTrue(res['passed'], res['issues'])
            self.assertEqual(res['summary']['new_interproc_edges'], ['Filter.init -> Filter.setupOutbound'])

            # Without a new interproc edge, Dim 2 fidelity must fail
            res_no_edge = check_dim2_fidelity(
                ground_truth=gt,
                buggy_callables=callables,
                fixed_callables=callables,
                buggy_call_edges=[],
                v2_buggy_src=vb,
                v2_fixed_src=vf,
                seed_buggy_src=sb,
                seed_fixed_src=sf,
                orig_target_classes={'Filter'},
            )
            self.assertFalse(res_no_edge['passed'])

    def test_dim2_classification_and_skip_validation(self):
        def _side(hit: bool):
            return {'target_hit': hit, 'total_alerts': 1 if hit else 0, 'non_target_alert_count': 0}

        self.assertEqual(
            classify_variant_pair(_side(False), _side(False), dimension='dim2_interproc_dependency')['failure_reason'],
            'dim2_buggy_intraproc_only',
        )
        self.assertEqual(
            classify_variant_pair(_side(True), _side(True), dimension='dim2_interproc_dependency')['failure_reason'],
            'dim2_fixed_intraproc_only_or_too_broad',
        )
        prompt = render_variant_user_prompt(
            dimension='dim2_interproc_dependency',
            vulnerability_summary='Summary text',
            seed_buggy_files=['p/A.java'],
            seed_fixed_files=['p/A.java'],
        )
        self.assertIn('v2_buggy_src', prompt)
        self.assertIn('Rule A', prompt)

        # applicable=False requires non-empty skip_reason
        with self.assertRaises(Exception):
            VariantGroundTruth.model_validate({
                'dimension': 'dim2_interproc_dependency',
                'variant_id': 'v2_cross_function',
                'applicable': False,
                'buggy': {'expected_alert': True, 'targets': []},
                'fixed': {'expected_alert': False, 'targets': []},
            })
        gt_skip = VariantGroundTruth.model_validate({
            'dimension': 'dim2_interproc_dependency',
            'variant_id': 'v2_cross_function',
            'applicable': False,
            'skip_reason': 'Pure atomic local idiom with no natural split point',
            'buggy': {'expected_alert': True, 'targets': []},
            'fixed': {'expected_alert': False, 'targets': []},
        })
        self.assertFalse(gt_skip.applicable)


if __name__ == '__main__':
    unittest.main()
