# 数据流安全 Query 的五元组形式化定义与泛化性评估框架

> 本文档面向 **“从 CVE 自动生成高泛化静态分析（CodeQL）Query”** 的科研任务，系统给出：
> 1. 研究问题的边界与目标漏洞范式；
> 2. 安全语义不变量与数据流 Query 的**五元组形式化定义**；
> 3. 基于 CodeQL 官方测试套件实证归纳、且与五元组严格对齐的**五大泛化性评估维度**与分范式测试矩阵。

---

## 一、研究边界与目标漏洞范式（Problem Scope）

基于对 `codeql/java-queries` v1.8.2（`codeql/java-all` v7.7.2）中 `Security/CWE/` 全部 64 个 CWE 目录、118 条官方查询的实证分析，并非所有 CVE 都适合建模为可跨仓库泛化的静态数据流查询。本研究将目标漏洞域界定为 **API-Anchored / Dataflow-Governed Security Vulnerabilities（具备公共生态 API 或语言原语锚点的数据流/配置流漏洞）**，覆盖四类核心范式：

| 目标范式 | 核心数据流结构 | 典型 CWE 与官方代表 | 跨仓库泛化基础 |
|---|---|---|---|
| **A. 全生态污点注入类** | `ActiveThreatModelSource` → `TaintTracking::Global` → MaD `sinkNode` | `CWE-022` 路径穿越、`CWE-074` JNDI/XSLT、`CWE-078` 命令/环境变量注入、`CWE-079` XSS、`CWE-089` SQLi、`CWE-094` 表达式/模板注入、`CWE-502` 反序列化、`CWE-918` SSRF | 统一威胁模型入口 + 公共生态 Sink/Summary 契约 |
| **B1. 外部输入 → 领域语义 Sink 类** | `ActiveThreatModelSource` → `TaintTracking::Global` → 语义/引擎/语法 Sink | `CWE-611` XXE、`CWE-094` SpEL、`CWE-730` PolynomialReDoS、`CWE-134` 格式化字符串、`CWE-681` 窄化强转 | 统一威胁模型入口 + 语言原语/解析器配置语义 |
| **B2. 协议/标准对象源流类** | 标准协议/运行时对象源 → `Global` 污点流 → 文件/响应 Sink | `CWE-022` ZipSlip（`ZipEntry`/`ArchiveEntry`）、`CWE-209` 异常堆栈/消息泄露、`CWE-200` 临时目录泄露 | 标准 JDK/协议库对象作为跨仓库通用源 |
| **B3. 安全原语错误配置与缺失校验类** | 不安全配置值流 / 状态机流 / 负向流（`not SafeFlow`）→ 安全原语 API | `CWE-273`/`295`/`297` TLS 校验、`CWE-326`/`327`/`330`/`335`/`780`/`1204` 密码学、`CWE-347` JWT 漏验签、`CWE-614` Cookie `Secure`、`CWE-927` `PendingIntent` | 行业高度标准化的加密、认证与安全配置 API |

> [!NOTE]
> **显式排除出“跨仓库高泛化合成”范围的边界（Out of Scope）**：
> 1. **依赖全局敏感词表/命名启发式的泄露类**（如 `CWE-312`/`532`/`798` 中靠 `password|secret|token` 巨型正则识别敏感变量的规则，无法从单个 CVE 归纳）；
> 2. **无公共 API 锚点的纯业务逻辑与细粒度越权漏洞**（如业务 IDOR/BOLA）；
> 3. **纯组件版本号/供应链依赖漏洞（SCA）**与单一历史事件特征（如 `CWE-1104` Bintray、`CWE-338` JHipster 脚手架漏洞）。

---

## 二、安全语义不变量与 Query 的五元组形式化定义

### 2.1 核心概念：安全语义不变量（Security Semantic Invariant）

在程序分析与漏洞检测语境下，**安全语义不变量（Security Semantic Invariant）** 统一了两层含义：

