# CodeQL Java 安全查询泛化性全景统计、领域知识复用与 CVE 高泛化建模指南

基于当前工作区 `codeql/java-queries` **v1.8.2**（底层库 `codeql/java-all` **v7.7.2**）的磁盘源码逐一核实，`Security/CWE/` 目录下共包含 **64 个 CWE 子目录、118 条 `.ql` 安全查询**。

本报告围绕你的三个核心问题展开：
1. **全景分类与统计**：118 条官方查询中，哪些有泛化性、哪些没有？它们的 CWE 分布与底层实现机制是什么？
2. **领域知识系统化提取**：官方 `.qll` 与 `ext/*.model.yml` 沉淀了哪些安全专业知识，如何直接拿来为我所用？
3. **从单点 CVE 到高泛化 Query**：如何克服 Agent“只针对 `vuln/fix` diff 过拟合”的通病，写出能挖同仓库变体乃至跨仓库 0-day 的高泛化查询？

---

## 一、全量 118 条官方 CWE 查询的分类统计与泛化性分析

### 1. 先破除一个误区：泛化性的本质是什么？

很多人直觉认为“全局数据流 = 泛化性强，局部 AST 匹配 = 没泛化性”，但看完 118 条官方查询后会发现更准确的规律：

> [!IMPORTANT]
> **泛化性的本质，取决于查询建模的是“底层安全语义不变量（Security Invariant）”，还是“表层代码语法巧合（Syntactic Coincidence）”。**
> - 全局数据流如果把 Source/Sink 写死在某一个冷门类的方法名上，泛化性依然很弱；
> - 局部静态分析如果建模的是通用数学/自动机规律（例如 [ReDoS.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-730/ReDoS.ql) 的正则 NFA 指数回溯分析），不依赖任何框架建模就能通杀所有 Java 项目，泛化性反而极强。

### 2. 全量 118 条查询的五大建模范式统计

按 `@kind` 统计：`path-problem` **68 条（57.6%）**，`problem` **49 条（41.5%）**，`table` **1 条（0.8%）**。  
按底层建模架构与泛化能力，可精确划分为 **3 大类、5 个子范式**：

| 范式分类 | 数量 | 占比 | 核心建模特征 | 跨仓库泛化能力 | 代表查询与 CWE |
|---|---:|---:|---|---|---|
| **A. 全生态数据驱动全局流**<br>(`ActiveThreatModelSource` + MaD `sinkNode`) | **25** | **21.2%** | 威胁模型统一入口 + YAML `sinkModel`/`summaryModel` 驱动 + 领域 Sanitizer / 辅助流 | **极强（天花板）**<br>跨 Web/RPC 框架通杀，新增第三方库仅需补 YAML | `CWE-022` [TaintedPath.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-022/TaintedPath.ql)、`CWE-074` JNDI/XSLT、`CWE-078` 命令注入、`CWE-079` XSS、`CWE-089` SQLi、`CWE-094` 表达式/模板注入、`CWE-502` 反序列化、`CWE-918` SSRF |
| **B1. 外部输入 → 领域语义 Sink 全局流**<br>(`ActiveThreatModelSource` + QL 语义 Sink) | **16** | **13.6%** | Source 仍复用通用威胁模型，但 Sink 是语言语法结构或复杂状态对象（非简单 API 列表） | **强**<br>入口完全泛化，Sink 取决于语言原语或协议语义 | `CWE-611` [XXE.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-611/XXE.ql)、`CWE-094` SpEL、`CWE-730` [PolynomialReDoS.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-730/PolynomialReDoS.ql)、`CWE-134` 格式化字符串、`CWE-681` 数值窄化强转、`CWE-020` 未建模外部 API 审计 |
| **B2. 内部/特定源 → 外部通道全局流**<br>(特定领域 Source + `Global` 流) | **20** | **16.9%** | 数据流方向反转或起点特殊（如压缩包条目、异常堆栈、敏感变量名正则、硬编码凭据） | **中高**<br>传播链跨函数泛化，但受限于特定 Source 枚举或命名启发式 | `CWE-022` [ZipSlip.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-022/ZipSlip.ql)、`CWE-209` 错误/堆栈泄露、`CWE-312`/`CWE-532` 明文存储与敏感日志、`CWE-798` 硬编码凭据流、`CWE-352` CSRF 调用图可达 |
| **B3. 安全配置 / 密码学状态机全局流**<br>(`DataFlow::Global` / `GlobalWithState` / 负向流) | **25** | **21.2%** | 不追踪用户输入，而是跨过程追踪**配置常量、密钥/算法参数、或“缺失的安全设置”** | **强（针对特定标准 API）**<br>能跨工厂类/工具类抓出配置缺陷，远强于局部语法检查 | `CWE-295` `InsecureTrustManager`、`CWE-297` 主机名校验、`CWE-326`/`327`/`780`/`1204` 密码学误用、`CWE-347` JWT 漏验签、`CWE-614` `InsecureCookie`、`CWE-927` `ImplicitPendingIntents` |
| **C. 局部特征 / AST / CFG / 配置文件检查**<br>(无 `Global` 跨过程数据流) | **32** | **27.1%** | 仅用 AST、过程内 `localExprFlow`、CFG 支配、正则自动机或 XML/POM/Properties 检查 | **两极分化**<br>语言规律类泛化强；特定写法/单事件类几乎无泛化性 | **强泛化子集**：`CWE-730` `ReDoS`、`CWE-833` 死锁顺序；<br>**窄模式子集**：`CWE-023` `PartialPathTraversal`、`CWE-078` `ExecRelative`；<br>**零泛化特例**：`CWE-338` JHipster、`CWE-1104` Bintray |

