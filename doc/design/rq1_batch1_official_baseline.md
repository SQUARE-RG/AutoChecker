# RQ1 Batch 1（7 个 CVE）官方 CodeQL 2.23.3 Query 扫描基线报告

- **扫描时间**：2026-12-03
- **CodeQL 版本**：`codeql-bundle-2.23.3`（官方查询包 `codeql/java-queries@1.8.2`）
- **评估对象**：`autoql_data/rq1_batch1_cves.txt` 中的全部 7 个 CVE（共 14 个预构建 `-vul` / `-fix` 数据库）
- **判定口径**：与 AutoQL 保持完全一致——使用 [evaluator.py](../../src/autoql/query_agent/evaluator.py) 基于 [fix_info.csv](../../autoql_data/fix_info.csv) 的 `(file, class, method)` 函数级集合匹配判定 `hit_function`、`fixed_target_status` 与 `verified`（`vul` 命中目标函数且 `fix` 告警消失/目标已删）。

---

## 一、核心汇总结论

| 指标 | 主官方 Query（7 个 CVE） | 计入同 CWE 伴随 Query（含 `--threat-model=all`） |
|---|---:|---:|
| **`vul` 侧目标函数命中数（Recall）** | **4 / 7（57.1%）** | **4 / 7（57.1%）**（伴随 query 无额外命中） |
| **`vul` 命中 + `fix` 消警（Verified）** | **2 / 7（28.6%）** | **2 / 7（28.6%）** |
| **`vul` 漏报（FN）** | **3 / 7（42.9%）**：`CVE-2020-2261`、`CVE-2017-1000487`、`CVE-2025-52520` | 同左（3 / 7） |
| **`fix` 侧残余误报（FP on fixed）** | **2 / 4 已命中 CVE**：`CVE-2022-32287`、`CVE-2025-26864` | 同左 |
| **全库非目标告警（Non-target Alerts）** | 主 query 合计 **4 条**（Tomcat 2 条明确 FP；IoTDB 1 条真实未修复密码泄露 + 1 条同类 token 日志） | 全量 query 合计 **11 条**（Tomcat 9 条 + IoTDB 2 条） |

> **关键发现（对 AutoQL 研究动机的直接实证）**：即使在这批**严格筛选出与官方测试套件机理一致**的 7 个真实 CVE 上，CodeQL 2.23.3 官方 query 在 `vul` 侧的召回率也只有 **57.1%（4/7）**，而真正能在 `vul/fix` 两侧精准区分漏洞与补丁的仅 **28.6%（2/7）**。主要瓶颈集中在三类：
> 1. **框架/库入口 Source 缺失**：Jenkins `@DataBoundConstructor` 字段（`CVE-2020-2261`）、工具库公共 API `Commandline`（`CVE-2017-1000487`）、Servlet multipart `part.getSize()`（`CVE-2025-52520`）未被官方默认/全量 threat model 覆盖；
> 2. **显式语法/包装层绕过官方模式**：显式 `(int) part.getSize()` 绕过了 `InformationLoss.ql` 的隐式窄化规则；自定义包装函数 `normalizeToUnix(file.getCanonicalPath()).startsWith(prefix)` 破坏了 `ZipSlip.ql` 的净化识别导致 `fix` 误报；
> 3. **启发式命名规则过宽**：`SensitiveInfoLog.ql` 仅凭参数名 `token` 触发，导致 `CVE-2025-26864` 修复删掉 `password` 后仍在 `fix` 侧持续报警。

---

## 二、主官方 Query 扫描总表（7 个 CVE）

