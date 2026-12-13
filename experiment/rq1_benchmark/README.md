# AutoQL RQ1 泛化评估测试集（Batch 1）

本目录整理了 **RQ1（生成 Query 的泛化能力评估）第一批测试集**：从 `autoql_data/RQ1.txt`（2 个）与 `autoql_data/cve_bak.txt`（32 个）共 **34 个候选 CVE** 中，经过“初筛机理对齐 + 逐行源码与修复 diff 深度复核”两轮严格筛选，最终保留 **7 个高质量机理对齐 CVE（覆盖 6 个独立修复 commit）**，并将其对应的 **4 组官方 CodeQL 2.23.3 Java 安全测试用例**（源码、`.expected` 预期结果、`.ext.yml` 威胁模型配置、最小依赖 `stubs/` 以及结构化 `ground_truth.json`）独立提取整理在此，便于后续直接用于实验评测。

> **说明**：本目录仅包含测试用例源码、依赖 stub 与结构化对应关系，**未编译任何 CVE 或构建 CodeQL 数据库**。

---

## 目录结构

```text
experiment/rq1_benchmark/
├── README.md                    # 本文档（筛选说明、总览表、正负例、剔除与排除说明）
├── manifest.json                # 完整结构化清单（4 组测试套件、7 个对齐 CVE、27 个排除 CVE）
├── cve_to_test_mapping.csv      # 7 行 CVE ↔ 官方测试套件平铺映射表
├── rq1_batch1_cves.txt          # 7 个入选 Batch 1 的 CVE ID 列表（与 autoql_data/rq1_batch1_cves.txt 同步）
├── build_rq1_benchmark.py       # 复现脚本（默认仅整理文件与映射，不编译/不建库）
└── suites/
    ├── cwe022_zipslip/          # CWE-022 Zip Slip（ZipTest.java + ZipSlip.expected + ground_truth.json）
    ├── cwe078_cmdi/             # CWE-078 命令注入（Test.java + ExecTainted.ext.yml + expected + ground_truth.json）
    ├── cwe190_info_loss/        # CWE-190 窄化与整数溢出（Test.java + commons-lang3 stub + InformationLoss.expected + ground_truth.json）
    └── cwe532_sensitive_log/    # CWE-532 敏感信息写日志（Test.java + TokenSequenceParserTest.java + log4j2 stub + expected + ground_truth.json）
```

---

## 一、CVE ↔ 官方测试套件映射总览（7 CVE ↔ 4 Suites）

