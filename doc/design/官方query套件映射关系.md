> **本地代码路径映射**：文中相对路径均对应本机 CodeQL 2.23.3 源码仓 `/root/code_check/reference/codeql/`（运行期已安装 QLPack 位于 `/opt/codeql-bundle-2.23.3/qlpacks/codeql/`，其中 `java/ql/src/` ↔ `java-queries/1.8.2/`，`java/ql/lib/` ↔ `java-all/7.7.2/`，`shared/threat-models/` ↔ `threat-models/1.0.33/`）。

可以把 CodeQL 2.23.3 官方 Java 安全套件（`reference/codeql/java/ql/src/Security/CWE/` 共 **121 条**查询）从 `.ql` 到 `.model.yml` 的完整映射依赖关系，总结成下面这张 **6 层依赖架构图** 和 **4 种连接机制**。

---

### 一、全景映射依赖图（6 层链路）

```text
[Layer 0: 套件筛选层]   java/ql/src/codeql-suites/*.qls + misc/suite-helpers/*-selectors.yml
       │  (按 .ql 顶部元数据 @tags / @precision / @kind 自动筛选)
       ▼
[Layer 1: 入口查询层]   java/ql/src/Security/CWE/CWE-XXX/*.ql        (121 条，通常 ~20 行薄壳)
       │  ① 显式 import: semmle.code.java.security.<Vuln>Query
       │  ② 显式 import: <Vuln>Flow::PathGraph
       ▼
[Layer 2: 流配置层]     java/ql/lib/semmle/code/java/security/*Query.qll  (89 条查询走此模式)
       │  定义 module <Vuln>Config implements DataFlow::ConfigSig
       │  实例化 module <Vuln>Flow = TaintTracking::Global<Config>
       ├────────────────────────┬─────────────────────────┬──────────────────────────┐
       │ (Source)               │ (Sink)                  │ (Barrier)                │ (Propagation 引擎)
       ▼                        ▼                         ▼                          ▼
[Layer 3: 专项语义库层]
  FlowSources.qll         *Query.qll / <Vuln>.qll   *Sanitizer.qll            TaintTracking.qll
  ActiveThreatModelSource sinkNode(this, "<kind>")  Sanitizers.qll            TaintTrackingUtil.qll
       │                        │                   (abstract class 并集)      FlowSummaryImpl.qll
       │ currentThreatModel(k)  │                                                    │
       │ sourceNode(this, k)    │                                                    │
       ▼                        ▼                                                    ▼
[Layer 4: 外部流桥接层] ExternalFlow.qll  +  shared/threat-models/.../ThreatModels.qll
       │  将字符串 kind ("remote" / "path-injection" / "taint")
       │  通过 interpretElement(...) 绑定到目标项目 DB 中的真实 Java 类/方法/调用点
       │  底层读取 ExternalFlowExtensions.qll 声明的 4 个空壳可扩展谓词：
       │    sourceModel / sinkModel / summaryModel / neutralModel
       ▲
       │ (反向数据注入：addsTo -> pack: codeql/java-all, extensible: ...)
[Layer 5: 包注册层]     java/ql/lib/qlpack.yml (dataExtensions: ext/**/*.model.yml)
                        shared/threat-models/qlpack.yml
       ▲
       │ (声明加载路径)
[Layer 6: 领域知识层]   java/ql/lib/ext/**/*.model.yml              (550 个文件，上万条 API 模型)
                        shared/threat-models/ext/*.model.yml        (威胁模型默认开关与分组)
```

---

### 二、最关键的 4 种“跨层映射关系”（看懂为什么不能只靠单一 `import` 追踪）

从 `.ql` 走到 `.model.yml`，**并不是一路靠 `import` 直线相连**，中间经历了 **4 种不同性质的依赖机制**：

