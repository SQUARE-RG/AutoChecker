"""Unit tests for the V2 MaD-guided 13-strategy variant generation & packed evaluation architecture."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from langchain_core.messages import AIMessage

from autoql.query_agent.graph import _orig_non_target_alert_count, _query_rank, run_query
from autoql.query_agent.nodes import extract_query
from autoql.query_agent.prompt_renderer import (
    GENERALIZATION_REQUIREMENTS_BLOCK,
    SEMANTIC_REPAIR_WITH_QUICK_EVAL_SYSTEM_PROMPT,
    render,
)
from autoql.query_agent.tools import RetrievalContext
from autoql.runtime import Limits, compute_deadline, remaining
from autoql.variant_gen.mad_index import (
    build_mad_hints_for_seed,
    build_mad_index,
    find_compatible_mad_candidates,
    lookup_mad_kind,
)
from autoql.variant_gen.orchestrator import build_full_generalization_gate
from autoql.variant_gen.packed_builder import (
    BatchVariantWorkspaceBackend,
    PackedVariantDBBuilder,
    SingleVariantVerifier,
)
from autoql.variant_gen.seed_extractor import (
    _index_jar_classes_with_majors,
    _pick_best_jar,
    filter_compatible_jars,
    jdk_to_bytecode_major,
    parse_jdk_major_version,
)
from autoql.variant_gen.strategy_planner import (
    StrategyPlanner,
    VariantCritic,
    build_fallback_variant_plan,
)
from autoql.variant_gen.strategy_registry import (
    ACTIVE_V2_STRATEGIES,
    DEFERRED_V2_STRATEGIES,
    STRATEGY_REGISTRY,
    enforce_eight_slot_policy,
    is_neutral_variant_class_name,
)
from autoql.variant_gen.variant_evaluator import evaluate_query_on_packed_suite
from autoql.variant_gen.variant_prompts import VariantTarget
from autoql.variant_gen.variant_verifier import resolve_variant_target


def _make_fake_class_bytes(major: int) -> bytes:
    # CAFEBABE + minor(0) + major
    return b'\xca\xfe\xba\xbe' + struct.pack('>HH', 0, major) + b'\x00\x01'


def _write_synthetic_jar(path: Path, class_paths: list[str], major: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as zf:
        for cp in class_paths:
            zf.writestr(cp, _make_fake_class_bytes(major))


def _make_ql_block(body: str, tag: str = 't') -> str:
    return (
        '```query\n'
        f'/** @name Test-{tag}\n'
        f' * @description Test query {tag}.\n'
        ' * @kind problem\n'
        ' * @problem.severity warning\n'
        f' * @id autoql/test-{tag}\n'
        ' */\n'
        f'{body}\n'
        '```'
    )


class FakeLLM:
    def __init__(self, responses):
        self.deadline = time.time() + 120
        self.responses = iter(responses)
        self.calls = 0

    def call(self, messages, tools, phase):
        self.calls += 1
        return next(self.responses)


class JdkJarFilteringTests(unittest.TestCase):
    def test_parse_jdk_major_and_bytecode_major(self):
        self.assertEqual(parse_jdk_major_version(8), 8)
        self.assertEqual(parse_jdk_major_version('1.8'), 8)
        self.assertEqual(parse_jdk_major_version('1.8.0_392'), 8)
        self.assertEqual(parse_jdk_major_version('11.0.21-tem'), 11)
        self.assertEqual(parse_jdk_major_version('17.0.10-tem'), 17)
        self.assertIsNone(parse_jdk_major_version(None))

        self.assertEqual(jdk_to_bytecode_major(8), 52)
        self.assertEqual(jdk_to_bytecode_major(11), 55)
        self.assertEqual(jdk_to_bytecode_major(17), 61)

    def test_jar_indexing_and_version_filtering_excludes_newer_bytecode(self):
        with tempfile.TemporaryDirectory() as tmp:
            m2 = Path(tmp) / 'm2'
            jar8 = m2 / 'org' / 'example' / 'demo' / '1.0' / 'demo-1.0.jar'
            jar17 = m2 / 'org' / 'example' / 'demo' / '2.0' / 'demo-2.0.jar'
            jar17_only = m2 / 'org' / 'future' / 'mod' / '3.0' / 'mod-3.0.jar'

            _write_synthetic_jar(jar8, ['org/example/Foo.class'], major=52)
            _write_synthetic_jar(jar17, ['org/example/Foo.class'], major=61)
            _write_synthetic_jar(jar17_only, ['org/future/Bar.class'], major=61)

            index, majors = _index_jar_classes_with_majors([jar8, jar17, jar17_only])
            self.assertEqual(majors[str(jar8)], 52)
            self.assertEqual(majors[str(jar17)], 61)
            self.assertEqual(majors[str(jar17_only)], 61)

            # JDK 8 target (major <= 52): picks jar8 over jar17, excludes jar17_only
            compat8 = filter_compatible_jars(
                [str(jar17), str(jar8)], jar_majors=majors, max_bytecode_major=52,
            )
            self.assertEqual(compat8, [str(jar8)])

            picked8 = _pick_best_jar(
                index['org.example.Foo'],
                qname='org.example.Foo',
                preferred_tokens=set(),
                jar_majors=majors,
                max_bytecode_major=52,
            )
            self.assertEqual(picked8, str(jar8))

            picked_future_on_8 = _pick_best_jar(
                index['org.future.Bar'],
                qname='org.future.Bar',
                preferred_tokens=set(),
                jar_majors=majors,
                max_bytecode_major=52,
            )
            self.assertIsNone(picked_future_on_8)

            # JDK 17 target (major <= 61): jar17_only becomes available
            picked_future_on_17 = _pick_best_jar(
                index['org.future.Bar'],
                qname='org.future.Bar',
                preferred_tokens=set(),
                jar_majors=majors,
                max_bytecode_major=61,
            )
            self.assertEqual(picked_future_on_17, str(jar17_only))

    def test_pick_best_jar_prefers_newer_compatible_api_versions_and_matching_group(self):
        servlet_candidates = [
            '/root/.m2/repository/javax/servlet/servlet-api/2.5/servlet-api-2.5.jar',
            '/root/.m2/repository/javax/servlet/javax.servlet-api/3.1.0/javax.servlet-api-3.1.0.jar',
            '/root/.m2/repository/javax/servlet/javax.servlet-api/4.0.1/javax.servlet-api-4.0.1.jar',
            '/root/.m2/repository/org/mortbay/jetty/servlet-api-2.5/6.1.14/servlet-api-2.5-6.1.14.jar',
            '/root/.m2/repository/org/eclipse/jetty/toolchain/jetty-servlet-api/4.0.6/jetty-servlet-api-4.0.6.jar',
        ]
        majors = {
            servlet_candidates[0]: 49,
            servlet_candidates[1]: 51,
            servlet_candidates[2]: 52,
            servlet_candidates[3]: 48,
            servlet_candidates[4]: 55,  # JDK 11 only
        }
        picked_servlet = _pick_best_jar(
            servlet_candidates,
            preferred_tokens={'spark'},
            qname='javax.servlet.http.HttpServletRequest',
            jar_majors=majors,
            max_bytecode_major=52,
        )
        self.assertEqual(picked_servlet, servlet_candidates[2])

        # Multi-digit newer version beats shorter older version (2.18.3 > 2.3.1)
        jackson_candidates = [
            '/root/.m2/repository/com/fasterxml/jackson/core/jackson-databind/2.3.1/jackson-databind-2.3.1.jar',
            '/root/.m2/repository/com/fasterxml/jackson/core/jackson-databind/2.18.3/jackson-databind-2.18.3.jar',
            '/root/.m2/repository/com/fasterxml/jackson/core/jackson-databind/2.19.0-RC1/jackson-databind-2.19.0-RC1.jar',
        ]
        picked_jackson = _pick_best_jar(
            jackson_candidates,
            preferred_tokens=set(),
            qname='com.fasterxml.jackson.databind.ObjectMapper',
        )
        self.assertEqual(picked_jackson, jackson_candidates[1])

        # Exact artifact match commons-logging 1.3.5 beats legacy commons-logging-api 1.1
        jcl_candidates = [
            '/root/.m2/repository/commons-logging/commons-logging-api/1.1/commons-logging-api-1.1.jar',
            '/root/.m2/repository/commons-logging/commons-logging/1.3.5/commons-logging-1.3.5.jar',
        ]
        picked_jcl = _pick_best_jar(
            jcl_candidates,
            preferred_tokens=set(),
            qname='org.apache.commons.logging.Log',
        )
        self.assertEqual(picked_jcl, jcl_candidates[1])

    def test_worktree_declared_versions_and_repo_maven_classpath_priority(self):
        from autoql.variant_gen.seed_extractor import (
            _assemble_side_classpath,
            extract_worktree_declared_versions,
        )

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / 'repo'
            wt.mkdir()
            (wt / 'pom.xml').write_text(
                """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <properties>
    <snakeyaml.version>1.29</snakeyaml.version>
  </properties>
  <dependencies>
    <dependency>
      <groupId>org.yaml</groupId>
      <artifactId>snakeyaml</artifactId>
      <version>${snakeyaml.version}</version>
    </dependency>
  </dependencies>