| # | CVE ID | 来源列表 | 项目（Repo） | 数据集 CWE | 对应测试套件 (`suite_id`) | 对应官方 Query（CodeQL 2.23.3） | 对齐度 | 漏洞位置（buggy 行号）与核心机理 |
|---|---|---|---|---|---|---|---|---|
| 1 | `CVE-2022-25842` | `cve_bak.txt` | `alibaba/one-java-agent` | CWE-022 | [`cwe022_zipslip`](suites/cwe022_zipslip/) | `Security/CWE/CWE-022/ZipSlip.ql` | exact | `IOUtils.java::unzip [L106-161]`：`ZipEntry.getName()` 未做规范路径前缀校验即写入 `FileOutputStream`（fix 中删除该方法） |
| 2 | `CVE-2022-32287` | `cve_bak.txt` | `apache/uima-uimaj` | CWE-022 | [`cwe022_zipslip`](suites/cwe022_zipslip/) | `Security/CWE/CWE-022/ZipSlip.ql` | exact | `FileUtil.java::extractFilesFromJar [L729-759]`：`JarEntry.getName()` 未做目标目录边界校验即解压写文件 |
| 3 | `CVE-2020-2261` | `RQ1.txt` | `jenkinsci/perfecto-plugin` | CWE-078 | [`cwe078_cmdi`](suites/cwe078_cmdi/) | `Security/CWE/CWE-078/ExecTainted.ql` | exact | `PerfectoBuildWrapper.java::getTunnelId [L151-194]` / `setUp [L205-252]`：Jenkins 构建/凭据参数拼接进 `bash -c` / `cmd.exe /c` 并在 `getTunnelId` 中经 `Runtime.exec` / `ProcessBuilder` 执行（fix 删除 `getTunnelId` 并增加输入正则校验） |
| 4 | `CVE-2017-1000487` | `RQ1.txt` | `codehaus-plexus/plexus-utils` | CWE-078 | [`cwe078_cmdi`](suites/cwe078_cmdi/) | `Security/CWE/CWE-078/ExecTainted.ql` | strong | `Commandline.java::execute [L618-659]` / `getShellCommandline` / `Shell.getRawCommandLine`：未无条件转义的参数通过 `getShellCommandline()` 传入 `/bin/sh -c` 并由 `Runtime.exec` 执行 |
| 5 | `CVE-2025-52520` | `cve_bak.txt` | `apache/tomcat` | CWE-190 | [`cwe190_info_loss`](suites/cwe190_info_loss/) | `Likely Bugs/Arithmetic/InformationLoss.ql` | strong | `Request.java::parseParts [L2462-2622]`：`int postSize = 0` 循环累加 `postSize += (int) part.getSize()`（显式 `long->int` 窄化强转 + `int` 累加溢出绕过 `maxPostSize`），修复改为 `long` + `Math.addExact` |
| 6 | `CVE-2025-26795` | `cve_bak.txt` | `apache/iotdb` | CWE-200* | [`cwe532_sensitive_log`](suites/cwe532_sensitive_log/) | `Security/CWE/CWE-532/SensitiveInfoLog.ql` | exact | `IoTDBDataSourceFactory.java::setProperties [L43-64]`：`logger.info("Password set {}", password)` 明文记录密码（修复直接删除日志行） |
| 7 | `CVE-2025-26864` | `cve_bak.txt` | `apache/iotdb` | CWE-200* | [`cwe532_sensitive_log`](suites/cwe532_sensitive_log/) | `Security/CWE/CWE-532/SensitiveInfoLog.ql` | exact | `OpenIdAuthorizer.java::login [L148-183]`：`logger.error(..., token, password)` 明文记录密码（与 `CVE-2025-26795` 共享修复 commit `34fcaff6`，位于不同子模块） |

> **说明**：
> - `*` `CVE-2025-26795` 与 `CVE-2025-26864` 在 NVD 中标注为宽泛的 `CWE-200`，实际代码漏洞为**明文密码写入日志**，精确对应 CodeQL 官方 `CWE-532 (SensitiveInfoLog.ql)`。
> - **对 `CVE-2025-26864` 的实验注意点**：`OpenIdAuthorizer.login` 在修复后移除了 `password` 日志，但仍保留 `logger.error("... username (token): {}", token)`（将名为 `token` 的参数当作用户名打印）；若生成的 CWE-532 query 将所有名为 `token` 的变量均判为敏感源，在 `fixed` 侧可能继续报警，实验分析时需留意该点。
> - **对应 `autoql_data/fix_info.csv` 同步修正**：上述 7 个 CVE 的 ground truth 已逐一按 buggy 源码核验修正（补齐 `CVE-2020-2261` 缺失的核心 Sink `PerfectoBuildWrapper.getTunnelId`，精简 `CVE-2020-2261` / `CVE-2017-1000487` / `CVE-2025-26864` 中的无关方法，去重并修正 `CVE-2025-52520` / `CVE-2022-25842` 的 buggy 行号）。

---

## 二、4 组官方测试套件内容与 Ground Truth 统计

每组测试套件的 `suites/<suite_id>/ground_truth.json` 均记录了逐行标注的 `expected_positives`（含官方行号 `official_lines` 与逻辑等价 sink 行号 `accept_lines`）、`expected_negatives`（安全/已净化用例），并将官方测试文件本身标注为误报的行单独归类到 `known_official_spurious`。

