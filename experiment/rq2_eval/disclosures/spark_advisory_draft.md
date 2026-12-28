# SparkJava (`perwendel/spark`) 漏洞官方提报与 CVE 申请全套提报稿

> **已核实通道状态（2026-12-28）**：
> - `https://github.com/perwendel/spark/security` **未开启** GitHub Private Vulnerability Reporting（无 `Report a vulnerability` 入口），且仓库无 `SECURITY.md`，自 `2022-07-10`（`1973e402f5d4`）起已停止维护。
> - 从最新提交记录核实作者邮箱：**`per.i.wendel@gmail.com`**（Per Wendel）。
> - **已验证成功的同类 CNA 路径**：`perwendel/spark` 在 2026 年的漏洞 **`CVE-2026-17459`**（`ExternalResourceHandler` 软链跟随，对应公开 Issue `perwendel/spark#1296`）是由 **VulDB CNA**（`https://vuldb.com/`）受理并分配 CVE 的！同时 **MITRE CNA**（`https://cveform.mitre.org/`）也接受无专属 CNA 开源项目的 CVE 申请。
>
> **推荐提报流程（负责任披露 + 高成功率拿 CVE）**：
> 1. **第一步（私下通知原作者）**：使用 **模板 A** 发英文邮件至 **`per.i.wendel@gmail.com`**，告知漏洞、补丁与协调窗口（如 14–30 天），确保满足负责任披露规范；
> 2. **第二步（申请 CVE）**：
>    - 若希望在公开前先**预留 CVE 编号**：提交 **模板 B** 至 **MITRE CNA**（`https://cveform.mitre.org/`）；
>    - 若维护者超期无响应（考虑到项目已 4 年未维护）：先用 **模板 D** 在 `https://github.com/perwendel/spark/issues/new` 建立公开漏洞参考链接（仅在私下通知窗口期结束后！），再用 **模板 C** 提交至 **VulDB CNA**（`https://vuldb.com/`，与 `CVE-2026-17459` 完全相同的已验证路径）或把 Issue 链接补充给 MITRE CNA 完成 CVE 发布。
>
> *发送前请将所有 `[Your Name / Affiliation]`、`[Your Contact Email]` 及 `[YYYY-MM-DD]` 替换为你的真实信息。*

---

## 模板 A：发往原作者的私下披露邮件（英文，第一步）

- **收件人（To）**：`per.i.wendel@gmail.com`
- **邮件主题（Subject）**：`[Security Vulnerability] Partial Path Traversal & File Existence Oracle in SparkJava Static File Handlers (CWE-22)`

---

Dear Per Wendel,

I am writing to privately report an unpatched security vulnerability (CWE-22: Partial Path Traversal and File Existence Oracle) affecting SparkJava (`com.sparkjava:spark-core <= 2.9.4`, verified on the latest `master` commit `1973e402f5d4c1442ad34a1d38ed0758079f7773`). Since GitHub Private Vulnerability Reporting is not enabled on `perwendel/spark`, I am reaching out directly via email.

### 1. Summary of the Issue