</project>
""",
                encoding='utf-8',
            )
            (wt / 'build.gradle').write_text(
                'dependencies { implementation "org.slf4j:slf4j-api:1.7.13" }\n',
                encoding='utf-8',
            )
            declared = extract_worktree_declared_versions(wt)
            self.assertEqual(declared.get('snakeyaml'), {'1.29'})
            self.assertEqual(declared.get('slf4j-api'), {'1.7.13'})

            # Declared 1.29 beats breaking major 2.3 (exact match); if 1.29 is absent,
            # same-major 1.30 still beats breaking major 2.3!
            yaml_cands = [
                '/root/.m2/repository/org/yaml/snakeyaml/1.29/snakeyaml-1.29.jar',
                '/root/.m2/repository/org/yaml/snakeyaml/1.30/snakeyaml-1.30.jar',
                '/root/.m2/repository/org/yaml/snakeyaml/2.3/snakeyaml-2.3.jar',
            ]
            self.assertEqual(
                _pick_best_jar(yaml_cands, set(), qname='org.yaml.snakeyaml.Yaml', preferred_versions=declared),
                yaml_cands[0],
            )
            self.assertEqual(
                _pick_best_jar(yaml_cands[1:], set(), qname='org.yaml.snakeyaml.Yaml', preferred_versions=declared),
                yaml_cands[1],
            )
            # Without repo declaration (e.g. V2 variant introducing a new library), newest compatible wins
            self.assertEqual(
                _pick_best_jar(yaml_cands, set(), qname='org.yaml.snakeyaml.Yaml'),
                yaml_cands[2],
            )

            # Precomputed exact Maven classpath takes precedence over global jar_index
            exact_jar = '/root/.m2/repository/org/yaml/snakeyaml/1.26/snakeyaml-1.26.jar'
            cp, rep = _assemble_side_classpath(
                side='buggy',
                worktree=None,
                external_types=['org.yaml.snakeyaml.Yaml'],
                jar_index={'org.yaml.snakeyaml.Yaml': yaml_cands},
                jdk_major=8,
                preferred_tokens=set(),
                precomputed_worktree=([], [], {}),
                precomputed_extra={},
                precomputed_repo_deps=({'org.yaml.snakeyaml.Yaml': [exact_jar]}, {}),
                preferred_versions={},
            )
            self.assertIn(exact_jar, cp)
            self.assertEqual(rep['exact_worktree'][0]['source_kind'], 'repo_maven_classpath')
            self.assertEqual(rep['heuristic_cache_jar'], [])


class MadIndexAndSourceRegimeTests(unittest.TestCase):
    def _build_synthetic_mad_index(self, root: Path) -> dict:
        ext_dir = root / 'ext'
        ext_dir.mkdir(parents=True, exist_ok=True)
        (ext_dir / 'sample.model.yml').write_text(
            """extensions:
  - addsTo:
      pack: codeql/java-all
      extensible: sourceModel
    data:
      - ["javax.servlet.http", "HttpServletRequest", True, "getParameter", "(String)", "", "ReturnValue", "remote", "manual"]
      - ["java.net.http", "HttpResponse", True, "body", "()", "", "ReturnValue", "remote", "manual"]
  - addsTo:
      pack: codeql/java-all
      extensible: sinkModel
    data:
      - ["java.io", "File", True, "exists", "()", "", "Argument[this]", "path-injection", "manual"]
      - ["java.io", "File", True, "isDirectory", "()", "", "Argument[this]", "path-injection", "manual"]
      - ["java.io", "File", True, "setExecutable", "(boolean)", "", "Argument[this]", "path-injection", "manual"]
      - ["java.io", "FileOutputStream", True, "FileOutputStream", "(File)", "", "Argument[0]", "path-injection", "manual"]
      - ["java.io", "FileOutputStream", True, "FileOutputStream", "(String)", "", "Argument[0]", "path-injection", "manual"]
      - ["java.nio.file", "Files", False, "newOutputStream", "(Path,OpenOption[])", "", "Argument[0]", "path-injection", "manual"]
      - ["org.apache.commons.io", "FileUtils", False, "writeByteArrayToFile", "(File,byte[])", "", "Argument[0]", "path-injection", "manual"]
      - ["org.future.lib", "NewWriter", False, "write", "(String)", "", "Argument[0]", "path-injection", "manual"]
      - ["java.lang", "Runtime", False, "exec", "(String)", "", "Argument[0]", "command-injection", "manual"]
      - ["java.lang", "ProcessBuilder", False, "ProcessBuilder", "(String[])", "", "Argument[0]", "command-injection", "manual"]
      - ["java.lang", "ProcessBuilder", False, "command", "(List)", "", "Argument[0]", "command-injection", "manual"]
""",
            encoding='utf-8',
        )
        return build_mad_index(ext_dir)

    def test_mad_lookup_and_compatible_candidate_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx = self._build_synthetic_mad_index(root)
            self.assertEqual(len(idx['sink_models']), 11)
            self.assertEqual(len(idx['source_models']), 2)

            hits = lookup_mad_kind(
                {
                    'exact_types': ['java.io.FileOutputStream'],
                    'wildcard_pkgs': [],
                    'simple_to_pkgs': {'FileOutputStream': ['java.io']},
                    'constructors': ['FileOutputStream'],
                    'method_names': [],
                    'qualified_calls': [],
                },
                idx,
            )
            self.assertEqual(hits['detected_sink_kind'], 'path-injection')

            jar8 = '/m2/commons-io-2.11.jar'
            jar17 = '/m2/future-lib-2.0.jar'
            jar_index = {
                'org.apache.commons.io.FileUtils': [jar8],
                'org.future.lib.NewWriter': [jar17],
            }
            jar_majors = {jar8: 52, jar17: 61}

            # cross_library on JDK 8: JDK Files.newOutputStream first, jar8 second, jar17 excluded!
            cands_k3 = find_compatible_mad_candidates(
                'sinkModel',
                'path-injection',
                mad_index=idx,
                target_jdk_major=8,
                jar_index=jar_index,
                jar_majors=jar_majors,
                mode='cross_library',
                orig_pkg='java.io',
                orig_type='FileOutputStream',
            )
            types_k3 = [(c['pkg'], c['type'], c['origin']) for c in cands_k3]
            self.assertEqual(types_k3[0], ('java.nio.file', 'Files', 'jdk'))
            self.assertIn(('org.apache.commons.io', 'FileUtils', 'jar'), types_k3)
            self.assertNotIn(('org.future.lib', 'NewWriter', 'jar'), types_k3)

            # sibling_overload for FileOutputStream returns FileOutputStream entries
            cands_k1 = find_compatible_mad_candidates(
                'sinkModel',
                'path-injection',
                mad_index=idx,
                target_jdk_major=8,
                jar_index=jar_index,
                jar_majors=jar_majors,
                mode='sibling_overload',
                orig_pkg='java.io',
                orig_type='FileOutputStream',
            )
            self.assertTrue(all(c['type'] == 'FileOutputStream' for c in cands_k1))

            # subtype_capable returns extensible=True (FileOutputStream), excludes extensible=False (Files)
            cands_k2 = find_compatible_mad_candidates(
                'sinkModel',
                'path-injection',
                mad_index=idx,
                target_jdk_major=8,
                jar_index=jar_index,
                jar_majors=jar_majors,
                mode='subtype_capable',
            )
            self.assertTrue(any(c['type'] == 'FileOutputStream' for c in cands_k2))
            self.assertFalse(any(c['type'] == 'Files' for c in cands_k2))

            # JDK 8 excludes java.net.http; JDK 11 includes java.net.http
            src_jdk8 = find_compatible_mad_candidates(
                'sourceModel', 'remote', mad_index=idx, target_jdk_major=8, jar_index={}, jar_majors={},
            )
            src_jdk11 = find_compatible_mad_candidates(
                'sourceModel', 'remote', mad_index=idx, target_jdk_major=11, jar_index={}, jar_majors={},
            )
            self.assertFalse(any(c['pkg'] == 'java.net.http' for c in src_jdk8))
            self.assertTrue(any(c['pkg'] == 'java.net.http' for c in src_jdk11))

    def test_source_semantics_dichotomy_zipslip_vs_cmdi_with_ioexception(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx = self._build_synthetic_mad_index(root)
            seed_env = {
                'sides': {'buggy': {'jdk_major': 8}},
                'jar_index': {},
                'jar_majors': {},
                'preferred_tokens': set(),
            }

            # Case 1: ZipSlip with ZipEntry + FileOutputStream + throws IOException
            zip_src = root / 'zip_seed'
            zip_src.mkdir()
            (zip_src / 'Unzipper.java').write_text(
                """package com.demo;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.util.zip.ZipEntry;
public class Unzipper {
    public void extract(ZipEntry entry, File dir) throws IOException {
        File out = new File(dir, entry.getName());
        new FileOutputStream(out).close();
    }
}
""",
                encoding='utf-8',
            )
            zip_hints = build_mad_hints_for_seed(
                seed_buggy_src=zip_src, seed_env=seed_env, mad_index=idx,
            )
            self.assertEqual(zip_hints['source_semantics_class'], 'domain_artifact_source')
            self.assertFalse(zip_hints['allow_generic_source_swap'])
            self.assertEqual(zip_hints['detected_sink_kind'], 'path-injection')
            self.assertIn('archive_entry', zip_hints['domain_source_hints'])
            self.assertNotIn('exception_info', zip_hints['domain_source_hints'])

            # Case 2: Framework private entry (@DataBoundConstructor) + apiKey param + Runtime.exec + throws IOException
            cmd_src = root / 'cmd_seed'
            cmd_src.mkdir()
            (cmd_src / 'Builder.java').write_text(
                """package com.demo;
import java.io.IOException;
public class Builder {
    private final String cmd;
    private final String apiKey;
    public Builder(String cmd, String apiKey) { this.cmd = cmd; this.apiKey = apiKey; }
    public void run() throws IOException {
        Runtime.getRuntime().exec(this.cmd + this.apiKey);
    }
}
""",
                encoding='utf-8',
            )
            cmd_hints = build_mad_hints_for_seed(
                seed_buggy_src=cmd_src, seed_env=seed_env, mad_index=idx,
            )
            self.assertEqual(cmd_hints['source_semantics_class'], 'generic_user_input_proxy')
            self.assertTrue(cmd_hints['allow_generic_source_swap'])
            self.assertEqual(cmd_hints['detected_sink_kind'], 'command-injection')
            self.assertEqual(cmd_hints['domain_source_hints'], [])
            # Non-subclassable JDK classes (Runtime / ProcessBuilder) must not appear in K2
            k2_types = {c['type'] for c in cmd_hints['compatible_candidates']['K2']}
            self.assertNotIn('Runtime', k2_types)
            self.assertNotIn('ProcessBuilder', k2_types)

    def test_low_priority_file_checks_do_not_outrank_command_injection_and_multi_kind_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx = self._build_synthetic_mad_index(root)
            seed_env = {
                'sides': {'buggy': {'jdk_major': 8}},
                'jar_index': {},
                'jar_majors': {},
                'preferred_tokens': set(),
            }
            # Mirrors CVE-2017-1000487: 3 low-priority File metadata checks + 1 real Runtime.exec sink
            src = root / 'mixed_seed'
            src.mkdir()
            (src / 'Runner.java').write_text(
                """package com.demo;