| Suite ID | CWE | 包含测试文件 | 依赖 Stubs / 配置 | 正例（逻辑用例 / 官方告警位点） | 负例（安全用例） | 官方已知伪告警 (`known_official_spurious`) | 原始官方路径 (`reference/codeql/java/ql/test/query-tests/security/...`) |
|---|---:|---|---|---:|---:|---:|---|
| `cwe022_zipslip` | CWE-022 | `ZipTest.java` | 无（纯 JDK） | 3 / 3 | 5 | 0 | `CWE-022/semmle/tests/` |
| `cwe078_cmdi` | CWE-078 | `Test.java` | `ext/ExecTainted.ext.yml`（启用 `local` threat model） | 5 / 5 | 5 | 0 | `CWE-078/` |
| `cwe190_info_loss` | CWE-190 | `Test.java` | `stubs/apache-commons-lang3-3.7` | 3 / 3 | 5 | 1 (`Test.java:87`) | `CWE-190/semmle/tests/` |
| `cwe532_sensitive_log` | CWE-532 | `Test.java`, `TokenSequenceParserTest.java` | `stubs/apache-log4j-2.14.1` | 2 / 2 | 5 | 0 | `CWE-532/` |
| **合计** | **4 类** | **5 个文件** | — | **13 / 13** | **20** | **1** | — |

### 各套件评测要点提示
1. **`cwe078_cmdi`**：官方测试以 `main(String[] args)` 为源，运行官方 `ExecTainted.ql` 时需加载 `ext/ExecTainted.ext.yml`（或 `--threat-models=local`）；`ground_truth.json` 的 `accept_lines` 同时兼容报在 `new ProcessBuilder(...)`（官方行为）与紧随其后的 `pb.start()` 的生成 query。
2. **`cwe190_info_loss`**：官方 `Test.java` 中包含多个 CWE-190 子规则用例，其中 `InformationLoss` 对应第 68、289、293 行（正例）与第 76 行（安全 `long` 累加负例）；第 87 行 `int i = 0; long j = 100; i += j;` 在官方源码注释中明示为 `FALSE POSITIVE`，单独记在 `known_official_spurious`。此外 `Test.java` 第 202、241、280 行也包含显式 `(int)` 窄化强转用例，可作为 `CVE-2025-52520` 显式 `(int) part.getSize()` 的补充观察点。

---

## 三、经源码与补丁 diff 深度核查后移出 Batch 1 的 3 个 CVE 说明

初筛阶段曾将以下 3 个 CVE 纳入候选，但在深入核查其本地仓库 buggy 源码与修复 diff 后，发现存在**机理错配或“泛化与 fixed 消警天然冲突”**，因此移出 Batch 1（对应暂不启用的 `cwe327_weak_crypto` 与 `cwe918_ssrf` 套件目录亦一并清理）：

| CVE ID | 原拟对应套件 | 实查代码发现的核心问题 | 移出原因 |
|---|---|---|---|
| **`CVE-2025-27508`**<br>(`NationalSecurityAgency/emissary`, CWE-327) | `cwe327_weak_crypto` | 查看 `ChecksumCalculator.java` 修复 diff（`da3a81a8`）发现：**补丁完全没有移除 `this("SHA-1", true)`，也没有修改 `MessageDigest.getInstance(alg)`**，仅仅删掉了类与构造器的 `public` 关键字（改为包级可见）并补充 Javadoc 说明“仅供内部 Kff 使用”。 | **泛化与消警天然冲突**：任何正常的弱哈希 query 在 `fixed` 上都会继续报警（`still_present`）；若为了在 `fixed` 消警而强加 `isPublic()` 限制，则在官方 `CWE-327` 的包级可见测试方法 `WeakHashing.hashing()` 与 `class Test` 上会直接 0 召回。 |
| **`CVE-2023-51441`**<br>(`apache/axis-axis1-java`, NVD 标 CWE-918) | `cwe918_ssrf` | 查看 `ServiceFactory.java::getService`（L86–135）源码与 diff（`685c309f`）发现：实际 Sink 是 **`InitialContext.lookup(name)`（JNDI 注入，CWE-074）**而非 HTTP SSRF（`java.net.URL` / `HttpClient`）；且修复仅是在原有协议黑名单 `if` 条件中追加了 `"IIOP"` 和 `"CORBANAME"` 两个字符串判断。 | **双重问题**：① 真实机理是 JNDI 注入（对应官方 `CWE-074/JndiInjection`）而非 `cwe918_ssrf`；② 补丁仅靠追加两个黑名单字符串修复，通用 JNDI query 在 `buggy` 与 `fixed` 上会同样触发，无法自然在 `fixed` 消警。 |
| **`CVE-2024-48944`**<br>(`apache/kylin`, CWE-918) | `cwe918_ssrf` | 追踪跨文件数据流确认存在真实的 `@RequestParam("host")`（`NSystemController`）→ `NBasicController.decodeHost` → `NBasicController.getHttpResponse`（`restTemplate.exchange`） / `downloadFromRemoteHost`（`restTemplate.execute`）SSRF 链路；但查看修复 diff（`4e6a5acd`）发现：补丁仅在 `decodeHost` 中加了 `EncryptUtil.decrypt`，**却在第 643 行保留了 `if (host.startsWith("http://")) return host;`，在第 650 行 `catch` 异常后也依然 `return host;`**。 | **补丁本身留有直通绕过路径**：任何通用 SSRF query（包括官方 `RequestForgery.ql`）在 `fixed` 侧仍能经 `http://` 分支或异常回退分支到达 `RestTemplate` Sink，导致 `fixed` 验证持续报 `still_present`；此外 `fix_info.csv` 原本也缺失全部 Sink 函数。 |

