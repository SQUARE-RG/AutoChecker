# RQ2 最新版仓库扫描未公开漏洞整理与审计归档报告

> **用途**：内部安全审计留档与 ISSTA 2027 论文 RQ2 实验素材库（基于 `batch_01+02` 12 个最新版 Java 开源仓库扫描结果整理）。  
> **生成时间（UTC）**：`2026-12-28`  
> **保密提示**：本文件记录了未公开/未修复漏洞的精确仓库名、Commit SHA、源码路径与动态复现 PoC，**仅限内部留档与负责任披露使用**；写入论文正文或 Table 7 时，必须严格使用第 4 节的脱敏版本。

---

## 一、发现总览

| 内部编号 | 仓库 / 分支 / 版本 | 测试 Commit (日期) | CWE | 漏洞类型与影响 | 发现来源 | 动态 PoC 验证 | 已有 CVE 区分 | 当前 RQ2 统计口径 |
| :--- | :--- | :--- | :---: | :--- | :--- | :---: | :--- | :--- |
| **`N1`** (`V_SPARK_EXTERNAL_PARTIAL_TRAVERSAL`) | `perwendel/spark` (`master`, `2.9.4-SNAPSHOT`) | `1973e402f5d4` (`2022-07-10`) | `CWE-022` | **同级前缀部分路径穿越**（任意读同级前缀目录文件，同时影响 `External` 与 `ClassPath` 静态资源）+ **全文件系统 400/404 文件存在探测** | `official_codeql` (`java/path-injection`) 直接命中 5 raw / 4 dedup | **已通过**（External 读取 + Oracle + ClassPath 读取） | 区别于历史 `CVE-2016-9177`/`CVE-2018-9159` 及软链漏洞 `CVE-2026-17459` | 计入 `official_codeql`：`Confirmed=1, New=1` |
| **`N2`** (`V_HUTOOL_BUILDFILE_PRECHECK_MKDIRS`) | `chinabugotech/hutool` (`v5-master`, `5.8.48`) | `87ec11862baa` (`2026-10-09`) | `CWE-022` | **部分 Zip Slip：Linux/macOS 下任意目录创建**（`FileUtil.file()` 先 `buildFile().mkdirs()` 后 `checkSlip()`） | 审计 `autoql_init` (`CVE-2018-17297`) 与 `official_codeql` (`java/zipslip`) 告警链时在上游发现 | **已通过**（端到端 `ZipUtil.unzip` 实测创建越界多级目录） | 区别于已修复的 `CVE-2018-17297`（任意文件写入已由 `checkSlip` 阻断） | 严格口径暂不计入当前告警 TP（所报 sink 在 `checkSlip` 之后）；列为同链审计新发现 & 规则泛化改进目标 |