Due to a normalization mismatch between `UriPath.canonical()` (which ignores backslashes `\`) and `StringUtils.cleanPath()` (which converts `\` to `/` and folds `..` on **both Linux and Windows**), combined with a missing trailing path separator check in `DirectoryTraversal.isPathWithinFolder()`, an unauthenticated remote attacker sending URL-encoded backslashes (`%5c`) can:

1. **Read arbitrary files in sibling-prefix directories** (`HTTP 200 OK`) via **both** `ExternalResourceHandler` (`staticFiles.externalLocation("/path/static")` -> reads `/path/static-secret/flag.txt` via `GET /..%5cstatic-secret%5cflag.txt`) and `ClassPathResourceHandler` (`staticFiles.location("/public")` -> reads `public-secret/secret.properties` via `GET /..%5cpublic-secret%5csecret.properties`), without requiring any symlinks.
2. **Probe arbitrary file existence across the server filesystem** (`HTTP 400 Bad Request` if an out-of-root file like `/etc/passwd` exists vs. `HTTP 404 Not Found` if it does not), because `ExternalResourceHandler.getResource()` invokes `resource.exists()` and `resource.isDirectory()` *before* `DirectoryTraversal.protectAgainstForExternal()`.

*(Note: This is distinct from `CVE-2016-9177`, `CVE-2018-9159`, and the symlink-following vulnerability `CVE-2026-17459` — no symlinks are needed here.)*

### 2. Root Cause & Verified Live HTTP PoC

- `ExternalResourceHandler.java:66` & `ClassPathResourceHandler.java:66`: `UriPath.canonical(path)` splits only on `'/'`, leaving `/..\static-secret\flag.txt` unchanged.
- `ExternalResource.java:40` & `ClassPathResource.java:78`: `StringUtils.cleanPath()` replaces `\` with `/` on all OSes and folds `static/..` into `/path/static-secret/flag.txt`.
- `DirectoryTraversal.java:30-34`: `isPathWithinFolder()` strips trailing slashes via `removeLeadingAndTrailingSlashesFrom()` and then calls `rlatsPath.startsWith(rlatsFolder)`, so `"path/static-secret/flag.txt".startsWith("path/static")` returns `true`.
- `ExternalResourceHandler.java:72-82`: `resource.exists()` runs before `DirectoryTraversal.protectAgainstForExternal()`.

Tested live against Spark `2.9.4-SNAPSHOT` (default embedded Jetty `9.4.48.v20220622`, Linux JDK 17) configured with `staticFiles.location("/public")` and `staticFiles.externalLocation("/tmp/spark-poc/static")`:

```bash
curl -i --path-as-is 'http://127.0.0.1:18567/..%5cstatic-secret%5cflag.txt'
# -> HTTP/1.1 200 OK (returns contents of /tmp/spark-poc/static-secret/flag.txt)

curl -i --path-as-is 'http://127.0.0.1:18567/..%5cpublic-secret%5csecret.properties'
# -> HTTP/1.1 200 OK (returns contents of classpath public-secret/secret.properties)

curl -i --path-as-is 'http://127.0.0.1:18567/..%5c..%5c..%5c..%5c..%5c..%5c..%5c..%5cetc%5cpasswd'
# -> HTTP/1.1 400 Bad Request

curl -i --path-as-is 'http://127.0.0.1:18567/..%5c..%5c..%5c..%5c..%5c..%5c..%5c..%5cetc%5cnonexistent_xyz_12345'
# -> HTTP/1.1 404 Not Found
```

### 3. Suggested Fix

1. Reject `\` before calling `UriPath.canonical(path)` in `ExternalResourceHandler` and `ClassPathResourceHandler`.
2. Use component-wise `Path.toAbsolutePath().normalize().startsWith(...)` (and `toRealPath()`) in `DirectoryTraversal.protectAgainstForExternal()`, and enforce a `"/"` boundary in `isPathWithinFolder()`: `rlatsPath.equals(rlatsFolder) || rlatsPath.startsWith(rlatsFolder + "/")`.
3. Move `DirectoryTraversal.protectAgainstForExternal()` before `resource.exists()` / `resource.isDirectory()`.

### 4. CVE Request & Disclosure Coordination

Could you please confirm receipt of this report and let me know whether you plan to address this issue and/or open a GitHub Security Advisory to request a CVE ID? If I do not hear back within 30 days (by `[YYYY-MM-DD]`), or if you prefer that I handle the CVE submission directly, I plan to request a CVE ID via MITRE / VulDB CNA and publish an advisory so downstream users are informed.

I am happy to provide a pull request or additional testing details upon request.

Best regards,  
`[Your Name / Affiliation]`  
`[Your Contact Email]`

---

## 模板 B：MITRE CNA 表单逐字段填写稿（`https://cveform.mitre.org/`）

> **适用时机**：发邮件通知原作者后，可立即用此表单向 MITRE 申请预留 CVE ID（或在公开发布 GitHub Issue 后附上公开参考链接完成发布）。

| 表单字段 | 填写内容 |
| :--- | :--- |
| **Select a request type** | `Report Vulnerability / Request CVE ID` |
| **Your Email Address** | `[Your Contact Email]` |
| **Vulnerability Type (CWE)** | `Directory Traversal (CWE-22)` |
| **Vendor of the Product(s)** | `SparkJava (perwendel)` |
| **Affected Product Code Base** | `com.sparkjava:spark-core (perwendel/spark)` |
| **Affected Version(s)** | `<= 2.9.4` (verified on latest `master` commit `1973e402f5d4c1442ad34a1d38ed0758079f7773`, `2.9.4-SNAPSHOT`) |
| **Has vendor confirmed or acknowledged the vulnerability?** | `No (vendor notified privately at per.i.wendel@gmail.com on [YYYY-MM-DD]; repository inactive since July 2022)` |
| **Attack Type** | `Remote` |
| **Impact** | `Information Disclosure (Partial Path Traversal reading files in sibling-prefix directories via ExternalResourceHandler and ClassPathResourceHandler; arbitrary file existence oracle via 400 vs 404 responses)` |
| **Affected Component(s)** | `spark.staticfiles.DirectoryTraversal.isPathWithinFolder`, `spark.resource.ExternalResourceHandler.getResource`, `spark.resource.ClassPathResourceHandler.getResource`, `spark.resource.UriPath.canonical` |
| **Attack Vectors** | Remote unauthenticated HTTP GET requests containing URL-encoded backslashes (`%5c`), e.g., `GET /..%5cstatic-secret%5cflag.txt` or `GET /..%5cpublic-secret%5csecret.properties`. |
| **Suggested Description of the Vulnerability for Use in the CVE** | `A partial path traversal vulnerability in SparkJava (com.sparkjava:spark-core) through 2.9.4 allows remote unauthenticated attackers to read arbitrary files in sibling directories sharing the configured static folder name as a prefix (via both ExternalResourceHandler and ClassPathResourceHandler) and to probe arbitrary file existence on the server filesystem (via HTTP 400 vs. 404 status oracle) using URL-encoded backslash sequences ("%5c") on Linux and Windows. UriPath.canonical() ignores backslashes while StringUtils.cleanPath() converts backslashes to forward slashes and collapses ".." segments; DirectoryTraversal.isPathWithinFolder() strips trailing slashes before calling String.startsWith(), bypassing boundary validation, and ExternalResourceHandler.getResource() checks resource.exists() prior to invoking DirectoryTraversal.protectAgainstForExternal(). Note: this is distinct from the symlink-following issue CVE-2026-17459 and requires no symlinks.` |
| **CVSS v3.1 (Optional)** | `CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:H/I:N/A:N` (`5.9 Medium`, sibling-prefix file disclosure; `5.3 Medium` `AC:L/C:L` for zero-precondition existence oracle) |
| **Reference(s)** | `https://github.com/perwendel/spark` + `[超期后建立的 GitHub Issue 或公开 Advisory URL]` |
| **Discoverer(s) / Credits** | `[Your Name / Affiliation]` |

---

## 模板 C：VulDB CNA 提报稿（`https://vuldb.com/`，已验证成功路径）

> **说明**：`perwendel/spark` 的上一条 2026 年 CVE（`CVE-2026-17459`）即由 **VulDB CNA** 受理分配。登录 `https://vuldb.com/` 后直接提交以下内容：

```markdown
Title: SparkJava (perwendel/spark) <= 2.9.4 Partial Path Traversal & File Existence Oracle via Backslash Normalization Mismatch and Missing Slash Boundary in DirectoryTraversal.isPathWithinFolder()

Vendor: Per Wendel / SparkJava
Product: com.sparkjava:spark-core (https://github.com/perwendel/spark)
Affected Versions: <= 2.9.4 (verified on master commit 1973e402f5d4c1442ad34a1d38ed0758079f7773, 2.9.4-SNAPSHOT)
Vulnerability Class: CWE-22 (Improper Limitation of a Pathname to a Restricted Directory / Partial Path Traversal)
CVSS v3.1: 5.9 (Medium) - CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:H/I:N/A:N (7.5 High when sibling-prefix directories exist; 5.3 Medium AC:L/C:L for arbitrary file existence oracle)
Affected Files & Functions:
- src/main/java/spark/staticfiles/DirectoryTraversal.java (isPathWithinFolder, protectAgainstForExternal, protectAgainstInClassPath)
- src/main/java/spark/resource/ExternalResourceHandler.java (getResource)
- src/main/java/spark/resource/ClassPathResourceHandler.java (getResource)
- src/main/java/spark/resource/UriPath.java (canonical)

Distinction from CVE-2026-17459:
CVE-2026-17459 covers symlink following (CWE-59/61) in ExternalResourceHandler requiring a pre-existing symlink inside the static folder. This vulnerability requires NO symlinks and is caused by (1) backslash normalization mismatch between UriPath.canonical() and StringUtils.cleanPath(), (2) missing trailing slash boundary in DirectoryTraversal.isPathWithinFolder() (startsWith bug affecting BOTH ExternalResourceHandler and ClassPathResourceHandler), and (3) ExternalResourceHandler calling resource.exists() before protectAgainstForExternal().

Technical Details:
1. Default embedded Jetty (9.4.48.v20220622) decodes "%5c" in HTTP request paths to "\" and passes it to AbstractResourceHandler.getResource().
2. UriPath.canonical() only splits on '/', leaving "/..\static-secret\flag.txt" unchanged.
3. ExternalResource and ClassPathResource call StringUtils.cleanPath(), which replaces all '\' with '/' on ALL operating systems (including Linux) and resolves "..", producing "/path/static-secret/flag.txt" (external) or "public-secret/secret.properties" (classpath).
4. DirectoryTraversal.isPathWithinFolder() strips trailing slashes from both paths using removeLeadingAndTrailingSlashesFrom() and evaluates rlatsPath.startsWith(rlatsFolder), which returns true for sibling directories sharing the base folder name as a prefix ("static-secret" starts with "static"; "public-secret" starts with "public").
5. Furthermore, ExternalResourceHandler.java:72-82 checks resource.exists() before protectAgainstForExternal(), leaking HTTP 400 (exists) vs. HTTP 404 (non-existent) for arbitrary server files.

Live HTTP Proof of Concept (Linux JDK 17, Spark 2.9.4-SNAPSHOT / Jetty 9.4.48.v20220622):
Server configuration:
  Spark.port(18567);
  Spark.staticFiles.location("/public");
  Spark.staticFiles.externalLocation("/tmp/spark-poc/static");

Exploit requests & observed responses:
  GET /..%5cstatic-secret%5cflag.txt HTTP/1.1           -> HTTP/1.1 200 OK (body: TOP_SECRET_EXTERNAL)
  GET /..%5cpublic-secret%5csecret.properties HTTP/1.1  -> HTTP/1.1 200 OK (body: CLASSPATH_SECRET=12345)
  GET /..%5c..%5c...%5cetc%5cpasswd HTTP/1.1            -> HTTP/1.1 400 Bad Request
  GET /..%5c..%5c...%5cetc%5cnonexistent_xyz HTTP/1.1   -> HTTP/1.1 404 Not Found

Vendor Notification Status:
Privately reported to maintainer Per Wendel (per.i.wendel@gmail.com) on [YYYY-MM-DD]. Repository has been unmaintained since July 2022 and does not enable GitHub Private Vulnerability Reporting.
Public Reference (if applicable after disclosure window): [GitHub Issue URL]

CVE Request:
Please verify this issue and assign a CVE ID.

Credit: [Your Name / Affiliation] ([Your Contact Email])
```

---

## 模板 D：公开 GitHub Issue 模板（仅在邮件超期无响应后使用）

> **注意**：`https://github.com/perwendel/spark/issues/new` 为公开页面！**请务必先发模板 A 邮件给原作者并等待合理协调窗口后再公开**（类似于 `perwendel/spark#1296` 的流程，公开后可将 Issue 链接作为 Reference URL 填回 MITRE / VulDB 表单）。

**Issue Title**：`[Security] Partial Path Traversal (Sibling-Prefix Bypass) and File Existence Oracle in ExternalResourceHandler & ClassPathResourceHandler (CWE-22)`

```markdown
### Summary
SparkJava (`<= 2.9.4`, latest `master` `1973e402`) is affected by a partial path traversal vulnerability (CWE-22) in both `ExternalResourceHandler` and `ClassPathResourceHandler`, plus a file existence oracle in `ExternalResourceHandler`, exploitable over HTTP on Linux and Windows using URL-encoded backslashes (`%5c`).

*(Note: This is distinct from `#1296` / `CVE-2026-17459` symlink following and requires no symlinks.)*

### Root Cause
1. `UriPath.canonical(path)` (`UriPath.java:32-60`) only normalizes `'/'` and ignores `'\\'`.
2. `ExternalResource` (`ExternalResource.java:40`) and `ClassPathResource` (`ClassPathResource.java:78`) call `StringUtils.cleanPath()`, which replaces `'\\'` with `'/'` on **all OSes (including Linux)** and collapses `..`.
3. `DirectoryTraversal.isPathWithinFolder()` (`DirectoryTraversal.java:30-34`) strips trailing slashes via `removeLeadingAndTrailingSlashesFrom()` and then checks `rlatsPath.startsWith(rlatsFolder)` without a trailing `'/'`, allowing traversal into any sibling directory whose name starts with the configured static folder name (e.g., `/static` -> `/static-secret`, `/public` -> `/public-secret`).
4. `ExternalResourceHandler.getResource()` (`ExternalResourceHandler.java:72-82`) invokes `resource.exists()` before `DirectoryTraversal.protectAgainstForExternal()`, returning HTTP `400 Bad Request` if an out-of-root file exists versus `404 Not Found` if it does not.

### Reproduction (Linux JDK 17, Spark `2.9.4-SNAPSHOT` / Jetty `9.4.48.v20220622`)
With `Spark.staticFiles.location("/public")` and `Spark.staticFiles.externalLocation("/tmp/spark-poc/static")`, where sibling `/tmp/spark-poc/static-secret/flag.txt` and classpath `/public-secret/secret.properties` exist:

```bash
curl -i --path-as-is 'http://127.0.0.1:18567/..%5cstatic-secret%5cflag.txt'
# HTTP/1.1 200 OK -> TOP_SECRET_EXTERNAL

curl -i --path-as-is 'http://127.0.0.1:18567/..%5cpublic-secret%5csecret.properties'
# HTTP/1.1 200 OK -> CLASSPATH_SECRET=12345

curl -i --path-as-is 'http://127.0.0.1:18567/..%5c..%5c..%5c..%5c..%5c..%5c..%5c..%5cetc%5cpasswd'
# HTTP/1.1 400 Bad Request

curl -i --path-as-is 'http://127.0.0.1:18567/..%5c..%5c..%5c..%5c..%5c..%5c..%5c..%5cetc%5cnonexistent_xyz'
# HTTP/1.1 404 Not Found
```

### Suggested Fix
1. Reject `'\\'` in `ExternalResourceHandler.getResource()` and `ClassPathResourceHandler.getResource()` prior to `UriPath.canonical()`.
2. Enforce component-wise `Path.toAbsolutePath().normalize().startsWith(...)` (plus `toRealPath()`) in `DirectoryTraversal.protectAgainstForExternal()`, and require a trailing `'/'` boundary in `DirectoryTraversal.isPathWithinFolder()` (`rlatsPath.equals(rlatsFolder) || rlatsPath.startsWith(rlatsFolder + "/")`).
3. Perform `DirectoryTraversal.protectAgainstForExternal()` before calling `resource.exists()` / `resource.isDirectory()`.

### Disclosure Note
Private notification was sent to the maintainer via email on `[YYYY-MM-DD]` prior to opening this issue.
```