```mermaid
flowchart TD
    Root["Security/CWE 全部 118 条查询 (64 个 CWE)"]
    Root --> Global["跨过程全局分析 Global Flow: 86 条 (72.9%)"]
    Root --> Local["局部/静态结构分析 No Global Flow: 32 条 (27.1%)"]

    Global --> A["A. 威胁模型 + MaD YAML 驱动: 25 条<br/>(注入/RCE/SSRF/XSS/路径穿越 — 泛化天花板)"]
    Global --> B1["B1. 威胁模型 + 领域语义 Sink: 16 条<br/>(XXE/SpEL/PolynomialReDoS/类型强转)"]
    Global --> B2["B2. 特定/敏感源全局流: 20 条<br/>(ZipSlip/CWE-209/敏感信息明文落盘与日志)"]
    Global --> B3["B3. 配置/密码学值流与负向流: 25 条<br/>(TLS 证书/弱算法/JWT 验签/Cookie Secure)"]

    Local --> C1["C1. 语言/自动机/并发通用规律: ~6 条<br/>(ReDoS NFA/正则范围/锁顺序/TOCTOU — 泛化强)"]
    Local --> C2["C2. 特定框架配置与 API 局部误用: ~23 条<br/>(PartialPathTraversal/Manifest/Actuator — 泛化中等偏窄)"]
    Local --> C3["C3. 单一历史事件 / 单 CVE 狙击: ~3 条<br/>(JHipster CVE-2019-16303 / Bintray 仓库 — 无泛化性)"]
```

---

### 3. 有高泛化性的 Query 分布在哪些 CWE？它们是怎么做到的？

把高泛化性查询（主要集中在 **A、B1、B3 以及 C1**）按漏洞领域归类，可以看到清晰的 CWE 版图与三大泛化支柱：

#### 版图 1：外部输入注入与 RCE 家族（A + B1 为主，共约 30+ 条，泛化最成熟）
- **核心 CWE 分布**：
  - **路径与文件**：`CWE-022`（路径穿越）、`CWE-552`（URL Forward）
  - **代码 / 表达式 / 模板 / 反序列化 RCE**：`CWE-074`（JNDI、XSLT）、`CWE-078`（OS 命令与环境变量注入）、`CWE-094`（Groovy、JEXL、MVEL、SpEL、SSTI 模板注入、Bean Validation）、`CWE-470`（Android Fragment 反射注入）、`CWE-502`（反序列化）、`CWE-917`（OGNL 注入）
  - **查询与协议注入**：`CWE-079`（XSS）、`CWE-089`（SQL/NoSQL 注入）、`CWE-090`（LDAP 注入）、`CWE-113`（HTTP 响应头拆分）、`CWE-117`（日志注入）、`CWE-601`（开放重定向）、`CWE-611`（XXE）、`CWE-643`（XPath 注入）、`CWE-730`（正则注入 & 多项式 ReDoS）、`CWE-918`（SSRF）