import java.io.File;
import java.io.IOException;
public class Runner {
    public void execTool(File bin, String arg) throws IOException {
        if (bin.exists() && !bin.isDirectory()) {
            bin.setExecutable(true);
            Runtime.getRuntime().exec(bin.getPath() + " " + arg);
        }
    }
}
""",
                encoding='utf-8',
            )
            hints = build_mad_hints_for_seed(seed_buggy_src=src, seed_env=seed_env, mad_index=idx)
            # High-signal Runtime.exec MUST beat 3 low-priority File metadata calls!
            self.assertEqual(hints['detected_sink_kind'], 'command-injection')
            self.assertEqual(hints['detected_sink_kinds'], ['command-injection', 'path-injection'])
            by_kind = hints['compatible_candidates_by_sink_kind']
            self.assertIn('command-injection', by_kind)
            self.assertIn('path-injection', by_kind)
            cmd_k3_types = {c['type'] for c in by_kind['command-injection']['K3']}
            path_k3_types = {c['type'] for c in by_kind['path-injection']['K3']}
            self.assertIn('ProcessBuilder', cmd_k3_types)
            self.assertIn('Files', path_k3_types)

    def test_wildcard_import_recognizes_interface_parameter_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx = self._build_synthetic_mad_index(root)
            seed_env = {
                'sides': {'buggy': {'jdk_major': 8}},
                'jar_index': {},
                'jar_majors': {},
                'preferred_tokens': set(),
            }
            src = root / 'servlet_seed'
            src.mkdir()
            (src / 'DemoServlet.java').write_text(
                """package com.demo;
