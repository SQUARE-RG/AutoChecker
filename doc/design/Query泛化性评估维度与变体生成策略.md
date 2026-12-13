# CodeQL Query 泛化性评估维度与变体生成策略

> 机制依据来自 QL 论文、CodeQL 官方文档，以及 `codeql-cli/v2.23.3` 对应的 Java 查询、分析库和测试预期结果。本文据此定义 AutoQL 的评估维度。

---

## 0. 泛化性的定义与评估依据

CodeQL 将程序表示为关系数据。查询可以访问语法、名称和类型，也可以查询调用、数据流和控制流等关系。对同一个 CVE 的修复前后版本，依赖业务名称的查询和识别漏洞成立条件的查询都有可能给出正确结果。要判断查询能否泛化，需要观察它在程序发生受控变化后的表现。 [QL 论文，ECOOP 2016](https://drops.dagstuhl.de/entities/document/10.4230/LIPIcs.ECOOP.2016.2) · [CodeQL 程序表示](https://codeql.github.com/docs/codeql-overview/about-codeql/)

本文将查询泛化性定义为**在声明的适用范围内，持续识别同一漏洞机制，并在漏洞成立条件发生变化时给出正确区分的能力**。评估包含两类对照。

| 组别               | 改变什么                                               | 预期结果                                               |
| :----------------- | :----------------------------------------------------- | :----------------------------------------------------- |
| A 组：保持安全语义 | 改变具体实现或写法，保持与目标漏洞有关的行为           | 漏洞样例仍在目标位置报警，安全样例的目标位置仍保持静默 |
| B 组：检验安全边界 | 改变与目标漏洞是否成立有关的条件，其余相关条件尽量保持 | 查询结果应与各样例的预期安全状态一致                   |

维度的推导以官方路径注入查询为例。该查询分别定义分析起点、危险操作、补充传播关系和防护阻断条件，再用全局污点分析判断输入能否影响危险操作。由此得到入口、目标、传播和防护四个评估问题。程序的名称和局部语法可以在上述安全条件保持时发生变化，因此另外评估表示不变性。针对表面相似的安全程序保留困难负例，检验查询是否要求漏洞成立所必需的条件。 [官方路径注入查询实现](../../reference/codeql/java/ql/lib/semmle/code/java/security/TaintedPathQuery.qll#L59) · [CodeQL 数据流分析原理](https://codeql.github.com/docs/writing-codeql-queries/about-data-flow-analysis/)

这套推导对数据流类查询最直接。其他查询按其实际判定条件选择适用维度。例如，并发类查询可能依据共享状态与同步关系，入口泛化可以不适用。官方实现说明依赖哪些程序关系，官方测试预期说明这些关系在具体样例中的判定。本文的维度衡量查询对所考察变化的表现，跨项目迁移能力仍需独立实验验证。 [官方 TOCTOU 查询](../../reference/codeql/java/ql/src/Security/CWE/CWE-367/TOCTOURace.ql#L18)

---

## 1. 六个评估维度

### D1 入口泛化（Source）

**定义。** 在同一威胁模型下，当不同框架、库或调用形式提供了同一种不可信输入时，查询能否识别这些入口，并在其余漏洞成立条件保持时继续报告目标位置。

**官方查询如何实现。** Java 的 `java/xss` 查询使用同一套全局污点分析。它的配置把入口条件写成“这个节点是否属于当前威胁模型启用的输入源”。下面是配置中负责选择入口的完整谓词。 [官方 `XSS.ql`](../../reference/codeql/java/ql/src/Security/CWE/CWE-079/XSS.ql#L14) · [官方 `XssQuery.qll`](../../reference/codeql/java/ql/lib/semmle/code/java/security/XssQuery.qll#L11)

```ql
predicate isSource(DataFlow::Node source) { source instanceof ActiveThreatModelSource }
```

**机制依据。** 输入的识别分两步。首先，各框架模型根据程序中的类、方法和参数关系，找出由外部请求提供的参数，并把它映射为代表该参数值的数据流节点。随后，`ActiveThreatModelSource` 按当前威胁模型筛选这些节点。Spring MVC 和 JAX-RS 的具体识别条件不同，但两者得到的节点都被归为远程输入（`remote`）。当该类输入启用时，XSS 查询可从这两种节点出发，继续执行同一套传播和目标判定。 [公共入口选择与远程输入分类](../../reference/codeql/java/ql/lib/semmle/code/java/dataflow/FlowSources.qll#L53) · [Spring 入口模型](../../reference/codeql/java/ql/lib/semmle/code/java/dataflow/FlowSources.qll#L148) · [JAX-RS 入口模型](../../reference/codeql/java/ql/lib/semmle/code/java/dataflow/FlowSources.qll#L113)

**官方测试例子。** 以下摘自 v2.23.3 的两份测试，只保留类与方法声明，省略导入和方法体。两份测试都把 `userControlled` 标成输入源，具体识别依据各不相同。 [`SpringXSS.java`](../../reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/SpringXSS.java#L12) · [`JaxXSS.java`](../../reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/JaxXSS.java#L11)

```java
@RestController
public class SpringXSS {
  @GetMapping
  public static ResponseEntity<String> specificContentType(
      boolean safeContentType, boolean chainDirectly, String userControlled) {
    // 方法体省略
  }
}
```

```java
@Path("")
public class JaxXSS {
  @GET
  public static Response specificContentType(
      boolean safeContentType, boolean chainDirectly, boolean contentTypeFirst,
      String userControlled) {
    // 方法体省略
  }
}
```

- **Spring MVC。** `@GetMapping` 使方法进入 Spring 的请求映射模型。模型检查该方法的参数，支持显式标注的输入，也识别符合条件的隐式输入，因此这里没有单独加参数注解的 `String userControlled` 仍可成为入口。 [请求映射方法](../../reference/codeql/java/ql/lib/semmle/code/java/frameworks/spring/SpringController.qll#L123) · [参数输入判定](../../reference/codeql/java/ql/lib/semmle/code/java/frameworks/spring/SpringController.qll#L296)
- **JAX-RS。** `@Path` 标记资源类，`@GET` 对应一个由框架处理的资源方法。入口模型识别可由容器调用的方法，再将其参数映射到数据流入口。这里的 `userControlled` 就通过这条路径进入同一查询。 [资源类和资源方法](../../reference/codeql/java/ql/lib/semmle/code/java/frameworks/JaxWS.qll#L206) · [可由容器调用的方法](../../reference/codeql/java/ql/lib/semmle/code/java/frameworks/JaxWS.qll#L270)

同一份 `XSS.expected` 记录了这条查询从 `SpringXSS.java:16` 和 `JaxXSS.java:15` 的参数出发产生的预期告警。这里的证据是**同一条查询能够覆盖两种框架入口**。这两份官方测试的下游实现也有差异，不能单独量化入口变化带来的影响。AutoQL 评估 D1 时，应保持目标操作、传播关系和防护条件，只改变输入入口。这样才能用结果判断候选查询是否依赖原有入口。 [Spring MVC 的预期结果](../../reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/XSS.expected#L35) · [JAX-RS 的预期结果](../../reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/XSS.expected#L2)

### D2 目标泛化（Sink）

**定义。** 同一危险操作由不同 API、重载或调用位置表达时，查询能否正确识别它及受影响的位置。

**机制依据。** CodeQL 将调用与其声明关联，并区分调用的接收者和各个参数。分析由此可以把危险操作表示为某个与安全有关的输入位置。同一操作可能由多个 API 实现，同一个调用的各个输入位置也可能承担不同角色。 [Java/Kotlin 分析库](https://codeql.github.com/docs/codeql-language-guides/codeql-library-for-java/) · [官方库模型说明](https://codeql.github.com/docs/codeql-language-guides/customizing-library-models-for-java-and-kotlin/)

**官方查询如何实现。** Java 的路径注入查询 `java/path-injection` 在全局污点分析的结果中报告受不可信输入影响的路径。它在查询配置中使用统一的目标判定。标准库再把 API 模型中标为 `path-injection` 的具体程序位置纳入这类目标。以下是两处相关代码。 [官方查询](../../reference/codeql/java/ql/src/Security/CWE/CWE-022/TaintedPath.ql#L16) · [官方目标定义](../../reference/codeql/java/ql/lib/semmle/code/java/security/TaintedPathQuery.qll#L11) · [官方分析配置](../../reference/codeql/java/ql/lib/semmle/code/java/security/TaintedPathQuery.qll#L62)

```ql
// TaintedPathConfig 中的目标条件
predicate isSink(DataFlow::Node sink) { sink instanceof TaintedPathSink }

// DefaultTaintedPathSink 中的目标模型
DefaultTaintedPathSink() { sinkNode(this, "path-injection") }
```

**同一类目标如何覆盖不同调用。** CodeQL 先解析调用对应的类型和方法签名，再根据模型选出调用里的具体位置。例如，实例方法 `File.delete()` 没有显式参数，要删除哪个文件取决于发起调用的 `File` 对象，所以模型选接收者 `Argument[this]`。静态方法 `Files.delete(Path)` 的路径来自第一个参数，所以模型选 `Argument[0]`。同一个方法名也可能对应不同位置。`Files.copy(Path, Path, CopyOption...)` 的两个 `Path` 分别决定读哪个文件、写哪个文件，模型纳入两个位置。`Files.copy(InputStream, Path, CopyOption...)` 的第一个参数提供内容，第二个参数才提供目标路径，因此这条路径注入查询只将后者视为路径目标。 [目标节点的解释](../../reference/codeql/java/ql/lib/semmle/code/java/dataflow/ExternalFlow.qll#L571) · [`java.io` 官方模型](../../reference/codeql/java/ql/lib/ext/java.io.model.yml#L11) · [`java.nio.file` 官方模型](../../reference/codeql/java/ql/lib/ext/java.nio.file.model.yml#L6)

**官方测试例子。** `Test.java` 用同一个输入来源覆盖多种调用位置，`TaintedPath.expected` 记录同一条查询在这些位置的预期告警。下表列的是官方测试中的调用位置及对应结果。

| 测试调用 | 预期告警的位置 | 官方测试与预期结果 |
| :-- | :-- | :-- |
| `File.delete()` | `File` 接收者 | [测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L53) · [预期告警](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L11) |
| `Files.delete(Path)` | 第一个参数 | [测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L121) · [预期告警](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L46) |
| `Files.copy(Path, Path, CopyOption...)` | 第一个、第二个参数分别测试，两者都应报警 | [第一个参数的测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L101) · [第二个参数的测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L104) · [预期告警](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L35) |
| `Files.copy(InputStream, Path, CopyOption...)` | 第二个参数提供目标路径 | [测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L105) · [预期告警](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L38) |

**这样做的好处。** 首先，查询可以用同一套传播与防护判定，覆盖实现同类行为的多个 API。其次，按签名和位置区分输入的作用，可以避免把只影响文件内容的数据当成路径注入。最后，新增 API 的覆盖可以通过扩充目标模型获得，查询的分析逻辑可继续复用。D2 因此要同时考察两件事：**能否覆盖等价操作，以及能否找准影响危险行为的位置**。 [官方目标模型说明](https://codeql.github.com/docs/codeql-language-guides/customizing-library-models-for-java-and-kotlin/) · [官方路径注入配置](../../reference/codeql/java/ql/lib/semmle/code/java/security/TaintedPathQuery.qll#L62)

### D3 跨函数传递性（Interprocedural Data Flow）

**定义。** 当入口和目标分布在不同函数时，查询能否沿着实际发生的参数传递或返回值传递，识别两者之间仍然成立的依赖。这个维度固定入口和目标，观察值跨越函数边界后，查询能否保持原判定。

**机制依据。** CodeQL 先在函数内建立数据流关系，再用调用关系把不同函数里的数据流接起来。值进入被调用函数时，分析把调用处的实参与可能被调用的方法中对应的形参关联。值返回时，分析把被调用方法的返回值与调用处接收该值的表达式关联。全局分析沿这些关系求解入口到目标的可达性，因此可以跨越多个调用边界。只知道一个函数调用了另一个函数，还不足以建立数据流关系，仍需确定相关值经过了哪个参数或返回值。 [Java/Kotlin 全局数据流](https://codeql.github.com/docs/codeql-language-guides/analyzing-data-flow-in-java/) · [实参与形参之间的调用边](../../reference/codeql/shared/dataflow/codeql/dataflow/internal/DataFlowImplCommon.qll#L1895) · [Java 返回值节点](../../reference/codeql/java/ql/lib/semmle/code/java/dataflow/internal/DataFlowPrivate.qll#L31)

**官方查询如何实现。** D2 中的官方路径注入查询 `java/path-injection` 也能说明跨函数传递。规则用 `TaintTracking::Global` 执行污点分析，再用 `flowPath` 获取从入口到目标的路径。参数与返回值的传递由全局分析库处理，查询可以直接使用得到的路径。 [官方全局分析配置](../../reference/codeql/java/ql/lib/semmle/code/java/security/TaintedPathQuery.qll#L79) · [官方查询的路径判定](../../reference/codeql/java/ql/src/Security/CWE/CWE-022/TaintedPath.ql#L18)

```ql
module TaintedPathFlow = TaintTracking::Global<TaintedPathConfig>;
```

```ql
from TaintedPathFlow::PathNode source, TaintedPathFlow::PathNode sink
where TaintedPathFlow::flowPath(source, sink)
```

**官方查询测试中的返回值。** `Test.java` 第 32 行在辅助方法 `source()` 内读取请求参数并返回。第 37 行的 `test()` 调用该方法，使用返回值作为资源位置。官方预期结果把第 32 行的请求参数读取标为源，把第 37 行的表达式标为告警位置，并记录了数据流经过第 37 行的 `source()` 调用。这例说明，查询识别出的依赖跨过了辅助方法的返回边界。 [测试代码](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L29) · [预期告警](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L3) · [预期路径边](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L85)

**官方数据流库测试中的参数传递。** `callctx` 测试用空方法 `sink` 作为观测点。以下节选展示两次参数传递。第一次从调用者进入 `wrapFoo1`，第二次从 `wrapFoo1` 进入 `foo`。原测试在 `sink(c1)` 处要求识别标签 `C1.1` 的值流，预期结果记录了从调用者实参到 `wrapFoo1` 形参，以及从 `foo(x)` 的实参到 `foo` 形参的边。 [官方库测试](../../reference/codeql/java/ql/test/library-tests/dataflow/callctx/A.java#L13) · [调用处](../../reference/codeql/java/ql/test/library-tests/dataflow/callctx/A.java#L54) · [第一条预期边](../../reference/codeql/java/ql/test/library-tests/dataflow/callctx/test.expected#L37) · [第二条预期边](../../reference/codeql/java/ql/test/library-tests/dataflow/callctx/test.expected#L10)

```java
// 调用者中的测试语句
new C1().wrapFoo1(source("C1.1"));

// C1 中的两个方法
void wrapFoo1(Object x) {
  foo(x);
}

void foo(Object x) {
  Object c1 = x;
  sink(c1);
}
```

**为什么能评估泛化。** 项目中的函数拆分可以改变某个值经过的方法，同时保持入口到目标的依赖。D3 关注的是查询在这类代码组织变化下能否继续识别依赖。评估时应固定入口、目标和防护，只改变相关值经过的函数边界。只在同一个方法内查找入口和目标的查询，会在这个对照中暴露覆盖缺口。

### D4 表示不变性（Invariance under Equivalent Rewrites）

**定义。** 程序的名称或语法结构发生变化时，只要影响安全判定的行为保持等价，查询就应维持原判定。

**机制依据。** CodeQL 同时提供语法结构和控制流关系。语法结构不同的程序可以满足同一个控制流约束，例如某个操作只有在特定条件成立时才可达。查询可以依据该约束来识别等价写法。 [CodeQL 程序表示](https://codeql.github.com/docs/codeql-overview/about-codeql/) · [官方控制流守卫实现](../../reference/codeql/java/ql/lib/semmle/code/java/controlflow/Guards.qll#L64)

**例子。** 一种写法把操作放在权限检查通过的分支里，另一种写法在检查不通过时提前返回。假设两种写法检查同一权限，且相关路径上的行为等价，查询应对两者给出相同的安全判定。

### D5 防护有效性辨别（Defense Effectiveness）

**定义。** 查询能否区分真正阻止目标漏洞的防护与未达到这一效果的防护。

**机制依据。** CodeQL 可以按数据流和控制流条件表达防护是否生效。判断需要结合防护作用的值或对象，以及操作执行时必须满足的条件。官方路径防护测试把防护作为污点流中的阻断条件来检验。 [官方路径查询的阻断条件](../../reference/codeql/java/ql/lib/semmle/code/java/security/TaintedPathQuery.qll#L62) · [官方路径防护测试](../../reference/codeql/java/ql/test/library-tests/pathsanitizer/test.ql#L5)

**例子。** 审查权限检查时，要确认它约束的是实际被访问的资源，并且操作只能在检查通过后执行。两段代码即使调用了同样的权限检查函数，只有满足这些条件的一段才应被认作防护有效。D4 考察防护效果相同的不同写法，D5 考察防护效果不同的情况。

### D6 抗干扰（Hard Negatives）

**定义。** 当安全样例保留易与漏洞混淆的程序特征时，查询能否依据漏洞成立的必要条件避免误报。

**机制依据。** QL 查询可以组合多项程序关系，要求候选位置同时满足对象、作用域、数据依赖或并发等约束。因此，具有相同名称或调用形态的代码，可以因缺少某项必要条件而得到不同判定。D6 从困难负例角度检验这些约束，可与 D1–D5 记录的具体失配原因对应。 [QL 的关系查询模型](https://drops.dagstuhl.de/entities/document/10.4230/LIPIcs.ECOOP.2016.2) · [官方 TOCTOU 查询](../../reference/codeql/java/ql/src/Security/CWE/CWE-367/TOCTOURace.ql#L90)

**例子。** 两段代码都先检查对象状态，再使用该对象。如果其中一段只操作当前线程内新建且未共享的对象，它就缺少这类并发问题所需的共享前提。官方 Java TOCTOU 查询通过局部对象是否可能逃逸的检查，减少这类误报。 [官方 TOCTOU 查询的局部对象分析](../../reference/codeql/java/ql/src/Security/CWE/CWE-367/TOCTOURace.ql#L90)

> 本节的维度定义为 D1–D6。下文保留原有策略和评分草案，其中的 D7 条目待策略讨论时同步处理。

---

## 2. 各维度的判定标准 + 变体生成策略

通用约定：

- 每次**只施加 1 个维度、1 个算子**（单因子控制），便于归因 Query 挂在哪一维。
- 每个变体必须携带元数据：`{seed_id, dimension, operator, expected: BAD|GOOD, rationale, source_of_material}`。
- 真值标签由**算子的语义保证**，而不是让 Agent 事后主观判断（见第 4 节）。

### D1 入口泛化（Source）

**判定问题**：把种子的输入入口换成同类的其他入口，Query 还能命中吗？

**反泛化信号**（静态检查 Query 源码即可发现）：

- 硬编码了种子仓库的业务类名/包名/方法名/参数字符串。
- 只匹配单一库（如只认 `java.util.zip.ZipEntry`），不走继承树（`getASourceSupertype*`）或威胁模型。
- 不使用 `ActiveThreatModelSource` / 官方 `*Query.qll` 提供的入口。

**变体策略**

| 策略 | 评估内容 | 官方证据 |
| :-- | :-- | :-- |
| S1-1 同族库或框架入口变化 | 在同一威胁模型下，不同库或框架提供同一类输入时，查询能否识别该入口。 | [`java/xss` 的跨框架预期结果](../../reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/XSS.expected#L2) |
| S1-2 入口绑定方式变化 | 在同一框架内，同类输入绑定在不同程序位置时，查询能否识别该入口。注解用来识别绑定关系，参数、字段和返回值描述输入出现的位置。 | [JAX-RS 的构造器参数和字段测试](../../reference/codeql/java/ql/test/library-tests/frameworks/JaxWs/JaxRs2.java#L32) |

Agent 为 `variant_v1` 选择其中一项，依据是它与当前 seed 的入口语义是否匹配，以及是否有可核对的官方证据。每对只记录一个策略编号，并说明选择理由和证据来源。若两项都不适用，记录 D1 不适用。判定以目标位置为准，buggy 侧应命中，fix 侧应消警。

---

### D2 目标泛化（Sink）

**判定问题**：把种子的危险调用换成语义等价的其他 API / 重载 / 参数槽位，Query 还能命中吗？

**反泛化信号**：

- 手写 Sink 白名单（`FileOutputStream`、`Files.write`…）而非复用 `sinkNode(n, "<kind>")` / 官方 `*Sink` 抽象类。
- 参数位置用 `getAnArgument()` 一刀切，不区分危险槽位。
- 漏掉 `Argument[this]` 型 Sink（如 `file.delete()`、`file.renameTo()`）。

**变体策略**

| 策略 | 评估内容 | 预期结果 | 官方测试依据 |
| :-- | :-- | :-- | :-- |
| S2-1 等价 API 变化 | 同类危险操作由另一个库的 API 或同一 API 的不同重载实现时，查询能否继续识别该操作。 | 若漏洞成立条件保持，仍应报警。 | `java/path-injection` 同时覆盖 JDK `Files.copy` 和 Spring `FileCopyUtils.copy`，也覆盖多个 `FileReader` 重载。[跨库测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L100) · [Spring 测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L150) · [重载测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L90) · [预期结果](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L30) |
| S2-2 危险位置变化 | 固定 API 签名，考察查询能否识别同一调用中承担危险作用的不同位置，包括接收者和实参。 | 若输入影响的位置仍可触发目标漏洞，仍应报警。 | `java/path-injection` 分别检查 `File.renameTo(File)` 的接收者和显式参数，两者都有预期告警。[测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java#L68) · [预期结果](../../reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.expected#L19) |
| S2-3 非危险位置对照 | 保留同一调用，考察查询能否识别输入只影响与当前漏洞无关的部分。参数下标相同的两个输入位置也可能承担不同作用。 | 输入无法影响目标危险行为时，该目标应保持静默。 | `java/ssrf` 的 Spring 测试中，同一个 `getForObject` 重载在第 36 行和第 38 行使用同一输入。影响主机的第 36 行有预期告警，仅影响路径的第 38 行无告警。[测试](../../reference/codeql/java/ql/test/query-tests/security/CWE-918/SpringSSRF.java#L35) · [预期结果](../../reference/codeql/java/ql/test/query-tests/security/CWE-918/RequestForgery.expected#L258) |

S2-1 和 S2-2 是覆盖率对照。Agent 根据当前 seed 的目标操作和可核对的官方证据选一项。S2-3 是可选的负例对照，用于检查查询能否区分输入在调用中的实际作用。若一个负例同时用于 D6 诊断，只计一次结果。

---

### D3 传播泛化（Propagation）

**判定问题**：在 Source 与 Sink 之间插入多跳/封装，Query 还能追踪吗？

**反泛化信号**：

- `isAdditionalFlowStep` 里手写 JDK 基础类（`File` / `Path` / `String`）的传播步，却不依赖官方 `summaryModel`（容易重复或破坏官方的条件传播，如 `FileConstructorChildArgumentStep`）。
- 只用单函数内 AST 匹配，不用数据流。

**变体策略**：

| 策略                  | 做法                                                                                       |            真值            |
| :-------------------- | :----------------------------------------------------------------------------------------- | :-------------------------: |
| S3-1 字符串载体       | `+` ↔ `StringBuilder.append` ↔ `String.format` ↔ 文本块/模板                      |             BAD             |
| S3-2 容器载体         | `String` ↔ `String[]` ↔ `List<String>` ↔ `Map` 值（先写入再取出）               |             BAD             |
| S3-3 类型转换链       | `String → Path → File → URI` 等，按 `summaryModel` 拼 1~3 跳                        |             BAD             |
| S3-4 方法封装         | 把中间步骤抽成 helper 方法（单层 → 多层、静态 ↔ 实例、接口多态）                         |             BAD             |
| S3-5 对象/字段中转    | 先存入对象字段或 DTO，再读出使用（注意不超过 `accessPathLimit=5`）                       |             BAD             |
| S3-6 间接化变量       | 常量拆分重赋值（`feature = ""; feature = "..."`）、工厂方法返回、`ThreadLocal`         |             BAD             |
| S3-7 断流对照（可选） | 插入反射/动态代理/异步事件/DB 往返，作为"引擎本就无法跟踪"的已知边界，**不计入扣分** | BAD（标注 `known_limit`） |

**`.model.yml` 素材**：`summaryModel`（按 `input → output` 连成合法转换链，保证"真的传污点"，避免 Agent 写断）。

---

### D4 结构泛化（Control-flow / Structure）

**判定问题**：逻辑等价、只改写控制流/作用域/方法边界后，判定结果是否保持不变？

**反泛化信号**：

- 对校验只匹配固定语法形态（只认 `if (!x.contains(".."))` 而不认 `&&` 组合、提前 `throw`、`return`、抽出的 `validate()`）。
- 依赖语句书写顺序而非控制流支配关系（`Guard.controls` / `dominates`）。

**变体策略**：

| 策略              | 做法                                                                    |         真值         |
| :---------------- | :---------------------------------------------------------------------- | :------------------: |
| S4-1 守卫形态互换 | `if (ok) { use }` ↔ `if (!ok) throw/return; use` ↔ 三元表达式     |     与原真值相同     |
| S4-2 逻辑结构改写 | `A && B` ↔ `!(!A \|\| !B)`；条件顺序调换（`A && B` ↔ `B && A`） |     与原真值相同     |
| S4-3 校验方法抽离 | 校验抽成同类私有方法 / 工具类静态方法（失败即抛异常）                   |     与原真值相同     |
| S4-4 作用域改写   | 同步方法级 ↔ 同步块级；局部变量提升为字段（需保持语义）                |     与原真值相同     |
| S4-5 分支覆盖对照 | 同一 `if` 同时检查 then 块与 else 块（防止"见到校验就整个方法消警"）  | then=GOOD / else=BAD |

**素材**：官方 `library-tests/pathsanitizer/Test.java` 的现成模式；无需 `.model.yml`。

---

### D5 边界辨别（Defense Completeness / Polarity）

**判定问题**：面对"残缺修复 / 反向配置 / 顺序错位"，Query 是否仍然报警？面对"完整修复"是否消警？

**反泛化信号**：

- 见到任一 Sanitizer 关键词就整体消警（只要出现 `startsWith` 就算安全）。
- 对配置类漏洞只检查"是否调用了某个安全开关"，不检查布尔值或开关是否成套。
- 对拼接类修复不区分"用户输入位置"（前缀 / 后缀）。

**变体策略**（均以一个"完整修复"为锚点，向外做小幅退化）：

| 策略               | 做法                                                                                                       |           真值           |
| :----------------- | :--------------------------------------------------------------------------------------------------------- | :-----------------------: |
| S5-1 缺项残缺      | 多条件修复拿掉一条（只 `startsWith` 无 `normalize`/`..` 检查；XXE 只关一个 entity）                  |            BAD            |
| S5-2 参数微调      | 修复里的关键参数偏移（`regionMatches(0,…)` → `(1,…)`；`matches("/safe/.*")` → `".*/safe/.*"`） |            BAD            |
| S5-3 极性翻转      | 配置布尔 `true ↔ false`；`equals` 分支的 else 块                                                      |            BAD            |
| S5-4 位置/顺序互换 | `"https://ex.com/" + x` ↔ `x + "https://ex.com/"`；先校验后解码 ↔ 先解码后校验                       |   前者 GOOD / 后者 BAD   |
| S5-5 半吊子修复    | `getCanonicalPath().startsWith(dir)` 不拼 `File.separator`（官方将其拆成 CWE-023）                     | BAD（对应 CWE-023 Query） |
| S5-6 完整修复锚点  | 官方认定的完整修复写法（`normalize + startsWith`、`File.getName()` 等）                                |           GOOD           |

**素材**：`PathSanitizer.qll` / `Sanitizers.qll` 的 Guard 组合；官方测试里已有的 GOOD / BAD 配对；`ModelValidation` 无关。

---

### D6 抗干扰（Hard Negative）

**判定问题**：保留触发关键词/API，但破坏漏洞成立的必要条件，Query 是否仍保持沉默？

**反泛化信号**：

- 匹配规则只看 API 名（"调用了 `Files.*` 就报"）。
- 不区分常量 / 变量，不区分对象是否逃逸，不区分是否经过 shell。

**变体策略**：

| 策略               | 做法                                                                                        |             真值             |
| :----------------- | :------------------------------------------------------------------------------------------ | :---------------------------: |
| S6-1 中性 API 替换 | 把 Sink 换成同类里的"只读/元数据"方法（`Files.size`、`isRegularFile`）                  |             GOOD             |
| S6-2 常量替换      | 把污点参数换成编译期常量或白名单枚举值                                                      |             GOOD             |
| S6-3 类型消毒      | 污点先转 `int` / `UUID` / `enum` / `boolean` 再使用（`SimpleTypeSanitizer` 语义） |             GOOD             |
| S6-4 对象未逃逸    | 竞态/状态类漏洞中，对象为局部新建、不逃逸                                                   |             GOOD             |
| S6-5 语义隔离      | 命令注入中直传可执行程序参数数组（不经 shell 解释器）                                       |             GOOD             |
| S6-6 测试代码      | 把代码放进测试类（`NonSecurityTestClass`，污点默认被排除）                                | GOOD（标注 `context=test`） |

**`.model.yml` 素材**：`neutralModel`（`kind = sink`）——官方明确"不是 sink"的 API，与真 Sink 同类同形，是最高质量的干扰项。

---

### D7（可选）环境泛化

| 策略                     | 做法                                                             |     真值     |
| :----------------------- | :--------------------------------------------------------------- | :----------: |
| S7-1 Kotlin 版本         | 把核心片段改写成 Kotlin（扩展函数、默认参数）                    | 与原真值相同 |
| S7-2 构建/依赖版本       | 同一库的新旧版本 API（如 Apache HttpClient 4 vs 5）              |     BAD     |
| S7-3 生成代码/第三方代码 | 代码置于 `generated` / vendored 目录，观察排除策略是否符合预期 |  视产品策略  |

---

## 3. 评分表（Query 泛化性画像）

对一个候选 Query，在每个维度的变体集合上统计，得到一张 6~7 行的画像表：

| 维度      | 变体数 |  期望 BAD 命中率  |   期望 GOOD 消警率   | 备注                         |
| :-------- | :----: | :----------------: | :-------------------: | :--------------------------- |
| D1 入口   |        |       Recall       |          –          | 低 → 入口过拟合             |
| D2 目标   |        |       Recall       |   正确静默率（S2-3）   | 低 → Sink 手写过窄/槽位错误 |
| D3 传播   |        |       Recall       |          –          | 低 → 传播断流               |
| D4 结构   |        |       Recall       |       Precision       | 低 → 只认固定语法           |
| D5 边界   |        | Recall（残缺修复） | Precision（完整修复） | 低 → Sanitizer 过粗或过细   |
| D6 抗干扰 |        |         –         |       Precision       | 低 → 名称匹配/过度宽泛      |
| D7 环境   |        |       Recall       |       Precision       | 视情况                       |

结论读法：

- **A 组（D1–D4）低、B 组高** → 过拟合 / 过窄；优先复用官方底座（`TaintedPathSink`、`sinkNode`、`ActiveThreatModelSource`）。
- **A 组高、B 组低** → 过泛 / 误报多；检查 Sanitizer、`neutralModel` 干扰项、无条件传播步。
- 种子 CVE 的 Buggy 版本必须始终命中、Fixed 版本必须消警（硬性门禁，不进入评分）。

---

## 4. 变体生成流程（给 Agent 编排用）

```text
种子（Buggy + Fixed 代码，及 CVE 元数据）
   │
   ├─ 步骤 1：解析种子的"语义角色"
   │         输入入口 / 危险调用 / 传播载体 / 防御形态 / 控制结构
   │
   ├─ 步骤 2：按维度选算子（单因子）
   │         (维度, 算子, 素材来源, 期望真值)
   │
   ├─ 步骤 3：素材抽取（确定性，不靠 LLM 记忆）
   │         D1: sourceModel；D2: sinkModel；D3: summaryModel；D6: neutralModel
   │
   ├─ 步骤 4：Agent 仅负责"把素材安全地嵌入种子"
   │
   ├─ 步骤 5：自动校验
   │         ① 编译通过 ② 官方基线 Query / 种子 Query 上的真值冒烟
   │         ③ 对 BAD 变体：官方底座能报则确认真值；不能报则标 known_limit，需人工复核
   │
   └─ 步骤 6：跑待评 Query，汇总第 3 节画像
```

### 真值保真的三条规则

1. **A 组算子不得改变语义**：Agent 只改写形式（换 API、加封装、改控制流形态），不得引入或删除校验。
2. **B 组算子必须显式声明真值依据**：例如"缺少 `..` 检查 → BAD，依据官方 `pathsanitizer` 用例 `allowListGuard` 第一组"。
3. **不得用待评 Query 自己的输出来定真值**；真值只来自算子语义、官方测试结论或官方基线 Query 的复核。

### 素材抽样约束

- **同分布覆盖**：D2 按 `package` 分层抽样，避免总是 `java.io` / `java.nio`。
- **可编译优先**：目标仓库内原地插桩时，只抽 JDK 标准库 + 该仓库已有依赖；独立合成项目时才开放第三方库（预置 Servlet、Spring、Commons IO、Commons Compress、Guava、zip4j 等）。
- **GOOD 与 BAD 配平**：每个 A 组 BAD 变体至少配 1 个 D5/D6 的 GOOD 对照，避免评测偏向"越宽越好"。

---

## 5. `.model.yml` → 维度 速查

| `.model.yml` 区块                                             | 关键列                                           | 对应维度 | 用法                                                                      |
| :-------------------------------------------------------------- | :----------------------------------------------- | :------: | :------------------------------------------------------------------------ |
| `sourceModel`                                                 | `kind`、`output`、`ext`                    |    D1    | 抽不同入口形态（返回值 / 参数 / 注解）                                    |
| `sinkModel`                                                   | `kind`、`input`、`signature`、`subtypes` |    D2    | 遍历库、重载、危险槽位；非危险槽位作 GOOD 对照                            |
| `summaryModel`                                                | `input`、`output`、`kind`（taint / value） |    D3    | 拼接合法的多跳转换链                                                      |
| `neutralModel`（`kind=sink`）                               | 无 input/output                                  |    D6    | 生成"形似而安全"的干扰项                                                  |
| `provenance`（`manual` / `ai-manual` / `df-generated`） | –                                               |   全部   | 抽样时优先 `manual` / `hq-manual`（可信度高），`*-generated` 需谨慎 |

> 注意：MaD 本身不校验"语义是否真实"，抽样出的素材只保证**签名合法**；真值仍需由第 4 节的三条规则保证。

---

## 6. 官方测试用例对照索引（便于 Agent 学习 / 引用）

| 维度 | 官方文件                                                                                                                                              |
| :--- | :---------------------------------------------------------------------------------------------------------------------------------------------------- |
| D1   | `CWE-079/semmle/tests/{XSS,SpringXSS,JaxXSS,JsfXSS,WebsocketXss}.java`；`CWE-022/semmle/tests/{TaintedPath,Test,ZipTest}.java`                    |
| D2   | `CWE-022/semmle/tests/Test.java`（槽位/重载矩阵）；`CWE-918/*SSRF.java`（按客户端库拆分）；`CWE-611/*Tests.java`（按解析器拆分）                |
| D3   | `CWE-078/Test.java`；`CWE-023/semmle/tests/PartialPathTraversalTest.java`；`CWE-611/DocumentBuilderTests.java`                                  |
| D4   | `library-tests/pathsanitizer/Test.java`；`CWE-022/semmle/tests/ZipTest.java`（m4 校验抽离）；`CWE-367/semmle/tests/Test.java`                   |
| D5   | `CWE-611/DocumentBuilderTests.java`；`CWE-918/SanitizationTests.java`；`library-tests/pathsanitizer/Test.java`                                  |
| D6   | `CWE-023/semmle/tests/PartialPathTraversalTest.java`（foo2）；`CWE-367/semmle/tests/Test.java`（good3）；`CWE-078/Test.java`（nonShellCommand） |
| D7   | `library-tests/pathsanitizer/TestKt.kt`                                                                                                             |

（以上路径均相对于 `codeql/java/ql/test/query-tests/security/`，pathsanitizer 相对于 `codeql/java/ql/test/library-tests/`。）

---

## 7. 对 CVE-2022-25842（ZipSlip）的落地示例

种子：`one-java-agent` 的解压逻辑（`ZipEntry.getName()` → `new File(dir, name)` → 文件写入）。

| 维度 | 示例变体                                                                                                                                                       |  真值  |
| :--- | :------------------------------------------------------------------------------------------------------------------------------------------------------------- | :----: |
| D1   | `TarArchiveEntry.getName()` / zip4j `FileHeader.getFileName()` / Ant `ZipEntry`                                                                          |  BAD  |
| D2   | 写入改为 `Files.newOutputStream` / `FileChannel.open` / `FileUtils.copyInputStreamToFile` / `File.renameTo`                                            |  BAD  |
| D3   | `getName()` 先经 `Paths.get(...).resolve(...)`、`StringBuilder`、helper 方法再进 `new File`                                                            |  BAD  |
| D4   | `if (!canonical.startsWith(dir)) throw` ↔ 抽成 `validate()` ↔ `if (ok) { write }`                                                                      |  GOOD  |
| D5   | 只 `startsWith` 无 `normalize`（BAD）；`startsWith(dir)` 缺 `File.separator`（BAD，CWE-023 范畴）；`normalize + startsWith(dir + separator)`（GOOD） | 如标注 |
| D6   | 把写入换成 `Files.size` / `isRegularFile`；用常量文件名；只用 `File.getName()` 取末段                                                                    |  GOOD  |
| D7   | Kotlin 版解压循环                                                                                                                                              |  BAD  |

---

## 8. 使用建议

1. 先对待评 Query 做**静态反过拟合检查**（各维度"反泛化信号"）。
2. 再按本表生成变体并跑**画像表**，定位弱维度。
3. 针对弱维度回到 Query：
   - D1/D2 弱 → 复用官方 `sinkNode` / `ActiveThreatModelSource` / 抽象类，只用 `or` 补增量（注意 `or` 为并集、`and` 为过滤）；
   - D3 弱 → 先用探针确认是哪一步断流，再用外置 `.model.yml` 的 `summaryModel` 补，不手写 JDK 基础传播步；
   - D4/D5 弱 → 复用 `PathInjectionSanitizer` / `BarrierGuard`，必要时 `ConfigSig` 委托包装做精确豁免；
   - D6 弱 → 去掉按名称的宽泛匹配，检查 `neutralModel` 与类型净化。
4. 每次修改后重跑：**种子 Buggy 命中 + Fixed 消警 + 官方对应 CWE 测试集零回归**。