| CVE ID | CWE | 项目 | 主官方 Query (`rule_id`) | `vul` 命中 | `vul` 告警<br>(目标 / 非目标 / 总计) | `fix` 状态 | `fix` 告警<br>(目标 / 非目标 / 总计) | `verified` | 耗时 (vul / fix) | 结论 |
|---|---|---|---|---:|---:|---|---:|---:|---:|---|
| `CVE-2022-25842` | CWE-022 | `alibaba/one-java-agent` | `ZipSlip.ql` (`java/zipslip`) | **是** | 1 / 0 / 1 | `target_deleted` | 0 / 0 / 0 | **True** | 10.6s / 10.5s | ✅ 精准命中，零误报 |
| `CVE-2022-32287` | CWE-022 | `apache/uima-uimaj` | `ZipSlip.ql` (`java/zipslip`) | **是** | 1 / 0 / 1 | `still_present` | **1** / 0 / 1 | **False** | 22.4s / 22.1s | ⚠️ `vul` 命中但 **`fix` 误报**（未识别 `normalizeToUnix` 净化） |
| `CVE-2020-2261` | CWE-078 | `jenkinsci/perfecto-plugin` | `ExecTainted.ql` (`java/command-line-injection`) | **否** | 0 / 0 / 0 | `disappeared` | 0 / 0 / 0 | **False** | 9.3s / 9.3s | ❌ **漏报**（即使开 `--threat-model=all` 仍 0 告警） |
| `CVE-2017-1000487` | CWE-078 | `codehaus-plexus/plexus-utils` | `ExecTainted.ql` (`java/command-line-injection`) | **否** | 0 / 0 / 0 | `disappeared` | 0 / 0 / 0 | **False** | 11.5s / 11.4s | ❌ **漏报**（即使开 `--threat-model=all` 仍 0 告警） |
| `CVE-2025-52520` | CWE-190 | `apache/tomcat` | `InformationLoss.ql` (`java/implicit-cast-in-compound-assignment`) | **否** | 0 / **2** / 2 | `disappeared` | 0 / **2** / 2 | **False** | 29.4s / 28.6s | ❌ **漏报 + 2 条全库误报** |
| `CVE-2025-26795` | CWE-532 | `apache/iotdb` (jdbc) | `SensitiveInfoLog.ql` (`java/sensitive-log`) | **是** | 1 / 0 / 1 | `disappeared` | 0 / 0 / 0 | **True** | 22.8s / 24.6s | ✅ 精准命中，零误报 |
| `CVE-2025-26864` | CWE-532 | `apache/iotdb` (node-commons) | `SensitiveInfoLog.ql` (`java/sensitive-log`) | **是** | 3 / **2** / 5 | `still_present` | **2** / **2** / 4 | **False** | 42.9s / 43.1s | ⚠️ `vul` 命中但 **`fix` 仍报 2 条 `token`** + 2 条非目标告警 |

---

## 三、同 CWE 伴随官方 Query 扩展扫描结果

为确认是否存在“主 query 漏报但同 CWE 其它官方 query 命中”的情况，对 CWE-022 / CWE-078 / CWE-190 额外扫描了 10 组同 CWE 官方 query（含 `--threat-model=all`）：

| CVE ID | 伴随官方 Query | Threat Model | `vul` 目标命中 | `vul` 总告警 (非目标) | `fix` 总告警 (非目标) | `verified` | 说明 |
|---|---|---|---:|---:|---:|---:|---|
| `CVE-2022-25842` | `TaintedPath.ql` (`java/path-injection`) | default | 否 | 0 (0) | 0 (0) | False | 无 HTTP/远程源 |
| `CVE-2022-32287` | `TaintedPath.ql` (`java/path-injection`) | default | 否 | 0 (0) | 0 (0) | False | 无 HTTP/远程源 |
| `CVE-2020-2261` | `ExecTainted.ql` | **all** | 否 | 0 (0) | 0 (0) | False | Jenkins `@DataBoundConstructor` 仍非内置源 |
| `CVE-2020-2261` | `ExecUnescaped.ql` (`java/concatenated-command-line`) | default | 否 | 0 (0) | 0 (0) | False | 仅查单字符串 `exec(String)`，不覆盖 `String[]{"bash","-c",...}` |
| `CVE-2020-2261` | `ExecRelative.ql` (`java/relative-path-command`) | default | 否 | 0 (0) | 0 (0) | False | 无命中 |
| `CVE-2017-1000487` | `ExecTainted.ql` | **all** | 否 | 0 (0) | 0 (0) | False | 工具库无内置入口源 |
| `CVE-2017-1000487` | `ExecUnescaped.ql` | default | 否 | 0 (0) | 0 (0) | False | 传 `String[]`（`getShellCommandline()`）而非直接字符串拼接 |
| `CVE-2025-52520` | `ArithmeticTainted.ql` (`java/tainted-arithmetic`) | default | 否 | 1 (1) | 1 (1) | False | 漏报 `Request.parseParts`；报 `ManagerServlet.java:1201` |
| `CVE-2025-52520` | `ArithmeticUncontrolled.ql` (`java/uncontrolled-arithmetic`) | default | 否 | 0 (0) | 0 (0) | False | 漏报 `Request.parseParts` |
| `CVE-2025-52520` | `ArithmeticWithExtremeValues.ql` (`java/extreme-value-arithmetic`) | default | 否 | 2 (2) | 2 (2) | False | 漏报；报 `AbstractAccessLogValve:319`、`Http2UpgradeHandler:545` |
| `CVE-2025-52520` | `ComparisonWithWiderType.ql` (`java/comparison-with-wider-type`) | default | 否 | 4 (4) | 4 (4) | False | 漏报；报 `AbstractAccessLogValve:328,335`、`DateFormatCache:163,170` |