1. **安全属性层（Safety Property, $\Phi$）**：一类安全程序在语义域上必须始终成立的安全契约（例如：“任意流向文件系统原语的外部不可信路径，在到达前必经路径边界支配校验或安全类型净化”）。漏洞检测 Query 的任务是在程序静态抽象上寻找**不变量违背（Invariant Violation, $\neg \Phi$）**的见证路径（Witness）。
2. **表征不变层（Representation Invariance）**：不变量违背的判定谓词定义在程序的**语义关系**（数据流、控制流支配、类型继承契约、对象状态迁移）上，而非特定仓库的**表层语法/词汇特征**（私有类名、函数名、固定 AST 深度）上；因此在语义保持的代码重构与跨仓库迁移下，判定结果保持不变。

### 2.2 程序语义抽象表示

给定待分析程序 $P$，静态分析引擎将其建模为语义程序图：

$$G(P) = \langle V,\ E_{\text{ast}},\ E_{\text{cfg}},\ E_{\text{dfg}},\ \preceq,\ \mathcal{M} \rangle$$

其中：
- $V$ 为程序元素与数据流节点集合（表达式、参数、字段、SSA 变量、调用点等）；
- $E_{\text{ast}}, E_{\text{cfg}}, E_{\text{dfg}}$ 分别为抽象语法树边、控制流图边与数据流/污点流边；
- $\preceq$ 为面向对象类型系统中的子类型与方法重写偏序关系（对应 CodeQL 中的 `getAnAncestor()` / `overrides*()` / MaD `subtypes: True`）；
- $\mathcal{M}$ 为公共标准库与第三方框架的建模摘要库（对应 MaD `sourceModel` / `summaryModel` / `sinkModel`）。

进一步地，将程序中出现的所有符号划分为两个不相交的域：
- **$\Sigma_{\text{pub}}$（公共生态符号域）**：语言内建语法、JDK 标准库及公开第三方框架/协议库中的类型与 API 符号；
- **$\Sigma_{\text{repo}}$（仓库私有符号域）**：目标 CVE 所在代码仓库自定义的业务包名、类名、方法名与字段名。

### 2.3 数据流 Query 的五元组形式化定义

针对数据流驱动的漏洞类别 $V$，一条静态检测 Query $Q$（即安全语义不变量的违背规约 $\Psi_V$）形式化定义为一个**五元组**：

$$\Psi_V = \langle \mathcal{S},\ \mathcal{K},\ \mathcal{P},\ \mathcal{B},\ \mathcal{C} \rangle$$

各分量的形式化语义及在 CodeQL 中的对应实现如下：

1. **$\mathcal{S} \subseteq V$（抽象源契约，Abstract Source）**  
   界定不安全数据、协议对象或配置状态的起源集合。
   - 在 A / B1 中，$\mathcal{S}$ 由信任边界定义（如威胁模型 `ActiveThreatModelSource`）；
   - 在 B2 中，$\mathcal{S}$ 由协议/运行时顶层接口定义（如 `ZipEntry` / `ArchiveEntry` 的 `getName()`、`Throwable.getMessage()`）；
   - 在 B3 中，$\mathcal{S}$ 由不安全字面量/常量或安全对象的初始化点定义（如 `"DES"`、`Jwts.parser().setSigningKey(...)`、`new Intent(...)`）。

2. **$\mathcal{K} \subseteq V$（抽象汇聚原语，Abstract Sink）**  
   界定触发安全危害或安全契约被检验的目标操作集合。
   - 必须定义在语言原语或公共生态接口族上，并在类型偏序 $\preceq$ 下向下封闭（$\forall t' \preceq t,\ \text{API}(t) \in \mathcal{K} \implies \text{API}(t') \in \mathcal{K}$），而非锚定于业务包装函数。