- **它们是如何做到高泛化的？**
  1. **入口与出口彻底解耦（Threat Models + MaD YAML）**：查询代码里**一行具体的 Servlet/Spring/Netty API 都不写**，入口统一交给 `ActiveThreatModelSource`，出口统一交给 `sinkNode(this, "<kind>")`，中间容器/字符串/流转换全部由数千条 `summaryModel` 自动桥接。
  2. **按“接口继承树”而非“具体实现类”匹配**：YAML 中 `subtypes: True` 或 QL 中 `getAnAncestor()` / `overrides*()` 确保只要实现了 `javax.naming.Context`、`java.sql.Statement`、`jakarta.servlet.ServletRequest` 的任何第三方实现类都自动命中。
  3. **用“第二条辅助全局流”消除上下文误报**：不是简单看参数受控就报警，而是同时用 `DataFlow::Global` 追踪**引擎对象自身的安全开关**（例如 `XsltInjection` 追踪 `FEATURE_SECURE_PROCESSING`，`JexlInjection` 追踪沙箱化的 `JexlBuilder`，[UnsafeDeserialization.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-502/UnsafeDeserialization.ql) 用了 **6 条辅助全局流**分别判断 Jackson `enableDefaultTyping`、XStream 安全白名单、Kryo 注册要求等）。

#### 版图 2：密码学、认证与安全配置家族（B3 为主，约 25 条）
- **核心 CWE 分布**：`CWE-273`/`295`/`297`（SSL 证书与 Hostname 校验绕过）、`CWE-319`/`522`（明文 HTTP/LDAP 传输凭据）、`CWE-326`/`327`/`330`/`335`/`780`/`1204`（弱哈希/弱加密/ECB/无 OAEP/不足密钥长度/伪随机数/固定种子与静态 IV）、`CWE-347`（JWT `parse` 未验签）、`CWE-614`（Cookie 缺 `Secure`）。
- **它们是如何做到高泛化的？**
  - 如果用局部 AST 检查 `Cipher.getInstance("DES")`，只要开发者把 `"DES"` 抽成配置常量或跨工具类封装就会漏报。
  - 官方全部改用 **`DataFlow::Global`（全局值流）** 或 **`not SafeConfigFlow::flowTo(sink)`（全局负向流）**：不管 `"AES/ECB/..."` 常量、全信任的 `X509TrustManager` 实例、或未调用 `setSecure(true)` 的 `Cookie` 对象在项目里绕了多少层工厂方法，都能精准跨过程追踪到最终生效点。

#### 版图 3：官方库里“几乎没有泛化性”的反面/特例对照（C2 / C3）
理解官方为什么也有“不泛化”的查询，能帮我们避坑：
- **单一历史事件补丁型（零泛化）**：
  - [JHipsterGeneratedPRNG.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-338/JHipsterGeneratedPRNG.ql)：专门针对 JHipster 脚手架历史漏洞 `CVE-2019-16303`，写死匹配类名 `RandomUtil`、方法名 `generate*` 且调用 `RandomStringUtils`。除 JHipster 生成的代码外对任何其他项目无效。
  - [MavenPomDependsOnBintray.ql](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/Security/CWE/CWE-1104/MavenPomDependsOnBintray.ql)：专门检查 `pom.xml` 是否包含已关停的 `.bintray.com`。
- **局部语法惯用法狙击型（窄泛化）**：
  - 如前文分析的 `CWE-023/PartialPathTraversal.ql`、`CWE-078/ExecRelative.ql`、`CWE-732/ReadingFromWorldWritableFile.ql`（仅检查同一个非参数局部变量同时出现在设权限和读文件中）。它们是为了在**不牺牲 CI 精准度**的前提下低成本抓高频固定错法，而不是通用检测方案。

---

## 二、如何系统性提取和利用官方 Query 与 YAML 中的领域知识？

官方 `codeql/java-all` 库其实是一座已经结构化好的**Java 安全领域知识库**。你可以从以下 4 个维度系统提取并直接复用：