---

## 四、其余 24 个初筛未入选 CVE 汇总

为避免评估中出现“CVE 漏洞机理与官方测试用例根本不是同一类漏洞”导致的伪失败，初筛阶段排除了以下 24 个候选 CVE（加上上方 3 个深度核查移出的 CVE，共 27 个排除，7 + 27 = 34 个候选全覆盖）：

| 排除类别 | 数量 | CVE 列表与简明原因 |
|---|---:|---|
| **官方无对应安全测试套件（框架/业务逻辑/鉴权/状态机类）** | 16 | `CVE-2025-30177` (Camel header filter)、`CVE-2025-24399` (Jenkins OIDC 用户名大小写)、`CVE-2025-22227` (Reactor Netty 重定向头泄露)、`CVE-2025-53003` (Jans scope 校验)、`CVE-2025-54380` (Opencast 账号信息暴露)、`CVE-2014-3576` (ActiveMQ shutdown 命令)、`CVE-2025-23015` (Cassandra 角色权限)、`CVE-2025-1391` (Keycloak org mapper)、`CVE-2025-48734` (BeanUtils `declaringClass`)、`CVE-2023-51982` (CrateDB `X-Real-IP`)、`CVE-2025-3910` (Keycloak required actions)、`CVE-2025-7365` (Keycloak IdP 账号绑定)、`CVE-2025-24789` (Snowflake JDBC 浏览器路径)、`CVE-2025-31720`/`CVE-2025-31721` (Jenkins agent 权限检查)、`CVE-2025-2240` (SmallRye metrics OOM) |
| **NVD CWE 相同但具体漏洞机理与官方测试用例不匹配** | 7 | `CVE-2025-27522` & `CVE-2025-27531`（InLong MySQL JDBC URL 字符串黑名单绕过 ≠ 官方 CWE-502 `ObjectInputStream`/XStream/Kryo 反序列化测试）；`CVE-2021-30181`（Dubbo `ScriptEngine.eval` ≠ 官方 CWE-094 Groovy/JEXL/MVEL/SpEL/OGNL 测试）；`CVE-2023-34468` & `CVE-2025-30067`（NiFi/Kylin JDBC 参数注入 RCE ≠ 官方 CWE-094 测试）；`CVE-2022-1274`（Keycloak 邮件 HTML 模板注入 ≠ 官方 CWE-079 Servlet/Spring XSS 测试）；`CVE-2025-53103`（JUnit XML 报告写入 Git URL 凭据 ≠ 官方 CWE-312 Cookie/Android 测试） |
| **本地缺少补丁 diff 暂未核验机理** | 1 | `CVE-2025-24790`（Snowflake JDBC 缓存文件权限，需核验是否对应 `CWE-377/TempDirLocalInformationDisclosure` 后再决定是否纳入后续批次） |

全部 27 条排除记录的详细说明见 [`manifest.json`](manifest.json) 中的 `excluded_candidates` 字段。