import javax.servlet.http.*;
public class DemoServlet {
    public String read(HttpServletRequest req) {
        return req.getParameter("cb");
    }
}
""",
                encoding='utf-8',
            )
            hints = build_mad_hints_for_seed(seed_buggy_src=src, seed_env=seed_env, mad_index=idx)
            self.assertEqual(hints['detected_source_kind'], 'remote')
            self.assertEqual(hints['source_semantics_class'], 'generic_user_input_proxy')
            self.assertTrue(hints['allow_generic_source_swap'])


class StrategyRegistryAndEightSlotPolicyTests(unittest.TestCase):
    def test_registry_counts_and_neutral_naming(self):
        self.assertEqual(len(ACTIVE_V2_STRATEGIES), 13)
        self.assertEqual(DEFERRED_V2_STRATEGIES, ('C1', 'C2'))

        self.assertTrue(is_neutral_variant_class_name('VarK3_NioWriter', orig_target_classes={'IOUtils'})[0])
        self.assertFalse(is_neutral_variant_class_name('VarK3_SafeWriter', orig_target_classes={'IOUtils'})[0])
        self.assertFalse(is_neutral_variant_class_name('VarS2_BuggyInput', orig_target_classes={'IOUtils'})[0])
        self.assertFalse(is_neutral_variant_class_name('IOUtils', orig_target_classes={'IOUtils'})[0])
        self.assertFalse(is_neutral_variant_class_name('badName', orig_target_classes=set())[0])

    def test_eight_slot_policy_prunes_and_enforces_polarity_and_pure_deletion(self):
        # Propose all 13 strategies as applicable (with intentionally flipped polarity on S2)
        raw_all = [
            {
                'strategy_id': sid,
                'applicable': True,
                'base_side': STRATEGY_REGISTRY[sid].default_base_side,
                'expected_alert': True,  # intentionally wrong for TN strategies!
                'variant_class_name': f'Var{sid.replace("-", "")}_Case',
                'mutation_plan': 'Apply mutation.',
            }
            for sid in ACTIVE_V2_STRATEGIES
        ]

        enforced = enforce_eight_slot_policy(raw_all, max_active=8, fixed_is_pure_deletion=False)
        active = [x for x in enforced if x['applicable']]
        active_ids = [x['strategy_id'] for x in active]
        self.assertEqual(len(active), 8)
        # Canonical TN polarity forced regardless of input
        by_id = {x['strategy_id']: x for x in enforced}
        self.assertFalse(by_id['S2']['expected_alert'])
        self.assertFalse(by_id['B3']['expected_alert'])
        self.assertFalse(by_id['K4']['expected_alert'])
        # Tier 1 anchors & mutual-exclusion winners selected
        for must_have in ('S2', 'B3', 'P1', 'K3', 'B2', 'S1', 'K4'):
            self.assertIn(must_have, active_ids)
        # At least 2 TN strategies preserved
        tn_count = sum(1 for x in active if not x['expected_alert'])
        self.assertGreaterEqual(tn_count, 2)

        # Pure deletion: P4, B1, B2 must be disabled; B3 switches to base_side='buggy'
        enforced_del = enforce_eight_slot_policy(raw_all, max_active=8, fixed_is_pure_deletion=True)
        by_del = {x['strategy_id']: x for x in enforced_del}
        for sid in ('P4', 'B1', 'B2'):
            self.assertFalse(by_del[sid]['applicable'])
        self.assertTrue(by_del['B3']['applicable'])
        self.assertEqual(by_del['B3']['base_side'], 'buggy')
        self.assertFalse(by_del['B3']['expected_alert'])

        # Default uncapped policy (Limits().variant_max_active_strategies == 0): keeps all applicable strategies
        self.assertEqual(Limits().variant_max_active_strategies, 0)
        enforced_uncapped = enforce_eight_slot_policy(raw_all, max_active=None, fixed_is_pure_deletion=False)
        self.assertEqual(sum(1 for x in enforced_uncapped if x['applicable']), len(ACTIVE_V2_STRATEGIES))
        by_uncapped = {x['strategy_id']: x for x in enforced_uncapped}
        self.assertFalse(by_uncapped['S2']['expected_alert'])
        self.assertFalse(by_uncapped['B3']['expected_alert'])
        self.assertFalse(by_uncapped['K4']['expected_alert'])
        enforced_uncapped_del = enforce_eight_slot_policy(raw_all, max_active=0, fixed_is_pure_deletion=True)
        self.assertEqual(sum(1 for x in enforced_uncapped_del if x['applicable']), len(ACTIVE_V2_STRATEGIES) - 3)


class PlannerAndCriticTests(unittest.TestCase):
    def test_planner_parses_json_sanitizes_and_falls_back_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            buggy_src = root / 'seed_buggy'
            fixed_src = root / 'seed_fixed'
            buggy_src.mkdir()
            fixed_src.mkdir()
            (buggy_src / 'A.java').write_text('package com.x; public class A { void f() {} }', encoding='utf-8')
            (fixed_src / 'A.java').write_text('package com.x; public class A { void f() {} }', encoding='utf-8')

            valid_resp = json.dumps({
                'cve_id': 'CVE-TEST-1',
                'source_semantics_class': 'domain_artifact_source',
                'detected_source_kind': None,
                'detected_sink_kind': 'path-injection',
                'fixed_is_pure_deletion': False,
                'planning_rationale': 'Domain artifact path injection.',
                'items': [
                    {
                        'strategy_id': 'S2',
                        'applicable': True,
                        'base_side': 'buggy',
                        'expected_alert': True,  # flipped on purpose
                        'variant_class_name': 'VarS2_SafeConst',  # polarity word on purpose
                        'mutation_plan': 'Use constant filename.',
                    },
                    {
                        'strategy_id': 'P1',
                        'applicable': True,
                        'base_side': 'buggy',
                        'expected_alert': True,
                        'variant_class_name': 'VarP1_HelperChain',
                        'mutation_plan': 'Split flow across private helper.',
                    },
                    {
                        'strategy_id': 'K4',
                        'applicable': False,
                        'skip_reason': 'No safe slot.',
                        'base_side': 'buggy',
                        'expected_alert': False,
                        'variant_class_name': None,
                        'mutation_plan': None,
                        'selected_mad_api': None,
                    },
                ],
            })
            planner = StrategyPlanner(llm=FakeLLM([AIMessage(content=f'```json\n{valid_resp}\n```')]), output_dir=root)
            plan = planner.plan(
                cve_id='CVE-TEST-1',
                vulnerability_summary='ZipSlip',
                seed_buggy_src=buggy_src,
                seed_fixed_src=fixed_src,
                fixed_is_pure_deletion=False,
                mad_hints={'compatible_candidates': {}},
                orig_target_classes={'A'},
            )
            saved_plan = json.loads((root / 'variants' / 'v2_strategy_plan.json').read_text(encoding='utf-8'))
            self.assertEqual(saved_plan['source'], 'llm_planner')
            by_id = {i.strategy_id: i for i in plan.items}
            self.assertFalse(by_id['S2'].expected_alert)
            # Polarity word 'Safe' sanitized out
            self.assertNotIn('Safe', by_id['S2'].variant_class_name)
            self.assertEqual(by_id['P1'].variant_class_name, 'VarP1_HelperChain')
            self.assertFalse(by_id['K4'].applicable)
            self.assertEqual(by_id['K4'].mutation_plan, '')

            # First malformed JSON -> 1-shot retry succeeds with valid JSON -> source == 'llm_planner_retry'
            retry_llm = FakeLLM([
                AIMessage(content='not valid json at all'),
                AIMessage(content=f'```json\n{valid_resp}\n```'),
            ])
            retry_planner = StrategyPlanner(llm=retry_llm, output_dir=root)
            retry_plan = retry_planner.plan(
                cve_id='CVE-TEST-1',
                vulnerability_summary='ZipSlip',
                seed_buggy_src=buggy_src,
                seed_fixed_src=fixed_src,
                fixed_is_pure_deletion=False,
                mad_hints={'compatible_candidates': {}},
                orig_target_classes={'A'},
            )
            self.assertEqual(retry_llm.calls, 2)
            saved_retry = json.loads((root / 'variants' / 'v2_strategy_plan.json').read_text(encoding='utf-8'))
            self.assertEqual(saved_retry['source'], 'llm_planner_retry')
            self.assertEqual({i.strategy_id: i for i in retry_plan.items}['P1'].variant_class_name, 'VarP1_HelperChain')

            # Two consecutive malformed outputs -> deterministic fallback
            bad_llm = FakeLLM([
                AIMessage(content='not valid json'),
                AIMessage(content='{"broken": true}'),
            ])
            bad_planner = StrategyPlanner(llm=bad_llm, output_dir=root)
            fb_plan = bad_planner.plan(
                cve_id='CVE-TEST-1',
                vulnerability_summary='ZipSlip',
                seed_buggy_src=buggy_src,
                seed_fixed_src=fixed_src,
                fixed_is_pure_deletion=True,
                mad_hints={'compatible_candidates': {}},
                orig_target_classes={'A'},
            )
            self.assertEqual(bad_llm.calls, 2)
            fb_by_id = {i.strategy_id: i for i in fb_plan.items}
            self.assertTrue(fb_by_id['B3'].applicable)
            self.assertEqual(fb_by_id['B3'].base_side, 'buggy')
            self.assertFalse(fb_by_id['B2'].applicable)

    def test_variant_critic_keeps_drops_and_defaults_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            buggy_src = root / 'seed_buggy'
            fixed_src = root / 'seed_fixed'
            buggy_src.mkdir()
            fixed_src.mkdir()
            (buggy_src / 'A.java').write_text('package com.x; public class A {}', encoding='utf-8')
            (fixed_src / 'A.java').write_text('package com.x; public class A {}', encoding='utf-8')
            u1_file = root / 'VarS2_Case.java'
            u2_file = root / 'VarB1_Case.java'
            u3_file = root / 'VarP1_Case.java'
            for f in (u1_file, u2_file, u3_file):
                f.write_text('package com.x; public class X {}', encoding='utf-8')

            critic_json = json.dumps({
                'verdicts': [
                    {'strategy_id': 'S2', 'verdict': 'KEEP', 'rationale': 'Constant input is genuinely safe.'},
                    {'strategy_id': 'B1', 'verdict': 'DROP', 'rationale': 'Check accidentally blocks all traversal.'},
                ]
            })
            critic = VariantCritic(llm=FakeLLM([AIMessage(content=critic_json)]), output_dir=root)
            verdicts = critic.review(
                vulnerability_summary='ZipSlip',
                seed_buggy_src=buggy_src,
                seed_fixed_src=fixed_src,
                compiled_units=[
                    {'strategy_id': 'S2', 'base_side': 'buggy', 'expected_alert': False, 'variant_class_name': 'VarS2_Case', 'source_file': str(u1_file)},
                    {'strategy_id': 'B1', 'base_side': 'fixed', 'expected_alert': True, 'variant_class_name': 'VarB1_Case', 'source_file': str(u2_file)},
                    {'strategy_id': 'P1', 'base_side': 'buggy', 'expected_alert': True, 'variant_class_name': 'VarP1_Case', 'source_file': str(u3_file)},
                ],
            )
            self.assertEqual(verdicts['S2']['verdict'], 'KEEP')
            self.assertEqual(verdicts['B1']['verdict'], 'DROP')
            self.assertEqual(verdicts['P1']['verdict'], 'KEEP')
            self.assertTrue((root / 'variants' / 'v2_critic_review.json').is_file())


class PackedBuilderAndEvaluatorTests(unittest.TestCase):
    def test_workspace_backend_isolates_writable_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = BatchVariantWorkspaceBackend(root_dir=tmp, base_side='buggy', virtual_mode=True)
            self.assertTrue(backend._writable_java_path('/work/variants/from_buggy_src/com/a/VarS2_Case.java'))
            self.assertFalse(backend._writable_java_path('/work/variants/from_fixed_src/com/a/VarB3_Case.java'))
            self.assertFalse(backend._writable_java_path('/seed_buggy/com/a/Orig.java'))
            self.assertFalse(backend._writable_java_path('/work/variants/from_buggy_src/../escape.java'))
            self.assertFalse(backend._writable_java_path('/work/variants/from_buggy_src/notes.txt'))

    def test_single_variant_verifier_fidelity_checks_and_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / 'ws'
            seed_b = root / 'seed_buggy'
            seed_f = root / 'seed_fixed'
            (seed_b / 'com' / 'demo').mkdir(parents=True)
            (seed_f / 'com' / 'demo').mkdir(parents=True)
            (seed_b / 'com' / 'demo' / 'Orig.java').write_text(
                'package com.demo;\npublic class Orig { public void go(String s) { System.out.println(s); } }\n',
                encoding='utf-8',
            )
            (seed_f / 'com' / 'demo' / 'Orig.java').write_text(
                'package com.demo;\npublic class Orig { public void go(String s) {} }\n',
                encoding='utf-8',
            )

            verifier = SingleVariantVerifier(
                base_side='buggy',
                output_dir=root,
                workspace_dir=ws,
                seed_buggy_src=seed_b,
                seed_fixed_src=seed_f,
                seed_env={'sides': {'buggy': {'javac_path': 'javac'}}},
                assigned_items=[
                    {'strategy_id': 'K2', 'mutation_plan': 'Subclass sink'},
                    {'strategy_id': 'P1', 'mutation_plan': 'Add helper method'},
                ],
                orig_target_classes={'Orig'},
                deadline=time.time() + 120,
            )

            src_dir = ws / 'work' / 'variants' / 'from_buggy_src' / 'com' / 'demo'
            src_dir.mkdir(parents=True)

            # 1. K2 without extends/implements -> FIDELITY_FAILED
            k2_file = src_dir / 'VarK2_Sub.java'
            k2_file.write_text(
                'package com.demo;\npublic class VarK2_Sub { public void run(String x) { System.out.println(x); } }\n',
                encoding='utf-8',
            )
            res_k2_fail = verifier.verify_unit({
                'strategy_id': 'K2',
                'file': 'com/demo/VarK2_Sub.java',
                'class_name': 'VarK2_Sub',
                'targets': [{'file': 'com/demo/VarK2_Sub.java', 'class_name': 'VarK2_Sub', 'method': 'run'}],
                'mutation_summary': 'Test without subclass.',
            })
            self.assertEqual(res_k2_fail['result'], 'FIDELITY_FAILED')
            self.assertTrue(any('K2' in i for i in res_k2_fail['issues']))

            # 2. P1 with single method & no lambda -> FIDELITY_FAILED
            p1_file = src_dir / 'VarP1_Chain.java'
            p1_file.write_text(
                'package com.demo;\npublic class VarP1_Chain { public void run(String x) { System.out.println(x); } }\n',
                encoding='utf-8',
            )
            res_p1_fail = verifier.verify_unit({
                'strategy_id': 'P1',
                'file': 'com/demo/VarP1_Chain.java',
                'class_name': 'VarP1_Chain',
                'targets': [{'file': 'com/demo/VarP1_Chain.java', 'class_name': 'VarP1_Chain', 'method': 'run'}],
                'mutation_summary': 'Single method.',
            })
            self.assertEqual(res_p1_fail['result'], 'FIDELITY_FAILED')

            # 3. Valid P1 with helper method -> PASS (mocking javac) AND mounts seed_buggy_classes on -cp
            (root / 'variants' / 'seed_buggy_classes').mkdir(parents=True, exist_ok=True)
            p1_file.write_text(
                'package com.demo;\npublic class VarP1_Chain {\n'
                '  private String wrap(String s) { return s; }\n'
                '  public void run(String x) { System.out.println(wrap(x)); }\n}\n',
                encoding='utf-8',
            )
            seen_cps = []

            def fake_compile(*, classpath, **kwargs):
                seen_cps.append(classpath)
                return {'ok': True, 'stderr': '', 'stdout': ''}

            with patch('autoql.variant_gen.packed_builder.resolve_classpath_for_sources', return_value=('/tmp/a.jar', {})), \
                 patch('autoql.variant_gen.packed_builder._compile_side', side_effect=fake_compile):
                res_p1_ok = verifier.verify_unit({
                    'strategy_id': 'P1',
                    'file': '/work/variants/from_buggy_src/com/demo/VarP1_Chain.java',
                    'class_name': 'VarP1_Chain',
                    'targets': [{'file': 'com/demo/VarP1_Chain.java', 'class_name': 'VarP1_Chain', 'method': 'run'}],
                    'mutation_summary': 'Split through helper method.',
                })
            self.assertEqual(res_p1_ok['result'], 'PASS')
            self.assertTrue(seen_cps and str(root / 'variants' / 'seed_buggy_classes') in seen_cps[0])

            # 4. Stripping framework annotation (@DataBoundConstructor) on non-S1 TP strategy -> FIDELITY_FAILED
            (seed_b / 'com' / 'demo' / 'Orig.java').write_text(
                'package com.demo;\npublic class Orig { @DataBoundConstructor public Orig(String s) {} }\n',
                encoding='utf-8',
            )
            res_strip = verifier.verify_unit({
                'strategy_id': 'P1',
                'file': 'com/demo/VarP1_Chain.java',
                'class_name': 'VarP1_Chain',
                'targets': [{'file': 'com/demo/VarP1_Chain.java', 'class_name': 'VarP1_Chain', 'method': 'run'}],
                'mutation_summary': 'Missing annotation.',
            })
            self.assertEqual(res_strip['result'], 'FIDELITY_FAILED')
            self.assertTrue(any('@DataBoundConstructor' in i for i in res_strip['issues']))
            self.assertEqual(verifier.pending_strategy_ids(), ['K2'])
            skip_res = verifier.skip_strategy('K2', 'No extensible class')
            self.assertEqual(skip_res['result'], 'SKIPPED')
            self.assertTrue(verifier.all_resolved())

    def test_packed_builder_conflict_isolation_and_v2_evaluator_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            u_tp_file = root / 'VarK3_Nio.java'
            u_tn_file = root / 'VarS2_Const.java'
            u_clash_file = root / 'VarS1_Clash.java'
            for f in (u_tp_file, u_tn_file, u_clash_file):
                f.write_text('package com.demo; public class X {}', encoding='utf-8')

            units = [
                {
                    'strategy_id': 'K3',
                    'strategy_name': 'Sink Cross-Library',
                    'category': 'K',
                    'base_side': 'buggy',
                    'expected_alert': True,
                    'variant_class_name': 'VarK3_Nio',
                    'rel_path': 'com/demo/VarK3_Nio.java',
                    'source_file': str(u_tp_file),
                    'targets': [{'file': 'com/demo/VarK3_Nio.java', 'class_name': 'VarK3_Nio', 'method': 'writeEntry'}],
                    'mutation_summary': 'Swapped sink inside VarK3_Nio to NIO file writer.',
                    'cp_entries': ['/cp/common.jar'],
                },
                {
                    'strategy_id': 'S2',
                    'strategy_name': 'Benign Source Control',
                    'category': 'S',
                    'base_side': 'buggy',
                    'expected_alert': False,
                    'variant_class_name': 'VarS2_Const',
                    'rel_path': 'com/demo/VarS2_Const.java',
                    'source_file': str(u_tn_file),
                    'targets': [{'file': 'com/demo/VarS2_Const.java', 'class_name': 'VarS2_Const', 'method': 'writeEntry'}],
                    'mutation_summary': 'Replaced dynamic input in VarS2_Const with constant literal.',
                    'cp_entries': ['/cp/common.jar'],
                },
                {
                    'strategy_id': 'S1',
                    'strategy_name': 'Source Framework Swap',
                    'category': 'S',
                    'base_side': 'buggy',
                    'expected_alert': True,
                    'variant_class_name': 'VarS1_Clash',
                    'rel_path': 'com/demo/VarS1_Clash.java',
                    'source_file': str(u_clash_file),
                    'targets': [{'file': 'com/demo/VarS1_Clash.java', 'class_name': 'VarS1_Clash', 'method': 'handle'}],
                    'mutation_summary': 'Replaced entry point in VarS1_Clash.',
                    'cp_entries': ['/cp/conflict.jar'],
                },
            ]

            builder = PackedVariantDBBuilder(
                output_dir=root,
                codeql=SimpleNamespace(),
                seed_env={'sides': {'buggy': {'javac_path': 'javac'}, 'fixed': {'javac_path': 'javac'}}},
                deadline=time.time() + 120,
            )

            # Simulate classpath conflict whenever /cp/common.jar and /cp/conflict.jar are combined
            def fake_compile_side(*, classpath, **kwargs):
                if '/cp/common.jar' in classpath and '/cp/conflict.jar' in classpath:
                    return {'ok': False, 'stderr': 'classpath clash', 'stdout': ''}
                return {'ok': True, 'stderr': '', 'stdout': ''}

            with patch('autoql.variant_gen.packed_builder._compile_side', side_effect=fake_compile_side):
                groups = builder._partition_conflict_free_groups(base_side='buggy', units=units)
            db_ids = [g['db_id'] for g in groups]
            self.assertEqual(db_ids, ['packed_buggy', 'isolated_buggy_s1'])
            self.assertEqual([u['strategy_id'] for u in groups[0]['units']], ['K3', 'S2'])
            self.assertEqual([u['strategy_id'] for u in groups[1]['units']], ['S1'])

            # Now test evaluate_query_on_packed_suite with TP (function hit) + TN (strict file-level hit -> FP)
            qpath = root / 'cand.ql'
            qpath.write_text('import java\nselect 1, "x"', encoding='utf-8')
            packed_src = root / 'variants' / 'packed_buggy_src'
            packed_src.mkdir(parents=True, exist_ok=True)

            suite_lock = {
                'suite_version': 'v2_packed',
                'databases': {
                    'packed_buggy': {
                        'db_id': 'packed_buggy',
                        'base_side': 'buggy',
                        'db_path': str(root / 'packed_buggy_db'),
                        'src_root': str(packed_src),
                        'strategy_ids': ['K3', 'S2'],
                        'callables': [
                            {
                                'file': 'com/demo/VarK3_Nio.java',
                                'class_name': 'VarK3_Nio',
                                'method': 'writeEntry',
                                'signature': 'writeEntry(String)',
                                'start_line': 5,
                                'end_line': 12,
                            },
                            {
                                'file': 'com/demo/VarS2_Const.java',
                                'class_name': 'VarS2_Const',
                                'method': 'writeEntry',
                                'signature': 'writeEntry()',
                                'start_line': 5,
                                'end_line': 12,
                            },
                        ],
                    }
                },
                'strategies': {
                    'K3': {
                        'strategy_id': 'K3',
                        'category': 'K',
                        'base_side': 'buggy',
                        'expected_alert': True,
                        'status': 'READY',
                        'applicable': True,
                        'db_id': 'packed_buggy',
                        'file': 'com/demo/VarK3_Nio.java',
                        'variant_class_name': 'VarK3_Nio',
                        'mutation_summary': 'Swapped sink inside VarK3_Nio to NIO writer.',
                        'resolved_targets': [
                            {
                                'file': 'com/demo/VarK3_Nio.java',
                                'seed_file': 'com/demo/VarK3_Nio.java',
                                'class_name': 'VarK3_Nio',
                                'method': 'writeEntry',
                                'signature': 'writeEntry(String)',
                            }
                        ],
                    },
                    'S2': {
                        'strategy_id': 'S2',
                        'category': 'S',
                        'base_side': 'buggy',
                        'expected_alert': False,
                        'status': 'READY',
                        'applicable': True,
                        'db_id': 'packed_buggy',
                        'file': 'com/demo/VarS2_Const.java',
                        'variant_class_name': 'VarS2_Const',
                        'mutation_summary': 'Replaced source in VarS2_Const with constant literal.',
                        'resolved_targets': [
                            {
                                'file': 'com/demo/VarS2_Const.java',
                                'seed_file': 'com/demo/VarS2_Const.java',
                                'class_name': 'VarS2_Const',
                                'method': 'writeEntry',
                                'signature': 'writeEntry()',
                            }
                        ],
                    },
                },
            }

            # Fake SARIF: misses K3 (FN), and hits line 20 (helper line outside writeEntry) in VarS2_Const.java -> strict file-level FP!
            fake_sarif = {
                'runs': [{
                    'results': [{
                        'message': {'text': 'Spurious alert'},
                        'locations': [{
                            'physicalLocation': {
                                'artifactLocation': {'uri': 'com/demo/VarS2_Const.java'},
                                'region': {'startLine': 20},
                            }
                        }],
                    }]
                }]
            }

            class FakeCodeQL:
                def analyze_to(self, db_path, query_path, sarif_path, label):
                    return fake_sarif, {'returncode': 0}

            ev = evaluate_query_on_packed_suite(
                codeql=FakeCodeQL(),
                query_path=qpath,
                suite_lock=suite_lock,
                output_dir=root,
                attempt_label=1,
            )
            self.assertEqual(ev['passed_variants'], 0)
            self.assertEqual(ev['total_applicable_variants'], 2)
            self.assertEqual(ev['passed_tp_variants'], 0)
            self.assertEqual(ev['total_tp_variants'], 1)
            self.assertEqual(ev['passed_tn_variants'], 0)
            self.assertEqual(ev['total_tn_variants'], 1)
            self.assertFalse(ev['all_variants_passed'])
            self.assertEqual(ev['strategies']['K3']['failure_kind'], 'FN')
            self.assertEqual(ev['strategies']['S2']['failure_kind'], 'FP')
            # Sanitization: variant class names & helper method names MUST NOT leak into feedback; no hardcoded sinkNode(sink, "...") answers
            self.assertNotIn('VarK3_Nio', ev['feedback'])
            self.assertNotIn('VarS2_Const', ev['feedback'])
            self.assertNotIn('writeEntry', ev['feedback'])
            self.assertNotIn('sinkNode(sink,', ev['feedback'])

            # Passing SARIF: hits target method line 8 of VarK3_Nio.java, 0 alerts in VarS2_Const.java -> 2/2 PASS
            pass_sarif = {
                'runs': [{
                    'results': [{
                        'message': {'text': 'Real hit'},
                        'locations': [{
                            'physicalLocation': {
                                'artifactLocation': {'uri': 'com/demo/VarK3_Nio.java'},
                                'region': {'startLine': 8},
                            }
                        }],
                    }]
                }]
            }

            class FakeCodeQLPass:
                def analyze_to(self, db_path, query_path, sarif_path, label):
                    return pass_sarif, {'returncode': 0}

            ev_pass = evaluate_query_on_packed_suite(
                codeql=FakeCodeQLPass(),
                query_path=qpath,
                suite_lock=suite_lock,
                output_dir=root,
                attempt_label=2,
            )
            self.assertTrue(ev_pass['all_variants_passed'])
            self.assertEqual(ev_pass['passed_variants'], 2)
            self.assertEqual(ev_pass['passed_tp_variants'], 1)
            self.assertEqual(ev_pass['passed_tn_variants'], 1)
            self.assertEqual(ev_pass['feedback'], '')

    def test_packed_builder_build_resolves_targets_and_rejects_stub_tp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            u_ok = root / 'VarP1_Ok.java'
            u_stub = root / 'VarK3_Stub.java'
            u_tn = root / 'VarB3_Guard.java'
            for f in (u_ok, u_stub, u_tn):
                f.write_text('package com.demo; public class X {}', encoding='utf-8')

            approved = [
                {
                    'strategy_id': 'P1',
                    'strategy_name': 'Interprocedural',
                    'category': 'P',
                    'base_side': 'buggy',
                    'expected_alert': True,
                    'variant_class_name': 'VarP1_Ok',
                    'rel_path': 'com/demo/VarP1_Ok.java',
                    'source_file': str(u_ok),
                    'targets': [{'file': 'com/demo/VarP1_Ok.java', 'class_name': 'VarP1_Ok', 'method': 'run'}],
                    'cp_entries': [],
                },
                {
                    'strategy_id': 'K3',
                    'strategy_name': 'Sink Swap',
                    'category': 'K',
                    'base_side': 'buggy',
                    'expected_alert': True,
                    'variant_class_name': 'VarK3_Stub',
                    'rel_path': 'com/demo/VarK3_Stub.java',
                    'source_file': str(u_stub),
                    'targets': [{'file': 'com/demo/VarK3_Stub.java', 'class_name': 'VarK3_Stub', 'method': 'run'}],
                    'cp_entries': [],
                },
                {
                    'strategy_id': 'B3',
                    'strategy_name': 'Equiv Defense',
                    'category': 'B',
                    'base_side': 'fixed',
                    'expected_alert': False,
                    'variant_class_name': 'VarB3_Guard',
                    'rel_path': 'com/demo/VarB3_Guard.java',
                    'source_file': str(u_tn),
                    'targets': [{'file': 'com/demo/VarB3_Guard.java', 'class_name': 'VarB3_Guard', 'method': 'run'}],
                    'cp_entries': [],
                },
            ]

            def fake_callables(*, db_dir, **kwargs):
                if 'buggy' in str(db_dir):
                    return [
                        {
                            'file': 'com/demo/VarP1_Ok.java',
                            'class_name': 'VarP1_Ok',
                            'method': 'run',
                            'signature': 'run(String)',
                            'start_line': 3,
                            'end_line': 10,
                            'body_status': 'non_trivial',
                        },
                        {
                            'file': 'com/demo/VarK3_Stub.java',
                            'class_name': 'VarK3_Stub',
                            'method': 'run',
                            'signature': 'run(String)',
                            'start_line': 3,
                            'end_line': 4,
                            'body_status': 'empty',
                        },
                    ]
                return [
                    {
                        'file': 'com/demo/VarB3_Guard.java',
                        'class_name': 'VarB3_Guard',
                        'method': 'run',
                        'signature': 'run(String)',
                        'start_line': 3,
                        'end_line': 10,
                        'body_status': 'non_trivial',
                    }
                ]

            builder = PackedVariantDBBuilder(
                output_dir=root,
                codeql=SimpleNamespace(),
                seed_env={'sides': {'buggy': {'javac_path': 'javac'}, 'fixed': {'javac_path': 'javac'}}},
                deadline=time.time() + 120,
            )
            with patch('autoql.variant_gen.packed_builder._compile_side', return_value={'ok': True, 'stderr': '', 'stdout': ''}), \
                 patch('autoql.variant_gen.packed_builder._create_seed_db', return_value={'ok': True, 'stderr': ''}), \
                 patch('autoql.variant_gen.packed_builder._query_db_callables', side_effect=fake_callables):
                suite = builder.build(approved_units=approved, skipped_records={})

            self.assertEqual(suite['suite_version'], 'v2_packed')
            self.assertEqual(set(suite['databases'].keys()), {'packed_buggy', 'packed_fixed'})
            self.assertEqual(suite['strategies']['P1']['status'], 'READY')
            self.assertEqual(suite['strategies']['B3']['status'], 'READY')
            # Stub TP target must be rejected!
            self.assertEqual(suite['strategies']['K3']['status'], 'BUILD_FAILED')
            self.assertIn('stub body', suite['strategies']['K3']['error'])
            self.assertEqual(set(suite['ready_strategies']), {'P1', 'B3'})

    def test_overloaded_methods_resolve_by_file_class_method_without_signature(self):
        callables = [
            {
                'file': 'com/demo/VarB1_FakeGuard.java',
                'class_name': 'VarB1_FakeGuard',
                'method': 'unpackArchive',
                'signature': 'unpackArchive(java.util.jar.JarFile,java.io.File)',
                'start_line': 5,
                'end_line': 8,
                'body_status': 'non_trivial',
            },
            {
                'file': 'com/demo/VarB1_FakeGuard.java',
                'class_name': 'VarB1_FakeGuard',
                'method': 'unpackArchive',
                'signature': 'unpackArchive(java.util.jar.JarFile,java.io.File,java.io.FileFilter)',
                'start_line': 10,
                'end_line': 25,
                'body_status': 'non_trivial',
            },
        ]

        # Without signature: matches all same-name overloads in the class (aligning with Evaluator)
        res_all = resolve_variant_target(
            VariantTarget(
                file='com/demo/VarB1_FakeGuard.java',
                class_name='VarB1_FakeGuard',
                method='unpackArchive',
            ),
            callables,
            'buggy',
            prefix='from',
        )
        self.assertEqual(res_all['status'], 'matched')
        self.assertEqual(res_all['match_kind'], 'class_and_method_overloads')
        self.assertEqual(len(res_all['callables']), 2)

        # With explicit signature: still narrows to the exact single overload
        res_sig = resolve_variant_target(
            VariantTarget(
                file='com/demo/VarB1_FakeGuard.java',
                class_name='VarB1_FakeGuard',
                method='unpackArchive',
                signature='unpackArchive(JarFile,File,FileFilter)',
            ),
            callables,
            'buggy',
            prefix='from',
        )
        self.assertEqual(res_sig['status'], 'matched')
        self.assertEqual(res_sig['match_kind'], 'normalized_signature')
        self.assertEqual(len(res_sig['callables']), 1)

        # End-to-end PackedVariantDBBuilder accepts overloaded TP & TN units without signature
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_tp = root / 'VarB1_FakeGuard.java'
            src_tp.write_text('package com.demo; class VarB1_FakeGuard {}', encoding='utf-8')
            src_tn = root / 'VarB3_Guard.java'
            src_tn.write_text('package com.demo; class VarB3_Guard {}', encoding='utf-8')
            approved = [
                {
                    'strategy_id': 'B1',
                    'strategy_name': 'Flawed Sanitizer',
                    'category': 'B',
                    'base_side': 'buggy',
                    'expected_alert': True,
                    'variant_class_name': 'VarB1_FakeGuard',
                    'rel_path': 'com/demo/VarB1_FakeGuard.java',
                    'source_file': str(src_tp),
                    'targets': [{'file': 'com/demo/VarB1_FakeGuard.java', 'class_name': 'VarB1_FakeGuard', 'method': 'unpackArchive'}],
                    'cp_entries': [],
                },
                {
                    'strategy_id': 'B3',
                    'strategy_name': 'Alternative Valid Defense',
                    'category': 'B',
                    'base_side': 'fixed',
                    'expected_alert': False,
                    'variant_class_name': 'VarB3_Guard',
                    'rel_path': 'com/demo/VarB3_Guard.java',
                    'source_file': str(src_tn),
                    'targets': [{'file': 'com/demo/VarB3_Guard.java', 'class_name': 'VarB3_Guard', 'method': 'unpackArchive'}],
                    'cp_entries': [],
                },
            ]

            def fake_callables(*, db_dir, **kwargs):
                if 'buggy' in str(db_dir):
                    return callables
                return [
                    {**c, 'file': 'com/demo/VarB3_Guard.java', 'class_name': 'VarB3_Guard'}
                    for c in callables
                ]

            builder = PackedVariantDBBuilder(
                output_dir=root,
                codeql=SimpleNamespace(),
                seed_env={'sides': {'buggy': {'javac_path': 'javac'}, 'fixed': {'javac_path': 'javac'}}},
                deadline=time.time() + 120,
            )
            with patch('autoql.variant_gen.packed_builder._compile_side', return_value={'ok': True, 'stderr': '', 'stdout': ''}), \
                 patch('autoql.variant_gen.packed_builder._create_seed_db', return_value={'ok': True, 'stderr': ''}), \
                 patch('autoql.variant_gen.packed_builder._query_db_callables', side_effect=fake_callables):
                suite = builder.build(approved_units=approved, skipped_records={})

            self.assertEqual(suite['strategies']['B1']['status'], 'READY')
            self.assertEqual(suite['strategies']['B3']['status'], 'READY')
            self.assertEqual(len(suite['strategies']['B1']['resolved_targets']), 2)
            self.assertEqual(len(suite['strategies']['B3']['resolved_targets']), 2)
            self.assertEqual(set(suite['ready_strategies']), {'B1', 'B3'})


class GuardPromptAndGraphV2Tests(unittest.TestCase):
    def test_anti_shortcut_official_query_import_guard(self):
        # Blocked: whole pre-built official security query module
        with self.assertRaisesRegex(ValueError, 'Direct import of pre-built official'):
            extract_query(_make_ql_block(
                'import java\nimport semmle.code.java.security.ZipSlipQuery\nfrom Method m select m, "x"'
            ))
        with self.assertRaisesRegex(ValueError, 'Direct import of pre-built official'):
            extract_query(_make_ql_block(
                'import java\nprivate import semmle.code.java.security.CommandLineQuery\nfrom Method m select m, "x"'
            ))

        # Allowed: standard CodeQL java-all library primitives
        ok_ql = extract_query(_make_ql_block(
            'import java\n'
            'import semmle.code.java.dataflow.ExternalFlow\n'
            'import semmle.code.java.dataflow.FlowSources\n'
            'import semmle.code.java.security.PathSanitizer\n'
            'from Method m select m, "x"'
        ))
        self.assertIn('ExternalFlow', ok_ql)
        self.assertIn('PathSanitizer', ok_ql)

    def test_semantic_repair_quick_eval_prompt_includes_generalization_block(self):
        self.assertIn(
            GENERALIZATION_REQUIREMENTS_BLOCK.strip()[:80],
            SEMANTIC_REPAIR_WITH_QUICK_EVAL_SYSTEM_PROMPT,
        )
        msgs = render({'vulnerability_summary': 'Test', 'evidence': []}, 'import java', 'fb', '(none)', 'semantic_repair')
        self.assertIn('Library Boundary (CRITICAL)', msgs[0].content)

    def test_orig_non_target_alert_count_and_rank_tie_breaker(self):
        eval_dict = {
            'evaluation_granularity': 'function',
            'buggy': {
                'num_results': 5,
                'hits': [
                    {'result_id': [0, 0], 'basis': 'primary', 'function_hit': True, 'file_hit': True},
                    {'result_id': [0, 1], 'basis': 'primary', 'function_hit': False, 'file_hit': True},
                ],
            },
            'fixed': {
                'num_results': 3,
                'hits': [],
            },
        }
        # buggy: 5 - 1 target = 4; fixed: 3 - 0 = 3 -> total = 7
        self.assertEqual(_orig_non_target_alert_count(eval_dict), 7)
        # Minimal mock dict safely returns 0
        self.assertEqual(_orig_non_target_alert_count({'verified': True}), 0)

        # Tie on passed_variants -> prefer higher passed_tn_variants, then lower orig_non_target_alerts
        e_low_tn = {'anchor_aligned': True, 'passed_variants': 6, 'passed_tn_variants': 1, 'orig_non_target_alerts': 0}
        e_high_tn_noisy = {'anchor_aligned': True, 'passed_variants': 6, 'passed_tn_variants': 2, 'orig_non_target_alerts': 10}
        e_high_tn_clean = {'anchor_aligned': True, 'passed_variants': 6, 'passed_tn_variants': 2, 'orig_non_target_alerts': 2}
        self.assertGreater(_query_rank(e_high_tn_noisy), _query_rank(e_low_tn))
        self.assertGreater(_query_rank(e_high_tn_clean), _query_rank(e_high_tn_noisy))

    def test_graph_rejects_alert_explosion_and_restores_best(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp,
                buggy_commit='a' * 40,
                fix_commit='b' * 40,
                cve_id='CVE-TEST-EXP',
                buggy_db_path='old',
                fixed_db_path='new',
            )

            class FakeCompiler:
                pack = root / 'ql'

                def compile(self, path, attempt):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, *args):
                    return {'runs': []}, {'returncode': 0}

            # Candidate 1: 0 non-target alerts (passes orig repo, 4/8 variants -> becomes best)
            # Candidate 2: 60 non-target alerts (> floor 50!) -> rejected by alert explosion guard!
            # Candidate 3: 1 non-target alert, passes all 8/8 variants -> wins!
            eval_seq = iter([
                {
                    'verified': True,
                    'evaluation_granularity': 'function',
                    'fixed_target_status': 'disappeared',
                    'buggy': {'num_results': 1, 'hits': [{'result_id': [0, 0], 'basis': 'primary', 'function_hit': True}]},
                    'fixed': {'num_results': 0, 'hits': []},
                },
                {
                    'verified': True,
                    'evaluation_granularity': 'function',
                    'fixed_target_status': 'disappeared',
                    'buggy': {'num_results': 61, 'hits': [{'result_id': [0, 0], 'basis': 'primary', 'function_hit': True}]},
                    'fixed': {'num_results': 0, 'hits': []},
                },
                {
                    'verified': True,
                    'evaluation_granularity': 'function',
                    'fixed_target_status': 'disappeared',
                    'buggy': {'num_results': 2, 'hits': [{'result_id': [0, 0], 'basis': 'primary', 'function_hit': True}]},
                    'fixed': {'num_results': 0, 'hits': []},
                },
            ])

            class FakeEvaluator:
                granularity = 'function'

                def evaluate(self, old, new):
                    return next(eval_seq)

            gate_calls = []

            class FakeGate:
                def evaluate_candidate(self, *, candidate, **kwargs):
                    gate_calls.append(candidate)
                    if candidate == 1:
                        return {
                            'anchor_aligned': True,
                            'passed_variants': 4,
                            'total_applicable_variants': 8,
                            'passed_tn_variants': 1,
                            'total_tn_variants': 2,
                            'all_variants_passed': False,
                            'request_semantic_repair': True,
                            'repair_feedback': 'Fix K3.',
                            'seed_alignment': {'status': 'anchor_aligned'},
                            'variant_generation': {'status': 'completed'},
                            'four_dim_evaluation': {'dimensions': {}},
                        }
                    return {
                        'anchor_aligned': True,
                        'passed_variants': 8,
                        'total_applicable_variants': 8,
                        'passed_tn_variants': 2,
                        'total_tn_variants': 2,
                        'all_variants_passed': True,
                        'request_semantic_repair': False,
                        'repair_feedback': '',
                        'seed_alignment': {'status': 'anchor_aligned'},
                        'variant_generation': {'status': 'completed'},
                        'four_dim_evaluation': {'dimensions': {}},
                    }

            llm = FakeLLM([
                AIMessage(content=_make_ql_block('import java\nfrom Method m where m.fromSource() select m, "c1"', 'c1')),
                AIMessage(content=_make_ql_block('import java\nfrom Method m where m.fromSource() select m, "c2"', 'c2')),
                AIMessage(content=_make_ql_block('import java\nfrom Method m where m.fromSource() select m, "c3"', 'c3')),
            ])
            limits = Limits(
                max_query_attempts=5,
                max_semantic_repairs=4,
                early_stop_stagnant_rounds=2,
                orig_alert_explosion_factor=5,
                orig_alert_explosion_floor=50,
            )
            final = run_query(
                task=task,
                spec={'vulnerability_summary': 'Test', 'evidence': []},
                llm=llm,
                retrieval=RetrievalContext(tmp, limits),
                codeql=FakeCompiler(),
                evaluator=FakeEvaluator(),
                limits=limits,
                variant_gate=FakeGate(),
            )
            # Candidate 2 was intercepted by explosion guard BEFORE entering variant_gate!
            self.assertEqual(gate_calls, [1, 3])
            self.assertEqual(final['final_status'], 'query_verified')
            self.assertEqual(final['stop_reason'], 'all_variants_passed')
            self.assertEqual(final['best_query']['candidate'], 3)
            self.assertIn('Original Repository Alert Explosion Guard', (root / 'attempts' / '2' / 'variant_feedback.txt').read_text(encoding='utf-8'))

    def test_timeout_expired_recovers_best_query_and_wall_timeout_disabled_by_default(self):
        self.assertEqual(Limits().task_wall_timeout_seconds, 0)
        self.assertEqual(Limits().generalization_task_wall_timeout_seconds, 0)
        self.assertIsNone(compute_deadline(0))
        self.assertIsNone(compute_deadline(None))
        self.assertEqual(remaining(None, 300), 300.0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = SimpleNamespace(
                output_dir=tmp,
                buggy_commit='a' * 40,
                fix_commit='b' * 40,
                cve_id='CVE-TEST-TO',
                buggy_db_path='old',
                fixed_db_path='new',
            )

            class TimeoutOnSecondAnalyzeCompiler:
                pack = root / 'ql'
                analyze_calls = 0

                def compile(self, path, attempt):
                    return {'returncode': 0, 'stderr': '', 'stdout': ''}

                def analyze(self, db, path, side, attempt):
                    self.analyze_calls += 1
                    if attempt >= 2:
                        raise subprocess.TimeoutExpired(['codeql', 'database', 'analyze'], 60)
                    return {'runs': []}, {'returncode': 0}

            class FakeEvaluator:
                granularity = 'function'

                def evaluate(self, old, new):
                    return {
                        'verified': True,
                        'evaluation_granularity': 'function',
                        'fixed_target_status': 'disappeared',
                        'buggy': {'num_results': 1, 'hits': [{'result_id': [0, 0], 'basis': 'primary', 'function_hit': True}]},
                        'fixed': {'num_results': 0, 'hits': []},
                    }

            class FakeGate:
                def evaluate_candidate(self, *, candidate, **kwargs):
                    return {
                        'anchor_aligned': True,
                        'passed_variants': 5,
                        'total_applicable_variants': 6,
                        'passed_tn_variants': 1,
                        'total_tn_variants': 2,
                        'all_variants_passed': False,
                        'request_semantic_repair': True,
                        'repair_feedback': 'Fix B3.',
                        'seed_alignment': {'status': 'anchor_aligned'},
                        'variant_generation': {'status': 'completed'},
                        'four_dim_evaluation': {'dimensions': {}},
                    }

            llm = FakeLLM([
                AIMessage(content=_make_ql_block('import java\nfrom Method m where m.fromSource() select m, "c1"', 'c1')),
                AIMessage(content=_make_ql_block('import java\nfrom Method m where m.fromSource() select m, "c2"', 'c2')),
            ])
            limits = Limits(max_query_attempts=4, max_semantic_repairs=3, early_stop_stagnant_rounds=2)
            final = run_query(
                task=task,
                spec={'vulnerability_summary': 'Test', 'evidence': []},
                llm=llm,
                retrieval=RetrievalContext(tmp, limits),
                codeql=TimeoutOnSecondAnalyzeCompiler(),
                evaluator=FakeEvaluator(),
                limits=limits,
                variant_gate=FakeGate(),
            )
            self.assertEqual(final['final_status'], 'query_verified')
            self.assertEqual(final['stop_reason'], 'subprocess_timeout_fallback')
            self.assertEqual(final['best_query']['candidate'], 1)
            self.assertTrue((root / 'final.ql').is_file())
            self.assertTrue((root / 'generalization_summary.json').is_file())


class OrchestratorAndCliV2WiringTests(unittest.TestCase):
    def test_orchestrator_v2_mode_wires_v2_callbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = SimpleNamespace(
                cve_id='CVE-TEST-2',
                workspace=tmp,
                repo_path=tmp,
                buggy_commit='a' * 40,
                fix_commit='b' * 40,
                buggy_db_path=tmp,
                fixed_db_path=tmp,
            )
            gate_v2 = build_full_generalization_gate(
                task=task,
                spec={'vulnerability_summary': 'Test'},
                output_dir=tmp,
                codeql=SimpleNamespace(),
                evaluator=SimpleNamespace(),
                llm=FakeLLM([]),
                limits=Limits(),
                deadline=time.time() + 120,
                variant_mode='v2',
            )
            gate_v1 = build_full_generalization_gate(
                task=task,
                spec={'vulnerability_summary': 'Test'},
                output_dir=tmp,
                codeql=SimpleNamespace(),
                evaluator=SimpleNamespace(),
                llm=FakeLLM([]),
                limits=Limits(),
                deadline=time.time() + 120,
                variant_mode='v1',
            )
            self.assertEqual(gate_v2.variant_suite_builder.__name__, 'variant_suite_builder_v2')
            self.assertEqual(gate_v2.variant_suite_evaluator.__name__, 'variant_suite_evaluator_v2')
            self.assertEqual(gate_v1.variant_suite_builder.__name__, 'variant_suite_builder')
            self.assertEqual(gate_v1.variant_suite_evaluator.__name__, 'variant_suite_evaluator')

    def test_cli_variant_mode_flag(self):
        from autoql import run_patch

        p = argparse.ArgumentParser()
        # Inspect main parser indirectly by invoking run_patch source parse pattern via inspect
        src = Path(run_patch.__file__).read_text(encoding='utf-8')
        self.assertIn("--variant-mode", src)
        self.assertIn("choices=('v1', 'v2')", src)
        self.assertIn("default='v1'", src)

    def test_seed_policy_grants_fresh_budget_slice_on_semantic_regeneration(self):
        from autoql.variant_gen.seed_agent import SeedPolicy
        from autoql.runtime import BudgetExceeded

        with tempfile.TemporaryDirectory() as tmp:
            limits = Limits(seed_max_model_calls=25, seed_max_tool_calls=60, seed_semantic_max_regens=2)
            llm = SimpleNamespace(counts={'seed': 25}, deadline=None)
            verifier = SimpleNamespace(last_passed_sha256=None, current_source_sha256=lambda: 'sha1')
            policy = SeedPolicy(llm, limits, Path(tmp), verifier, {'evidence': []})

            # Before start_invocation(), used_models == 25 hits the per-invocation cap
            req = SimpleNamespace(
                tools=[SimpleNamespace(name='read_file'), SimpleNamespace(name='SeedBuildSummary')],
                messages=[],
                override=lambda **kw: kw,
            )
            with self.assertRaises(BudgetExceeded):
                policy.wrap_model_call(req, lambda r: r)

            # After start_invocation() (as called by SeedAgent.regenerate()), a fresh 25-call slice starts
            policy.tool_calls = 58
            policy.start_invocation()
            out = policy.wrap_model_call(req, lambda r: r)
            self.assertEqual(policy.tool_calls, 0)
            self.assertIn('25 model calls, 60 tool calls remain', out['messages'][-1].content)

    def test_select_referenced_supporting_seed_files_copies_helpers_transitively_and_excludes_target(self):
        from autoql.variant_gen.packed_builder import select_referenced_supporting_seed_files

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed_src = root / 'seed_buggy_src'
            var_src = root / 'var_src'
            (seed_src / 'org' / 'demo').mkdir(parents=True)
            (seed_src / 'org' / 'demo' / 'reporters').mkdir(parents=True)
            (seed_src / 'org' / 'demo' / 'io').mkdir(parents=True)
            (var_src / 'org' / 'demo').mkdir(parents=True)

            # Target file (must be excluded)
            (seed_src / 'org' / 'demo' / 'JarFileUtils.java').write_text(
                'package org.demo; class JarFileUtils {}', encoding='utf-8'
            )
            # Unreferenced entry caller (must be excluded)
            (seed_src / 'org' / 'demo' / 'EntryMain.java').write_text(
                'package org.demo; public class EntryMain { JarFileUtils u; }', encoding='utf-8'
            )
            # Directly imported helper referencing a transitive helper
            (seed_src / 'org' / 'demo' / 'reporters' / 'Files.java').write_text(
                'package org.demo.reporters;\n'
                'import org.demo.io.StreamCopier;\n'
                'public class Files { public static void copyFile() { StreamCopier.copy(); } }\n',
                encoding='utf-8',
            )
            # Transitive helper referenced by Files.java
            (seed_src / 'org' / 'demo' / 'io' / 'StreamCopier.java').write_text(
                'package org.demo.io;\n'
                'public class StreamCopier { public static void copy() {} }\n',
                encoding='utf-8',
            )
            # Same-package helper referenced without explicit import
            (seed_src / 'org' / 'demo' / 'PathHelper.java').write_text(
                'package org.demo;\n'
                'class PathHelper { static String join(String a) { return a; } }\n',
                encoding='utf-8',
            )

            var_file = var_src / 'org' / 'demo' / 'VarP1_Test.java'
            var_file.write_text(
                'package org.demo;\n'
                'import org.demo.reporters.Files;\n'
                'public class VarP1_Test {\n'
                '  void run(String x) { String tag = "EntryMain"; PathHelper.join(x + tag); Files.copyFile(); }\n'
                '}\n',
                encoding='utf-8',
            )

            selected = select_referenced_supporting_seed_files(
                seed_src_root=seed_src,
                unit_source_paths=[var_file],
                excluded_rel_paths={'org/demo/JarFileUtils.java'},
            )
            selected_rels = [rel for rel, _ in selected]
            self.assertEqual(
                selected_rels,
                [
                    'org/demo/PathHelper.java',
                    'org/demo/io/StreamCopier.java',
                    'org/demo/reporters/Files.java',
                ],
            )
            self.assertNotIn('org/demo/JarFileUtils.java', selected_rels)
            self.assertNotIn('org/demo/EntryMain.java', selected_rels)

    def test_packed_builder_inherits_seed_cp_and_resolves_transitive_deps_for_supporting_files(self):
        import os
        from unittest.mock import patch
        from autoql.variant_gen.packed_builder import (
            PackedVariantDBBuilder,
            _read_seed_compile_cp_entries,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variants_dir = root / 'variants'
            variants_dir.mkdir(parents=True)
            seed_src = root / 'seed_buggy_src'
            unit_src = root / 'from_buggy_src'
            (seed_src / 'org' / 'demo').mkdir(parents=True)
            (unit_src / 'org' / 'demo').mkdir(parents=True)

            # Supporting helper referenced by the variant
            (seed_src / 'org' / 'demo' / 'FileResourceManager.java').write_text(
                'package org.demo;\npublic class FileResourceManager {}\n',
                encoding='utf-8',
            )
            var_file = unit_src / 'org' / 'demo' / 'VarP1_Test.java'
            var_file.write_text(
                'package org.demo;\npublic class VarP1_Test { FileResourceManager m; }\n',
                encoding='utf-8',
            )

            # Seed javac_buggy.args holds xnio jar (with quotes)
            xnio_jar = '/fake/m2/xnio-api.jar'
            jboss_jar = '/fake/m2/jboss-logging.jar'
            (variants_dir / 'javac_buggy.args').write_text(
                f'-encoding\nUTF-8\n-cp\n"{xnio_jar}"\n-d\n/tmp/cls\n',
                encoding='utf-8',
            )
            self.assertEqual(_read_seed_compile_cp_entries(variants_dir, 'buggy'), [xnio_jar])

            builder = PackedVariantDBBuilder(
                output_dir=root,
                codeql=None,
                seed_env={
                    'sides': {'buggy': {'javac_path': 'javac'}},
                    'jar_index': {},
                },
                deadline=None,
                seed_buggy_src=seed_src,
                target_seed_files={'buggy': set()},
            )

            seen_cps: list[str] = []
            seen_resolve_calls: list[tuple[list[str] | None, list[str] | None]] = []

            def fake_compile(*, classpath, **kwargs):
                seen_cps.append(classpath)
                entries = classpath.split(os.pathsep) if classpath else []
                if xnio_jar not in entries:
                    return {
                        'ok': False,
                        'stderr': 'FileResourceManager.java:11: error: package org.xnio does not exist\n',
                    }
                if jboss_jar not in entries:
                    return {
                        'ok': False,
                        'stderr': (
                            'warning: unknown enum constant Level.ERROR\n'
                            '  reason: class file for org.jboss.logging.Logger not found\n'
                        ),
                    }
                return {'ok': True, 'stderr': ''}

            def fake_resolve(*, extra_types=None, extra_packages=None, **kwargs):
                seen_resolve_calls.append((extra_types, extra_packages))
                if extra_types and 'org.jboss.logging.Logger' in extra_types:
                    return jboss_jar, {}
                return '', {}

            units = [{
                'strategy_id': 'P1',
                'rel_path': 'org/demo/VarP1_Test.java',
                'source_file': str(var_file),
                'cp_entries': ['/fake/unit/base.jar'],
            }]
            with patch('autoql.variant_gen.packed_builder._compile_side', side_effect=fake_compile), \
                 patch('autoql.variant_gen.packed_builder.resolve_classpath_for_sources', side_effect=fake_resolve):
                ok, src_root, *_ = builder._try_compile_group(
                    group_id='packed_buggy', base_side='buggy', units=units,
                )

            self.assertTrue(ok)
            # Supporting file remained staged (no fallback to variant-only)
            self.assertTrue((src_root / 'org' / 'demo' / 'FileResourceManager.java').is_file())
            # Call 1: unit cp -> fails missing xnio; Call 2: inherits javac_buggy.args -> fails missing jboss;
            # Call 3: parse_javac_missing_refs pulls jboss-logging -> succeeds!
            self.assertEqual(len(seen_cps), 3)
            self.assertIn(xnio_jar, seen_cps[1])
            self.assertIn(jboss_jar, seen_cps[2])
            self.assertEqual(seen_resolve_calls, [(['org.jboss.logging.Logger'], None)])

    def test_discover_worktree_bytecode_skips_test_fixtures_dotfiles_and_corrupt_jars(self):
        import zipfile
        from autoql.variant_gen.seed_extractor import (
            _assemble_side_classpath,
            _discover_worktree_bytecode,
        )

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            test_res = wt / 'core' / 'src' / 'test' / 'resources'
            test_res.mkdir(parents=True)
            # Test fixture jars (both valid and corrupt/AppleDouble) must be skipped
            (test_res / '._avro-ipc-1.5.0.jar').write_bytes(b'\x00\x05\x16\x07appledouble')
            (test_res / 'textFileWithJarExtension.jar').write_text('not a zip', encoding='utf-8')
            with zipfile.ZipFile(test_res / 'fixture.jar', 'w') as zf:
                zf.writestr('META-INF/MANIFEST.MF', 'Manifest-Version: 1.0\n')

            # Real lib dir with 10 valid jars + 1 corrupt AppleDouble jar -> must NOT collapse to `lib/*`!
            lib_dir = wt / 'lib'
            lib_dir.mkdir()
            for idx in range(10):
                with zipfile.ZipFile(lib_dir / f'good-{idx}.jar', 'w') as zf:
                    zf.writestr(f'com/demo/C{idx}.class', b'\xca\xfe\xba\xbe')
            (lib_dir / '._corrupt.jar').write_bytes(b'corrupt')
            (lib_dir / 'bad.jar').write_text('not a zip', encoding='utf-8')

            _, jars = _discover_worktree_bytecode(wt)
            jar_names = [j.name for j in jars]
            self.assertEqual(len(jars), 10)
            self.assertTrue(all(n.startswith('good-') for n in jar_names))

            cp_entries, _ = _assemble_side_classpath(
                side='buggy',
                worktree=wt,
                external_types=[],
                wildcard_packages=[],
                jar_index={},
                jdk_major=8,
                preferred_tokens=set(),
                extra_jar_dirs=[],
                precomputed_worktree=([], jars, {}),
                precomputed_extra={},
                precomputed_repo_deps=({}, {}),
            )
            self.assertNotIn(f'{lib_dir}/*', cp_entries)
            self.assertEqual(len(cp_entries), 10)


if __name__ == '__main__':
    unittest.main()
