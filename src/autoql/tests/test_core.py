import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from autoql.analysis_agent.evidence_registry import EvidenceRegistry
from autoql.query_agent.evaluator import location_points, enclosing, normalize_uri, Evaluator
from autoql.query_agent.graph import extract_query
from autoql.task_loader import (UnsupportedInput, load_task, safe_relative,
                                select_project, validate_codeql_databases)
from autoql.prompt.codeql_template_prompt import query_skeleton


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.root), *args]).decode().strip()
        git('init', '-q')
        git('config', 'user.email', 'tests@example.invalid')
        git('config', 'user.name', 'Tests')
        (self.root / 'a.java').write_bytes(b'first\r\nrepeat\r\nunique\r\nrepeat\r\nlast')
        git('add', 'a.java')
        git('commit', '-qm', 'test')
        sha = git('rev-parse', 'HEAD')
        self.registry = EvidenceRegistry(SimpleNamespace(repo_path=str(self.root),
            buggy_commit=sha, fix_commit=sha, output_dir=str(self.root / 'output')))

    def tearDown(self):
        self.temp.cleanup()

    def test_coordinates_and_repetition(self):
        result, last = self.registry.materialize([
            {'id': 'E1', 'revision': 'buggy', 'file': 'a.java',
             'start_line': 3, 'end_line': 3},
            {'id': 'E2', 'revision': 'buggy', 'file': 'a.java',
             'start_line': 5, 'end_line': 5},
        ])
        self.assertEqual((result['start_line'], result['end_line']), (3, 3))
        self.assertEqual(result['code'], 'unique\r\n')
        self.assertEqual(last['code'], 'last')

    def test_fail_closed(self):
        invalid = [
            {'id': 'E1', 'revision': 'parent', 'file': 'a.java',
             'start_line': 1, 'end_line': 1},
            {'id': 'E1', 'revision': 'buggy', 'file': '../a.java',
             'start_line': 1, 'end_line': 1},
            {'id': 'E1', 'revision': 'buggy', 'file': 'a.java',
             'start_line': 9, 'end_line': 9},
        ]
        for location in invalid:
            with self.assertRaises((KeyError, ValueError)):
                self.registry.materialize([location])