3. **$\mathcal{P} \subseteq V \times V$（语义传播关系，Semantic Propagation）**  
   界定从源到汇聚点的跨过程语义传递边集合，涵盖：
   - 跨过程污点流（`TaintTracking::Global`）与值流（`DataFlow::Global`）；
   - 公共库摘要传播（MaD `summaryModel`）与领域专属包装步（`AdditionalTaintStep`，如 `JMXServiceURL` → `RMIConnector`、`DOMSource` → `Templates` → `Transformer`）；
   - 带状态迁移的污点流（`TaintTracking::GlobalWithState`，将节点扩展为 $(v, q) \in V \times Q_{\text{state}}$，用于建模 `ImplicitPendingIntents` 等多阶段状态转换）。

4. **$\mathcal{B} \subseteq V$（语义净化与控制流守卫，Semantic Barrier & Guard）**  
   界定合法阻断不安全传播的节点集合，由两类语义机制构成：
   - **数据变换净化（Value/Type Sanitizer）**：经不可携带攻击载荷的类型转换或标准转义原语（如 `SimpleTypeSanitizer`、`Pattern.quote`、`FilenameUtils.getName`）；
   - **控制流支配守卫（Control-Flow BarrierGuard）**：存在控制流条件节点 $g$ 满足在 CFG 上支配（dominate）使用点 $u$，且 $g$ 对目标变量施加了合法安全约束（如 `PathInjectionSanitizer` 对 `normalize().startsWith(...)` 分支的支配建模）。

5. **$\mathcal{C}(P, k) \in \{\text{True}, \text{False}\}$（上下文配置状态约束，Contextual Configuration Constraint）**  
   刻画汇聚点 $k \in \mathcal{K}$ 处漏洞实际可触发所需的引擎/对象配置前置条件。  
   在复杂安全分析中，$\mathcal{C}(P, k)$ 通常由**辅助全局流（Auxiliary Global Flow）**实现：
   - **正向危险配置流**（如 `JndiInjection` 要求存在开启 `setReturningObjFlag(true)` 的 `SearchControls` 流向 `search` 调用；`Jackson` 要求 `enableDefaultTyping()` 流向 `ObjectMapper`）；
   - **负向缺失安全配置流**（如 `XsltInjection` 要求不存在开启 `FEATURE_SECURE_PROCESSING` 的 `TransformerFactory` 流向 `newTransformer`；`XXE` 要求解析器未流经安全加固；`InsecureCookie` 要求 `Cookie` 未流经 `setSecure(true)`）。

#### 统一漏洞判定语义

记 $\text{Reach}_{\mathcal{P} \setminus \mathcal{B}}(s, k)$ 表示在 $G(P)$ 中存在一条从 $s$ 到 $k$、仅沿 $\mathcal{P}$ 中的边且不经过任何 $b \in \mathcal{B}$ 的合法语义路径（同时保持调用上下文与时序敏感性）。则五元组 Query 在程序 $P$ 上报出漏洞的判定条件统一表示为：

$$\text{Vuln}(P, \Psi_V) \iff \exists s \in \mathcal{S}(P),\ k \in \mathcal{K}(P):\ \text{Reach}_{\mathcal{P} \setminus \mathcal{B}}(s, k) \land \mathcal{C}(P, k)$$

- 当 $\mathcal{C}(P, k) \equiv \text{True}$ 时，退化为标准污点流查询（如 `TaintedPath`、`SqlTainted`、`ZipSlip`）；
- 当针对 B3 类“缺失安全操作”漏洞（如 `InsecureCookie`、`ImproperIntentVerification`）时，可等价表达为单点汇聚与负向可达性约束：$\exists k \in \mathcal{K}(P):\ \neg \exists s_{\text{safe}} \in \mathcal{S}_{\text{safe}}(P),\ \text{Reach}_{\mathcal{P}}(s_{\text{safe}}, k)$。

