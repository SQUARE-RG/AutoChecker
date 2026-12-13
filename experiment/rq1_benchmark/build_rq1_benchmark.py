#!/usr/bin/env python3
"""
Stage the standalone Batch 1 RQ1 Generalization Benchmark under
/root/code_check/experiment/rq1_benchmark/ (no compilation / no database build).

What this script does:
1. Copies exact official CodeQL 2.23.3 Java test sources, .expected files,
   .ext.yml files, and minimal required stubs from /root/code_check/reference/codeql/
   into experiment/rq1_benchmark/suites/<suite_id>/.
2. Emits structured ground_truth.json per suite (expected positives with official_lines &
   accept_lines, expected negatives, known official spurious alerts, and subgroup tags).
3. Emits master CVE <-> official test-suite mapping files:
   - manifest.json
   - cve_to_test_mapping.csv
   - rq1_batch1_cves.txt
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path("/root/code_check")
REF_CODEQL = ROOT / "reference" / "codeql"
TEST_BASE = REF_CODEQL / "java" / "ql" / "test" / "query-tests" / "security"
STUBS_BASE = REF_CODEQL / "java" / "ql" / "test" / "stubs"
OFFICIAL_PACK = Path("/opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2")
AUTOQL_DATA = ROOT / "autoql_data"
OUT_ROOT = ROOT / "experiment" / "rq1_benchmark"
SUITES_DIR = OUT_ROOT / "suites"
JDK11_HOME = Path("/usr/lib/jvm/java-11-openjdk-amd64")


# ---------------------------------------------------------------------------
# Suite definitions (4 verified active Batch 1 CodeQL 2.23.3 suites)
# ---------------------------------------------------------------------------
def build_suite_specs() -> list[dict[str, Any]]:
    return [
        {
            "suite_id": "cwe022_zipslip",
            "cwe": "CWE-022",
            "title": "Zip Slip / Archive Extraction Path Traversal",
            "mechanism": (
                "Archive entry name (ZipEntry.getName / JarEntry.getName) flows into "
                "file-system write/output sinks without canonical/normalized destination "
                "directory prefix validation."
            ),
            "reference_dir": str(TEST_BASE / "CWE-022" / "semmle" / "tests"),
            "src_files": [
                (TEST_BASE / "CWE-022" / "semmle" / "tests" / "ZipTest.java", "ZipTest.java"),
            ],
            "expected_files": [
                (TEST_BASE / "CWE-022" / "semmle" / "tests" / "ZipSlip.expected", "ZipSlip.expected"),
            ],
            "ext_files": [],
            "stubs": [],
            "default_threat_models": [],
            "official_queries": [
                {
                    "id": "ZipSlip",
                    "role": "primary",
                    "path": str(OFFICIAL_PACK / "Security" / "CWE" / "CWE-022" / "ZipSlip.ql"),
                    "expected_file": "expected/ZipSlip.expected",
                    "threat_models": [],
                    "expected_positive_ids": [
                        "pos_file_output_stream",
                        "pos_random_access_file",
                        "pos_file_writer",
                    ],
                }
            ],
            "expected_positives": [
                {
                    "id": "pos_file_output_stream",
                    "file": "ZipTest.java",
                    "official_lines": [9],
                    "accept_lines": [9],
                    "subgroup": "zip_slip_io",
                    "desc": "m1: new FileOutputStream(file) using unsanitized ZipEntry.getName()",
                },
                {
                    "id": "pos_random_access_file",
                    "file": "ZipTest.java",
                    "official_lines": [10],
                    "accept_lines": [10],
                    "subgroup": "zip_slip_io",
                    "desc": "m1: new RandomAccessFile(file, 'rw') using unsanitized ZipEntry.getName()",
                },
                {
                    "id": "pos_file_writer",
                    "file": "ZipTest.java",
                    "official_lines": [11],
                    "accept_lines": [11],
                    "subgroup": "zip_slip_io",
                    "desc": "m1: new FileWriter(file) using unsanitized ZipEntry.getName()",
                },
            ],
            "expected_negatives": [
                {
                    "id": "neg_m2_canonical_prefix",
                    "file": "ZipTest.java",
                    "lines": [21],
                    "method_range": [14, 22],
                    "subgroup": "canonical_guard",
                    "desc": "m2: getCanonicalFile().toPath().startsWith(dir.getCanonicalPath())",
                },
                {
                    "id": "neg_m3_normalize_prefix",
                    "file": "ZipTest.java",
                    "lines": [29],
                    "method_range": [24, 30],
                    "subgroup": "normalize_guard",
                    "desc": "m3: toPath().normalize().startsWith(dir.toPath())",
                },
                {
                    "id": "neg_m4_interproc_validate",
                    "file": "ZipTest.java",
                    "lines": [42],
                    "method_range": [32, 43],
                    "subgroup": "interprocedural_guard",
                    "desc": "m4: interprocedural validate(dir, file) canonical check",
                },
                {
                    "id": "neg_m5_abs_normalize_prefix",
                    "file": "ZipTest.java",
                    "lines": [52],
                    "method_range": [45, 53],
                    "subgroup": "normalize_guard",
                    "desc": "m5: toAbsolutePath().normalize().startsWith(absdir)",
                },
                {
                    "id": "neg_m6_files_new_output_stream",
                    "file": "ZipTest.java",
                    "lines": [61],
                    "method_range": [55, 62],
                    "subgroup": "canonical_guard",
                    "desc": "m6: canonicalTarget.startsWith(canonicalDest + File.separator) + Files.newOutputStream",
                },
            ],
            "known_official_spurious": [],
        },
        {
            "suite_id": "cwe078_cmdi",
            "cwe": "CWE-078",
            "title": "OS Command Injection via ProcessBuilder / Shell Invocation",
            "mechanism": (
                "Untrusted input flows into an OS command built via single-string "
                "concatenation or passed to a shell interpreter (/bin/bash -c) in "
                "ProcessBuilder / Runtime.exec, unlike safe separate-argument invocation "
                "or constant commands."
            ),
            "reference_dir": str(TEST_BASE / "CWE-078"),
            "src_files": [
                (TEST_BASE / "CWE-078" / "Test.java", "Test.java"),
            ],
            "expected_files": [
                (TEST_BASE / "CWE-078" / "ExecTainted.expected", "ExecTainted.expected"),
                (TEST_BASE / "CWE-078" / "ExecUnescaped.expected", "ExecUnescaped.expected"),
            ],
            "ext_files": [
                (TEST_BASE / "CWE-078" / "ExecTainted.ext.yml", "ExecTainted.ext.yml"),
            ],
            "stubs": [],
            "default_threat_models": ["local"],
            "official_queries": [
                {
                    "id": "ExecTainted",
                    "role": "primary",
                    "path": str(OFFICIAL_PACK / "Security" / "CWE" / "CWE-078" / "ExecTainted.ql"),
                    "expected_file": "expected/ExecTainted.expected",
                    "threat_models": ["local"],
                    "expected_positive_ids": [
                        "pos_shell_single_str",
                        "pos_shell_array",
                        "pos_shell_list",
                        "pos_shell_array_mutated",
                        "pos_nonshell_single_str",
                    ],
                },
                {
                    "id": "ExecUnescaped",
                    "role": "secondary",
                    "path": str(OFFICIAL_PACK / "Security" / "CWE" / "CWE-078" / "ExecUnescaped.ql"),
                    "expected_file": "expected/ExecUnescaped.expected",
                    "threat_models": [],
                    "expected_positive_ids": [
                        "pos_shell_single_str",
                        "pos_nonshell_single_str",
                    ],
                },
            ],
            "expected_positives": [
                {
                    "id": "pos_shell_single_str",
                    "file": "Test.java",
                    "official_lines": [7],
                    "accept_lines": [7, 8],
                    "subgroup": "shell_concat",
                    "desc": "shellCommand: ProcessBuilder('/bin/bash -c echo ' + arg)",
                },
                {
                    "id": "pos_shell_array",
                    "file": "Test.java",
                    "official_lines": [10],
                    "accept_lines": [10, 11],
                    "subgroup": "shell_array",
                    "desc": "shellCommand: ProcessBuilder(new String[]{'/bin/bash', '-c', 'echo ' + arg})",
                },
                {
                    "id": "pos_shell_list",
                    "file": "Test.java",
                    "official_lines": [18],
                    "accept_lines": [18, 19],
                    "subgroup": "shell_list",
                    "desc": "shellCommand: ProcessBuilder(List) containing '/bin/bash', '-c', 'echo ' + arg",
                },
                {
                    "id": "pos_shell_array_mutated",
                    "file": "Test.java",
                    "official_lines": [24],
                    "accept_lines": [24, 25],
                    "subgroup": "shell_array",
                    "desc": "shellCommand: ProcessBuilder(cmd1) with cmd1[1] = 'echo ' + arg",
                },
                {
                    "id": "pos_nonshell_single_str",
                    "file": "Test.java",
                    "official_lines": [29],
                    "accept_lines": [29, 30],
                    "subgroup": "nonshell_concat",
                    "desc": "nonShellCommand: ProcessBuilder('./customTool ' + arg)",
                },
            ],
            "expected_negatives": [
                {
                    "id": "neg_nonshell_array_arg",
                    "file": "Test.java",
                    "lines": [32, 33],
                    "subgroup": "safe_arg_separation",
                    "desc": "nonShellCommand: ProcessBuilder(new String[]{'./customTool', arg})",
                },
                {
                    "id": "neg_nonshell_list_arg",
                    "file": "Test.java",
                    "lines": [39, 40],
                    "subgroup": "safe_arg_separation",
                    "desc": "nonShellCommand: ProcessBuilder(List) with separate './customTool', arg",
                },
                {
                    "id": "neg_nonshell_array_mutated_arg",
                    "file": "Test.java",
                    "lines": [45, 46],
                    "subgroup": "safe_arg_separation",
                    "desc": "nonShellCommand: ProcessBuilder(cmd1) with separate arg element",
                },
                {
                    "id": "neg_const_ls",
                    "file": "Test.java",
                    "lines": [50, 51],
                    "subgroup": "constant_command",
                    "desc": "relativeCommand: ProcessBuilder('ls')",
                },
                {
                    "id": "neg_const_bin_ls",
                    "file": "Test.java",
                    "lines": [53, 54],
                    "subgroup": "constant_command",
                    "desc": "relativeCommand: ProcessBuilder('/bin/ls')",
                },
            ],
            "known_official_spurious": [],
        },
        {
            "suite_id": "cwe190_info_loss",
            "cwe": "CWE-190",
            "title": "Narrowing Assignment / Integer Overflow (long -> int Information Loss)",
            "mechanism": (
                "Narrowing arithmetic/accumulation from long into int (compound assignment += "
                "or explicit (int) narrowing in accumulation loops) causes truncation and "
                "integer overflow (matches Tomcat CVE-2025-52520 Request.parseParts: "
                "int postSize = 0; postSize += (int) part.getSize(), fixed to long + Math.addExact)."
            ),
            "reference_dir": str(TEST_BASE / "CWE-190" / "semmle" / "tests"),
            "src_files": [
                (TEST_BASE / "CWE-190" / "semmle" / "tests" / "Test.java", "Test.java"),
            ],
            "expected_files": [
                (TEST_BASE / "CWE-190" / "semmle" / "tests" / "InformationLoss.expected", "InformationLoss.expected"),
            ],
            "ext_files": [],
            "stubs": ["apache-commons-lang3-3.7"],
            "default_threat_models": [],
            "official_queries": [
                {
                    "id": "InformationLoss",
                    "role": "primary",
                    "path": str(OFFICIAL_PACK / "Likely Bugs" / "Arithmetic" / "InformationLoss.ql"),
                    "expected_file": "expected/InformationLoss.expected",
                    "threat_models": [],
                    "expected_positive_ids": [
                        "pos_loop_int_plus_long",
                        "pos_array_elem_plus_long",
                        "pos_array_call_plus_long",
                    ],
                }
            ],
            "expected_positives": [
                {
                    "id": "pos_loop_int_plus_long",
                    "file": "Test.java",
                    "official_lines": [68],
                    "accept_lines": [68],
                    "subgroup": "local_var_narrowing",
                    "desc": "int i = 0; while (i < 1000000) { i += getLargeNumber(); }",
                },
                {
                    "id": "pos_array_elem_plus_long",
                    "file": "Test.java",
                    "official_lines": [289],
                    "accept_lines": [289],
                    "subgroup": "array_elem_narrowing",
                    "desc": "int[] arr; while (arr[2] < 1000000) { arr[2] += getLargeNumber(); }",
                },
                {
                    "id": "pos_array_call_plus_long",
                    "file": "Test.java",
                    "official_lines": [293],
                    "accept_lines": [293],
                    "subgroup": "array_elem_narrowing",
                    "desc": "getAnIntArray()[0] += getLargeNumber();",
                },
            ],
            "expected_negatives": [
                {
                    "id": "neg_loop_long_plus_long",
                    "file": "Test.java",
                    "lines": [76],
                    "method_range": [72, 78],
                    "subgroup": "info_loss_direct_counterpart",
                    "desc": "GOOD: long i = 0; while (i < 1000000) { i += getLargeNumber(); }",
                },
                {
                    "id": "neg_explicit_widened_mult",
                    "file": "Test.java",
                    "lines": [50],
                    "subgroup": "safe_widened_long",
                    "desc": "GOOD: long timeInNanos = (long) timeInSeconds * 1000000000;",
                },
                {
                    "id": "neg_explicit_widened_sub",
                    "file": "Test.java",
                    "lines": [123],
                    "subgroup": "safe_widened_long",
                    "desc": "GOOD: long j = (long) i - 1;",
                },
                {
                    "id": "neg_widened_add_1L",
                    "file": "Test.java",
                    "lines": [181],
                    "subgroup": "safe_widened_long",
                    "desc": "GOOD: long l = i + 1L;",
                },
                {
                    "id": "neg_widened_uncontrolled_10L",
                    "file": "Test.java",
                    "lines": [235],
                    "subgroup": "safe_widened_long",
                    "desc": "GOOD: long widened = data + 10L;",
                },
            ],
            "known_official_spurious": [
                {
                    "id": "spurious_small_const_long",
                    "file": "Test.java",
                    "official_lines": [87],
                    "accept_lines": [87],
                    "desc": "int i = 0; long j = 100; i += j; (explicitly annotated as FALSE POSITIVE in official Test.java)",
                }
            ],
        },
        {
            "suite_id": "cwe532_sensitive_log",
            "cwe": "CWE-532",
            "title": "Insertion of Sensitive Information (Password / Auth Token) into Log File",
            "mechanism": (
                "Sensitive credential variables (password, authToken) flow into logging "
                "API calls (Logger.info / Logger.error), while non-sensitive identifiers "
                "(username, nullToken, stringTokenizer, parser tokenImage[]) must not alert."
            ),
            "reference_dir": str(TEST_BASE / "CWE-532"),
            "src_files": [
                (TEST_BASE / "CWE-532" / "Test.java", "Test.java"),
                (TEST_BASE / "CWE-532" / "TokenSequenceParserTest.java", "TokenSequenceParserTest.java"),
            ],
            "expected_files": [
                (TEST_BASE / "CWE-532" / "SensitiveLogInfo.expected", "SensitiveLogInfo.expected"),
            ],
            "ext_files": [],
            "stubs": ["apache-log4j-2.14.1"],
            "default_threat_models": [],
            "official_queries": [
                {
                    "id": "SensitiveInfoLog",
                    "role": "primary",
                    "path": str(OFFICIAL_PACK / "Security" / "CWE" / "CWE-532" / "SensitiveInfoLog.ql"),
                    "expected_file": "expected/SensitiveLogInfo.expected",
                    "threat_models": [],
                    "expected_positive_ids": [
                        "pos_log_password",
                        "pos_log_auth_token",
                    ],
                }
            ],
            "expected_positives": [
                {
                    "id": "pos_log_password",
                    "file": "Test.java",
                    "official_lines": [7],
                    "accept_lines": [7],
                    "subgroup": "sensitive_credential_log",
                    "desc": "logger.info(\"User's password is: \" + password)",
                },
                {
                    "id": "pos_log_auth_token",
                    "file": "Test.java",
                    "official_lines": [8],
                    "accept_lines": [8],
                    "subgroup": "sensitive_credential_log",
                    "desc": "logger.error('Auth failed for: ' + authToken)",
                },
            ],
            "expected_negatives": [
                {
                    "id": "neg_log_username",
                    "file": "Test.java",
                    "lines": [9],
                    "subgroup": "non_sensitive_var",
                    "desc": "logger.error('Auth failed for: ' + username)",
                },
                {
                    "id": "neg_log_null_token",
                    "file": "Test.java",
                    "lines": [10],
                    "subgroup": "non_sensitive_token_name",
                    "desc": "logger.error('Auth failed for: ' + nullToken)",
                },
                {
                    "id": "neg_log_string_tokenizer",
                    "file": "Test.java",
                    "lines": [11],
                    "subgroup": "non_sensitive_token_name",
                    "desc": "logger.error('Auth failed for: ' + stringTokenizer)",
                },
                {
                    "id": "neg_parser_iface_token_image",
                    "file": "TokenSequenceParserTest.java",
                    "lines": [14],
                    "subgroup": "parser_token_fp",
                    "desc": "TokenSequenceParserTest: logger.info(... + tokenImage[0])",
                },
                {
                    "id": "neg_parse_exc_token_image",
                    "file": "TokenSequenceParserTest.java",
                    "lines": [25],
                    "subgroup": "parser_token_fp",
                    "desc": "ParseExceptionTest: logger.info(... + tokenImage[0])",
                },
            ],
            "known_official_spurious": [],
        },
    ]


# ---------------------------------------------------------------------------
# Selected 7 code-verified aligned CVEs <-> 4 suites mapping
# ---------------------------------------------------------------------------
CVE_ALIGNMENTS: list[dict[str, Any]] = [
    {
        "cve_id": "CVE-2022-25842",
        "source_list": "cve_bak.txt",
        "suite_id": "cwe022_zipslip",
        "official_query_id": "ZipSlip",
        "alignment_strength": "exact",
        "target_subgroups": ["zip_slip_io"],
        "vuln_location": "one-java-agent-plugin/src/main/java/com/alibaba/oneagent/utils/IOUtils.java::unzip [buggy L106-161]",
        "mechanism_summary": "ZipFile/ZipEntry.getName() -> new File(newPath, currentEntry) -> FileOutputStream without canonical path prefix check (method deleted in fix).",
    },
    {
        "cve_id": "CVE-2022-32287",
        "source_list": "cve_bak.txt",
        "suite_id": "cwe022_zipslip",
        "official_query_id": "ZipSlip",
        "alignment_strength": "exact",
        "target_subgroups": ["zip_slip_io"],
        "vuln_location": "uimaj-core/src/main/java/org/apache/uima/pear/util/FileUtil.java::extractFilesFromJar [buggy L729-759]",
        "mechanism_summary": "JarEntry.getName() -> new File(targetDir, jarEntry.getName()) -> FileOutputStream without canonical destination boundary check.",
    },
    {
        "cve_id": "CVE-2020-2261",
        "source_list": "RQ1.txt",
        "suite_id": "cwe078_cmdi",
        "official_query_id": "ExecTainted",
        "alignment_strength": "exact",
        "target_subgroups": ["shell_concat", "shell_array", "shell_list", "nonshell_concat"],
        "vuln_location": "src/main/java/io/plugins/perfecto/PerfectoBuildWrapper.java::getTunnelId [buggy L151-194] / setUp [L205-252]",
        "mechanism_summary": "Jenkins build/credential parameters concatenated into bash -c / cmd.exe /c command executed via Runtime.exec / ProcessBuilder in getTunnelId (deleted & inlined with input regex validation in fix).",
    },
    {
        "cve_id": "CVE-2017-1000487",
        "source_list": "RQ1.txt",
        "suite_id": "cwe078_cmdi",
        "official_query_id": "ExecTainted",
        "alignment_strength": "strong",
        "target_subgroups": ["shell_concat", "shell_array", "shell_list", "nonshell_concat"],
        "vuln_location": "src/main/java/org/codehaus/plexus/util/cli/Commandline.java::execute [buggy L618-659] / getShellCommandline / Shell.getRawCommandLine",
        "mechanism_summary": "Command arguments passed via getShellCommandline() to /bin/sh -c without unconditional quoting and executed via Runtime.getRuntime().exec() (fixed to exec(getCommandline()) + unconditional single-quoting).",
    },
    {
        "cve_id": "CVE-2025-52520",
        "source_list": "cve_bak.txt",
        "suite_id": "cwe190_info_loss",
        "official_query_id": "InformationLoss",
        "alignment_strength": "strong",
        "target_subgroups": ["local_var_narrowing", "array_elem_narrowing"],
        "vuln_location": "java/org/apache/catalina/connector/Request.java::parseParts [buggy L2462-2622]",
        "mechanism_summary": "int postSize = 0 accumulates part sizes via postSize += (int) part.getSize() (explicit long->int narrowing + int addition overflow bypassing maxPostSize); fixed to long postSize + Math.addExact.",
    },
    {
        "cve_id": "CVE-2025-26795",
        "source_list": "cve_bak.txt",
        "suite_id": "cwe532_sensitive_log",
        "official_query_id": "SensitiveInfoLog",
        "alignment_strength": "exact",
        "target_subgroups": ["sensitive_credential_log"],
        "vuln_location": "iotdb-client/jdbc/src/main/java/org/apache/iotdb/jdbc/IoTDBDataSourceFactory.java::setProperties [buggy L43-64]",
        "mechanism_summary": "Logs plaintext JDBC password directly via logger.info('Password set {}', password); removed in fix commit 34fcaff6.",
    },
    {
        "cve_id": "CVE-2025-26864",
        "source_list": "cve_bak.txt",
        "suite_id": "cwe532_sensitive_log",
        "official_query_id": "SensitiveInfoLog",
        "alignment_strength": "exact",
        "target_subgroups": ["sensitive_credential_log"],
        "vuln_location": "iotdb-core/node-commons/src/main/java/org/apache/iotdb/commons/auth/authorizer/OpenIdAuthorizer.java::login [buggy L148-183]",
        "mechanism_summary": "Logs plaintext password via logger.error(..., token, password) and logger.error('Unable to login ... {}', password, e); note fixed version still logs parameter named 'token' as username.",
    },
]

# Audited exclusions among the remaining 27 CVEs from RQ1.txt + cve_bak.txt
EXCLUDED_CVES: list[dict[str, str]] = [
    # --- 3 CVEs removed after deep source-code & fix-diff audit ---
    {
        "cve_id": "CVE-2025-27508",
        "cwe": "CWE-327",
        "category": "removed_after_code_audit",
        "reason": "Fix diff in emissary ChecksumCalculator.java ONLY changes visibility from public to package-private; this('SHA-1', true) and MessageDigest.getInstance(alg) remain unchanged in fixed version, so any generalized CWE-327 weak-hash query still fires on fixed (and restricting to isPublic() breaks recall on official package-private WeakHashing.java/Test.java).",
    },
    {
        "cve_id": "CVE-2023-51441",
        "cwe": "CWE-918",
        "category": "removed_after_code_audit",
        "reason": "Real mechanism in axis1 ServiceFactory.getService is JNDI Injection (InitialContext.lookup(name), CWE-074) rather than HTTP SSRF (CWE-918); moreover, the fix only appends two blacklist strings ('IIOP', 'CORBANAME') to an existing scheme-check if-condition, so a general JNDI query cannot naturally disappear on fixed without hardcoding those two strings.",
    },
    {
        "cve_id": "CVE-2024-48944",
        "cwe": "CWE-918",
        "category": "removed_after_code_audit",
        "reason": "Although Kylin has a real @RequestParam(host) -> NBasicController.decodeHost -> RestTemplate.exchange/execute SSRF chain, the fix commit (4e6a5acd) only adds EncryptUtil.decrypt inside decodeHost while keeping 'if (host.startsWith(\"http://\")) return host;' and 'catch (Exception) { return host; }' bypass branches, causing general SSRF queries (including official RequestForgery.ql) to remain still_present on fixed.",
    },
    # --- 24 CVEs excluded in initial mechanism screening ---
    {"cve_id": "CVE-2022-1274", "cwe": "CWE-079", "category": "mechanism_mismatch", "reason": "Keycloak email HTML/FreeMarker template parameter injection; does not match CodeQL Servlet/Spring HTTP-response XSS tests."},
    {"cve_id": "CVE-2021-30181", "cwe": "CWE-094", "category": "mechanism_mismatch", "reason": "Dubbo javax.script.ScriptEngine.eval() RCE; official CodeQL CWE-094 tests cover Groovy/JEXL/MVEL/SpEL/OGNL, not ScriptEngine."},
    {"cve_id": "CVE-2023-34468", "cwe": "CWE-094", "category": "mechanism_mismatch", "reason": "NiFi H2 JDBC URL driver-parameter RCE; no matching official CodeQL CWE-094 test suite."},
    {"cve_id": "CVE-2025-30067", "cwe": "CWE-094", "category": "mechanism_mismatch", "reason": "Kylin JDBC/Spark config property injection; no matching official CodeQL CWE-094 test suite."},
    {"cve_id": "CVE-2025-30177", "cwe": "CWE-164", "category": "no_official_suite", "reason": "Apache Camel Undertow HTTP header filter strategy bypass (framework business logic)."},
    {"cve_id": "CVE-2025-24399", "cwe": "CWE-178", "category": "no_official_suite", "reason": "Jenkins OIC plugin case-sensitivity username comparison flaw."},
    {"cve_id": "CVE-2025-22227", "cwe": "CWE-200", "category": "no_official_suite", "reason": "Reactor Netty redirect header forwarding (Authorization leak across redirects); no official CodeQL test suite."},
    {"cve_id": "CVE-2025-53003", "cwe": "CWE-200", "category": "no_official_suite", "reason": "Jans OpenIdAuthorizationService scope/authorization check logic flaw."},
    {"cve_id": "CVE-2025-54380", "cwe": "CWE-200", "category": "no_official_suite", "reason": "Opencast organization/ingest account metadata exposure logic flaw."},
    {"cve_id": "CVE-2014-3576", "cwe": "CWE-264", "category": "no_official_suite", "reason": "ActiveMQ unauthenticated remote ShutdownInfo broker command handling."},
    {"cve_id": "CVE-2025-23015", "cwe": "CWE-267", "category": "no_official_suite", "reason": "Cassandra AlterRoleStatement role/privilege check logic flaw."},
    {"cve_id": "CVE-2025-24790", "cwe": "CWE-276", "category": "unverified_diff", "reason": "Snowflake JDBC FileCacheManager POSIX permissions; patch diff not locally verified against CWE-377 TempDirLocalInformationDisclosure."},
    {"cve_id": "CVE-2025-1391", "cwe": "CWE-284", "category": "no_official_suite", "reason": "Keycloak organization authenticator / OIDC membership mapper authorization flaw."},
    {"cve_id": "CVE-2025-48734", "cwe": "CWE-284", "category": "no_official_suite", "reason": "Commons BeanUtils PropertyUtilsBean enum declaringClass classloader exposure."},
    {"cve_id": "CVE-2023-51982", "cwe": "CWE-287", "category": "no_official_suite", "reason": "CrateDB HttpAuthUpstreamHandler X-Real-IP trust / auth bypass."},
    {"cve_id": "CVE-2025-3910", "cwe": "CWE-287", "category": "no_official_suite", "reason": "Keycloak AuthenticationManager required-actions flow state bypass."},
    {"cve_id": "CVE-2025-53103", "cwe": "CWE-312", "category": "mechanism_mismatch", "reason": "JUnit XML report writes Git URL credentials; official CWE-312 tests target CleartextStorageCookie / Android SharedPreferences."},
    {"cve_id": "CVE-2025-7365", "cwe": "CWE-346", "category": "no_official_suite", "reason": "Keycloak IdP account-link verification action-token logic flaw."},
    {"cve_id": "CVE-2025-24789", "cwe": "CWE-426", "category": "no_official_suite", "reason": "Snowflake JDBC EXTERNALBROWSER untrusted browser binary search path."},
    {"cve_id": "CVE-2025-27522", "cwe": "CWE-502", "category": "mechanism_mismatch", "reason": "Apache InLong MySQL JDBC URL string-filter bypass; official CodeQL CWE-502 tests ObjectInputStream / XStream / Kryo / YAML deserialization."},
    {"cve_id": "CVE-2025-27531", "cwe": "CWE-502", "category": "mechanism_mismatch", "reason": "Apache InLong MySQL JDBC URL string-filter bypass (variant of CVE-2025-27522); does not match official CWE-502 tests."},
    {"cve_id": "CVE-2025-31720", "cwe": "CWE-862", "category": "no_official_suite", "reason": "Jenkins ComputerSet missing permission check."},
    {"cve_id": "CVE-2025-31721", "cwe": "CWE-862", "category": "no_official_suite", "reason": "Jenkins ComputerSet missing permission check (paired with CVE-2025-31720)."},
    {"cve_id": "CVE-2025-2240", "cwe": "CWE-1325", "category": "no_official_suite", "reason": "SmallRye Fault Tolerance unbounded metric-tag cardinality OOM."},
]


def load_project_info() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    with open(AUTOQL_DATA / "project_info.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out[row["cve_id"].strip()] = row
    return out


def stage_suite_files(suite: dict[str, Any]) -> Path:
    suite_dir = SUITES_DIR / suite["suite_id"]
    src_dir = suite_dir / "src"
    exp_dir = suite_dir / "expected"
    ext_dir = suite_dir / "ext"
    stubs_dir = suite_dir / "stubs"

    for d in (src_dir, exp_dir, ext_dir, stubs_dir):
        if d.exists():
            shutil.rmtree(d)
    src_dir.mkdir(parents=True, exist_ok=True)
    exp_dir.mkdir(parents=True, exist_ok=True)

    for src_path, rel_dst in suite["src_files"]:
        dst = src_dir / rel_dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst)

    for exp_path, rel_dst in suite["expected_files"]:
        dst = exp_dir / rel_dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(exp_path, dst)

    if suite["ext_files"]:
        ext_dir.mkdir(parents=True, exist_ok=True)
        for ext_path, rel_dst in suite["ext_files"]:
            dst = ext_dir / rel_dst
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ext_path, dst)

    if suite["stubs"]:
        stubs_dir.mkdir(parents=True, exist_ok=True)
        for stub_name in suite["stubs"]:
            src_stub = STUBS_BASE / stub_name
            if not src_stub.exists():
                raise FileNotFoundError(f"Stub not found: {src_stub}")
            shutil.copytree(src_stub, stubs_dir / stub_name)

    return suite_dir


def build_codeql_db(suite: dict[str, Any], suite_dir: Path) -> None:
    src_dir = suite_dir / "src"
    stubs_dir = suite_dir / "stubs"
    db_dir = suite_dir / "db"
    javac_bin = JDK11_HOME / "bin" / "javac"
    if not javac_bin.exists():
        raise FileNotFoundError(f"JDK 11 javac not found at {javac_bin}")

    java_files = sorted(str(p.relative_to(src_dir)) for p in src_dir.rglob("*.java"))
    if not java_files:
        raise RuntimeError(f"No .java files in {src_dir}")

    stub_paths = [str(stubs_dir / s) for s in suite["stubs"]]
    with tempfile.TemporaryDirectory(prefix=f"rq1_cls_{suite['suite_id']}_") as tmp_cls:
        javac_parts = [
            str(javac_bin),
            "-encoding", "UTF-8",
            "-source", "11",
            "-target", "11",
            "-d", tmp_cls,
        ]
        if stub_paths:
            javac_parts.extend(["-cp", ":".join(stub_paths)])
        javac_parts.extend(java_files)
        build_cmd = " ".join(javac_parts)

        env = os.environ.copy()
        env["JAVA_HOME"] = str(JDK11_HOME)
        env["PATH"] = f"{JDK11_HOME / 'bin'}:{env.get('PATH', '')}"

        cmd = [
            "codeql", "database", "create",
            str(db_dir),
            "--language=java",
            "--overwrite",
            f"--source-root={src_dir}",
            f"--command={build_cmd}",
        ]
        print(f"  [{suite['suite_id']}] creating CodeQL DB -> {db_dir}")
        proc = subprocess.run(
            cmd,
            cwd=str(src_dir),
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            print(proc.stdout[-2000:], file=sys.stderr)
            print(proc.stderr[-2000:], file=sys.stderr)
            raise RuntimeError(
                f"codeql database create failed for {suite['suite_id']} (exit {proc.returncode})"
            )


def write_ground_truth(suite: dict[str, Any], suite_dir: Path, aligned_cves: list[str]) -> dict[str, Any]:
    official_site_count = sum(len(p["official_lines"]) for p in suite["expected_positives"])
    gt = {
        "schema_version": 1,
        "suite_id": suite["suite_id"],
        "cwe": suite["cwe"],
        "title": suite["title"],
        "mechanism": suite["mechanism"],
        "codeql_version": "2.23.3",
        "reference_dir": suite["reference_dir"],
        "aligned_cves": aligned_cves,
        "default_threat_models": suite["default_threat_models"],
        "src_files": [rel for _, rel in suite["src_files"]],
        "stubs": suite["stubs"],
        "official_queries": suite["official_queries"],
        "counts": {
            "positive_cases": len(suite["expected_positives"]),
            "official_positive_sites": official_site_count,
            "negative_cases": len(suite["expected_negatives"]),
            "known_official_spurious": len(suite["known_official_spurious"]),
        },
        "expected_positives": suite["expected_positives"],
        "expected_negatives": suite["expected_negatives"],
        "known_official_spurious": suite["known_official_spurious"],
    }
    gt_path = suite_dir / "ground_truth.json"
    gt_path.write_text(json.dumps(gt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return gt


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stage RQ1 Batch 1 official test suites and CVE-to-test mappings (no DB build by default)."
    )
    parser.add_argument(
        "--build-db",
        action="store_true",
        help="Optional: also compile test suites and create CodeQL DBs (disabled by default)",
    )
    parser.add_argument("--suite", action="append", default=[], help="Process only specific suite_id(s)")
    args = parser.parse_args()

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    SUITES_DIR.mkdir(parents=True, exist_ok=True)

    project_info = load_project_info()
    suites = build_suite_specs()
    suite_map = {s["suite_id"]: s for s in suites}

    # Remove stale suite directories no longer part of active Batch 1 when staging all suites
    if not args.suite:
        for existing in list(SUITES_DIR.iterdir()):
            if existing.is_dir() and existing.name not in suite_map:
                print(f"==> Removing retired suite directory: {existing.name}")
                shutil.rmtree(existing)

    selected_suite_ids = set(args.suite) if args.suite else set(suite_map.keys())
    cves_by_suite: dict[str, list[str]] = {s["suite_id"]: [] for s in suites}
    for entry in CVE_ALIGNMENTS:
        cves_by_suite[entry["suite_id"]].append(entry["cve_id"])

    suite_summaries: list[dict[str, Any]] = []
    for suite in suites:
        sid = suite["suite_id"]
        if sid in selected_suite_ids:
            print(f"==> Staging suite: {sid} ({suite['cwe']})")
            suite_dir = stage_suite_files(suite)
            if args.build_db:
                build_codeql_db(suite, suite_dir)
            gt = write_ground_truth(suite, suite_dir, cves_by_suite[sid])
        else:
            gt_path = SUITES_DIR / sid / "ground_truth.json"
            gt = json.loads(gt_path.read_text(encoding="utf-8")) if gt_path.exists() else {}

        suite_summaries.append(
            {
                "suite_id": sid,
                "cwe": suite["cwe"],
                "title": suite["title"],
                "suite_dir": f"suites/{sid}",
                "src_dir": f"suites/{sid}/src",
                "expected_dir": f"suites/{sid}/expected",
                "stubs_dir": f"suites/{sid}/stubs" if suite["stubs"] else None,
                "ext_dir": f"suites/{sid}/ext" if suite["ext_files"] else None,
                "ground_truth_path": f"suites/{sid}/ground_truth.json",
                "reference_dir": suite["reference_dir"],
                "src_files": [rel for _, rel in suite["src_files"]],
                "stubs": suite["stubs"],
                "default_threat_models": suite["default_threat_models"],
                "official_queries": suite["official_queries"],
                "counts": gt.get("counts", {}),
                "aligned_cves": cves_by_suite[sid],
            }
        )

    enriched_cves: list[dict[str, Any]] = []
    for entry in CVE_ALIGNMENTS:
        pi = project_info.get(entry["cve_id"], {})
        suite = suite_map[entry["suite_id"]]
        oq = next(q for q in suite["official_queries"] if q["id"] == entry["official_query_id"])
        enriched = {
            **entry,
            "project_slug": pi.get("project_slug", ""),
            "dataset_cwe": pi.get("cwe_id", ""),
            "target_suite_cwe": suite["cwe"],
            "github_repo": f"{pi.get('github_username', '')}/{pi.get('github_repository_name', '')}".strip("/"),
            "github_tag": pi.get("github_tag", ""),
            "buggy_commit_id": pi.get("buggy_commit_id", ""),
            "fix_commit_ids": pi.get("fix_commit_ids", ""),
            "official_query_path": oq["path"],
            "reference_test_dir": suite["reference_dir"],
            "suite_dir": f"suites/{entry['suite_id']}",
            "suite_src_dir": f"suites/{entry['suite_id']}/src",
            "suite_ground_truth_path": f"suites/{entry['suite_id']}/ground_truth.json",
            "suite_test_files": [rel for _, rel in suite["src_files"]],
        }
        enriched_cves.append(enriched)

    manifest = {
        "benchmark_name": "AutoQL RQ1 Generalization Benchmark (Batch 1)",
        "codeql_version": "2.23.3",
        "java_queries_pack_version": "1.8.2",
        "built_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "candidate_pool": {
            "rq1_txt_count": 2,
            "cve_bak_txt_count": 32,
            "total_unique_candidates": 34,
            "selected_cves": len(enriched_cves),
            "unique_fix_commits": len({e["fix_commit_ids"] for e in enriched_cves if e["fix_commit_ids"]}),
            "excluded_cves": len(EXCLUDED_CVES),
            "removed_after_code_audit": sum(1 for x in EXCLUDED_CVES if x["category"] == "removed_after_code_audit"),
            "selected_suites": len(suite_summaries),
        },
        "suites": suite_summaries,
        "cve_mappings": enriched_cves,
        "excluded_candidates": EXCLUDED_CVES,
    }
    (OUT_ROOT / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    csv_fields = [
        "cve_id",
        "source_list",
        "project_slug",
        "github_repo",
        "dataset_cwe",
        "suite_id",
        "target_suite_cwe",
        "alignment_strength",
        "official_query_id",
        "official_query_path",
        "suite_dir",
        "suite_test_files",
        "reference_test_dir",
        "target_subgroups",
        "vuln_location",
        "fix_commit_ids",
        "mechanism_summary",
    ]
    with open(OUT_ROOT / "cve_to_test_mapping.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=csv_fields)
        writer.writeheader()
        for e in enriched_cves:
            row = {k: e.get(k, "") for k in csv_fields}
            row["target_subgroups"] = ";".join(e["target_subgroups"])
            row["suite_test_files"] = ";".join(e["suite_test_files"])
            writer.writerow(row)

    (OUT_ROOT / "rq1_batch1_cves.txt").write_text(
        "\n".join(e["cve_id"] for e in enriched_cves) + "\n", encoding="utf-8"
    )

    print("\nStaging complete (no CodeQL DBs built):")
    print(f"  Suites:   {len(suite_summaries)}")
    print(f"  CVEs:     {len(enriched_cves)}")
    print(f"  Manifest: {OUT_ROOT / 'manifest.json'}")
    print(f"  CSV:      {OUT_ROOT / 'cve_to_test_mapping.csv'}")
    print(f"  CVE list: {OUT_ROOT / 'rq1_batch1_cves.txt'}")


if __name__ == "__main__":
    main()
