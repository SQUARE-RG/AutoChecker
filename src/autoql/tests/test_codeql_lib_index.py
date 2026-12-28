"""Unit tests for declaration-aware CodeQL library search and reading tools."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

from langchain_core.messages import AIMessage

from autoql.query_agent.codeql_lib_index import (
    CodeQLLibContext,
    CodeQLLibIndex,
    parse_ql_declarations,
)
from autoql.query_agent.graph import run_query
from autoql.query_agent.tools import RetrievalContext
from autoql.runtime import Limits


_SAMPLE_GUARDS_QLL = '''/**
 * Provides guard classes.
 */
import java

/** A guard expression controlling basic blocks. */
class Guard extends Expr {
  /** Holds if this guard controls `bb` when evaluating to `branch`. */
  predicate controls(BasicBlock bb, boolean branch) {
    // braces inside string "{" and comment } must not confuse parser
    exists(BasicBlock succ | succ.dominates(bb) and branch = true)
  }
}

/** A deliberately long predicate exceeding 30 lines to test range hints. */
private predicate longHelperPredicate(Expr a, Expr b) {
''' + '\n'.join(f'  a.toString() = "v{i}" or' for i in range(32)) + '''
  b = a
}
'''

_SAMPLE_SANITIZER_QLL = '''import java
import semmle.code.java.controlflow.Guards
import semmle.code.java.dataflow.DataFlow

/** Validates a callback string. */
private predicate callbackGuard(Guard g, Expr e, boolean branch) {
  g.(MethodCall).getMethod().hasName("isValidCallback") and
  e = g.(MethodCall).getArgument(0) and
  branch = true
}

class CallbackSanitizer extends DataFlow::Node {
  CallbackSanitizer() {
    this = DataFlow::BarrierGuard<callbackGuard/3>::getABarrierNode()
  }
}
'''

_SAMPLE_FORBIDDEN_QUERY_QLL = '''import java
module XssConfig implements DataFlow::ConfigSig {
  predicate isSource(DataFlow::Node s) { any() }
  predicate isSink(DataFlow::Node s) { any() }
}
'''

_SAMPLE_CONTROLFLOW_QLL = '''module Make {
  /** Guard check signature. */
  signature predicate guardChecksSig(Guard g, Expr e, boolean branch);
}
'''


def _build_fixture_packs(root: Path) -> tuple[Path, Path]:
    java_pack = root / 'qlpacks' / 'codeql' / 'java-all' / '7.7.2'
    cf_pack = root / 'qlpacks' / 'codeql' / 'controlflow' / '2.0.17'
    (java_pack / 'semmle' / 'code' / 'java' / 'controlflow').mkdir(parents=True)
    (java_pack / 'semmle' / 'code' / 'java' / 'security').mkdir(parents=True)
    (java_pack / 'semmle' / 'code' / 'java' / 'dataflow' / 'internal').mkdir(parents=True)
    (cf_pack / 'codeql' / 'controlflow').mkdir(parents=True)

    (java_pack / 'semmle' / 'code' / 'java' / 'controlflow' / 'Guards.qll').write_text(
        _SAMPLE_GUARDS_QLL, encoding='utf-8'
    )
    (java_pack / 'semmle' / 'code' / 'java' / 'security' / 'CallbackSanitizer.qll').write_text(
        _SAMPLE_SANITIZER_QLL, encoding='utf-8'
    )
    # Must be excluded by *Query.qll blocklist!
    (java_pack / 'semmle' / 'code' / 'java' / 'security' / 'XssQuery.qll').write_text(
        _SAMPLE_FORBIDDEN_QUERY_QLL, encoding='utf-8'
    )
    # Non-.qll file must also be excluded!
    (java_pack / 'semmle' / 'code' / 'java' / 'PrintAst.ql').write_text(
        'import java\nselect "x"\n', encoding='utf-8'
    )
    (java_pack / 'semmle' / 'code' / 'java' / 'dataflow' / 'internal' / 'DataFlowUtil.qll').write_text(
        'module BarrierGuard<guardChecksSig/3 guardChecks> {\n  Node getABarrierNode() { none() }\n}\n',
        encoding='utf-8',
    )
    (cf_pack / 'codeql' / 'controlflow' / 'Guards.qll').write_text(
        _SAMPLE_CONTROLFLOW_QLL, encoding='utf-8'
    )
    return java_pack, cf_pack


class CodeQLLibIndexTests(unittest.TestCase):
    def test_parse_ql_declarations_handles_strings_comments_and_nesting(self):
        decls = parse_ql_declarations(_SAMPLE_GUARDS_QLL.splitlines())
        names = [(d.kind, d.name, d.depth, d.parent_name) for d in decls]
        self.assertIn(('class', 'Guard', 0, ''), names)
        self.assertIn(('predicate', 'controls', 1, 'Guard'), names)
        self.assertIn(('predicate', 'longHelperPredicate', 0, ''), names)
        controls = next(d for d in decls if d.name == 'controls')
        self.assertIn('controls `bb`', controls.doc_summary)
        self.assertLessEqual(controls.line_count, 8)
        long_pred = next(d for d in decls if d.name == 'longHelperPredicate')
        self.assertGreater(long_pred.line_count, 30)

    def test_excludes_query_qll_and_blocks_traversal_and_provides_complete_short_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            java_pack, cf_pack = _build_fixture_packs(Path(tmp))
            idx = CodeQLLibIndex([('java-all', java_pack), ('controlflow', cf_pack)])
            paths = [f.logical_path for f in idx.files]
            self.assertTrue(any('CallbackSanitizer.qll' in p for p in paths))
            self.assertTrue(any('codeql/controlflow/Guards.qll' in p for p in paths))
            self.assertFalse(any('XssQuery.qll' in p for p in paths))
            self.assertFalse(any('PrintAst.ql' in p for p in paths))

            # Forbidden query file & path traversal strictly blocked
            self.assertIn('forbidden', idx.read_file('semmle/code/java/security/XssQuery.qll').lower())
            self.assertIn('forbidden', idx.read_file('semmle/code/java/PrintAst.ql').lower())
            self.assertIn('Invalid library path', idx.read_file('/etc/passwd'))
            self.assertIn('Invalid library path', idx.read_file('../XssQuery.qll'))

            # Batch search returns short complete declaration block + generic signature with warning
            res = idx.search(['BarrierGuard<', 'guardChecksSig'])
            self.assertIn('Complete `predicate CallbackSanitizer`', res)
            self.assertIn('DataFlow::BarrierGuard<callbackGuard/3>::getABarrierNode()', res)
            self.assertIn('signature predicate guardChecksSig(Guard g, Expr e, boolean branch);', res)
            self.assertIn('import the public `semmle.code.java.*` wrapper', res)

            # Long declaration returns exact read_codeql_lib range hint
            long_res = idx.search('v15')
            self.assertIn('longHelperPredicate', long_res)
            self.assertIn('read_codeql_lib(', long_res)

            # Outline mode lists symbols & line ranges
            outline = idx.read_file('semmle/code/java/controlflow/Guards.qll', mode='outline')
            self.assertIn('class Guard extends Expr', outline)
            self.assertIn('predicate controls(BasicBlock bb, boolean branch)', outline)
            self.assertIn('longHelperPredicate', outline)

            # Internal module warns against direct import
            internal_res = idx.read_file('semmle/code/java/dataflow/internal/DataFlowUtil.qll')
            self.assertIn('do not import internal modules directly', internal_res)

    def test_stage1_wires_lib_tools_and_enforces_closeout_soft_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            java_pack, _ = _build_fixture_packs(root)
            task = SimpleNamespace(
                output_dir=str(root / 'run'), buggy_commit='a' * 40, fix_commit='b' * 40,
                cve_id='CVE-LIB-TEST', buggy_db_path='old', fixed_db_path='new',
            )
            (root / 'run').mkdir()
            valid_ql = (
                '/**\n * @name LibTest\n * @kind problem\n * @id autoql/lib-test\n */\n'
                'import java\nfrom Method m where m.fromSource() select m, "ok"\n'
            )

            class CompilerWithPack:
                pack = root / 'run' / 'ql'
                def __init__(self, jp):
                    self.java_pack = jp
                def compile(self, *args):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}
                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            class FakeLLM:
                deadline = time.time() + 60
                def __init__(self, responses):
                    self.responses = iter(responses)
                    self.seen = []
                    self.seen_tools = []
                def call(self, messages, tools, phase):
                    self.seen.append(messages)
                    self.seen_tools.append([t.name for t in tools])
                    return next(self.responses)

            # max_calls=3 -> draft_reserve=2 -> retrieval_close_at=1 (turn 0 open, turns 1-2 closed)
            limits = Limits(query_model_calls_per_attempt=3)
            llm = FakeLLM([
                AIMessage(content='', tool_calls=[{
                    'id': 'l1', 'name': 'search_codeql_lib',
                    'args': {'queries': ['BarrierGuard<']},
                }]),
                # Turn 1 (closed): trying read_codeql_lib MUST be soft-refused without mutating tools
                AIMessage(content='', tool_calls=[{
                    'id': 'l2', 'name': 'read_codeql_lib',
                    'args': {'path': 'semmle/code/java/controlflow/Guards.qll', 'mode': 'outline'},
                }]),
                AIMessage(content='', tool_calls=[{
                    'id': 'w1', 'name': 'write_query', 'args': {'query_code': valid_ql},
                }]),
            ])
            state = run_query(
                task, {'vulnerability_summary': 'Test', 'evidence': []},
                llm, RetrievalContext(root / 'run', limits),
                CompilerWithPack(java_pack),
                SimpleNamespace(evaluate=lambda *a: {'verified': True}),
                limits,
            )
            self.assertEqual(state['final_status'], 'query_verified')
            self.assertIn('search_codeql_lib', llm.seen_tools[0])
            self.assertIn('read_codeql_lib', llm.seen_tools[0])
            # Fixed tools invariant across all turns (KV-Cache preserved)
            self.assertTrue(all(t == llm.seen_tools[0] for t in llm.seen_tools))
            # Turn 0 retrieved callbackGuard; Turn 1 was soft-refused
            self.assertIn('callbackGuard/3', str(llm.seen[1][-2].content))
            self.assertTrue(any('Tool `read_codeql_lib` was not executed' in str(m.content) for m in llm.seen[2]))

    def test_multi_token_keyword_strip_and_relaxed_path_filter_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            java_pack, cf_pack = _build_fixture_packs(Path(tmp))
            idx = CodeQLLibIndex([('java-all', java_pack), ('controlflow', cf_pack)])

            # 1. Keyword-prefixed single symbol ('class Guard instanceof' -> Guard)
            res_kw = idx.search('class Guard instanceof')
            self.assertIn('class Guard extends Expr', res_kw)

            # 2. Multi-token class + member predicate query ('Guard controls')
            res_mt = idx.search('Guard controls')
            self.assertIn('predicate controls', res_mt)
            self.assertIn('in `Guard`', res_mt)

            # 3. Over-narrow path_filter automatically expands across sibling packs
            res_pf = idx.search('guardChecksSig', path_filter='java-all:semmle/code/java/security')
            self.assertIn('signature predicate guardChecksSig', res_pf)
            self.assertIn('expanded to all standard libraries', res_pf)

            # 4. Forbidden *Query.qll search explicitly blocked even with fallback
            res_forb = idx.search('XssQuery.qll')
            self.assertIn('excluded by the library boundary policy', res_forb)
            self.assertNotIn('XssConfig', res_forb)

    def test_real_installed_java_all_pack_smoke(self):
        real_java_pack = Path('/opt/codeql-bundle-2.23.3/qlpacks/codeql/java-all/7.7.2')
        if not real_java_pack.is_dir():
            self.skipTest('Local CodeQL bundle 2.23.3 not present')
        ctx = CodeQLLibContext.from_codeql(SimpleNamespace(java_pack=real_java_pack))
        self.assertTrue(ctx.available)
        self.assertGreater(len(ctx.index.files), 350)
        self.assertFalse(any(f.abs_path.name.endswith('Query.qll') for f in ctx.index.files))

        res = ctx.index.search(['BarrierGuard<', 'guardChecksSig'])
        self.assertIn('DataFlow::BarrierGuard<', res)
        self.assertIn('signature predicate guardChecksSig(Guard g, Expr e, boolean branch)', res)

        # Real multi-token queries that previously returned 0 matches
        res_if = ctx.index.search('IfStmt getThen getElse')
        self.assertIn('getThen', res_if)
        self.assertIn('in `IfStmt`', res_if)
        res_block = ctx.index.search('class Block getStmt getNumStmt')
        self.assertIn('BlockStmt', res_block)
        res_rt = ctx.index.search('RefType getASourceSupertype getAnAncestor')
        self.assertIn('getAnAncestor', res_rt)
        res_bg = ctx.index.search('class BarrierGuard', path_filter='java-all:semmle/code/java')
        self.assertIn('BarrierGuard', res_bg)


if __name__ == '__main__':
    unittest.main()