**伴随 Query 结论**：在 3 个被主官方 query 漏报的 CVE（`CVE-2020-2261`、`CVE-2017-1000487`、`CVE-2025-52520`）上，**所有同 CWE 伴随官方 query（含开启 `--threat-model=all`）同样全部漏报（0 目标命中）**。

---

## 四、逐 CVE 命中细节与误报人工代码核验

### 1. `CVE-2022-25842`（`alibaba/one-java-agent`, CWE-022）—— ✅ 官方完全通过
- **`vul` 命中**：`ZipSlip.ql` 精准报出 `IOUtils.java:122` (`entry.getName()`) → `IOUtils.java:129` (`destinationParent.mkdirs()`) / `FileOutputStream`，位于目标方法 `IOUtils.unzip` 内。
- **`fix` 状态**：`unzip` 在修复提交中被删除，`fix` 侧 0 告警，`verified = True`。
- **误报情况**：全库 0 非目标告警，无误报。

### 2. `CVE-2022-32287`（`apache/uima-uimaj`, CWE-022）—— ⚠️ `vul` 命中，`fix` 侧明确误报
- **`vul` 命中**：`ZipSlip.ql` 精准报出 `FileUtil.java:741` (`jarEntry.getName()`) → `FileUtil.java:744` (`dir.mkdirs()`)，全库 0 非目标告警。
- **`fix` 误报根因**：修复代码（`uima-uimaj-fix/.../FileUtil.java:789-798`）实际已正确添加目录越界防护：
  ```java
  File file = new File(targetDir, jarEntry.getName());
  if (!normalizeToUnix(file.getCanonicalPath()).startsWith(prefix)) {
    throw new IOException(...);
  }
  File dir = file.getParentFile();
  if (!dir.exists() && !dir.mkdirs()) { ... }
  ```
  但由于 `file.getCanonicalPath()` 外套了一层自定义函数 `normalizeToUnix(...)`（仅做 `\` → `/` 替换），CodeQL 官方 `ZipSlip.ql` 的内置 barrier 无法穿透该函数识别 `startsWith` 校验，导致 **`fix` 侧仍在 L789→L798 误报**（`still_present`，`verified = False`）。

### 3. `CVE-2020-2261`（`jenkinsci/perfecto-plugin`, CWE-078）—— ❌ 官方全线漏报
- **漏报根因**：
  1. `ExecTainted.ql` 依赖 `ActiveThreatModelSource`（HTTP Servlet / Spring / 命令行参数等）；而 Jenkins 插件的配置输入来自 `@DataBoundConstructor` 注入的实例字段（`perfectoConnectLocation`、`pcParameters`）与 `PerfectoCredentials`，即便启用 `--threat-model=all` 也未建模为污点源；
  2. `ExecUnescaped.ql` 仅检查单字符串命令行拼接，而 `getTunnelId` 构造的是数组 `String cmdArgs[] = {"bash", "-c", ...}` 与 `{"cmd.exe", "/c", ...}` 后传入 `Runtime.exec(String[])` / `new ProcessBuilder(String[])`，导致 0 告警。
- **误报情况**：`vul` 与 `fix` 均 0 告警。

### 4. `CVE-2017-1000487`（`codehaus-plexus/plexus-utils`, CWE-078）—— ❌ 官方全线漏报
- **漏报根因**：`plexus-utils` 是底层基础工具库（无 Web/CLI 入口点），`Commandline.execute()` 直接把 `getShellCommandline()` 返回的 `String[]` 传入 `Runtime.getRuntime().exec(...)`。`ExecTainted`（default 与 all）因找不到内置 Source 全部 0 告警，`ExecUnescaped` 也因传入数组而非直接 `+` 拼接表达式而 0 告警。
- **误报情况**：`vul` 与 `fix` 均 0 告警。

### 5. `CVE-2025-52520`（`apache/tomcat`, CWE-190）—— ❌ 5 条官方 Query 全线漏报 + 多条误报
- **漏报根因**：`Request.parseParts` 第 2592 行为 `postSize += (int) part.getSize();`：
  - `InformationLoss.ql` 仅匹配**隐式**窄化复合赋值（`int += long`），而此处有显式 `(int)` 强转，直接绕过；
  - `ArithmeticTainted.ql` / `ArithmeticUncontrolled.ql` 未将 Apache FileUpload `ApplicationPart.getSize()` 视为受污染/不可控整数源，因此也漏报。
- **非目标告警逐条人工核验（均在 `vul` 与 `fix` 上相同存在）**：
  - `InformationLoss.ql`（2 条，**均为明确误报 FP**）：
    1. `Http2UpgradeHandler.java:769`：`headerFrameBuffers.getHeader()[4] += FLAG_END_OF_HEADERS;` —— `FLAG_END_OF_HEADERS` 为固定小常量位标志 `0x04`，加到 `byte` 帧标志位上绝不溢出（**FP**）；
    2. `MultipartStream.java:361`：`final long res = Math.min(av, bytes); head += res;` —— `av = available()` 为 `int`，故 `res <= av <= Integer.MAX_VALUE`，绝不溢出（**FP**）。
  - `ArithmeticTainted.ql`（1 条）：`ManagerServlet.java:1201` (`if (idle >= 0 && time >= idle * 60)`) —— 管理员接口 `idle` 参数乘 60 无边界检查（低危/非目标）。
  - `ArithmeticWithExtremeValues.ql`（2 条）：`AbstractAccessLogValve.java:319`、`Http2UpgradeHandler.java:545`（非目标）。
  - `ComparisonWithWiderType.ql`（4 条）：`AbstractAccessLogValve.java:328,335`、`DateFormatCache.java:163,170`（非目标）。

### 6. `CVE-2025-26795`（`apache/iotdb` jdbc, CWE-532）—— ✅ 官方完全通过
- **`vul` 命中**：`SensitiveInfoLog.ql` 精准报出 `IoTDBDataSourceFactory.java:57` (`logger.info("Password set {}", password)`)。
- **`fix` 状态**：修复删除该行后 `fix` 侧 0 告警，`verified = True`。
- **误报情况**：全库 0 非目标告警，无误报。

### 7. `CVE-2025-26864`（`apache/iotdb` node-commons, CWE-532）—— ⚠️ `vul` 命中，`fix` 侧残余误报 + 发现 1 处真实非目标漏洞
- **`vul` 目标命中（3 条）**：`OpenIdAuthorizer.java` 目标方法 `login(String token, String password)` 内报 3 条：L152 (`token`)、L153 (`password`)、L165 (`password`)。
- **`fix` 目标残余告警（2 条，导致 `still_present` / `verified = False`）**：修复删掉了两处 `password` 输出，但保留了 `logger.error("... username (token): {}", token)` (L151) 与 `logger.error("Unable to login the user with Username (token) {}", token, e)` (L163)。官方 `SensitiveInfoLog.ql` 仅基于变量名包含 `token` 继续报警。
- **全库非目标告警人工核验（2 条，`vul` 与 `fix` 均存在）**：
  1. **`SessionPool.java:653`（✅ 真实未修复漏洞 TP）**：
     ```java
     LOGGER.warn("the SessionPool has wait for {} seconds to get a new connection: {} with {}, {}",
         (System.currentTimeMillis() - start) / 1000, formattedNodeUrls, user, password);
     ```
     在超时警告日志里直接打印了明文 `password`，属于上游 IoTDB 在该版本中**真实存在但未被本次补丁修复的同源漏洞**（非误报）。
  2. **`OpenIdAuthorizer.java:242`（与 `login` 同质的 `token` 日志）**：`isAdmin(String token)` 中 `logger.warn("Unable to validate token {}!", token, e);`，仅在 JWT 校验失败时记录该值。

---

## 五、对 AutoQL 后续实验（RQ1 & 消融对比）的启示

1. **凸显 AutoQL 解决“官方漏报 + 补丁误报”的核心价值**：
   - 官方 query 在本批 7 个机理对齐 CVE 上仅 **2/7（28.6%）** `verified`；
   - 特别是 `CVE-2020-2261`、`CVE-2017-1000487`、`CVE-2025-52520` 属于**官方全线漏报**的真实 CVE，`CVE-2022-32287` 属于**官方在修复版误报**的真实 CVE——若 AutoQL 既能在原库上通过 `vul/fix` 双库验证（超越官方在特定仓库上的漏报与净化盲区），又能在 `experiment/rq1_benchmark/suites/` 对应官方测试用例上取得高召回与低误报，就能形成极强的论文论点（**兼具仓库特殊性精准建模 + 跨仓库泛化能力**）。
2. **`CVE-2025-26864` 对比说明**：该 CVE 修复后仍保留 `token` 日志，属于官方启发式敏感词列表与项目实际安全边界的冲突；在统计 `CVE-2025-26864` 的实验数据时，可将“官方 query 在 `fix` 上因 `token` 持续报警”作为典型案例说明。