```mermaid
flowchart LR
    S["S: 抽象源契约<br/>(ThreatModel / 协议对象 / 配置源)"] --> P["P: 语义传播关系<br/>(Global Taint/Value/State + MaD Summary)"]
    P --> B{"B: 语义净化与支配守卫<br/>(Type Sanitizer / CFG BarrierGuard)"}
    B -- "未经过合法净化" --> K["K: 抽象汇聚原语<br/>(公共接口族 / 语言原语)"]
    B -- "经过合法净化" --> Safe["阻断 (Safe)"]
    Aux["辅助全局配置流<br/>(DataFlow::Global)"] --> C{"C: 上下文配置约束<br/>(存在危险开关 / 缺失安全加固)"}
    C -- "满足漏洞条件" --> K
    K --> Witness["输出路径见证 Witness (source -> ... -> sink)"]
```

---

### 2.4 “高泛化语义 Query” vs “Diff 过拟合 Query”的三条形式化判别公理

仅要求 Query 在单个 CVE 上满足 $Q(P_{\text{vuln}}) = 1 \land Q(P_{\text{fix}}) = 0$，极易诱发 **Diff 过拟合**（硬编码仓库私有函数名、写死局部 AST、按补丁函数名做排除）。一条真正捕获安全语义不变量的 Query 必须满足以下三条公理：

1. **公理 1（项目符号无关性，Repository-Symbol Independence）**  
   Query 中引用的程序符号集合 $\text{Sym}(Q)$ 与目标业务仓库私有符号域无交集：
   $$\text{Sym}(Q) \cap \Sigma_{\text{repo}} = \emptyset$$
   *(注：若目标仓库本身是公共第三方库如 Jackson/Log4j，仅允许引用其对外公开的公共 API 符号，严禁引用内部私有辅助方法或补丁特有命名。)*

2. **公理 2（漏洞保持变换下的召回不变性，Invariance under Vulnerability-Preserving Transformations）**  
   设 $\mathcal{T}_{\text{vuln}}$ 为一组保持漏洞语义、但改变代码表层形态的等价重构变换（重命名、跨过程抽取、容器/DTO 包装、多态子类与同族重载替换、Fluent/拆行改写），则：
   $$\forall T \in \mathcal{T}_{\text{vuln}}:\quad Q(P_{\text{vuln}}) = 1 \implies Q(T(P_{\text{vuln}})) = 1$$

3. **公理 3（修复语义敏感性与抗伪修复鲁棒性，Semantic Fix Sensitivity & Anti-Bypass）**  
   定义两类对偶变换：$\mathcal{T}_{\text{safe}}$（将原补丁替换为其他语义等价的安全防御/配置）与 $\mathcal{T}_{\text{bypass}}$（保留原补丁的语法表象但破坏其安全语义，如只修一半、配置值设反、时序颠倒、丢弃校验返回值），则：
   $$\forall T_{\text{safe}} \in \mathcal{T}_{\text{safe}}:\ Q(T_{\text{safe}}(P_{\text{vuln}})) = 0 \qquad \land \qquad \forall T_{\text{bypass}} \in \mathcal{T}_{\text{bypass}}:\ Q(T_{\text{bypass}}(P_{\text{fix}})) = 1$$

---

## 三、泛化性评估维度体系（基于 CodeQL 官方测试集实证归纳）

为避免凭空设定指标，本评估框架直接从 CodeQL 官方仓库 `/root/code_check/reference/codeql/java/ql/test/query-tests/security/` 下多个代表性安全测试套件（`CWE-022`、`CWE-078`、`CWE-209`、`CWE-347`、`CWE-502`、`CWE-611`、`CWE-918`）中实证提炼，并与五元组 **$\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B}, \mathcal{C} \rangle$** 一一严格对齐。

### 3.1 五大核心评估维度及官方实证依据

