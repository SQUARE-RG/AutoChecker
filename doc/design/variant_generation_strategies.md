# CVE 漏洞变体构造策略规范（13 条核心策略 · 审查版）

## 一、定位与设计原则

在 **“从 CVE 自动合成高泛化 CodeQL Query”** 的研究流程中，整体闭环如下：

```mermaid
flowchart LR
    CVE["输入 CVE (vuln / fix)"] --> Gen["合成初始 Query"]
    Gen --> Orig["原仓库验证 (vuln 报 / fix 不报)"]
    Orig --> Var["依据 13 条策略生成变体并验证"]
    Var -->|"全部通过"| Done["输出高泛化 Query"]
    Var -->|"存在漏报 FN / 误报 FP"| Fix["按失败策略定位五元组短板并迭代优化"]
    Fix --> Orig
```

只用原仓库的 `1 个 vuln + 1 个 fix` 验证，Agent 极易写出“只认识当前仓库函数名、类名或特定行写法”的过拟合 Query。为此，我们基于对 CodeQL 官方仓库 **72 个真实 Java 安全测试套件** 的系统实证分析（详见 [official_test_suites_empirical_analysis.md](file:///root/code_check/doc/design/official_test_suites_empirical_analysis.md)），去重收束出 **13 条核心变体构造策略**。

设计遵循三条原则：
1. **不强行做 CVE 范式分类**：真实 CVE 形态复杂，不设前置分类器；直接围绕数据流 Query 的五个核心检测要素（输入源 $\mathcal{S}$、危险触发点 $\mathcal{K}$、传播路径 $\mathcal{P}$、防护校验 $\mathcal{B}$、配置环境 $\mathcal{C}$）把 13 条策略分成 5 个通俗易懂的类别，由 Agent 按需勾选、跳过不适用项。
2. **每条策略有据可依**：每条策略均直接对应 CodeQL 官方安全测试套件的高频评估手法，具备扎实的实证依据。
3. **单策略单变体，失败即可归因**：每个变体只重点考验 1 条策略并标注预期结果（应报警 `TP` / 不应报警 `TN`），一旦测试不通过，即可直接指出 Query 哪个检测模块写得有问题并驱动下一轮优化。

---

## 二、形式化建模与退化情形说明（供论文 Problem Formulation 参考）

为了将“泛化性好坏”拆解为可验证、可归因的结构，我们将一条数据流安全 Query 抽象为一个统一五元组：

$$Q = \langle \mathcal{S},\ \mathcal{K},\ \mathcal{P},\ \mathcal{B},\ \mathcal{C} \rangle$$

它在待测程序 $P$ 上触发报警的条件统一表示为：

$$\text{Alert}(P, Q) \iff \exists s \in \mathcal{S}(P),\ k \in \mathcal{K}(P):\ \text{Reach}_{\mathcal{P} \setminus \mathcal{B}}(s, k) \land \mathcal{C}(P, k)$$

五个检测要素分别对应 CodeQL 规则里的五大模块，也直接对应后文 13 条变体策略的 **5 个策略类别**：

| 形式化符号 | 对应变体策略类别 | 白话含义 | 对应 CodeQL 实现 |
|---|---|---|---|
| **$\mathcal{S}$** | **输入源变体** | 危险数据或危险对象从哪来 | `isSource(...)` |
| **$\mathcal{K}$** | **危险触发点变体** | 漏洞在哪个危险 API 被触发 | `isSink(...)` / `sinkNode(...)` |
| **$\mathcal{P}$** | **传播路径与顺序变体** | 数据/状态怎么传过去、执行先后顺序如何 | `TaintTracking::Global` + `isAdditionalFlowStep` |
| **$\mathcal{B}$** | **防护与校验变体** | 主路径上有没有被合法净化或 `if` 守卫拦住 | `isBarrier(...)` / `BarrierGuard` |
| **$\mathcal{C}$** | **配置与环境变体** | 汇聚点所处的引擎开关、注解或外部文件是否处于危险态 | 辅助配置流（开关/注解/XML/Properties 校验） |

> **不是所有漏洞都具备全部 5 项要素，怎么解释？**  
> 五元组是一个**统一超模型（Canonical Super-Model）**，不涉及某项要素时自然退化为平凡值：
> - **没有安全配置开关**：$\mathcal{C}(P, k) \equiv \text{True}$，公式自动退化为标准污点流 $\text{Reach}_{\mathcal{P} \setminus \mathcal{B}}(s, k)$（如基础 SQLi、命令注入）；
> - **没有中途净化概念**：$\mathcal{B} = \emptyset$（如硬编码凭据、弱加密算法）；
> - **单点零跳危险 API**：$\mathcal{P}$ 允许 0 步路径 $s = k$（如 `File.createTempFile`）；
> - **缺失安全加固类漏洞**（如 Cookie 漏设 `Secure`、TLS 漏配主机名校验）：对象创建点为 $\mathcal{S}$、使用点为 $\mathcal{K}$、缺失的加固操作为 $\mathcal{B}$，表示“对象从创建流向使用且未经过安全加固”；
> - **$\mathcal{B}$ 与 $\mathcal{C}$ 的清晰界限**：$\mathcal{B}$ 作用在**主数据流路径本身**（把流经的数据/对象洗干净或拦住）；$\mathcal{C}$ 作用在**汇聚点外部的运行环境**（如解析器工厂开关、类/方法注解、`AndroidManifest.xml`）。
> - 当某个 CVE 在某项要素上处于退化态时，Agent 在生成变体时自动跳过该类别下的策略（标记 `N/A`）。

---

## 三、13 条核心变体策略一页速览

| 编号 | 策略名称（通俗版） | 策略类别（对应符号） | 修改基准 | 一句话说明“怎么改代码” | 预期结果 | 揪出 Query 的什么毛病 |
|---|---|---|---|---|---|---|
| **V-S1** | **更换输入入口与写法** | 输入源变体（$\mathcal{S}$） | `vuln` | 换个常见框架/协议接收用户输入，或把回调对象换种写法（匿名类/Lambda/具名类） | **应报警 (TP)** | 死绑原仓库私有入口函数或单一对象写法 |
| **V-S2** | **替换为安全输入（无害对照）** | 输入源变体（$\mathcal{S}$） | `vuln` | 下游代码不动，只把危险输入换成常量、本地可信值或不含载荷的安全字段 | **不应报警 (TN)** | 根本没追踪输入来源，看到危险函数就瞎报 |
| **V-K1** | **换用同族重载、危险参数位或子类** | 危险触发点变体（$\mathcal{K}$） | `vuln` | 在同一 API 家族内换个重载、挪到另一个同样危险的参数位，或经自定义子类调用 | **应报警 (TP)** | 死锁了某一个具体方法签名、参数下标或具体类 |
| **V-K2** | **换用等价的第三方库或版本** | 危险触发点变体（$\mathcal{K}$） | `vuln` | 保持漏洞原理不变，把触发漏洞的库换成干同一件事的其他常用库或大版本 | **应报警 (TP)** | 只认单一库 API，未复用标准 Sink 集合或跨库语义 |
| **V-K3** | **同一 API 改用安全参数位或安全重载** | 危险触发点变体（$\mathcal{K}$） | `vuln` | 还是调用这个 API，但把用户输入放到安全参数位，或换用同族安全重载/安全子类 | **不应报警 (TN)** | 不区分参数语义角色（如模板代码 vs 模板数据）导致误报 |
| **V-P1** | **跨方法、对象封装与回调传递** | 传播路径与顺序变体（$\mathcal{P}$） | `vuln` | 把直传数据绕道抽成辅助方法、包进对象字段/多层 Getter、放进 Lambda 或 `ThreadLocal` | **应报警 (TP)** *（干净兄弟对象 TN）* | 写了局部语法匹配，没真正使用全局跨过程/字段数据流 |
| **V-P2** | **经由集合、数组、字符串或流包装传递** | 传播路径与顺序变体（$\mathcal{P}$） | `vuln` | 把直传改道装进 `StringBuilder`/`List`/`Map`/数组，或套一层流/包装器对象再取出 | **应报警 (TP)** | 传播步骤不全，无法穿透常见容器、字符串构建或流包装 |
| **V-P3** | **拆行写法、事后篡改与执行顺序颠倒** | 传播路径与顺序变体（$\mathcal{P}$） | `vuln` / `fix` | 链式调用拆成多行加干扰；先建安全对象事后再塞污点；把安全配置写到危险触发之后（或反之） | **TP / TN** | 死记链式 AST 结构，或忽略对象状态变化与前后执行顺序 |
| **V-B1** | **替换为另一种等价的安全修复** | 防护与校验变体（$\mathcal{B}$） | `fix` | 把原补丁换成另一种同样有效的标准防御（转义/白名单/参数化），或抽成跨方法 `validate()` | **不应报警 (TN)** | 靠硬编码原仓库补丁函数名来消警，认不出其他合法修复 |
| **V-B2** | **构造有缺陷的“假净化”或脆弱白名单** | 防护与校验变体（$\mathcal{B}$） | `fix` | 保留修复外观但埋入可绕过缺陷（如 `replaceFirst`、单次解码、漏 `normalize()`、可变白名单、差一错误） | **应报警 (TP)** | 净化规则写得太松，只要看到 `replace`/`decode`/`contains` 就盲目放行 |
| **V-B3** | **破坏校验控制流或遗漏一半检查条件** | 防护与校验变体（$\mathcal{B}$） | `fix` | 校验条件写对但把 Sink 放进错分支、删掉 `return`/`throw` 导致穿透、删掉 `&&` 的一半条件、或 `if` 里只打日志 | **应报警 (TP)** | 只检查“附近有没有校验调用”，没验证校验是否真正控制住了 Sink |
| **V-C1** | **漏配安全开关、配错值或误用伪安全项** | 配置与环境变体（$\mathcal{C}$） | `fix` | 多项必配安全开关里故意少配 1 项、把开关值写反/填错、或换用实际挡不住该漏洞的“伪等价开关” | **应报警 (TP)** | 只要看到调用过某配置方法就当安全，未逐项核对完整开关组合与取值 |
| **V-C2** | **安全配置被覆盖、混合配置或外部文件切换** | 配置与环境变体（$\mathcal{C}$） | `fix` / `vuln` | 类级安全注解被方法/运行时覆盖；配置数组混入不安全项；`.properties` 弱默认；或仅改 XML/Manifest 属性 | **TP / TN** | 忽略配置覆盖优先级、数组存在性风险或外部配置文件的联动影响 |

---

## 四、13 条核心变体策略逐条详解

---

### 类别一：输入源变体（对应 $\mathcal{S}$）

#### `V-S1`：更换输入入口与写法（*Alternative Input Entry & Instantiation*）
- **策略类别**：输入源变体（$\mathcal{S}$）｜**修改基准**：`vuln`｜**预期结果**：**应报警（TP）**
- **白话解释**：保持后续漏洞代码不变，只把“用户输入从哪进来”或者“危险对象的创建写法”换一种常见形式。比如原 CVE 用的是原生 Servlet 的 `request.getParameter()`，变体改成 Spring MVC 的 `@RequestParam`、嵌套 POJO `@RequestBody` 或 `Socket.getInputStream()`；如果漏洞源是危险回调对象（如空实现 `TrustManager`、恒 `true` 的 `HostnameVerifier`），则把匿名内部类换成 Lambda、具名子类或静态常量字段。
- **常见具体变法**：
  1. Web/网络入口互换：Servlet `getParameter` ↔ Spring `@RequestParam`/`@PathVariable`/`@RequestBody`（含嵌套字段） ↔ JAX-RS ↔ `Socket`/`InputStream` ↔ Android `Intent`。
  2. 行为回调对象换写法：匿名内部类 ↔ Lambda 表达式 ↔ 独立具名类 ↔ 静态常量字段。
  3. 常量/数组源换形态：静态字面量 ↔ 常量数组/循环填充的固定数组（用于硬编码凭据、静态 IV 等场景）。
- **极简代码对比**：
  ```java
  // Before (原 CVE: Servlet 入口)
  String file = request.getParameter("path");
  new FileInputStream(file);

  // After (V-S1 变体: Spring 嵌套 POJO 入口)
  @PostMapping("/read")
  void read(@RequestBody ReqWrapper req) {
      String file = req.getInner().getPath();
      new FileInputStream(file); // 仍应报警 (TP)
  }
  ```
- **适用条件**：适用于几乎所有依赖外部输入、环境源或回调对象源的 CVE；若漏洞完全不涉及可替换的源（极少数零跳 API），标 `N/A`。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 把 Source 写死在了原仓库的某个具体 Controller/参数名/单一实例化形式上，应改为复用 CodeQL 标准威胁模型源（如 `ActiveThreatModelSource`）或按基类/接口抽象建模。
- **官方实证出处**：`CWE-022`, `CWE-079`, `CWE-094`, `CWE-295`, `CWE-297`, `CWE-347`, `CWE-502`, `CWE-552`, `CWE-1204`。

---

#### `V-S2`：替换为安全输入（无害对照）（*Benign Input Control*）
- **策略类别**：输入源变体（$\mathcal{S}$）｜**修改基准**：`vuln`｜**预期结果**：**不应报警（TN）**
- **白话解释**：把原 CVE 漏洞代码原封不动抄一遍，下游危险调用一行不改，只把最源头的危险输入替换成固定字符串常量、本地可信来源、或者本身不可能携带攻击载荷的安全字段。这个变体是专门用来验证 Query“真的追踪了危险来源”，而不是“只要看到某个危险函数调用就报警”。
- **常见具体变法**：
  1. 替换为硬编码常量或安全默认属性（如把 `java.io.tmpdir` 换成 `user.dir`）。
  2. 替换为本地/可信来源（如把 `getParameter` 换成 `InetAddress.getLocalHost()`、把外部拼接的 `Intent` 换成未修改的原始 `getIntent()`）。
  3. 替换为协议上天然无害的元数据或形似敏感词的良性变量（如 CRLF 场景用 `getHeader("Origin")`；敏感日志/权限场景用 `username`、`nullToken`、`obtainAuthor()`）。
- **极简代码对比**：
  ```java
  // Before (原 CVE: 远程输入)
  String target = request.getParameter("url");
  response.sendRedirect(target);

  // After (V-S2 变体: 仅将源换成安全常量，下游一字不改)
  String target = "/home/dashboard";
  response.sendRedirect(target); // 不应报警 (TN)
  ```
- **适用条件**：**通用必选**，几乎所有数据流型 CVE 都应构造至少 1 个无害源对照。
- **失败诊断**：若在此变体**误报（FP）** → 说明 Query 退化成了局部模式匹配（只匹配了 Sink 而没有真正要求数据来自危险 Source），或 Source 范围定义过宽（把常量/本地可信源/无害命名也当成了污点源）。
- **官方实证出处**：`CWE-023`, `CWE-113`, `CWE-129`, `CWE-200`, `CWE-532`, `CWE-730`, `CWE-807`, `CWE-940`。

---

### 类别二：危险触发点变体（对应 $\mathcal{K}$）

#### `V-K1`：换用同族重载、危险参数位或子类（*Sibling Overload, Slot & Subclass*）
- **策略类别**：危险触发点变体（$\mathcal{K}$）｜**修改基准**：`vuln`｜**预期结果**：**应报警（TP）**
- **白话解释**：不换第三方库，还在当前这个类或 API 家族里，换成另一个重载方法、把用户输入挪到另一个同样危险的参数位置（比如接收者 `this`、排序表达式、Map 的 key 或 value、可变参数尾部），或者通过一个自定义的子类/接口实现来调用它。
- **常见具体变法**：
  1. 同类重载切换：如 `Files.readString(path)` ↔ `Files.copy(src, dst)`、`Formatter.format(fmt, ...)` (arg 0) ↔ `Formatter.format(locale, fmt, ...)` (arg 1)。
  2. 次要危险位 / `this` 接收者切换：如 `new File(tainted).delete()`、XPath `selectNodes(safeExpr, taintedSortExpr)`、`ProcessBuilder.environment().put(taintedKey, "v")`、SpEL `getValue()` ↔ `setValue()`/`getValueType()`。
  3. 多态子类调用：定义一个 `class CustomXPath extends XPath` 或 `class MyObjectInput implements ObjectInput`，经子类引用触发 Sink。
- **极简代码对比**：
  ```java
  // Before (原 CVE: 常见单参重载)
  String fmt = request.getParameter("fmt");
  formatter.format(fmt, arg);

  // After (V-K1 变体: 带 Locale 的兄弟重载，危险位从 arg 0 移至 arg 1)
  String fmt = request.getParameter("fmt");
  formatter.format(Locale.US, fmt, arg); // 仍应报警 (TP)
  ```
- **适用条件**：当漏洞 Sink 所属类/接口存在其他重载、多危险参数位、或允许继承/实现时适用。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 死锁了具体方法参数个数/固定参数下标，或用 `getDeclaringType().hasQualifiedName(...)` 代替了支持继承的 `getASupertype*()` / 标准 MaD Sink 模型。
- **官方实证出处**：`CWE-022`, `CWE-078`, `CWE-094`, `CWE-117`, `CWE-129`, `CWE-134`, `CWE-502`, `CWE-643`。

---

#### `V-K2`：换用等价的第三方库或版本（*Cross-Library & Cross-Version Sink*）
- **策略类别**：危险触发点变体（$\mathcal{K}$）｜**修改基准**：`vuln`｜**预期结果**：**应报警（TP）**
- **白话解释**：保持整个漏洞的成因和代码逻辑不变，但把触发漏洞的 API 换成实现同类危险功能的**另一个常用库**或**同一库的另一个大版本**。例如文件读取从 `FileInputStream` 换成 `java.nio.file.Files.newInputStream` 或 Commons `FileUtils`；HTTP 请求从 Apache HttpClient v4 换成 v5 或 JDK `HttpClient`；模板渲染从 FreeMarker 换成 Velocity；XML 解析从 `DocumentBuilder` 换成 dom4j `SAXReader`。
- **常见具体变法**：
  1. JDK 旧/新 API 互换：`java.io.File*` ↔ `java.nio.file.Files.*`、`HttpURLConnection` ↔ `java.net.http.HttpClient`。
  2. 同类开源库互换：FreeMarker ↔ Velocity ↔ Thymeleaf、Jackson ↔ SnakeYAML ↔ Kryo、JNDI LDAP ↔ Spring LDAP ↔ UnboundID、JAXP ↔ dom4j ↔ JDOM。
  3. 跨大版本包名互换：Apache HttpClient 4 (`org.apache.http.*`) ↔ HttpClient 5 (`org.apache.hc.*`)、JEXL2 ↔ JEXL3、`javax.*` ↔ `jakarta.*`。
- **极简代码对比**：
  ```java
  // Before (原 CVE: Apache HttpClient v4)
  String url = request.getParameter("target");
  httpClient4.execute(new org.apache.http.client.methods.HttpGet(url));

  // After (V-K2 变体: 换成 JDK 原生或 HttpClient v5 等价 API)
  String url = request.getParameter("target");
  new java.net.URL(url).openConnection().getInputStream(); // 仍应报警 (TP)
  ```
- **适用条件**：当 CVE 属于通用漏洞原语（路径穿越、SSRF、SQL/LDAP/XPath/模板/表达式注入、XXE、反序列化、日志注入等）且 Java 生态中存在等价库时适用；若 CVE 是某软件独有的定制业务逻辑漏洞，则标 `N/A`。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 只手写了原仓库用到的单一库 API，未复用 CodeQL 官方通用 `sinkNode(..., kind)` 模型或抽象出跨库等价 Sink 集合。
- **官方实证出处**：`CWE-022`, `CWE-074`, `CWE-090`, `CWE-094`, `CWE-502`, `CWE-611`, `CWE-918`。

---

#### `V-K3`：同一 API 改用安全参数位或安全重载（*Safe Parameter Role & Safe Variant*）
- **策略类别**：危险触发点变体（$\mathcal{K}$）｜**修改基准**：`vuln`｜**预期结果**：**不应报警（TN）**
- **白话解释**：继续调用原 CVE 里同一个危险 API（或同族里的安全版本），但通过调整参数位置或安全重载，让用户输入不再具有破坏力。比如模板引擎里把用户输入放进数据模型 `context.put("x", input)` 而不是拼进模板正文；URL 跳转/SSRF 里把用户输入拼在固定地址的 `?key=` 之后；非 Shell 命令执行里把用户输入放进数组参数第 2 位；JWT 里调用验签的 `parseClaimsJws()` 而不是 `parse()`；或者换用安全子类（如 `SerialKiller`）。
- **常见具体变法**：
  1. 危险位 → 无害参数角色位：模板正文 → 模板上下文变量；URL 主机/路径 → `?` 后的 Query 参数；LDAP Filter → 属性列表/密码位；Groovy 脚本正文 → 源码文件名参数位；命令字符串 → 非 Shell 数组参数位（`arg > 0`）。
  2. 危险方法 → 同族安全重载/模式/子类：`JwtParser.parse()` → `parseClaimsJws()`；`Splitter.onPattern(regex)` → `Splitter.on(literalString)`；`ObjectInputStream` → `SerialKiller`；`execute("UPDATE ...")` → `execute("SELECT ...")`；全匹配 vs 部分匹配安全组合（ReDoS）。
- **极简代码对比**：
  ```java
  // Before (原 CVE: 污点进入模板代码位 -> SSTI 漏洞)
  String userInput = request.getParameter("name");
  Velocity.evaluate(context, writer, "log", "Hello " + userInput);

  // After (V-K3 变体: 同一 API，污点移到数据上下文位 -> 安全)
  String userInput = request.getParameter("name");
  context.put("name", userInput);
  Velocity.evaluate(context, writer, "log", "Hello $name"); // 不应报警 (TN)
  ```
- **适用条件**：当 Sink API 具有多个不同语义的参数位，或存在默认安全重载、安全子类、安全操作模式时适用。
- **失败诊断**：若在此变体**误报（FP）** → 说明 Query 把整个调用表达式或所有参数笼统当成了 Sink（例如写成 `call.getAnArgument()`），没有精确限定危险参数下标、排除安全重载/安全子类，或未区分安全上下文位置。
- **官方实证出处**：`CWE-078`, `CWE-090`, `CWE-094`, `CWE-347`, `CWE-352`, `CWE-502`, `CWE-552`, `CWE-601`, `CWE-730`, `CWE-918`。

---

### 类别三：传播路径与顺序变体（对应 $\mathcal{P}$）

#### `V-P1`：跨方法、对象封装与回调传递（*Interprocedural, Object & Callback Flow*）
- **策略类别**：传播路径与顺序变体（$\mathcal{P}$）｜**修改基准**：`vuln`｜**预期结果**：**应报警（TP）** *（附带干净兄弟对象对照时该分支为 **TN**）*
- **白话解释**：不要把 Source 的变量直接塞给 Sink，而是像真实业务代码那样绕几道弯——抽出一层辅助方法（甚至先转成 `Object` 再强转回来）、塞进业务对象或嵌套 POJO 的字段里再通过 Getter 取出来、包进 Lambda/`Consumer` 回调函数里执行，或者通过 `ThreadLocal` / 成员字段中转。还可以同时放一个同类型的干净对象（如 `Holder safe = new Holder("ok")`）做对照，验证 Query 不会把两个实例混为一谈。
- **常见具体变法**：
  1. 跨方法封装与类型擦除：`String x = wrap(input);` 或 `Object o = getInput(); sink((String) o);`。
  2. 对象字段与多层嵌套封装：`new Wrapper(new Inner(input)).getInner().getValue()`，以及跨生命周期成员字段存储。
  3. 回调与线程局部传递：`Consumer<String> fn = s -> sink(s); fn.accept(input);` 或 `ThreadLocal.withInitial(...)` 传递配置/数据对象。
  4. 同类型兄弟实例对照：同方法中 `Holder tainted`（报）与 `Holder safe`（不报）并存，测试字段流是否做了实例区分。
- **极简代码对比**：
  ```java
  // Before (原 CVE: 同方法内直接传递)
  String sql = "SELECT * FROM users WHERE name = '" + request.getParameter("u") + "'";
  stmt.executeQuery(sql);

  // After (V-P1 变体: 经 POJO 封装 + 辅助方法 + Lambda 回调传递)
  UserQuery q = new UserQuery(request.getParameter("u"));
  runWith(q, item -> stmt.executeQuery("SELECT * FROM users WHERE name = '" + item.getName() + "'")); // 仍应报警 (TP)
  ```
- **适用条件**：**通用必选**，所有数据流型 CVE 均可直接构造，零领域门槛。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 用了局部 AST 匹配或仅做了过程内 `localFlow`，没有使用全局 `TaintTracking::Global` / `DataFlow::Global` 或遗漏了字段/Lambda 摘要；若干净兄弟对象**误报（FP）** → 说明自定义 `isAdditionalFlowStep` 过度粗放，污染了整个类字段而非对象实例。
- **官方实证出处**：`CWE-022`, `CWE-078`, `CWE-094`, `CWE-190`, `CWE-502`, `CWE-611`, `CWE-730`, `CWE-927`。

---

#### `V-P2`：经由集合、数组、字符串或流包装传递（*Collection, String & Stream Wrapping*）
- **策略类别**：传播路径与顺序变体（$\mathcal{P}$）｜**修改基准**：`vuln`｜**预期结果**：**应报警（TP）**
- **白话解释**：把直接传递的字符串或数据，改道装进 Java 开发中最常见的容器、数组、字符串构造工具或流包装对象里再取出来使用。比如把 `+` 拼接改成 `StringBuilder` 或 `String.format`，把字符串转成 `byte[]`/`char[]`，塞进 `List`/`Map`/`Properties`/`数组` 再读取，或者套一层 `InputStreamReader`、`SAXSource`、`PrintWriter(StringWriter)` 等中间包装对象。
- **常见具体变法**：
  1. 字符串构造等价改写：`+` ↔ `StringBuilder.append().toString()` ↔ `StringBuffer` ↔ `String.format(...)` ↔ `getBytes()`/`toCharArray()`。
  2. 集合与数组改写：直传 ↔ `new String[]{x}` / 先创建数组再 `arr[1] = x` ↔ `List.add` / `Map.put` / `Properties.setProperty` / `Optional.of` / Android `Bundle`。
  3. 流包装、多阶段编译与底流副作用：`InputStream → InputStreamReader → BufferedReader`、`Source → StreamSource/SAXSource`、`parseExpression → Node → evaluate`、`ex.printStackTrace(new PrintWriter(stringWriter))` 后再取 `stringWriter.toString()`。
- **极简代码对比**：
  ```java
  // Before (原 CVE: 直接字符串拼接)
  String cmd = "ping " + request.getParameter("host");
  Runtime.getRuntime().exec(cmd);

  // After (V-P2 变体: 经 List + StringBuilder 包装传递)
  List<String> args = new ArrayList<>();
  args.add(request.getParameter("host"));
  StringBuilder sb = new StringBuilder("ping ").append(args.get(0));
  Runtime.getRuntime().exec(sb.toString()); // 仍应报警 (TP)
  ```
- **适用条件**：**通用必选**，绝大多数字符串、字节流、对象配置流 CVE 均可直接构造。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 用了严格的值流（`DataFlow`，不穿透字符串拼接/编码转换）而非污点流（`TaintTracking`），或者对特定领域包装对象（如 `SAXSource`、`CompositeName`、两阶段解析对象）缺少 `isAdditionalFlowStep`。
- **官方实证出处**：`CWE-022`, `CWE-074`, `CWE-078`, `CWE-089`, `CWE-094`, `CWE-209`, `CWE-502`, `CWE-611`, `CWE-918`, `CWE-927`。

---

#### `V-P3`：拆行写法、事后篡改与执行顺序颠倒（*Split Chain, Post-Mutation & Order Flip*）
- **策略类别**：传播路径与顺序变体（$\mathcal{P}$）｜**修改基准**：`vuln` 或 `fix`｜**预期结果**：**TP / TN（依具体顺序而定）**
- **白话解释**：不改变底层 API，但改变代码的书写节奏、对象修改时机和语句前后顺序，检验 Query 是否真的懂状态变化和执行时序。包含三种非常直观的改法：
  1. **链式拆行加干扰（TP）**：把 `builder.a().b().exec()` 拆成多行局部变量，中间插几句无关日志或无关配置调用；
  2. **先安全、事后篡改（TP）**：先用安全常量构造好对象，过几行再调用 `setExpression(tainted)`、`setClassName(tainted)` 或事后重赋值把污点塞进去；
  3. **颠倒配置与触发顺序（TP 或 TN）**：把安全配置放到危险操作**之后**才调用（已经晚了 → **应报警 TP**，如先 `socket.getOutputStream()` 再设 `"HTTPS"`）；或者反过来，把触发写在进入危险状态**之前**（还没变成危险态 → **不应报警 TN**，如先 `parse()` 再 `setSigningKey()`，或先 `nextInt()` OS 自播种再 `setSeed()`）。
- **极简代码对比**：
  ```java
  // 变法 A: 先安全构造，事后篡改 (TP)
  ExpressionAccessor acc = compileSafe("'constant'");
  acc.setExpression(parse(request.getParameter("expr"))); // 事后覆写为污点
  acc.get(ctx, root); // 应报警 (TP)

  // 变法 B: 安全配置写在触发之后，来不及生效 (TP)
  sslSocket.getOutputStream().write(data); // 握手已发生
  sslParams.setEndpointIdentificationAlgorithm("HTTPS"); // 事后配置无效 -> 应报警 (TP)
  ```
- **适用条件**：拆行加干扰适用于所有 Builder/Fluent 风格代码；事后篡改和时序颠倒适用于带有 setter、可变状态、或“先配置后执行”生命周期的 CVE。
- **失败诊断**：若拆行漏报 → Query 死匹配了链式调用 AST；若事后篡改或“事后才配置”漏报 → Query 没有按控制流先后顺序追踪状态，而是只查“同一个方法里有没有调用过安全配置/安全构造”。
- **官方实证出处**：`CWE-078`, `CWE-079`, `CWE-190`, `CWE-266`, `CWE-273`, `CWE-335`, `CWE-347`, `CWE-502`, `CWE-917`, `CWE-940`。

---

### 类别四：防护与校验变体（对应 $\mathcal{B}$）

#### `V-B1`：替换为另一种等价的安全修复（*Alternative Valid Fix*）
- **策略类别**：防护与校验变体（$\mathcal{B}$）｜**修改基准**：`fix`｜**预期结果**：**不应报警（TN）**
- **白话解释**：基于 CVE 的 `fix` 版本，把原仓库的补丁代码删掉，换成**另一种同样能彻底修好漏洞的主流防御方式**；或者保持校验逻辑不变，但把原本写在方法里的 `if (...) throw` 抽成一个跨方法的校验函数 `private void validate(x)`。用来检测 Query 是真的理解了“怎样才算安全”，还是只是硬背了原补丁里的某个函数名。
- **常见具体变法**：
  1. 换用等价防御机制：如路径穿越里把 `getCanonicalPath().startsWith(dir + "/")` 换成 `Path.normalize().startsWith(basePath)` 或只取 `new File(x).getName()`；SQL 注入把转义换成 `PreparedStatement` 或不可变常量白名单 `Set.of("a", "b").contains(x)`；XSS 把转义函数换成设置安全 `Content-Type: application/json`。
  2. 抽取跨方法抛异常守卫：把内联 `if (!valid) throw ...` 抽成 `void validateInput(x)`（无返回值，不合法直接抛异常）。
  3. 换用安全语言特性：如数组越界加 `catch (ArrayIndexOutOfBoundsException)`、整数溢出提升位宽至 `long`、安全类型收窄（转 `int`/枚举）。
- **极简代码对比**：
  ```java
  // Before (原 CVE fix: 使用 canonicalPath + File.separator 校验)
  File f = new File(baseDir, input);
  if (!f.getCanonicalPath().startsWith(baseDir.getCanonicalPath() + File.separator)) throw new SecurityException();
  return new FileInputStream(f);

  // After (V-B1 变体: 换成等价的 NIO Path.normalize() 校验，并抽成跨方法 helper)
  Path target = baseDir.toPath().resolve(input).normalize();
  validateUnderBase(baseDir.toPath(), target); // 内部检查 !target.startsWith(base) 则 throw
  return Files.newInputStream(target); // 不应报警 (TN)
  ```
- **适用条件**：**通用必选**，只要原 CVE 存在 `fix` 版本且安全领域存在其他标准修复方式，就应构造。
- **失败诊断**：若在此变体**误报（FP）** → 说明 Query 的 `isBarrier` 过拟合了原仓库的特定补丁方法名，或不支持跨过程守卫（`BarrierGuard` / 状态校验摘要），应补充通用标准防御模式。
- **官方实证出处**：`CWE-022`, `CWE-089`, `CWE-090`, `CWE-129`, `CWE-190`, `CWE-200`, `CWE-295`, `CWE-441`, `CWE-501`, `CWE-601`, `CWE-643`, `CWE-730`, `CWE-918`, `CWE-927`, `CWE-1204`。

---

#### `V-B2`：构造有缺陷的“假净化”或脆弱白名单（*Flawed Sanitization & Weak Allowlist*）
- **策略类别**：防护与校验变体（$\mathcal{B}$）｜**修改基准**：`fix`｜**预期结果**：**应报警（TP）**
- **白话解释**：基于 `fix` 版本，保留“看起来像在做安全过滤或白名单校验”的代码壳子，但故意制造真实开发中极易犯的绕过缺陷。这样代码在表面上依然出现了 `replace`、`decode`、`startsWith`、`contains`、`if` 等关键词，但实际上漏洞依然能被攻破。
- **常见具体变法**：
  1. **不彻底的字符净化/解码**：`replaceAll` 改成 `replaceFirst`（只删第一个非法字符）；只调用一次 `URLDecoder.decode`（可双重编码绕过）；非递归删除黑名单子串（如 `replaceAll("http://", "")`）；只删 `\n` 漏删 `\r` 或替换成非法字符；对弱随机数做 HTML 转义或乘法（不增加随机熵）。
  2. **省略前置步骤或边界差一**：跳过 `normalize()` 直接 `startsWith`（可被 `..` 绕过）；目录/URL 前缀漏写结尾斜杠 `/`（如 `startsWith("/safe/dir")` 可匹配 `/safe/dir_evil`，或 `"http://host:80" + param`）；数值校验差一（`size >= 0` 允许空数组后访问 `arr[0]`）；平台守卫只排除 `!IS_OS_LINUX`（遗漏 macOS/Unix）；先升 `long` 又强转回 `(int)`。
  3. **脆弱/被污染的白名单**：把 `final` 常量白名单改成非 `final` 可变集合，或往白名单里混入非常量/外部元素，或在辅助方法/Lambda 里动态 `add` 元素；权限校验传空字符串数组 `new String[0]` 或 `null`。
- **极简代码对比**：
  ```java
  // Before (原 CVE fix: 规范化 + 带结尾斜杠前缀检查)
  String p = file.getCanonicalPath();
  if (!p.startsWith(base.getCanonicalPath() + File.separator)) return;
  read(file);

  // After (V-B2 变体: 漏掉结尾斜杠 File.separator，仍可被兄弟目录 /base_evil 绕过)
  String p = file.getCanonicalPath();
  if (!p.startsWith(base.getCanonicalPath())) return;
  read(file); // 应报警 (TP)
  ```
- **适用条件**：**通用必选**，凡是 `fix` 包含净化、解码、前缀匹配、白名单、正则或数值边界检查的 CVE 均强烈适用。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 的 `isBarrier` 写得过于宽泛（例如只要见到任何 `replace*`/`startsWith`/`List.contains`/`URLDecoder` 就一刀切清除污点），必须收紧屏障条件以区分真防御与假净化。
- **官方实证出处**：`CWE-023`, `CWE-089`, `CWE-113`, `CWE-117`, `CWE-129`, `CWE-190`, `CWE-200`, `CWE-330`, `CWE-441`, `CWE-552`, `CWE-601`, `CWE-918`, `CWE-927`。

---

#### `V-B3`：破坏校验控制流或遗漏一半检查条件（*Broken Guard Control Flow & Partial Check*）
- **策略类别**：防护与校验变体（$\mathcal{B}$）｜**修改基准**：`fix`｜**预期结果**：**应报警（TP）**
- **白话解释**：保留 `fix` 里原本写得完全正确的校验语句，不改校验函数本身，但故意把**控制流结构写错**或**漏掉联合检查里的一半**，让危险代码在没通过校验的情况下依然能执行到。
- **常见具体变法**：
  1. **分支写反**：把 Sink 放进 `if (isValid)` 的 **`else` 分支**，或把黑/白名单正则的 `true`/`false` 分支对调。
  2. **合流穿透（漏写 `return`/`throw`）**：写了 `if (!isValid) { log.warn("bad"); }` 但**忘了 `return` 或 `throw`**，导致程序打完日志后继续往下执行 Sink；或者 `if` 块只包了日志没包住 Sink。
  3. **漏掉联合条件的一半 / 只修一条分支**：把 `checkA && checkB` 删掉一半（如只校验包名不校验类名、只校验下界 `i > MIN_VALUE` 防 `i + 1` 上溢）；或只在 `if` 分支做了修复、`else` 分支没修就合流到 Sink。
- **极简代码对比**：
  ```java
  // Before (原 CVE fix: 校验失败立即 return，支配下游 Sink)
  if (!isValid(input)) {
      log.warn("invalid input");
      return;
  }
  executeSink(input);

  // After (V-B3 变体: 删掉 return，校验后直接穿透执行 Sink)
  if (!isValid(input)) {
      log.warn("invalid input"); // 仅打日志未拦截！
  }
  executeSink(input); // 应报警 (TP)
  ```
- **适用条件**：**通用必选**，凡是 `fix` 通过 `if` 条件分支拦截漏洞的 CVE 均可零成本构造。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 没有用真正的控制流支配屏障（`BarrierGuard` / `checks` 绑定具体分支极性 `branch = true/false`），而是粗糙地写了 `not exists(Call c | c.getEnclosingCallable() = sink.getEnclosingCallable() and ...)`（只看同方法里出现过校验调用就放行）。
- **官方实证出处**：`CWE-023`, `CWE-117`, `CWE-190`, `CWE-200`, `CWE-266`, `CWE-295`, `CWE-552`, `CWE-807`, `CWE-940`。

---

### 类别五：配置与环境变体（对应 $\mathcal{C}$）

#### `V-C1`：漏配安全开关、配错值或误用伪安全项（*Missing, Inverted or Insufficient Config*）
- **策略类别**：配置与环境变体（$\mathcal{C}$）｜**修改基准**：`fix`｜**预期结果**：**应报警（TP）**
- **白话解释**：当漏洞修复依赖给解析器、框架引擎或组件对象配置安全选项时（如防 XXE 的 2–3 个 Feature、反序列化类型白名单校验器、Android Intent 权限位、TLS/LDAP 安全属性、密码算法与密钥长度组合），通过三种方式破坏配置：
  1. **少配一项**：需要同时配 2–3 个开关时，每次故意删掉其中 1 个；
  2. **配错值/写反**：把 `true` 改成 `false`、把空串 `""` 改成 `"ab"`、把安全具体类改成宽泛的 `Object.class`、把移除全部权限位改成只移一位、或者传 `setComponent(null)` 这种无效调用；
  3. **换用听起来安全但实际挡不住的“伪安全开关”**：比如 `DocumentBuilderFactory` 防 XXE 只开 `FEATURE_SECURE_PROCESSING`、XSLT 注入只配了防 XXE 属性、SpEL 传了不限制能力的 `StandardEvaluationContext`。
- **极简代码对比**：
  ```java
  // Before (原 CVE fix: 成对禁用外部 DTD 与外部参数实体)
  dbf.setFeature("http://xml.org/sax/features/external-general-entities", false);
  dbf.setFeature("http://xml.org/sax/features/external-parameter-entities", false);
  dbf.newDocumentBuilder().parse(input);

  // After (V-C1 变体: 漏配其中 1 项，或把 false 写反成 true)
  dbf.setFeature("http://xml.org/sax/features/external-general-entities", false);
  // 漏掉了 external-parameter-entities -> 仍可 XXE，应报警 (TP)
  dbf.newDocumentBuilder().parse(input);
  ```
- **适用条件**：适用于依赖引擎配置、特性开关、安全属性 Map、位掩码、算法/长度配对的 CVE（如 XXE、反序列化、SpEL、XSLT、JNDI、TLS/LDAP、密码学、Android 权限）；纯注入且无引擎配置开关的 CVE 标 `N/A`。
- **失败诊断**：若在此变体**漏报（FN）** → 说明 Query 没建立正交的配置对象数据流，或者只要看到对象调用过 `setFeature`/`setAttribute`/传入了任意 `Context` 就盲目放行，未核对**全部必需开关同时成立且取值正确**。
- **官方实证出处**：`CWE-074`, `CWE-094 (SpEL)`, `CWE-266`, `CWE-273`, `CWE-326`, `CWE-502`, `CWE-522`, `CWE-611`, `CWE-927`。

---

#### `V-C2`：安全配置被覆盖、混合配置或外部文件切换（*Config Override, Mixed Policy & External File Flip*）
- **策略类别**：配置与环境变体（$\mathcal{C}$）｜**修改基准**：`fix` 或 `vuln`｜**预期结果**：**TP / TN（依最终生效配置而定）**
- **白话解释**：把目光从单条 Java 语句放大到**多层配置继承关系**和**外部配置文件**：
  1. **安全配置被局部覆盖（TP）**：类注解上声明了安全配置（如 `@Produces(APPLICATION_JSON)`），但具体方法注解或运行时调用（如 `.type(TEXT_HTML)`）把它覆盖成了不安全配置；
  2. **策略数组混入不安全项（TP）**：配置数组同时写了安全项和危险项（如 `produces = {APPLICATION_JSON, TEXT_HTML}`、`method = {GET, POST}`），只要包含危险项就依然有漏洞；
  3. **外部配置文件联动（TP / TN）**：`.properties` 文件里配了弱值而代码默认值是强值（或反之，任一侧弱都应报）；或者 **Java 源码一行不改**，只把 `AndroidManifest.xml` 里的 `android:exported` 在 `true` / `false` / 省略+`<intent-filter>` 之间切换，或修改布局 XML 的 `inputType`。
- **极简代码对比**：
  ```java
  // Before (原 CVE fix: 类级声明安全响应类型)
  @Produces(MediaType.APPLICATION_JSON)
  class ApiController {
      @GET public String show(@QueryParam("q") String q) { return q; } // 安全 (TN)
  }

  // After (V-C2 变体: 方法级覆盖为混合类型数组，包含 TEXT_HTML)
  @Produces(MediaType.APPLICATION_JSON)
  class ApiController {
      @GET
      @Produces({MediaType.APPLICATION_JSON, MediaType.TEXT_HTML})
      public String show(@QueryParam("q") String q) { return q; } // 覆盖后变不安全 -> 应报警 (TP)
  }
  ```
- **适用条件**：适用于涉及注解继承（Spring/JAX-RS）、策略数组、`.properties`/YAML 配置、或 Android Manifest/Layout XML 联动的 CVE；不涉及注解或外部配置的文件标 `N/A`。
- **失败诊断**：若在覆盖/混合数组上**漏报（FN）** → Query 只检查了“存在某个安全配置项”，未判断最高优先级生效值或数组中是否存在危险项；若在外部文件切换上**误报（FP）或漏报（FN）** → Query 忽略了跨制品配置文件解析（XML / Properties）。
- **官方实证出处**：`CWE-079`, `CWE-327`, `CWE-352`, `CWE-524`, `CWE-749`, `CWE-925`。

---

## 五、Agent 使用规范：变体生成与反馈闭环协议

为了让论文实验流程简洁、可复现且反馈精准，Agent 在使用这 13 条策略时遵循以下 **4 条硬性约束**：

1. **按需勾选，拒绝硬套**：拿到具体 CVE（`vuln` + `fix`）后，Agent 逐一扫过 5 大类别共 13 条策略，判断其是否与该 CVE 的漏洞机制相关——适用则生成变体，不适用（例如该 CVE 不涉及安全开关或外部配置文件）则明确标记 `N/A` 并给出一句话理由（通常一个具体 CVE 会稳定命中 **7–10 条**适用策略，其中 `V-S2`, `V-P1`, `V-P2`, `V-B1`, `V-B2`, `V-B3` 几乎通用）。
2. **单策略单变体（One Strategy → One Focused Variant）**：每个独立编译通过的变体用例只施加 **1 条核心策略**，禁止把多种无关扰动混在同一用例里，确保“挂在哪条策略，就精准定位 Query 的哪一类检测模块”。
3. **统一变体元标签**：每个生成的变体必须附带结构化标签：
   ```json
   {
     "variant_id": "CVE-XXXX-YYYY_V-B3_01",
     "strategy": "V-B3",
     "category": "防护与校验变体 (B)",
     "base_version": "fix",
     "expected_alert": true,
     "mutation_summary": "删除 if (!isValid(path)) 分支中的 return 语句，制造校验穿透"
   }
   ```
4. **结构化反馈驱动 Query 优化**：运行候选 Query 后，将所有未达预期的变体汇总为反馈信号回传给 Query 合成 Agent：
   - **漏报（`expected=true`, `actual=false`）** → 直接给出对应策略的短板诊断（如 `V-P1` 漏报 → 补全局跨过程流；`V-K1` 漏报 → 放宽重载与子类继承；`V-B3` 漏报 → 改用分支敏感 `BarrierGuard`）；
   - **误报（`expected=false`, `actual=true`）** → 直接给出误报根因（如 `V-S2` 误报 → 补齐 Source 约束；`V-K3` 误报 → 精确限定危险参数下标；`V-B1` 误报 → 补充通用等价防御 Barrier）。

---

## 六、新旧策略名称对照表（供审查核对）

为便于对比审查，下表列出本次名称通俗化改写前后的完整对照：

| 编号 | 策略类别（对应符号） | 修改前（旧称） | 修改后（通俗审查版） |
|---|---|---|---|
| **V-S1** | 输入源变体（$\mathcal{S}$） | 等价源与多形态实例化替换 | **更换输入入口与写法** |
| **V-S2** | 输入源变体（$\mathcal{S}$） | 同构无害源对照 | **替换为安全输入（无害对照）** |
| **V-K1** | 危险触发点变体（$\mathcal{K}$） | 同族重载、参数位与多态子类 | **换用同族重载、危险参数位或子类** |
| **V-K2** | 危险触发点变体（$\mathcal{K}$） | 跨库/跨版本等价原语替换 | **换用等价的第三方库或版本** |
| **V-K3** | 危险触发点变体（$\mathcal{K}$） | 同 API 无害角色位与安全模式对照 | **同一 API 改用安全参数位或安全重载** |
| **V-P1** | 传播路径与顺序变体（$\mathcal{P}$） | 跨过程、回调与对象/字段封装 | **跨方法、对象封装与回调传递** |
| **V-P2** | 传播路径与顺序变体（$\mathcal{P}$） | 容器、数组、字符串与流包装改写 | **经由集合、数组、字符串或流包装传递** |
| **V-P3** | 传播路径与顺序变体（$\mathcal{P}$） | Fluent 拆行、事后覆写与时序扰动 | **拆行写法、事后篡改与执行顺序颠倒** |
| **V-B1** | 防护与校验变体（$\mathcal{B}$） | 等价安全防御与跨过程守卫替换 | **替换为另一种等价的安全修复** |
| **V-B2** | 防护与校验变体（$\mathcal{B}$） | 破损净化、省略前置步与污染白名单 | **构造有缺陷的“假净化”或脆弱白名单** |
| **V-B3** | 防护与校验变体（$\mathcal{B}$） | CFG 支配破坏与联合条件缺漏 | **破坏校验控制流或遗漏一半检查条件** |
| **V-C1** | 配置与环境变体（$\mathcal{C}$） | 合取多开关留一法与配置错配 | **漏配安全开关、配错值或误用伪安全项** |
| **V-C2** | 配置与环境变体（$\mathcal{C}$） | 配置覆盖优先级与跨制品联动 | **安全配置被覆盖、混合配置或外部文件切换** |