### 1. 把 `ext/*.model.yml` 当作“Java 攻击面、胶水函数与危险原语词典”
在 `codeql/java-all/7.7.2/ext/` 下，官方按包名沉淀了三大核心资产：
- **攻击面词典（`sourceModel`）**：所有 Web/RPC/Servlet/Spring/Android 的外部不可信输入入口。
- **数据流胶水词典（`summaryModel`）**：这是最宝贵的隐性知识——包括集合容器（`MapKey`/`MapValue`/`Element`）、流拷贝（`java.io` / Commons IO）、字符串构建器、甚至异常消息（`SyntheticField[java.lang.Throwable.message]`）如何传递污点。
- **危险原语词典（`sinkModel`）**：按 [ModelValidation.qll](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/.codeql/libraries/codeql/mad/1.0.33/codeql/mad/ModelValidation.qll#L25-L61) 中的 **30+ 种标准漏洞原语**（`path-injection`、`jndi-injection`、`request-forgery`、`template-injection`、`unsafe-deserialization` 等）归类好的全生态危险 API。

> [!TIP]
> **实战挖洞工作流（未知第三方库侦察）**：
> 审计一个陌生大型仓库时，**第一步先跑 `CWE-020/ExternalAPIsUsedWithUntrustedData.ql`**。它会利用官方已有的全部 `sourceModel` + `summaryModel`，自动帮你算出**“用户输入流向了哪些官方尚未建模的第三方/私有库 API”**并按频次排序。排在前面的函数，要么是**断流点**（补一条 `summaryModel` 就能激活所有官方高危查询），要么本身就是**新 Sink**！

### 2. 直接复用 `semmle.code.java.security.*` 里的“防御与净化知识模块”
自己写查询时千万不要重复造轮子（更不要手写粗糙的方法名排除），官方已经把复杂框架的安全配置与净化逻辑封装成了现成模块：
- **通用无害类型过滤**：[Sanitizers.qll](file:///opt/codeql-bundle-2.23.3/qlpacks/codeql/java-queries/1.8.2/.codeql/libraries/codeql/java-all/7.7.2/semmle/code/java/security/Sanitizers.qll) 中的 `SimpleTypeSanitizer`（自动排除基本数值类型、枚举、`UUID`、`Date`、`Temporal` 等不可能携带注入载荷的类型，一行代码砍掉一半误报）。
- **路径穿越防御识别**：`PathSanitizer.qll` 中的 `PathInjectionSanitizer`（精确用控制流 `BarrierGuard` 建模了 `startsWith`、`contains("..")`、`equals` 等分支校验）。
- **XML 解析器安全加固矩阵**：`XmlParsers.qll`（完整汇总了 DOM、SAX、StAX、JDOM、DOM4J、TransformerFactory 等所有 Java XML 引擎防 XXE 的 `setFeature`/`setProperty` 组合）。
- **反序列化引擎安全配置矩阵**：`UnsafeDeserializationQuery.qll`（汇总了 JDK `ObjectInputStream`、Jackson 多态配置、FastJson、XStream、SnakeYAML、Kryo 的危险用法与安全白名单模式）。
- **敏感变量启发式词库**：`SensitiveActions.qll`（提取好的密码、密钥、Token、隐私字段命名正则及防误报排除词表）。

### 3. 提炼官方最强的 5 种 QL 建模设计模式（可作为你的查询模板库）

| 设计模式 | 解决什么痛点 | 官方参考模板 |
|---|---|---|
| **① 主污点流 + 辅助配置流**<br>(Primary Taint + Config Value Flow) | 危险 API 只有在特定配置对象开启/未开启某开关时才可利用 | `JndiInjectionQuery.qll` (`UnsafeSearchControlsFlow`)<br>`XsltInjectionQuery.qll` (`TransformerFactoryWithSecureProcessingFeatureFlow`) |
| **② 负向全局流**<br>(`not SafeFlow::flowTo(sink)`) | 漏洞本质是“漏调了某个安全初始化步骤”（跨方法漏校验/漏设属性） | `CWE-614/InsecureCookie.ql`<br>`CWE-925/ImproperIntentVerification.ql` |
| **③ 带状态全局流**<br>(`TaintTracking::GlobalWithState`) | 漏洞需要对象依次经历多个状态转换才成立 | `CWE-927/ImplicitPendingIntents.ql`<br>`CWE-326/InsufficientKeySize.ql` |
| **④ 控制流支配守卫**<br>(`DataFlow::BarrierGuard`) | 只有当校验条件为 `true`/`false` 的特定受控分支内数据才安全 | `PathSanitizer.qll`<br>`CommandArguments.qll` |
| **⑤ 反向流追踪**<br>(Reversed Resource Flow) | 敏感操作把外部输出流对象当参数传进去（如 `e.printStackTrace(respWriter)`） | `StackTraceExposureQuery.qll` |

---

## 三、针对具体 CVE 编写高泛化 Query：如何避免 Agent“过拟合 Diff”？

### 1. 为什么直接让 Agent 按“vuln 报、fix 不报”写 Query 会丧失泛化性？

当你只给 Agent 一个仓库的 `vuln` commit、一个 `fix` commit，外加“在 vuln 报告、在 fix 不报告”的测试目标时，Agent 的优化目标是**最小代价通过这两个样本点**，于是几乎必然产生**四重过拟合（Diff Overfitting）**：

1. **标识符过拟合**：直接把该仓库特有的业务类名/方法名写进规则（如 `m.hasName("downloadUserReport")`）。
2. **抽象层级错位**：把业务中间层方法当成 Source 或 Sink，而不是继续向上/向下追到底层框架入口和 JDK/第三方库危险原语。
3. **补丁字面量过拟合**：假设 `fix` commit 新增了一句 `SecurityUtil.checkPath(p);`，Agent 往往偷懒写成 `not exists(MethodCall mc | mc.getMethod().hasName("checkPath"))`——只要换个仓库不叫 `checkPath`，或者同仓库另一个接口调了 `checkPath` 但没拦住另一个变量，规则就彻底失效。
4. **忽略中间数据流泛化**：在 `vuln` 代码里参数恰好是局部变量直传，Agent 就用了 AST 父子匹配或 `localExprFlow`，导致同仓库里跨了一层 Service/DTO 传递的同类变体全部漏报。

---

### 2. 向官方学习的“五步抽象升维法”（从单点 CVE 到跨仓库通用规则）

要写出能挖同仓库变体和其他仓库漏洞的 Query，必须把 CVE 的具体代码**向上/向下剥离业务外壳，还原为通用安全模型**：

````carousel
### 第一步：剥离业务外壳，下沉到底层原语（Primitive Lowering）
拿到 CVE 触发点后，连续追问两次：
1. **向上追 Source**：攻击者控制的数据最初是从哪个 Web/RPC/文件/压缩包标准协议入口进来的？
   - 凡是 HTTP/RPC 入口 → 一律替换为 `ActiveThreatModelSource`（绝不写死当前仓库的 Controller 类名）。
   - 凡是压缩包/外部响应/数据库 → 抽象为该协议层的顶层接口（如 `ArchiveEntry`）。
2. **向下追 Sink**：漏洞最终触发危害的那一步，调的是哪个 **JDK 或公用第三方库** 的原语？
   - 如果该原语已在官方 MaD 中（如文件读写、SQL、命令执行、反射、JNDI、SSRF），**直接复用 `sinkNode(this, "<kind>")` 或官方 `XxxSink`**！
   - 如果是官方未收录的第三方库原语，按**顶层接口 + `getAnAncestor()`**（或新增一条 MaD `sinkModel`）建模该第三方库 API，而不是业务包装函数。
<!-- slide -->
### 第二步：把 Fix Commit 翻译成“安全语义”，而非“函数名排除”
仔细看官方是怎么处理修复逻辑的——把 CVE 的 Fix 归入下面三类之一来建模：
1. **值转换/净化型修复**（例如改用了 `FilenameUtils.getName(p)`、`Integer.parseInt(s)`、`Pattern.quote(s)`）：
   - 建模为 `isBarrier`：拦截该净化 API 的输出节点（或直接复用 `SimpleTypeSanitizer`），甚至检查同类型标准净化原语。
2. **条件分支守卫型修复**（例如新增 `if (!normalized.startsWith(baseDir + "/")) throw ...`）：
   - **必须用 `DataFlow::BarrierGuard`（基于 CFG 分支支配）**！只有当程序走过了条件成立的安全分支，该变量后续的 SSA 节点才被洗白；如果别处调了校验函数却没判断返回值或分支写反了，依然能抓出变体！
3. **引擎/客户端配置型修复**（例如给 `Parser`/`Mapper`/`Client` 设了 `setFeature(..., true)` 或白名单）：
   - 模仿 `XsltInjection` / `UnsafeDeserialization`，写一条**辅助 `DataFlow::Global` 配置流**，判断“流向 Sink 的那个引擎实例是否未经过安全配置”。
<!-- slide -->
### 第三步：把导致断流的业务/库包装拆成 `summaryModel` 或 `AdditionalTaintStep`
如果官方通用查询（如 `TaintedPath.ql`）本来就覆盖这个 CWE，却在这个 CVE 的 `vuln` 版本上**漏报了**，先别急着另起炉灶写新 Query！
- **90% 的情况是因为中间断流或少了一个 Sink**。
- 找出官方查询是在哪一步断掉的（例如经过了某个第三方工具类、事件对象、异步上下文）：
  - 如果是通用第三方库方法没传递污点 → 补一条 YAML `summaryModel`；
  - 如果是新的危险第三方 API → 补一条 YAML `sinkModel`；
- 这样你直接复用了官方积累十年的全部 Source、Sanitizer 和框架支持，瞬间就能在全网所有用了该第三方库的仓库里挖出同类漏洞！
<!-- slide -->
### 第四步：永远面向“类型继承树”与“重载族”建模
检查你的谓词，把所有单点匹配升级为集合族匹配：
- 类名匹配：不用 `getDeclaringType().hasQualifiedName(pkg, cls)`，改用 **`getDeclaringType().getAnAncestor().hasQualifiedName(pkg, topInterfaceOrBaseClass)`**（或在 YAML 中将 `subtypes` 设为 `True`）。
- 方法重载：不要死锁唯一参数签名（除非只有某一个重载危险），思考其他重载的参数位是否同样受影响（如 `Runtime.exec` 的 6 个重载、`LdapOperations.search` 的多个重载）。
<!-- slide -->
### 第五步：用“扰动变体测试”替代单一的 `vuln/fix` 二元验证
单靠原仓库的 `vuln`（1 个正样本）和 `fix`（1 个负样本）根本无法检验泛化性。必须增加 3 类合成扰动用例验证 Query：
1. **跨过程扰动（正样本）**：把 `vuln` 代码里的直传参数拆成跨类字段、Setter/Getter、集合存取后再传入 Sink，Query **仍需报警**。
2. **伪修复绕过扰动（正样本）**：调用了 `fix` 中的校验函数但忽略了布尔返回值，或只校验了前缀没加 `/`（如 CWE-023），Query **仍需报警**。
3. **等价安全修复扰动（负样本）**：不用原 `fix` 的自定义工具函数，改用 JDK 标准等价防御写法（如 `Path.normalize().startsWith(basePath)`），Query **应当不报警**。
````

---

### 3. 可直接用于指导 Agent 编写高泛化 CVE Query 的约束清单（Prompt 模板）

以后让 Agent 针对某个 CVE 编写 CodeQL 查询时，可以在 Prompt 中直接附上以下**硬性架构约束**，强制它对齐官方建模水准：

```markdown
请针对该 CVE 编写高泛化性的 CodeQL Java 查询（`@kind path-problem`），严格遵守以下反过拟合规范：

1. 【零业务标识符禁令】QL 与 YAML 代码中严禁出现当前业务仓库自身的包名、类名、方法名或变量名；所有匹配必须下沉到 JDK 标准库或公用第三方框架的顶层接口/基类（使用 `getAnAncestor()` 或 MaD `subtypes: True`）。
2. 【优先诊断官方查询为何漏报】先检查 `codeql/java-queries` 中同 CWE 的官方查询（如 `TaintedPathQuery`、`JndiInjectionQuery`、`UnsafeDeserializationQuery` 等）：
   - 如果只是缺少第三方库的 Source / Summary / Sink，优先通过 MaD YAML 或继承官方开放的 `abstract class` / `ConfigSig` 进行扩展，最大化继承官方已有的框架建模与 Sanitizer。
3. 【跨过程全局流强制要求】必须使用 `TaintTracking::Global`（或配置状态类的 `DataFlow::Global`），Source 优先使用 `ActiveThreatModelSource`（除非漏洞源头是压缩包、异常对象、加密常量等非外部请求源）。严禁用 AST 父子嵌套或 `localExprFlow` 代替主漏洞链路。
4. 【语义化建模 Fix 逻辑】分析 fix commit 消除漏洞的底层安全机制，严禁用 `not exists(MethodCall | hasName("<fix里新增的业务校验函数>"))` 这种名字排除法：
   - 若 fix 是分支条件校验，必须使用 `DataFlow::BarrierGuard`（CFG 分支支配）建模校验原语；
   - 若 fix 是安全类型转换，复用 `SimpleTypeSanitizer` 或 `isBarrier`；
   - 若 fix 是引擎/解析器的安全开关配置，使用第二条辅助 `DataFlow::Global` 追踪该配置对象是否安全初始化。
5. 【泛化性自检报告】完成后请说明：
   - 若同仓库其他 Controller 通过不同 DTO/Service 跨多层调用同类危险原语，本查询能否检出？
   - 若换到另一个完全不同业务命名、但使用了相同底层框架/第三方库的开源仓库，本查询能否零修改检出同类漏洞？
```