class EvaluationTests(unittest.TestCase):
    @staticmethod
    def loc(path='module/src/Foo.java', line=15):
        return {'physicalLocation': {'artifactLocation': {'uri': path}, 'region': {'startLine': line}}}

    def test_mixed_and_multiple_runs(self):
        path = {'codeFlows': [{'threadFlows': [{'locations': [{'location': self.loc()}]}]}], 'locations': [self.loc(line=40)]}
        data = {'runs': [{'results': [path, {'locations': [self.loc(line=20)]}]}, {'results': [{'locations': [self.loc(line=30)]}]}]}
        points = list(location_points(data, '/repo'))
        self.assertEqual(len(points), 4)
        self.assertEqual({tuple(p['result_id']) for p in points}, {(0, 0), (0, 1), (1, 0)})
        self.assertEqual(points[0]['basis'], 'path')

    def test_path_and_function(self):
        self.assertEqual(normalize_uri('file:///repo/a/src/Foo.java', '/repo'), 'a/src/Foo.java')
        self.assertEqual(normalize_uri('a/src/Foo.java', '/repo', base_id='%SRCROOT%'), 'a/src/Foo.java')
        self.assertNotEqual(normalize_uri('a/src/Foo.java', '/repo'), normalize_uri('b/src/Foo.java', '/repo'))
        with self.assertRaises(ValueError):
            normalize_uri('file:///else/Foo.java', '/repo')
        methods = [{'file': 'a.java', 'start_line': 1, 'end_line': 40, 'method': 'outer'},
                   {'file': 'a.java', 'start_line': 10, 'end_line': 20, 'method': 'inner'}]
        self.assertEqual(enclosing({'file': 'a.java', 'line': 15}, methods)['method'], 'inner')

    def test_file_hit_does_not_substitute_for_function_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'fix_info.csv').write_text('cve_id,commit,file,class,method,method_start\ncase,old,module/src/Foo.java,Foo,target,10\n')
            (root / 'codeql-database.yml').write_text('sourceLocationPrefix: /repo\n')
            target = {'file': 'module/src/Foo.java', 'class_name': 'Foo', 'method': 'target',
                      'signature': 'target()', 'start_line': 10, 'end_line': 20}
            other = {**target, 'method': 'other', 'signature': 'other()', 'start_line': 30, 'end_line': 40}
            task = SimpleNamespace(dataset_dir=tmp, cve_id='case', buggy_commit='old',
                                   buggy_db_path=tmp, fixed_db_path=tmp)
            evaluator = Evaluator(task, [target, other], [target, other])
            data = {'runs': [{'results': [{'locations': [self.loc(line=35)]}]}]}
            evaluated = evaluator.evaluate(data, {'runs': [{'results': []}]})
            self.assertTrue(evaluated['buggy']['hit_file'])
            self.assertFalse(evaluated['buggy']['hit_function'])
            self.assertFalse(evaluated['verified'])
            # Any line within target works; no exact-line equality is required.
            data['runs'][0]['results'][0]['locations'] = [self.loc(line=18)]
            self.assertTrue(evaluator.evaluate(data, {'runs': [{'results': []}]})['verified'])

    def test_evaluator_ignores_method_start_and_matches_overloads_and_sig_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # method_start deliberately differs from buggy_methods (simulates vul/fix drift)
            # and includes duplicate rows for the same (file, class, method).
            (root / 'fix_info.csv').write_text(
                'cve_id,commit,file,class,method,method_start\n'
                'case,c1,module/src/Foo.java,Foo,target,999\n'
                'case,c2,module/src/Foo.java,Foo,target,888\n'
            )
            (root / 'codeql-database.yml').write_text('sourceLocationPrefix: /repo\n')
            ov1_buggy = {'file': 'module/src/Foo.java', 'class_name': 'Foo', 'method': 'target',
                         'signature': 'target(java.lang.String)', 'start_line': 10, 'end_line': 20}
            ov2_buggy = {'file': 'module/src/Foo.java', 'class_name': 'Foo', 'method': 'target',
                         'signature': 'target(java.lang.String,int)', 'start_line': 25, 'end_line': 35}
            # Fixed side changes parameter signature and line numbers.
            ov1_fixed = {'file': 'module/src/Foo.java', 'class_name': 'Foo', 'method': 'target',
                         'signature': 'target(java.lang.String,boolean)', 'start_line': 40, 'end_line': 55}
            task = SimpleNamespace(dataset_dir=tmp, cve_id='case', buggy_commit='old',
                                   fix_commit='new', repo_path=tmp,
                                   buggy_db_path=tmp, fixed_db_path=tmp)
            evaluator = Evaluator(task, [ov1_buggy, ov2_buggy], [ov1_fixed])
            self.assertEqual(len(evaluator.targets), 2)
            self.assertEqual(len(evaluator.fixed_targets), 1)
            self.assertFalse(evaluator.mapping_unknown)
            # Hit in second overload on buggy, disappeared on fixed -> verified
            buggy_sarif = {'runs': [{'results': [{'locations': [self.loc(line=30)]}]}]}
            fixed_empty = {'runs': [{'results': []}]}
            self.assertTrue(evaluator.evaluate(buggy_sarif, fixed_empty)['verified'])
            # Alert remaining on fixed renamed-signature method -> still_present
            fixed_still = {'runs': [{'results': [{'locations': [self.loc(line=48)]}]}]}
            res = evaluator.evaluate(buggy_sarif, fixed_still)
            self.assertEqual(res['fixed_target_status'], 'still_present')
            self.assertFalse(res['verified'])

    def test_evaluator_raises_when_file_class_method_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'fix_info.csv').write_text(
                'cve_id,commit,file,class,method,method_start\n'
                'case,old,module/src/Foo.java,Foo,missingMethod,10\n'
            )
            task = SimpleNamespace(dataset_dir=tmp, cve_id='case', buggy_commit='old',
                                   fix_commit='new', repo_path=tmp,
                                   buggy_db_path=tmp, fixed_db_path=tmp)
            other = {'file': 'module/src/Foo.java', 'class_name': 'Foo', 'method': 'other',
                     'signature': 'other()', 'start_line': 10, 'end_line': 20}
            with self.assertRaises(ValueError):
                Evaluator(task, [other], [other])

    def test_evaluator_falls_back_to_top_level_class_for_nested_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # fix_info.csv records outer top-level class name, while CodeQL extracts inner class name.
            (root / 'fix_info.csv').write_text(
                'cve_id,commit,file,class,method,method_start\n'
                'case,old,module/src/Foo.java,Foo,doCheck,200\n'
            )
            (root / 'codeql-database.yml').write_text('sourceLocationPrefix: /repo\n')
            inner_buggy = {'file': 'module/src/Foo.java', 'class_name': 'DescriptorImpl',
                           'top_level_class': 'Foo', 'method': 'doCheck',
                           'signature': 'doCheck(java.lang.String)', 'start_line': 190, 'end_line': 205}
            inner_fixed = {**inner_buggy, 'start_line': 200, 'end_line': 215}
            task = SimpleNamespace(dataset_dir=tmp, cve_id='case', buggy_commit='old',
                                   fix_commit='new', repo_path=tmp,
                                   buggy_db_path=tmp, fixed_db_path=tmp)
            evaluator = Evaluator(task, [inner_buggy], [inner_fixed])
            self.assertEqual(len(evaluator.targets), 1)
            self.assertEqual(evaluator.targets[0]['class_name'], 'DescriptorImpl')
            self.assertEqual(len(evaluator.fixed_targets), 1)
            buggy_sarif = {'runs': [{'results': [{'locations': [self.loc(line=195)]}]}]}
            fixed_empty = {'runs': [{'results': []}]}
            self.assertTrue(evaluator.evaluate(buggy_sarif, fixed_empty)['verified'])

    def test_target_deleted_in_patch_handles_myers_aligned_braces(self):
        from autoql.query_agent.evaluator import _target_deleted_in_patch
        target = {'start_line': 151, 'end_line': 194}
        # 5 isolated '}' / '}else {' lines skipped by Myers diff out of 44 total lines
        deleted_lines = set(range(151, 195)) - {157, 159, 168, 182, 192}
        self.assertTrue(_target_deleted_in_patch(target, deleted_lines))
        # Declaration line NOT deleted -> conservatively false
        self.assertFalse(_target_deleted_in_patch(target, set(range(152, 195))))
        # Only a tiny slice deleted -> conservatively false
        self.assertFalse(_target_deleted_in_patch(target, {151, 152, 153}))

    def test_deleted_anonymous_override_ignores_unrelated_same_name_methods(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'fix_info.csv').write_text(
                'cve_id,file,class,method\ncase,Outer.java,Outer,check\n'
            )
            task = SimpleNamespace(dataset_dir=tmp, cve_id='case', repo_path=tmp,
                                   buggy_commit='old', fix_commit='new')
            override = {'file': 'Outer.java', 'class_name': '', 'top_level_class': 'Outer',
                        'method': 'check', 'signature': 'check()', 'start_line': 10, 'end_line': 12}
            unrelated = {**override, 'file': 'Other.java', 'top_level_class': 'Other'}
            same_file = {**unrelated, 'file': 'Outer.java'}
            with patch('autoql.task_loader.git', return_value='@@ -10,3 +9,0 @@\n'):
                evaluator = Evaluator(task, [override], [unrelated])
                self.assertEqual(evaluator.deleted, [override])
                self.assertFalse(evaluator.mapping_unknown)
                evaluator = Evaluator(task, [override], [same_file])
                self.assertTrue(evaluator.mapping_unknown)

    def test_enclosing_handles_synthetic_initializers_and_nested_lambdas(self):
        # 1. <clinit> + <obinit> on top-level class declaration line -> None (no crash)
        methods = [
            {'file': 'Reader.java', 'class_name': 'Reader', 'method': '<clinit>', 'signature': '<clinit>()', 'start_line': 58, 'end_line': 58},
            {'file': 'Reader.java', 'class_name': 'Reader', 'method': '<obinit>', 'signature': '<obinit>()', 'start_line': 58, 'end_line': 58},
            {'file': 'Reader.java', 'class_name': 'Reader', 'method': 'buildInputs', 'signature': 'buildInputs(String)', 'start_line': 155, 'end_line': 179},
        ]
        self.assertIsNone(enclosing({'file': 'Reader.java', 'line': 58}, methods))
        self.assertEqual(enclosing({'file': 'Reader.java', 'line': 160}, methods)['method'], 'buildInputs')

        # 2. <clinit> + <obinit> + default constructor on class header line -> constructor wins
        with_ctor = [
            {'file': 'Mgr.java', 'class_name': 'Mgr', 'method': '<clinit>', 'signature': '<clinit>()', 'start_line': 34, 'end_line': 34},
            {'file': 'Mgr.java', 'class_name': 'Mgr', 'method': '<obinit>', 'signature': '<obinit>()', 'start_line': 34, 'end_line': 34},
            {'file': 'Mgr.java', 'class_name': 'Mgr', 'method': 'Mgr', 'signature': 'Mgr()', 'start_line': 34, 'end_line': 34},
        ]
        self.assertEqual(enclosing({'file': 'Mgr.java', 'line': 34}, with_ctor)['method'], 'Mgr')

        # 3. Nested single-line anonymous lambdas inside a named method -> resolves to outer named method
        nested_lambdas = [
            {'file': 'Solr.java', 'class_name': 'Solr', 'method': 'search', 'signature': 'search()', 'start_line': 1020, 'end_line': 1070},
            {'file': 'Solr.java', 'class_name': '', 'method': 'accept', 'signature': 'accept(Object)', 'start_line': 1048, 'end_line': 1048},
            {'file': 'Solr.java', 'class_name': '', 'method': 'accept', 'signature': 'accept(Collection)', 'start_line': 1048, 'end_line': 1048},
        ]
        self.assertEqual(enclosing({'file': 'Solr.java', 'line': 1048}, nested_lambdas)['method'], 'search')

        # 4. Two genuinely distinct named methods on the exact same line -> still raises ValueError
        ambiguous = [
            {'file': 'A.java', 'class_name': 'A', 'method': 'foo', 'signature': 'foo()', 'start_line': 10, 'end_line': 10},
            {'file': 'A.java', 'class_name': 'A', 'method': 'bar', 'signature': 'bar()', 'start_line': 10, 'end_line': 10},
        ]
        with self.assertRaisesRegex(ValueError, 'Ambiguous enclosing callable'):
            enclosing({'file': 'A.java', 'line': 10}, ambiguous)