#### D1. Source 泛化性（对应 $\mathcal{S}$）
评估 Query 是否独立于原 CVE 的单一入口或单一实例化形态，能够识别同一语义源的多种表现形式。
- **官方测试实证**：
  - `CWE-022` 同时测 `Socket.getInputStream()`（[TaintedPath.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.java#L13)）与 `HttpServletRequest.getParameter()`（[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L32)）；
  - `CWE-502` 同时覆盖 Socket、Servlet、JAX-RS `MessageBodyReader`、JMS `Message` 与 Android `Intent`；
  - `CWE-347`（[MissingJWTSignatureCheckTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-347/MissingJWTSignatureCheckTest.java#L12-L22)）针对配置对象源同时测试工厂方法 `Jwts.parser()`、Builder 模式 `Jwts.parserBuilder().build()` 与直接构造 `new DefaultJwtParser()`。

#### D2. Sink 泛化性（对应 $\mathcal{K}$）
评估 Query 是否按接口继承树、重载族与原语语义建模 Sink，而非锁死原 CVE 中的单行方法调用。针对“从单 CVE 合成 Query”的公平性，将 D2 显式划分为两层：
- **D2-L1（同 API 家族内泛化 — 单 CVE 必达基线）**：同一类/接口族的子类实现、其他方法重载、等价 Builder 与包装目标类型。
  - **官方测试实证**：[A.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/A.java#L22-L30) 测试 `ObjectInput` 接口及其自定义子类 `MyObjectInput`；[JacksonTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/JacksonTest.java#L69-L97) & [L138-L162](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/JacksonTest.java#L138-L162) 同时覆盖 `readValue`/`readValues`/`treeToValue` 重载，以及目标类的子类 `Employee` 与字段嵌套包装类 `Task`。
- **D2-L2（跨库生态泛化 — 生态知识复用能力）**：能否通过复用/扩展官方 `sinkNode` 与 MaD 模型，覆盖同 CWE 下的跨框架、跨主版本 API。
  - **官方测试实证**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L35-L205) 覆盖 JDK/Commons/Spring/Ant/Stapler 等 70+ 方法；[UnsafeDeserialization.expected](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/UnsafeDeserialization.expected#L1-L75) 覆盖 12+ 种反序列化库；[RequestForgery.expected](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/RequestForgery.expected#L1-L60) 覆盖 Apache HttpClient v4 与 v5 跨主版本 API。

#### D3. 传播结构泛化性（对应 $\mathcal{P}$）
评估 Query 在面对跨过程调用、复杂数据结构、流包装器与写法风格变换时的连通性与流序敏感性。
- **官方测试实证**：
  - **跨过程、高阶回调与 `ThreadLocal`**：[JacksonTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/JacksonTest.java#L16-L25) 用 Lambda 回调 `withSocket(string -> ...)` 传污点；[DocumentBuilderTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/DocumentBuilderTests.java#L107-L133) 把安全加固后的 `DocumentBuilder` 放入 `ThreadLocal` 跨方法取出；[ZipTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/ZipTest.java#L32-L43) 将路径校验抽成独立辅助函数 `validate(dir, file)`。
  - **容器、数组与多层流包装器**：[CWE-078/Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-078/Test.java#L6-L26) 对照测试字符串拼接、数组初始化、`ArrayList.add`、下标赋值 4 种等价构造；[DocumentBuilderTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/DocumentBuilderTests.java#L92-L105) 测试 `InputStream → InputSource → SAXSource/StreamSource` 多层包装。
  - **链式调用 vs 拆行调用 + 干扰指令**：[FlexjsonServlet.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/FlexjsonServlet.java#L101-L125) 对照测试 Fluent 链式写法与拆行写法，并在中间穿插无关指令。

#### D4. 防御与配置语义区分力（对应 $\mathcal{B}$ 与 $\mathcal{C}$）
由正反两个子维度组成，用于严格区分“真懂安全语义”和“宽松乱报 / 死记补丁”：
- **D4a. 等价安全防御泛化（抗误报，True-Negative Generalization）**：面对多种不同但语义等价的安全修复或无害场景，均应放行。
  - **官方测试实证**：[TaintedPath.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.java#L24-L88) 与 [ZipTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/ZipTest.java#L14-L62) 共测试 6 种等价路径防御；[CWE-078/Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-078/Test.java#L28-L47) 严格区分 Shell 命令与非 Shell 安全参数数组；[TransformerTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/TransformerTests.java#L24-L65) 覆盖常量/字面量属性设置及外层 `XMLReader` 加固等多种等价 XXE 防御。
- **D4b. 不完整修复与错误配置对抗区分（防漏报，Adversarial True-Positive）**：面对半吊子修复、参数设错、宽泛类型、时序颠倒等“伪修复”，必须依然报警。
  - **官方测试实证**：[DocumentBuilderTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/DocumentBuilderTests.java#L24-L90) 与 [TransformerTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/TransformerTests.java#L67-L137) 系统测试了无效开关（仅开 `FEATURE_SECURE_PROCESSING`）、只禁两个外部实体开关之一（`partialDisable*`）、配置值设反（`false`/`"ab"`）；[A.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/A.java#L108-L116) 测试 `new Constructor(A.class)` 仍可被绕过；[MissingJWTSignatureCheckTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-347/MissingJWTSignatureCheckTest.java#L76-L107) 测试调用时序颠倒（`parse` 后才 `setSigningKey`）及匿名回调安全/不安全分支区分。

#### D5. 路径溯源保真度与真实仓库精准度（Witness & Real-World Precision Fidelity）
评估 Query 的输出质量与真实工程可用性，防止“靠错误路径凑巧撞中行号”或“靠放宽条件导致全库误报爆炸”。
- **官方测试实证**：[TaintedPath.qlref](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.qlref#L1-L4) 与 [UnsafeDeserialization.qlref](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/UnsafeDeserialization.qlref#L1-L4) 结合 `InlineExpectationsTestQuery.ql` 与 `PrettyPrintModels.ql`，同时校验 `Source → Sink` 的完整传播边（`edges`）与每一步生效的模型溯源（`models`）。

---

### 3.2 四大数据流范式 × 五大评估维度 差异化测试矩阵

由于 A、B1、B2、B3 四类范式的语义结构不同，各维度在构造测试用例时应按以下矩阵差异化实例化：

| 评估维度（对齐五元组） | **A 类**（外部输入 → MaD 生态 Sink） | **B1 类**（外部输入 → 领域语义 Sink） | **B2 类**（特定对象源 → 危险 Sink） | **B3 类**（安全原语配置/缺失校验流） |
|---|---|---|---|---|
| **D1. Source 泛化性 ($\mathcal{S}$)** | 跨 Web/RPC/Socket/Android 等多框架威胁源 | 同 A：跨框架外部不可信输入源 | 同协议/对象家族接口与子类（如 `ZipEntry`/`ArchiveEntry`/`FileHeader`；`Throwable` 子类） | **配置/对象来源形态**：字面量 vs 常量变量 vs 工厂方法 vs Builder vs 直接 `new` |
| **D2. Sink 泛化性 ($\mathcal{K}$)** | **L1**：同库重载、接口子类、`this`/参数落点<br>**L2**：跨库、跨主版本等价危险 API | 引擎型（XXE/SpEL）：多解析器与重载；<br>语法型（强转/数组）：不同表达式上下文 | 同类多文件/多 HTTP 输出 API 及重载（如 `FileOutputStream`/`Files.write`/`sendError`/Spring 返回） | 同安全原语的多触发入口与重载（如 JWT `parse`/`parseClaimsJwt`/Handler 重载、`Cipher.getInstance`） |
| **D3. 传播结构泛化性 ($\mathcal{P}$)** | 跨过程、DTO 字段、List/Map/数组、流包装器、Lambda 回调 | 主污点流跨过程 + 引擎/解析器对象跨工厂或 `ThreadLocal` 传递 | 跨方法封装对象（如包装 `ZipEntry`、辅助方法 `printTrace`）、中间流/字符串转换 | 配置对象跨工厂返回、Fluent 链式 vs 拆行、穿插无关配置、**调用前后时序敏感性** |
| **D4a. 等价安全防御 ($\mathcal{B}/\mathcal{C}$ 抗误报)** | 多种等价 Sanitizer（类型收窄、白名单、控制流 Guard、跨方法 `validate`、非 Shell 数组） | 多种等价安全加固方案（如 XXE 禁 DTD vs 禁双实体开关 vs 加固 `XMLReader`） | 多种等价路径/输出防御写法（如 `getCanonicalFile`、`Path.normalize`、补 `File.separator`） | 多种等价安全配置（如 `parseClaimsJws` vs `onPlaintextJws`、`setSecure(true)` vs `isSecure()`、`OAEP`） |
| **D4b. 不完整/假修复对抗 ($\mathcal{B}/\mathcal{C}$ 防漏报)** | 分支写反、丢弃校验返回值、宽泛类型（`Object.class`）、路径校验漏 `..` 或漏末尾斜杠 | 半吊子加固（仅开 `SECURE_PROCESSING`、漏设属性之一）、配置值设错（`false`/`"ab"`） | 不完整校验（缺 `normalize`、缺尾部斜杠、绕过包装层） | 时序颠倒（先触发后配置）、配置值设反、匿名回调重写不安全分支、多实例混淆 |
| **D5. 路径保真与真实库精准度** | 完整 `edges` 正确 + 真实跨仓库低 FP | 同左 | 同左 | 同左（重点检验配置对象与 Sink 是否为同一实例，防止跨实例误关联） |

---

### 3.3 实验落地：双轨评估方案与量化指标

在论文实验部分，建议将上述 5 个维度落为 **“可控微基准（Synthetic Generalization Suite）+ 真实世界迁移（Real-World Cross-Repo Transfer）”** 双轨评估：

1. **静态合规检查（对应公理 1）**
   - **符号无关率（Symbol-Independence Rate）**：自动检查生成 Query 的 AST/文本中是否包含目标仓库私有符号（$\text{Sym}(Q) \cap \Sigma_{\text{repo}} = \emptyset$），直接暴露 Diff 过拟合。
2. **可控扰动微基准（精确分解 D1–D4 得分）**
   - 以每个 CVE 的 `vuln`/`fix` 为种子，按上表 4 类范式分别构造扰动变体集：
     - 正向泛化召回率（**D1 / D2-L1 / D3**）：$\text{Recall}_{\text{var}}(Q) = \frac{1}{|\mathcal{T}_{\text{vuln}}|} \sum_{T \in \mathcal{T}_{\text{vuln}}} \mathbb{I}[Q(T(P_{\text{vuln}})) = 1]$；
     - 等价修复抗误报率（**D4a**）：$\text{TNR}_{\text{safe}}(Q) = \frac{1}{|\mathcal{T}_{\text{safe}}|} \sum_{T \in \mathcal{T}_{\text{safe}}} \mathbb{I}[Q(T(P_{\text{vuln}})) = 0]$；
     - 伪修复对抗识别率（**D4b**）：$\text{Recall}_{\text{adv}}(Q) = \frac{1}{|\mathcal{T}_{\text{bypass}}|} \sum_{T \in \mathcal{T}_{\text{bypass}}} \mathbb{I}[Q(T(P_{\text{fix}})) = 1]$。
3. **真实世界跨仓库迁移评测（验证 D1 / D2-L2 / D5）**
   - **同仓库变体检测**：在原仓库全库运行，验证除目标 CVE 外能否发现其他同类变体，并统计全库误报数；
   - **跨仓库真实 CVE 迁移率（Cross-Repo Transfer F1）**：将由仓库 $A$ 的 CVE 生成的 Query 零修改运行在**其他完全陌生仓库 $B, C, \dots$ 的同 CWE 真实 CVE 的 `vuln`/`fix` 版本**上，衡量真实跨仓库泛化能力与精准度（Precision / Recall / F1），并与官方 CodeQL Query 的表现对齐比较。