*(注：本批扫描中 `autoql_init` 另在 `x-stream/xstream` `master` `a0f1637e` 上独立命中了 `RecordConverter` 绕过 `SecurityMapper` 的高危 RCE 变体，对应已公开 `CVE-2026-154293` (CVSS 9.2)，已在 [autoql_init/alerts_for_audit.csv](file:///root/code_check/experiment/rq2_eval/scans/autoql_init/alerts_for_audit.csv) 中记为 `Confirmed=1, New=0`，本文聚焦上述两项未公开漏洞。)*

---

## 二、漏洞一：`perwendel/spark` 静态资源处理器同级前缀部分路径穿越与文件存在探测

### 2.1 基本信息

- **受影响项目**：`perwendel/spark`（SparkJava，`com.sparkjava:spark-core`）
- **验证版本与快照**：`2.9.4-SNAPSHOT`，`master` 分支最新提交 `1973e402f5d4c1442ad34a1d38ed0758079f7773`（`2022-07-10`，上游仓库此后未再更新）
- **漏洞分类**：`CWE-022`（Improper Limitation of a Pathname to a Restricted Directory / Partial Path Traversal）
- **关联扫描告警**：
  - `official_codeql`（`java/path-injection`）命中 5 条原始告警 / 4 个去重位置（见 [official_codeql/audit_report.md](file:///root/code_check/experiment/rq2_eval/scans/official_codeql/audit_report.md)）：
    - [AbstractFileResolvingResource.java:112](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/AbstractFileResolvingResource.java#L107-L116)（`isReadable()`）
    - [ExternalResource.java:52](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ExternalResource.java#L51-L58)（`isDirectory()`）
    - [ExternalResource.java:57](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ExternalResource.java#L55-L59)（`exists()`）
    - [ExternalResource.java:67](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ExternalResource.java#L65-L68)（`getInputStream()`）
  - **人工扩展审计发现**：同仓库的 [ClassPathResourceHandler.java](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ClassPathResourceHandler.java#L60-L87) 与 [ClassPathResource.java](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ClassPathResource.java#L75-L112) 复用同一套规范化与前缀校验逻辑，**同样受同级前缀部分路径穿越影响**。

### 2.2 漏洞根因与触发链

该漏洞由 **三个叠加缺陷** 共同触发（Linux 与 Windows 均受影响）：

1. **规范化阶段分隔符不一致（`UriPath.canonical` 忽略反斜杠 `\`，但 `StringUtils.cleanPath` 将 `\` 视为路径分隔符并折叠 `..`）**：
   - Spark 接收请求后，Jetty 会将 URL 编码的 `%5c` 解码为 `\` 传入 `HttpServletRequest.getServletPath()` / `getPathInfo()`（Spark 自带单测 [StaticFilesTestExternal.java:120-128](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/test/java/spark/staticfiles/StaticFilesTestExternal.java#L120-L128) 即显式发送 `URLEncoder.encode("..\\..\\...", "UTF-8")`）。
   - [ExternalResourceHandler.java:66](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ExternalResourceHandler.java#L60-L86)（及 `ClassPathResourceHandler.java:66`）先调用 [UriPath.canonical(path)](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/UriPath.java#L32-L60)。`UriPath.canonical()` **仅按正斜杠 `'/'` 切分**，因此 `/..\static-secret\flag.txt` 原样通过。
   - 随后拼接 `baseResource`（如 `/srv/app/static`）得到 `/srv/app/static/..\static-secret\flag.txt`，传入 `new ExternalResource(addedPath)`（或 `new ClassPathResource(addedPath)`）。
   - 构造函数调用 [StringUtils.cleanPath(path)](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/utils/StringUtils.java#L218-L266)，第 `222` 行无条件将所有 `\` 替换为 `/`（跨平台，包括 Linux），并折叠 `static/..`，最终构造出越界路径 `/srv/app/static-secret/flag.txt`（或 classpath 路径 `public-secret/secret.properties`）。
2. **目录边界检查缺少路径分隔符（Partial Path Traversal）**：
   - [DirectoryTraversal.java:18-34](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/staticfiles/DirectoryTraversal.java#L18-L34) 中，`protectAgainstForExternal()` 与 `protectAgainstInClassPath()` 均调用 `isPathWithinFolder()`：
     ```java
     private static boolean isPathWithinFolder(String path, String folder) {
         String rlatsPath = removeLeadingAndTrailingSlashesFrom(path);
         String rlatsFolder = removeLeadingAndTrailingSlashesFrom(folder);
         return rlatsPath.startsWith(rlatsFolder);
     }
     ```
   - `removeLeadingAndTrailingSlashesFrom()` 主动剥离了 `folder` 末尾的 `/`（[StringUtils.java:394-406](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/utils/StringUtils.java#L394-L406)），导致 `"srv/app/static-secret/flag.txt".startsWith("srv/app/static")` 返回 `true`，安全校验被完全绕过。
   - 对于 `ClassPathResource`，[ClassPathResource.isInvalidPath()](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ClassPathResource.java#L95-L112) 在 `StringUtils.cleanPath()` 后仅检查 `path.contains("../")`，折叠后的 `/public-secret/secret.properties` 不含 `../`，因此两道防线全部放行。
3. **文件存在性检查先于路径越界检查（Arbitrary File Existence Oracle）**：
   - 在 [ExternalResourceHandler.java:72-85](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/resource/ExternalResourceHandler.java#L72-L85) 中，`resource.exists()` / `resource.isDirectory()` 在 `DirectoryTraversal.protectAgainstForExternal()` **之前**执行。
   - 若越界目标文件（如 `/etc/passwd`）存在，进入 `L81` 分支并由 `L82` 抛出 `DirectoryTraversalDetection`，[StaticFilesConfiguration.java:74-79](file:///root/code_check/cves_latex_repo/perwendel__spark/spark/src/main/java/spark/staticfiles/StaticFilesConfiguration.java#L70-L80) 捕获后返回 **HTTP `400 Bad Request`**；若目标文件不存在，则直接返回 `null`，应用继续走路由返回 **HTTP `404 Not Found`**。攻击者可借此探测服务器上任意路径文件是否存在。

```mermaid
flowchart TD
    A["HTTP GET /..%5cstatic-secret%5cflag.txt"] --> B["AbstractResourceHandler.getResource(req)<br/>Jetty 解码得 /..\\static-secret\\flag.txt"]
    B --> C["UriPath.canonical(path)<br/>仅按 '/' 分段，反斜杠原样放行"]
    C --> D["addPaths(base, path)<br/>/srv/app/static/..\\static-secret\\flag.txt"]
    D --> E["new ExternalResource / ClassPathResource<br/>StringUtils.cleanPath 将 '\\' 转 '/' 并折叠 '..'<br/>-> /srv/app/static-secret/flag.txt"]
    E --> F{"resource.exists()"}
    F -- "不存在" --> G["返回 null -> HTTP 404<br/>(形成存在探测差分)"]
    F -- "存在" --> H["DirectoryTraversal.isPathWithinFolder()<br/>去尾斜杠后 startsWith 校验"]
    H -- "非同级前缀 (如 /etc/passwd)" --> I["抛 DirectoryTraversalDetection<br/>-> HTTP 400"]
    H -- "同级前缀 (static-secret 匹配 static)" --> J["绕过成功! getInputStream() 读取并回传敏感文件 (HTTP 200)"]
```

### 2.3 与已有 CVE 的区分

| CVE 编号 | 影响范围 | 漏洞根因 | 与本漏洞的区别 |
| :--- | :--- | :--- | :--- |
| `CVE-2016-9177` | Spark < `2.5.2` | 静态资源无 `..` 防护 | 已被 `UriPath.canonical` + `DirectoryTraversal` 修复 |
| `CVE-2018-9159` | Spark < `2.7.2` | `file:` URL / 相对路径绕过 | 已被 `ClassPathResource.isInvalidPath` 等加固 |
| `CVE-2026-17459` | Spark ≤ `2.9.4` | `ExternalResourceHandler` 未用 `toRealPath()` 导致**符号链接跟随（CWE-59/61）** | 需静态目录内预先存在指向外部的符号链接；**本漏洞无需任何符号链接**，仅靠编码反斜杠 + `startsWith` 前缀缺陷即可直接读取同级前缀目录文件（且同时波及 `ClassPathResourceHandler`） |

### 2.4 动态 PoC 验证结果

在本地已编译的 `perwendel__spark`（`1973e402f5d4`）上使用 JDK 17 运行端到端验证（测试脚本保存在本次会话 `scratch/e2e_poc/SparkE2EPoC.java`），核心复现逻辑：

```java
// 1. ExternalResourceHandler 同级前缀目录任意文件读取
// base = ".../static", sibling = ".../static-secret/flag.txt" ("TOP_SECRET_EXTERNAL")
AbstractFileResolvingResource r1 = getResource(extHandler, "/..\\static-secret\\flag.txt");

// 2. ExternalResourceHandler 全文件系统 400 vs 404 文件存在探测
getResource(extHandler, "/" + "..\\".repeat(20) + "etc\\passwd");               // -> throws DirectoryTraversalDetection (HTTP 400)
getResource(extHandler, "/" + "..\\".repeat(20) + "etc\\nonexistent_file_xyz"); // -> returns null (HTTP 404)

// 3. ClassPathResourceHandler 同级前缀 classpath 资源任意读取
// baseResource = "/public", classpath 内存在 "public-secret/secret.properties" ("CLASSPATH_SECRET=12345")
AbstractFileResolvingResource r2 = getResource(cpHandler, "/..\\public-secret\\secret.properties");
```

**实测输出**：
```text
[External-Sibling] file=.../ext_fs/static-secret/flag.txt content=TOP_SECRET_EXTERNAL
[External-Oracle /etc/passwd] threw DirectoryTraversalDetection (HTTP 400)
[External-Oracle nonexistent] returned null (HTTP 404)
[ClassPath-Sibling] url=file:.../cp_root/public-secret/secret.properties content=CLASSPATH_SECRET=12345
```

### 2.5 修复建议

1. 在 `ExternalResourceHandler` / `ClassPathResourceHandler` 调用 `UriPath.canonical(path)` **之前**拒绝含 `\` 的路径或先统一规范化分隔符；
2. 在 `DirectoryTraversal.protectAgainstForExternal()` 中使用 `Path.toRealPath()`（或 `toAbsolutePath().normalize()` + 显式组件级 `Path.startsWith(Path)`），禁止对去尾斜杠的字符串使用 `String.startsWith()`；在 `protectAgainstInClassPath()` 中对 `rlatsFolder` 追加 `"/"`（或比较相等 `rlatsPath.equals(rlatsFolder) || rlatsPath.startsWith(rlatsFolder + "/")`）；
3. 将 `DirectoryTraversal` 校验前置到 `resource.exists()` 与 `resource.isDirectory()` 之前，消除 `400 vs 404` 存在探测差分。

### 2.6 对 AutoQL 研究的启示

本批扫描中 `autoql_init`（$Q_0$，来自 `CVE-2018-9159`）在该仓库为 0 告警，原因是 `CVE-2018-9159` 原补丁位于 `ClassPathResourceHandler`，未经过 Stage 2/3 泛化的 $Q_0$ 仅建模了 `ClassLoader` 资源解析 sink，未能泛化到 `ExternalResource` 的 `File`/`FileInputStream` sink（也未识别 `DirectoryTraversal.isPathWithinFolder` 这类不完整字符串前缀 barrier 变体）。这为论文中论证 **Sink 泛化（$\mathcal{K}$）与缺陷 Barrier 识别（$\mathcal{B}$）** 提供了直接的真实世界案例支撑。

---

## 三、漏洞二：`chinabugotech/hutool` `FileUtil.file()` 先 `mkdirs()` 后 `checkSlip()` 导致 Linux/macOS 任意目录创建

### 3.1 基本信息

- **受影响项目**：`chinabugotech/hutool`（原 `dromara/hutool`，`cn.hutool:hutool-core`、`cn.hutool:hutool-extra`）
- **验证版本与快照**：`5.8.48`（`v5-master` 分支最新提交 `87ec11862baae72914df703e25939eb44a8a843c`，`2026-10-09`，**活跃维护中**）
- **漏洞分类**：`CWE-022`（Path Traversal / Partial Zip Slip — Arbitrary Directory Creation）
- **发现路径**：
  - `autoql_init`（由 `CVE-2018-17297` 合成）与 `official_codeql`（`java/zipslip`）均在该仓库报出从 `ZipEntry.getName()` / `ArchiveEntry.getName()` 经 `FileUtil.file(parent, path)` 流向下游文件操作的路径。
  - 在人工核查为什么 `FileUtil.file()` 的防护（`checkSlip`）对下游文件写入已生效时，沿调用链审查 [FileUtil.java:316-321](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-core/src/main/java/cn/hutool/core/io/FileUtil.java#L316-L321) 与 [FileUtil.buildFile()](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-core/src/main/java/cn/hutool/core/io/FileUtil.java#L3708-L3728)，发现了这一**校验与副作用倒置**的未修复漏洞。

### 3.2 漏洞根因与受影响范围

查看 [FileUtil.java:316-321](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-core/src/main/java/cn/hutool/core/io/FileUtil.java#L316-L321)：

```java
public static File file(File parent, String path) {
    if (StrUtil.isBlank(path)) {
        throw new NullPointerException("File path is blank!");
    }
    return checkSlip(parent, buildFile(parent, path));
}
```

关键问题在于 Java 参数求值顺序：**先完整执行 `buildFile(parent, path)`，再把结果传给 `checkSlip(parent, ...)`**。而 [FileUtil.buildFile()](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-core/src/main/java/cn/hutool/core/io/FileUtil.java#L3708-L3728) 的实现包含有磁盘副作用的 `outFile.mkdirs()`：

```java
private static File buildFile(File outFile, String fileName) {
    // 替换Windows路径分隔符为Linux路径分隔符，便于统一处理
    fileName = fileName.replace('\\', '/');
    if (false == isWindows()
        // 检查文件名中是否包含"/"，不考虑以"/"结尾的情况
        && fileName.lastIndexOf(CharUtil.SLASH, fileName.length() - 2) > 0) {
        final List<String> pathParts = StrUtil.split(fileName, '/', false, true);
        final int lastPartIndex = pathParts.size() - 1;
        for (int i = 0; i < lastPartIndex; i++) {
            // 由于路径拆分，slip不检查，在最后一步检查
            outFile = new File(outFile, pathParts.get(i));
        }
        //noinspection ResultOfMethodCallIgnored
        outFile.mkdirs(); // <--- 缺陷点 (FileUtil.java:3723)：在 checkSlip 校验之前已在磁盘上创建越界目录！
        fileName = pathParts.get(lastPartIndex);
    }
    return new File(outFile, fileName);
}
```

**触发条件与影响**：
- **运行平台**：所有非 Windows 平台（Linux / macOS，绝大多数 Java 生产服务器环境）。
- **攻击载荷**：任意含路径穿越且包含目录分隔符（`/` 或 `\`，因第 `3710` 行会统一替换为 `/`）的条目名或路径，例如 `../pwned_outside_dir/nested/evil.txt` 或 `../../../../tmp/arbitrary_dir/a`。
- **实际安全影响**：
  - 虽然随后执行的 `checkSlip()` 会通过 `PathUtil.isSub()` 检测到路径逃逸并抛出 `IllegalArgumentException`（从而阻止 `evil.txt` 文件本身的创建与内容写入），但 **`outFile.mkdirs()` 已经在越界位置创建了任意层级的目录**（受限于 JVM 进程文件系统写权限）。
  - 单个恶意压缩包即可创建任意深度的多级目录（或配合多次上传在系统敏感路径下制造目录污染、破坏依赖“目录不存在”判断的业务逻辑或触发 DoS）。
- **受影响的高层 API 入口**：
  1. [ZipUtil.unzip(...)](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-core/src/main/java/cn/hutool/core/util/ZipUtil.java#L524-L600) → [ZipReader.readTo()](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-core/src/main/java/cn/hutool/core/compress/ZipReader.java#L162-L176)（`L172`）
  2. [SevenZExtractor.extractInternal()](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-extra/src/main/java/cn/hutool/extra/compress/extractor/SevenZExtractor.java#L156-L176)（`L172`，7z 解压）
  3. [StreamExtractor.extractInternal()](file:///root/code_check/cves_latex_repo/chinabugotech__hutool/hutool/hutool-extra/src/main/java/cn/hutool/extra/compress/extractor/StreamExtractor.java#L125-L147)（`L143`，tar/cpio/ar 等流式解压）
  4. 所有直接调用 `FileUtil.file(File parent, String path)`、`FileUtil.file(String parent, String path)`、`FileUtil.file(File directory, String... names)` 依赖其内置 Zip Slip 防护校验用户可控路径的下游应用代码。

```mermaid
flowchart TD
    A["恶意归档条目 / 用户可控路径<br/>../pwned_outside_dir/nested/evil.txt"] --> B["ZipUtil.unzip / ZipReader.readTo<br/>SevenZExtractor / StreamExtractor"]
    B --> C["FileUtil.file(targetDir, path)<br/>L320: checkSlip(parent, buildFile(parent, path))"]
    C --> D["先执行 FileUtil.buildFile()"]
    D --> E["Linux/macOS: StrUtil.split 按 '/' 拆段<br/>循环拼接 targetDir/.. /pwned_outside_dir/nested"]
    E --> F["L3723: outFile.mkdirs()<br/>越界多级目录被真实创建到磁盘!"]
    F --> G["返回 new File(outFile, 'evil.txt')"]
    G --> H["后执行 FileUtil.checkSlip()<br/>抛 IllegalArgumentException 阻止写文件<br/>但磁盘目录创建副作用已不可逆"]
```

### 3.3 动态 PoC 验证结果

在本地已编译的 `chinabugotech__hutool`（`5.8.48`, `87ec11862baa`）上使用 JDK 17 构造真实恶意 `.zip` 文件调用 `ZipUtil.unzip()` 进行端到端验证（测试脚本保存在 `scratch/e2e_poc/HutoolE2EPoC.java`）：

```java
// 构造包含穿越条目的真实 malicious.zip
try (ZipOutputStream zos = new ZipOutputStream(new FileOutputStream(malZip))) {
    zos.putNextEntry(new ZipEntry("../pwned_outside_dir/nested/evil.txt"));
    zos.write("payload".getBytes());
    zos.closeEntry();
}
// 调用 Hutool 顶层公开 API 解压
ZipUtil.unzip(malZip, targetDir);
```

**实测输出**：
```text
[Before ZipUtil.unzip] escapedDir.exists()=false
[ZipUtil.unzip] threw IllegalArgumentException: New file is outside of the parent dir: evil.txt
[After  ZipUtil.unzip] escapedDir.exists()=true (isDirectory=true)
[After  ZipUtil.unzip] evil.txt exists=false
```

### 3.4 静态分析复盘与修复建议

- **为何当前静态规则未直接报在 `FileUtil.java:3723`**：
  - `buildFile()` 中路径经由 `StrUtil.split(fileName, '/', false, true)` 转为 `List<String>` 再通过 `pathParts.get(i)` 拼接，CodeQL 污点分析在自定义 `StrUtil.split` 处断流，未继续传播到 `L3723` 的 `outFile.mkdirs()`；
  - 相反，污点走了 `if` 为假分支流过 `checkSlip()`（因 `checkSlip -> isSub -> PathUtil.isSub` 跨 3 层自定义方法未被识别为 barrier），导致 `autoql_init` 与 `official_codeql` 都报在了 `checkSlip()` 之后的下游 sink 上。
  - **改进方向**：这说明完整 `AutoQL` 若在传播建模（$\mathcal{P}$）中覆盖自定义字符串拆分/容器存取，并在 barrier（$\mathcal{B}$）中识别多层封装的路径包含校验，就能**一边消除 `checkSlip` 之后的 8 条误报，一边精准报出 `FileUtil.java:3723` 的真实漏洞**。
- **代码修复建议**：
  - 将 `buildFile()` 改为纯路径构造（移除第 `3723` 行的 `outFile.mkdirs()`），先由 `checkSlip(parent, file)` 校验路径合法性；
  - 若确实需要为解压创建父目录，在 `checkSlip()` 通过之后（或交由调用方 `FileUtil.writeFromStream` / `touch` / `mkParentDirs`）再执行 `mkdirs()`。

---

## 四、RQ2 实验统计口径与论文脱敏案例素材（对齐 `eval_plan.md`）

### 4.1 严格统计口径说明

按照 [eval_plan.md](file:///root/code_check/autoql_issta27/eval_plan.md) 中 RQ2 的双人人工安全审计口径：
- **`N1`（Spark 部分路径穿越）**：`official_codeql` 的 5 条原始告警（4 个去重位置）直接指向真实漏洞执行路径，去重后计为 **`Confirmed Vulns = 1, New Vulns = 1`**（对应 [comparison_summary.csv](file:///root/code_check/experiment/rq2_eval/scans/comparison_summary.csv) 当前记录）。
- **`N2`（Hutool `buildFile` 任意目录创建）**：由于 `autoql_init` 和 `official_codeql` 当前所报告警的 sink 行均位于 `checkSlip()` 之后，按严格审稿标准在当前版本中计为 **`FP`**（不强行算作当前规则检出的 TP），但在论文 Discussion / Case Study 中可如实记录“人工沿工具告警链审计时的附带发现”，并在后续升级 `AutoQL`（Stage 2/3）规则后验证是否可直接命中 `FileUtil.java:3723`。
- **`x-stream/xstream`（`CVE-2026-154293`）**：`autoql_init` 直接精确命中 `RecordConverter.java`（3 raw / 3 dedup），去重计为 **`Confirmed Vulns = 1, New Vulns = 0`**（因 2026 年已分配 CVE，但在最新 `master` 仍未修复，且 `official_codeql` 完全漏报）。

### 4.2 论文 Table 7 脱敏案例草稿（遵守负责任披露规范）

> 以下表格已按 `eval_plan.md` 隐去未修复漏洞的仓库名、Commit 哈希与源码路径，待 `QLCoder` 与完整 `AutoQL` 跑完后补齐对应列：

| Case | CWE | Discovered Variant Pattern (Anonymized) | Off. | AutoQL-Init | QLC. | AutoQL | Status |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| `V1` | `CWE-078/502` | 反序列化新语言特性转换器直接调用反射加载属性类名，绕过全局类型权限校验器 | ✗ | ✓ | TBD | TBD | Confirmed (Public CVE, Unpatched on `master`) |
| `V2` | `CWE-022` | 静态资源规范化忽略反斜杠且目录边界检查缺失尾部路径分隔符，允许跨同级前缀目录读取及存在探测 | ✓ | ✗ | TBD | TBD | Unreported (Repo Unmaintained) |
| `V3`* | `CWE-022` | 归档路径构造辅助方法在安全越界校验之前执行目录创建，允许在非 Windows 系统任意位置建目录 | ✗* | ✗* | TBD | TBD | To Be Reported |

*\*注：`V3` 为沿告警路径人工复核发现，待完整 `AutoQL` 若直接命中该 sink 行时转正计入 Table 6/7，否则仅作安全披露与讨论素材。*

### 4.3 负责任披露待办清单

- [ ] **`N2`（`chinabugotech/hutool` `5.8.48`）**：项目仍在活跃维护（2026-10 有提交），建议优先通过 GitHub Security Advisory（`https://github.com/chinabugotech/hutool/security/advisories/new`）或 Gitee 私有安全渠道向维护者提交 PoC 与补丁建议，争取官方确认/修复及 CVE 编号。
- [ ] **`N1`（`perwendel/spark` `2.9.4`）**：仓库已 4 年未维护，可酌情通过 GitHub Security Advisory 提交披露记录；论文投稿前需确保所有公开材料中保持脱敏。
- [ ] **双人复核**：请第二位作者在 [autoql_init/alerts_for_audit.csv](file:///root/code_check/experiment/rq2_eval/scans/autoql_init/alerts_for_audit.csv) 与 [official_codeql/alerts_for_audit.csv](file:///root/code_check/experiment/rq2_eval/scans/official_codeql/alerts_for_audit.csv) 中补全 `reviewer2_verdict` 列以完成 RQ2 双盲/双人确认流程。
