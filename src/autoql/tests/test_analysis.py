import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from pydantic import ValidationError

from autoql.analysis_agent.agent import AnalysisAgent, AnalysisPolicy, ReadOnlySourceBackend
from autoql.runtime import Limits
from autoql.analysis_agent.evidence_registry import EvidenceRegistry
from autoql.analysis_agent.prompts import explorer_system_prompt
from autoql.analysis_agent.schemas import AnalysisBrief
from autoql.analysis_agent.validator import (SpecValidationError, finalize,
                                              recover_analysis_brief_text,
                                              validate_brief)
from autoql.analysis_agent.vulnerability_metadata import (
    VulnerabilityMetadataError, canonical_cwe_id,
    load_vulnerability_metadata, prompt_section)
from autoql.llm import TrackedChatModel
from langchain_core.messages import AIMessage, HumanMessage


class AnalysisTests(unittest.TestCase):
    def test_recover_analysis_brief_from_text_output_variants(self):
        payload = {
            'vulnerability_summary': 'Unsafe operation is reachable.',
            'evidence': [{
                'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                'start_line': 2, 'end_line': 4,
            }],
        }
        encoded = json.dumps(payload)
        variants = [
            encoded,
            'Analysis complete.\n```json\n' + encoded + '\n```',
            'Final result:\n<AnalysisBrief>\n' + encoded +
            '\n</AnalysisBrief>',
            'Evidence collected. Result follows: ' + encoded,
        ]
        for text in variants:
            with self.subTest(text=text[:30]):
                recovered = recover_analysis_brief_text(text)
                value = (recovered.model_dump() if hasattr(recovered, 'model_dump')
                         else recovered)
                self.assertEqual(value, payload)

    def test_recover_analysis_brief_handles_braces_inside_strings(self):
        payload = {
            'vulnerability_summary': 'Input {value} reaches "unsafe" code.',
            'evidence': [{
                'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                'start_line': 1, 'end_line': 1,
            }],
        }
        recovered = recover_analysis_brief_text(
            'Result: ' + json.dumps(payload))
        self.assertEqual(recovered, payload)

    def test_source_readonly_and_work_writable(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = ReadOnlySourceBackend(root_dir=tmp, virtual_mode=True)
            self.assertIsNotNone(backend.write('/buggy/a.java', 'bad').error)
            self.assertIsNotNone(backend.edit('/fixed/a.java', 'a', 'b').error)
            self.assertIsNone(backend.write('/work/note.txt', 'notes').error)
            self.assertEqual((Path(tmp) / 'work/note.txt').read_text(), 'notes')
            with self.assertRaises(ValueError):
                backend.write('/work/../buggy/a.java', 'bad')

    def test_framework_model_uses_gateway(self):
        seen = []

        def call(messages, tools, phase):
            seen.append((messages, tools, phase))
            return AIMessage(content='complete')

        model = TrackedChatModel(gateway=SimpleNamespace(call=call))
        self.assertEqual(model.invoke([HumanMessage(content='x')]).content, 'complete')
        self.assertEqual(seen[0][2], 'analysis')

    def test_brief_rejects_model_generated_code_and_bad_range(self):
        base = {'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                'start_line': 1, 'end_line': 2}
        with self.assertRaises(ValidationError):
            AnalysisBrief.model_validate({
                'vulnerability_summary': 'summary',
                'evidence': [{**base, 'code': 'untrusted'}],
            })
        with self.assertRaises(ValidationError):
            AnalysisBrief.model_validate({
                'vulnerability_summary': 'summary',
                'evidence': [{**base, 'start_line': 3}],
            })

    def test_static_evidence_and_composer_constraints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, output = root / 'repo', root / 'output'
            repo.mkdir()
            output.mkdir()

            def git(*args):
                return subprocess.check_output(
                    ['git', '-C', str(repo), *args], text=True).strip()

            git('init', '-q')
            git('config', 'user.email', 'tests@example.invalid')
            git('config', 'user.name', 'Tests')
            (repo / 'A.java').write_text('class A {\n  void unsafe() {}\n}\n')
            git('add', 'A.java')
            git('commit', '-qm', 'buggy')
            buggy = git('rev-parse', 'HEAD')
            (repo / 'A.java').write_text('class A {\n}\n')
            git('commit', '-qam', 'fix')
            fixed = git('rev-parse', 'HEAD')

            task = SimpleNamespace(repo_path=str(repo), buggy_commit=buggy,
                                   fix_commit=fixed, output_dir=str(output))
            registry = EvidenceRegistry(task)
            raw = {
                'vulnerability_summary': 'An unsafe operation is removed by the fix.',
                'evidence': [
                    {'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                     'start_line': 1, 'end_line': 3},
                    {'id': 'E2', 'revision': 'fix', 'file': 'A.java',
                     'start_line': 1, 'end_line': 2},
                ],
            }
            brief = validate_brief(raw, registry)
            self.assertEqual(registry.entries['E1']['code'],
                             'class A {\n  void unsafe() {}\n}\n')
            spec = finalize(raw, brief, registry)
            self.assertEqual(set(spec), {'vulnerability_summary', 'evidence'})
            self.assertEqual([entry['id'] for entry in spec['evidence']], ['E1', 'E2'])

            changed = {**raw, 'evidence': [{**raw['evidence'][0], 'start_line': 2}]}
            with self.assertRaises(SpecValidationError):
                finalize(changed, brief, registry)
            invented = {**raw, 'evidence': [{
                'id': 'E9', 'revision': 'buggy', 'file': 'A.java',
                'start_line': 1, 'end_line': 1,
            }]}
            with self.assertRaises(SpecValidationError):
                finalize(invented, brief, registry)

    def test_explorer_prompt_is_task_independent(self):
        prompt = explorer_system_prompt()
        self.assertNotIn('CVE-', prompt)
        self.assertNotIn('fix_commit_message.txt', prompt)
        self.assertNotIn('analysis_kind', prompt)

        agent = AnalysisAgent.__new__(AnalysisAgent)
        agent.task = SimpleNamespace(fix_commit_message='update "quoted" version')
        request = agent._initial_request('')
        self.assertIn('update \\"quoted\\" version', request)
        self.assertNotIn('fix_commit_message.txt', request)

        current_spec = {
            'vulnerability_summary': 'Unsafe path reaches a file operation.',
            'evidence': [{
                'id': 'E1', 'revision': 'buggy', 'file': 'A.java',
                'start_line': 2, 'end_line': 3, 'code': 'sink(path);\n',
            }],
        }
        refresh = agent._evidence_refresh_request(
            current_spec, 'Add the caller that constructs path.', 2)
        self.assertIn('Request number: 2', refresh)
        self.assertIn('Add the caller that constructs path.', refresh)
        self.assertIn('"vulnerability_summary"', refresh)
        self.assertIn('sink(path)', refresh)
        self.assertIn('complete updated AnalysisBrief', refresh)

    def test_cve_metadata_is_loaded_exactly_and_rendered_dynamically(self):
        with tempfile.TemporaryDirectory() as tmp:
            dataset = Path(tmp)
            (dataset / 'project_info.csv').write_text(
                'cve_id,cwe_id,cwe_name,advisory_id\n'
                'CVE-2022-25842,CWE-022,Path Traversal,GHSA-test\n')
            (dataset / 'cve_info.json').write_text(json.dumps({
                '_meta': {'schema_version': 1, 'generated_at': 'cve-time'},
                'items': {'CVE-2022-25842': {
                    'description': 'Archive entries can escape the extraction directory.',
                    'published_date': '2022-01-01',
                    'modified_date': '2022-02-01',
                    'nvd_cwe_ids': ['CWE-22'],
                }},
            }))
            (dataset / 'cwe_info.json').write_text(json.dumps({
                '_meta': {'schema_version': 1, 'generated_at': 'cwe-time',
                          'catalog_version': '5.0'},
                'items': {'CWE-22': {
                    'name': 'Improper Limitation of a Pathname',
                    'description': 'A pathname can resolve outside a restricted directory.',
                    'extended_description': 'Dot-dot segments can escape the parent.',
                    'catalog_present': True,
                }},
            }))
            task = SimpleNamespace(input_kind='cve', cve_id='CVE-2022-25842',
                                   dataset_dir=str(dataset),
                                   fix_commit_message='remove unsafe unzip')
            metadata = load_vulnerability_metadata(task)
            self.assertEqual(metadata['cwe_id'], 'CWE-22')
            self.assertEqual(canonical_cwe_id('cwe-0022'), 'CWE-22')

            agent = AnalysisAgent.__new__(AnalysisAgent)
            agent.task = task
            agent.vulnerability_metadata = metadata
            request = agent._initial_request('')
            self.assertIn('## Vulnerability metadata', request)
            self.assertIn('Archive entries can escape', request)
            self.assertIn('A pathname can resolve outside', request)
            self.assertIn(
                'CWE-22 — Improper Limitation of a Pathname', request)
            self.assertNotIn('GHSA-test', request)
            self.assertNotIn('Dot-dot segments', request)
            self.assertLess(request.index('## Vulnerability metadata'),
                            request.index('## Commit message'))

            task.input_kind = 'commit'
            self.assertIsNone(load_vulnerability_metadata(task))
            self.assertEqual(prompt_section(None), '')

    def test_cve_metadata_is_optional_when_cache_entries_are_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            dataset = Path(tmp)
            (dataset / 'project_info.csv').write_text(
                'cve_id,cwe_id,cwe_name\nCVE-2022-25842,CWE-022,Path Traversal\n')
            (dataset / 'cve_info.json').write_text(json.dumps({
                '_meta': {'schema_version': 1}, 'items': {},
            }))
            (dataset / 'cwe_info.json').write_text(json.dumps({
                '_meta': {'schema_version': 1}, 'items': {'CWE-22': {}},
            }))
            task = SimpleNamespace(input_kind='cve', cve_id='CVE-2022-25842',
                                   dataset_dir=str(dataset))
            self.assertIsNone(load_vulnerability_metadata(task))

            (dataset / 'cwe_info.json').write_text(json.dumps({
                '_meta': {'schema_version': 1},
                'items': {'CWE-22': {
                    'name': 'Path Traversal',
                    'description': 'A path can escape its restricted directory.',
                }},
            }))
            metadata = load_vulnerability_metadata(task)
            self.assertEqual(metadata['cve_description'], '')
            rendered = prompt_section(metadata)
            self.assertNotIn('CVE description:', rendered)
            self.assertIn('CWE description:', rendered)

            with self.assertRaises(VulnerabilityMetadataError):
                canonical_cwe_id('not-a-cwe')

    def test_analysis_policy_blocks_exploration_tools_in_closing_phase(self):
        import time

        with tempfile.TemporaryDirectory() as tmp:
            limits = Limits(analysis_max_model_calls=30, analysis_max_tool_calls=60)
            llm = SimpleNamespace(counts={'analysis': 28}, deadline=time.time() + 60)
            policy = AnalysisPolicy(llm, limits, tmp)

            grep_tool = SimpleNamespace(name='grep')
            brief_tool = SimpleNamespace(name='AnalysisBrief')
            captured = {}

            class FakeRequest:
                tools = [grep_tool, brief_tool]
                messages = [HumanMessage(content='start')]

                def override(self, **kwargs):
                    captured.update(kwargs)
                    return self

            policy.wrap_model_call(FakeRequest(), lambda req: 'ok')
            # At left == 2 (counts == 28), only AnalysisBrief should remain bound
            self.assertEqual([t.name for t in captured['tools']], ['AnalysisBrief'])
            self.assertIn('FINAL SUBMISSION PHASE', captured['messages'][-1].content)

            # Even if the model hallucinates a grep tool call when left_after == 1, _tool_call blocks it
            llm.counts['analysis'] = 29
            executed = []
            msg = policy._tool_call(
                SimpleNamespace(tool_call={'name': 'grep', 'args': {'pattern': 'x'}, 'id': 'c1'}),
                lambda req: executed.append(req) or 'ran',
            )
            self.assertEqual(executed, [])
            self.assertIn('disabled', msg.content.lower())

            # AnalysisBrief itself must still be permitted even if tool_calls reached the limit
            policy.calls = 60
            res = policy._tool_call(
                SimpleNamespace(tool_call={'name': 'AnalysisBrief', 'args': {}, 'id': 'c2'}),
                lambda req: executed.append('brief') or 'submitted',
            )
            self.assertEqual(executed, ['brief'])
            self.assertEqual(res, 'submitted')

    def test_numbered_ro_reads_and_patch_diff_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'buggy' / 'src').mkdir(parents=True)
            (root / 'work').mkdir(parents=True)
            (root / 'input').mkdir(parents=True)
            (root / 'buggy' / 'src' / 'A.java').write_text('l1\nl2\nl3\nl4\n', encoding='utf-8')
            (root / 'work' / 'note.txt').write_text('w1\nw2\n', encoding='utf-8')
            (root / 'input' / 'patch.diff').write_text(
                'diff --git a/README.md b/README.md\n'
                '--- a/README.md\n'
                '+++ b/README.md\n'
                '-old\n'
                '+new\n'
                'diff --git a/src/main/java/Foo.java b/src/main/java/Foo.java\n'
                '--- a/src/main/java/Foo.java\n'
                '+++ b/src/main/java/Foo.java\n'
                '+check(x);\n'
                '+return;\n'
                'diff --git a/src/test/java/FooTest.java b/src/test/java/FooTest.java\n'
                '+assertTrue(true);\n',
                encoding='utf-8',
            )

            be_num = ReadOnlySourceBackend(root_dir=tmp, virtual_mode=True, number_ro_lines=True)
            ro_res = be_num.read('/buggy/src/A.java', offset=1, limit=2)
            self.assertEqual(ro_res.file_data['content'], '2 | l2\n3 | l3\n')
            # Writable /work files remain unnumbered
            work_res = be_num.read('/work/note.txt', offset=0, limit=5)
            self.assertEqual(work_res.file_data['content'], 'w1\nw2\n')
            # Default number_ro_lines=False preserves raw output for subclasses
            be_raw = ReadOnlySourceBackend(root_dir=tmp, virtual_mode=True)
            raw_res = be_raw.read('/buggy/src/A.java', offset=1, limit=2)
            self.assertEqual(raw_res.file_data['content'], 'l2\nl3\n')

            agent = AnalysisAgent.__new__(AnalysisAgent)
            agent.task = SimpleNamespace(fix_commit_message='Fix path check', workspace=tmp)
            req = agent._initial_request('')
            self.assertIn('## Patch file index (`/input/patch.diff`, 12 lines total)', req)
            self.assertIn('[doc/build] README.md (+1/-1) — patch.diff lines 1-5 (offset=0, limit=5)', req)
            self.assertIn('[src] src/main/java/Foo.java (+2/-0) — patch.diff lines 6-10 (offset=5, limit=5)', req)
            self.assertIn('[test] src/test/java/FooTest.java (+1/-0) — patch.diff lines 11-12 (offset=10, limit=2)', req)


if __name__ == '__main__':
    unittest.main()