class InputTemplateTests(unittest.TestCase):
    def test_select_project_by_cve_or_commit(self):
        commit = 'a' * 40
        rows = [{'cve_id': 'CVE-2022-25842', 'fix_commit_ids': commit}]
        self.assertEqual(select_project(rows, commit=commit)[0], rows[0])
        row, selected = select_project(rows, cve='cve-2022-25842')
        self.assertEqual(row, rows[0])
        self.assertIsNone(selected)
        with self.assertRaises(UnsupportedInput):
            select_project(rows, commit=commit, cve='CVE-2022-25842')
        with self.assertRaises(UnsupportedInput):
            select_project(rows, cve='not-a-cve')

    def test_dataset_requires_unique_exact_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root / 'autoql_data'
            dataset.mkdir()
            table = dataset / 'project_info.csv'
            commit = 'a' * 40
            for rows in ('', commit + '\n' + commit + '\n'):
                table.write_text('fix_commit_ids\n' + rows)
                with self.assertRaises(UnsupportedInput):
                    load_task(commit, root, root / 'run')
                self.assertFalse((root / 'run').exists())

    def test_analysis_task_loading_does_not_require_databases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root / 'autoql_data'
            repo = root / 'cves' / 'CVE-2022-25842' / 'example'
            dataset.mkdir()
            repo.mkdir(parents=True)

            def git(*args):
                return subprocess.check_output(
                    ['git', '-C', str(repo), *args], text=True).strip()

            git('init', '-q')
            git('config', 'user.email', 'tests@example.invalid')
            git('config', 'user.name', 'Tests')
            (repo / 'A.java').write_text('class A { void unsafe() {} }\n')
            git('add', 'A.java')
            git('commit', '-qm', 'buggy')
            buggy = git('rev-parse', 'HEAD')
            (repo / 'A.java').write_text('class A {}\n')
            git('commit', '-qam', 'fix')
            fixed = git('rev-parse', 'HEAD')
            (dataset / 'project_info.csv').write_text(
                'cve_id,github_repository_name,buggy_commit_id,fix_commit_ids\n'
                f'CVE-2022-25842,example,{buggy},{fixed}\n')

            task = load_task(None, root, root / 'run', dataset,
                             cve='CVE-2022-25842')
            self.assertEqual(task.fix_commit, fixed)
            self.assertEqual(task.input_kind, 'cve')
            self.assertFalse(Path(task.buggy_db_path).exists())
            self.assertFalse(Path(task.fixed_db_path).exists())
            self.assertFalse((root / 'run' / 'vuln_spec.json').exists())

    def test_database_validation_is_deferred_and_revision_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            buggy_sha = 'a' * 40
            fixed_sha = 'b' * 40
            paths = []
            for name, sha in (('buggy', buggy_sha), ('fixed', fixed_sha)):
                database = root / name
                database.mkdir()
                (database / 'codeql-database.yml').write_text(
                    'finalised: true\n'
                    'primaryLanguage: java\n'
                    'sourceLocationPrefix: /repo\n'
                    'creationMetadata:\n'
                    f'  sha: {sha}\n')
                paths.append(database)
            task = SimpleNamespace(
                buggy_db_path=str(paths[0]), fixed_db_path=str(paths[1]),
                buggy_commit=buggy_sha, fix_commit=fixed_sha)
            validated = validate_codeql_databases(task)
            self.assertEqual(
                [entry['revision'] for entry in validated],
                [buggy_sha, fixed_sha])

            task.fix_commit = 'c' * 40
            with self.assertRaisesRegex(ValueError, 'revision mismatch'):
                validate_codeql_databases(task)

    def test_templates(self):
        skeleton = query_skeleton()
        self.assertIn('class Source extends DataFlow::Node', skeleton)
        self.assertIn('class Sink extends DataFlow::Node', skeleton)
        self.assertIn('TaintTracking::Global<MyPathConfig>', skeleton)
        with self.assertRaises(TypeError):
            query_skeleton('structural_pattern')

    def test_query_format(self):
        query = '/** @kind problem */\nimport java\nfrom Method m where m.fromSource() select m, "Test"'
        self.assertEqual(extract_query('query_code:\n```query\n' + query + '\n```').strip(), query)
        self.assertEqual(extract_query('```ql\n' + query + '\n```').strip(), query)
        # Tolerates unclosed trailing ```query fence when query body is complete
        self.assertEqual(extract_query('```query\n' + query).strip(), query)
        # Tolerates short diagnostic snippet in prose alongside one complete query block
        diag = 'Diagnosis:\n```ql\nfrom Expr e\n```\n\nFixed query:\n```query\n' + query + '\n```'
        self.assertEqual(extract_query(diag).strip(), query)
        # Rejects ambiguous two complete queries, incomplete unclosed blocks, and placeholders
        with self.assertRaises(ValueError):
            extract_query('```ql\n' + query + '\n```\n```ql\n' + query + '\n```')
        with self.assertRaises(ValueError):
            extract_query('```query\n/** @kind problem */\nimport java\nfrom Method m')
        with self.assertRaises(ValueError):
            extract_query('query_code: ```query {{model.sources}} ```')
        with self.assertRaises(ValueError):
            extract_query('```query\n/** @kind path-problem */\n' +
                          'from Expr e where [Semantic source constraints] select e\n```')

    def test_path_input(self):
        for path in ['/etc/passwd', '../x', 'a/../../b', 'a\\b']:
            with self.assertRaises(ValueError):
                safe_relative(path)
        with self.assertRaises(ValueError):
            load_task('short-sha', Path('.'), Path('unused'))

    def test_command_decodes_non_utf8_stdout_with_replacement(self):
        from autoql.runtime import command
        out = command([
            sys.executable, '-c',
            'import sys; sys.stdout.buffer.write(b"ok\\xc3\\x28end")',
        ])
        self.assertEqual(out, 'ok\ufffd(end')


if __name__ == '__main__':
    unittest.main()
