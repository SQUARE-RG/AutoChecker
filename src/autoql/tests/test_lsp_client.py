"""Unit tests for CodeQLLspClient and QueryAgent check_query integration."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import textwrap
import time
from types import SimpleNamespace
import unittest

from langchain_core.messages import AIMessage

from autoql.query_agent.graph import run_query
from autoql.query_agent.lsp_client import CodeQLLspClient, format_diagnostics
from autoql.query_agent.tools import RetrievalContext
from autoql.runtime import Limits


FAKE_LSP_SCRIPT = textwrap.dedent('''
import json, sys, time

def send(obj):
    raw = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(raw)}\\r\\n\\r\\n".encode("ascii") + raw)
    sys.stdout.buffer.flush()

def recv():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\\r\\n", b"\\n"):
            break
        k, v = line.decode("ascii").split(":", 1)
        headers[k.strip().lower()] = v.strip()
    n = int(headers["content-length"])
    return json.loads(sys.stdin.buffer.read(n).decode("utf-8"))

last_diags = []
while True:
    msg = recv()
    if msg is None:
        break
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
    elif method == "exit":
        break
    elif method in ("textDocument/didOpen", "textDocument/didChange"):
        if method == "textDocument/didOpen":
            uri = msg["params"]["textDocument"]["uri"]
            text = msg["params"]["textDocument"]["text"]
        else:
            uri = msg["params"]["textDocument"]["uri"]
            text = msg["params"]["contentChanges"][0]["text"]
            # Emulate CodeQL 2.23+ re-emitting stale previous diagnostics first (without version)!
            send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                  "params": {"uri": uri, "diagnostics": last_diags}})
            time.sleep(0.05)
        diags = []
        for idx, line in enumerate(text.splitlines()):
            if "badPred()" in line:
                diags.append({
                    "range": {"start": {"line": idx, "character": line.index("badPred()")},
                              "end": {"line": idx, "character": line.index("badPred()") + 9}},
                    "severity": 1,
                    "message": "badPred() cannot be resolved for type Member::Method",
                })
        last_diags = diags
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": uri, "diagnostics": diags}})
''')


class FakeLspClientForTest(CodeQLLspClient):
    """Subclass overriding command to spawn the deterministic Python fake LSP."""

    def __init__(self, pack_dir: Path, script_path: Path, **kwargs):
        super().__init__(pack_dir, **kwargs)
        self._script_path = script_path

    def _build_command(self) -> list[str]:
        return [sys.executable, '-u', str(self._script_path)]


class LspClientTests(unittest.TestCase):
    def test_dual_notification_settling_and_cache_and_clean_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / 'fake_lsp.py'
            script.write_text(FAKE_LSP_SCRIPT, encoding='utf-8')
            draft = root / 'draft.ql'

            broken = 'import java\nfrom Method m where m.badPred() select m, "x"\n'
            fixed = 'import java\nfrom Method m where m.fromSource() select m, "x"\n'
            draft.write_text(broken, encoding='utf-8')

            client = FakeLspClientForTest(root, script, quiet_window=0.15, diag_timeout=5.0)
            try:
                res1 = client.check(draft, broken)
                self.assertEqual(res1['backend'], 'lsp')
                self.assertFalse(res1['ok'])
                self.assertEqual(len(res1['errors']), 1)
                self.assertEqual(res1['errors'][0]['line'], 2)
                self.assertIn('badPred()', res1['errors'][0]['message'])

                # Identical text hits cache in 0ms
                res1_cached = client.check(draft, broken)
                self.assertEqual(res1_cached['elapsed_ms'], 0)
                self.assertFalse(res1_cached['ok'])

                # Fix the error: fake LSP emits stale error first, then clean [] 50ms later.
                # Quiet-window settling must return the settled 0-error result!
                draft.write_text(fixed, encoding='utf-8')
                res2 = client.check(draft, fixed)
                self.assertTrue(res2['ok'])
                self.assertEqual(res2['errors'], [])

                # Re-introduce error: fake LSP emits stale [] first, then error 50ms later.
                draft.write_text(broken, encoding='utf-8')
                res3 = client.check(draft, broken)
                self.assertFalse(res3['ok'])
                self.assertEqual(len(res3['errors']), 1)
            finally:
                proc = client._proc
                client.close()
                if proc is not None:
                    self.assertIsNotNone(proc.poll())

    def test_lsp_early_exit_falls_back_immediately_to_compiler(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            crashing = root / 'crash_lsp.py'
            crashing.write_text('import sys; sys.stderr.write("OOM\\n"); sys.exit(99)\n', encoding='utf-8')
            draft = root / 'draft.ql'
            draft.write_text('import java\nfrom Method m where m.badPred() select m, "x"\n', encoding='utf-8')

            class FakeFallbackCompiler:
                calls = 0
                def compile(self, path, label):
                    self.calls += 1
                    return {
                        'returncode': 2,
                        'stdout': '',
                        'stderr': f'ERROR: badPred() cannot be resolved ({path}:2,22-31)\n',
                    }

            fb = FakeFallbackCompiler()
            client = FakeLspClientForTest(root, crashing, fallback_compiler=fb, init_timeout=10.0)
            t0 = time.monotonic()
            res = client.check(draft, draft.read_text(encoding='utf-8'))
            elapsed = time.monotonic() - t0
            client.close()

            self.assertLess(elapsed, 3.0)
            self.assertEqual(fb.calls, 1)
            self.assertEqual(res['backend'], 'compile_fallback')
            self.assertFalse(res['ok'])
            self.assertEqual(res['errors'][0]['line'], 2)
            self.assertIn('badPred()', res['errors'][0]['message'])

    def test_format_diagnostics_clean_and_truncated(self):
        clean = format_diagnostics({'ok': True, 'backend': 'lsp', 'errors': [], 'warnings': [{'line': 5, 'col': 1, 'message': 'unused var'}], 'elapsed_ms': 420})
        self.assertIn('LSP check passed (420ms): 0 errors (1 warning(s))', clean)
        self.assertIn('Line 5, Col 1 [Warning]', clean)

        many_errs = [{'line': i, 'col': 1, 'message': f'err {i}'} for i in range(1, 26)]
        formatted = format_diagnostics({'ok': False, 'backend': 'lsp', 'errors': many_errs, 'warnings': [], 'elapsed_ms': 500}, max_errors=20)
        self.assertIn('found 25 error(s)', formatted)
        self.assertIn('5 more error(s) omitted', formatted)

    def test_query_graph_check_query_fixes_errors_within_attempt_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp, buggy_commit='oldcommit', fix_commit='newcommit',
                cve_id='private-label', buggy_db_path='old', fixed_db_path='new')

            bad_ql = (
                '/**\n * @name Test\n * @kind problem\n * @id autoql/test\n */\n'
                'import java\n'
                'from Method m where m.badPred() select m, "Test"\n'
            )

            class CountingCompiler:
                pack = root / 'ql'
                compile_calls = 0

                def compile(self, path, attempt):
                    self.compile_calls += 1
                    text = Path(path).read_text(encoding='utf-8')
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
                            'ok': False, 'backend': 'lsp', 'elapsed_ms': 300,
                            'errors': [{'line': 7, 'col': 23, 'message': 'badPred() cannot be resolved'}],
                            'warnings': [],
                        }
                    return {'ok': True, 'backend': 'lsp', 'elapsed_ms': 250, 'errors': [], 'warnings': []}

            class RecordingLLM:
                deadline = time.time() + 60
                def __init__(self, responses):
                    self.responses = iter(responses)
                    self.seen_tools = []
                    self.seen_messages = []
                def call(self, messages, tools, phase):
                    self.seen_tools.append([t.name for t in tools])
                    self.seen_messages.append(messages)
                    return next(self.responses)

            lsp = StubLsp()
            compiler = CountingCompiler()
            llm = RecordingLLM([
                AIMessage(content='', tool_calls=[{'id': 'w1', 'name': 'write_query', 'args': {'query_code': bad_ql}}]),
                AIMessage(content='', tool_calls=[{'id': 'c1', 'name': 'check_query', 'args': {}}]),
                AIMessage(content='', tool_calls=[{'id': 'e1', 'name': 'edit_query', 'args': {'old_string': 'badPred()', 'new_string': 'fromSource()'}}]),
                AIMessage(content='', tool_calls=[{'id': 'c2', 'name': 'check_query', 'args': {}}]),
                AIMessage(content='SUBMIT'),
            ])
            result = run_query(
                task,
                {'vulnerability_summary': 'Unsafe operation.', 'evidence': []},
                llm,
                RetrievalContext(root, Limits()),
                compiler,
                SimpleNamespace(evaluate=lambda *args: {'verified': True}),
                Limits(),
                lsp_client=lsp,
            )
            self.assertEqual(result['final_status'], 'query_verified')
            self.assertEqual(result['candidate_count'], 1)
            self.assertEqual(result['compile_repairs'], 0)
            self.assertEqual(compiler.compile_calls, 1)
            self.assertEqual(lsp.checks, 2)
            self.assertIn('check_query', llm.seen_tools[0])
            # Verify the LLM actually saw the LSP error message after c1 and 0 errors after c2
            tool_texts = [m.content for m in llm.seen_messages[-1] if getattr(m, 'type', '') == 'tool']
            self.assertTrue(any('badPred() cannot be resolved' in t for t in tool_texts))
            self.assertTrue(any('0 errors' in t for t in tool_texts))


if __name__ == '__main__':
    unittest.main()