| 连接方式                           | 发生在哪几层之间           | 具体表现（以 CWE-022 为例）                                  | 关键特征                                                     |
| :--------------------------------- | :------------------------- | :----------------------------------------------------------- | :----------------------------------------------------------- |
| **1. 正向 `import` 静态引用**      | Layer 1 → 2 → 3 → 4        | [TaintedPath.ql](file:///root/code_check/reference/codeql/java/ql/src/Security/CWE/CWE-022/TaintedPath.ql) → [TaintedPathQuery.qll](file:///root/code_check/reference/codeql/java/ql/lib/semmle/code/java/security/TaintedPathQuery.qll) → [PathSanitizer.qll](file:///root/code_check/reference/codeql/java/ql/lib/semmle/code/java/security/PathSanitizer.qll) / [ExternalFlow.qll](file:///root/code_check/reference/codeql/java/ql/lib/semmle/code/java/dataflow/ExternalFlow.qll) | 显式代码引用，顺着 `import` 语句即可静态展开。               |
| **2. 反向 `extends` 集合并集**     | Layer 3 内部 & Layer 2 ↔ 3 | `PathInjectionSanitizer`、`TaintedPathSink`、`RemoteFlowSource`、`AdditionalTaintStep` 都是抽象父类；各具体子类反向 `extends` 往父集合里灌节点 | **反向依赖**：看父类看不到子类，必须搜所有可见的 `extends <父类>`（例如 `FileConstructorChildArgumentStep extends AdditionalTaintStep`）。 |
| **3. 字符串 `kind` 隔空路由**      | Layer 2/3 ↔ Layer 6        | `.qll` 里**从不 `import` 任何 `.model.yml`**，完全靠字符串键对齐：<br>• Sink：`sinkNode(this, "path-injection")` ↔ `sinkModel` 第 8 列 `"path-injection"`<br>• Source：`currentThreatModel("remote")` → `sourceNode(this, "remote")` ↔ `sourceModel` 第 8 列 `"remote"`<br>• Summary：`TaintTracking` 自动加载全部 `summaryModel`（`"taint"`/`"value"`） | **松耦合键匹配**：全 Java 安全库共有 **32 种 `sinkNode` 的 `kind` 字符串**（如 `"path-injection"`、`"sql-injection"`、`"command-injection"`、`"request-forgery"` 等）。 |
| **4. `qlpack.yml` 声明式反向注入** | Layer 5/6 → Layer 4        | [java/ql/lib/qlpack.yml](file:///root/code_check/reference/codeql/java/ql/lib/qlpack.yml#L21-L24) 用 `dataExtensions` 注册全部 `.model.yml`；每个 YAML 通过 `addsTo: { pack: codeql/java-all, extensible: ... }` 反向写入 [ExternalFlowExtensions.qll](file:///root/code_check/reference/codeql/java/ql/lib/semmle/code/java/dataflow/internal/ExternalFlowExtensions.qll#L10-L36) 的谓词表 | **运行/编译期统一装表**，再由关系引擎按 `kind` 过滤并与目标项目 DB 中的真实 `Member` 做哈希 Join，实现按需生效。 |

---

### 三、放眼整个官方 Java CWE 套件（121 条查询的两大范式）

统计本地 2.23.3 的全部 121 条 `Security/CWE/**/*.ql`，这套架构覆盖了两大类查询：

1. **污点/数据流类（`@kind path-problem`，69 条）**
   - 完整走通 **Layer 1 → Layer 6 全链路**（如 CWE-022 路径注入、CWE-089 SQL 注入、CWE-078 命令注入、CWE-079 XSS、CWE-918 SSRF、CWE-502 反序列化、CWE-611 XXE 等）。
   - 核心特征：`*.ql` 薄壳 → `*Query.qll`（`DataFlow::ConfigSig` + `TaintTracking::Global`）→ `FlowSources` + `*Sanitizer` + `sinkNode(this, "<kind>")` → `.model.yml`。
2. **结构/配置/局部模式类（`@kind problem`，51 条）**
   - 主要停留在 **Layer 1 → Layer 3**，通过 AST 模式、控制流（CFG）、局部数据流（`DataFlow::localFlow`）或 XML 配置文件解析来检测不安全用法（例如弱加密算法、禁用证书校验、或前面看过的 CWE-023 [PartialPathTraversal.qll](file:///root/code_check/reference/codeql/java/ql/lib/semmle/code/java/security/PartialPathTraversal.qll)），通常不依赖或仅少量依赖 `.model.yml`。

---

### 四、落到工程/索引设计上的直接启示

如果你们要为 Agent 重构本地 CodeQL 知识索引，照着上面的 4 种连接方式，只需要建 **3 张确定性映射表** 就能把整套官方体系 100% 串起来：

1. **表 1（CWE → `.ql` → `import` 依赖闭包）**：解决“连接 1”，按 CWE 标签直接拉出完整的 `.ql` + `*Query.qll` + `*Sanitizer.qll`。
2. **表 2（`abstract class` → 子类列表 & `.qll` → `kind` 字符串键）**：解决“连接 2 & 3”，记录每个 CWE 依赖哪些抽象扩展点（及其实现子类）和哪些 `sinkNode`/`sourceNode` 的 `kind`。
3. **表 3（`.model.yml` 结构化 SQLite 表）**：解决“连接 3 & 4”，把 550 个 YAML 解析成 `(extensible, kind, package, type, subtypes, name, signature, ext, input, output, provenance, comment)`，按 `kind` 或按 `(package, type, name)` 精确查表。