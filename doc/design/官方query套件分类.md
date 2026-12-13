### 二、CodeQL 2.23.3 官方 `Security/CWE/`（全部 121 条 Query）的范式分类

我把本地 [reference/codeql/java/ql/src/Security/CWE](file:///root/code_check/reference/codeql/java/ql/src/Security/CWE) 的全部 **121 条** `.ql` 连同其递归 `import` 的 `*Query.qll` 做了全量静态解析（`@kind` 分布为 `path-problem: 69`、`problem: 51`、`table: 1`），按实际底层分析范式可精细划分为 **5 大类**：

| 范式大类 | 细分子类 | 数量（占比） | 核心技术特征 | 典型官方 Query |
|---|---|---:|---|---|
| **1. 全局污点追踪类**<br>*(重点关注)* | `1a. 标准全局污点`<br>`1b. 带 FlowState 全局污点` | **69** (57.0%)<br>**3** (2.5%) | `TaintTracking::Global` / `GlobalWithState`；最典型地走通 6 层架构（其中 **39 条**用 MaD `sinkNode(...)`，**44 条**用 `ThreatModel`/`RemoteFlowSource`） | `TaintedPath`、`ZipSlip`、`ExecTainted`、`SensitiveInfoLog`、`SqlInjection`、`RequestForgery`、`ArbitraryApkInstallation` (FlowState) |
| **2. 全局值数据流类** | `2a. 标准全局值流`<br>`2b. 带 FlowState 全局值流` | **14** (11.6%)<br>**1** (0.8%) | `DataFlow::Global` / `GlobalWithState`；只追踪精确对象/常量/极值传递（不做字符串拼接污点扩散），常用于加密配置、证书校验、数组越界、算术极值 | `InsecureTrustManager`、`UnsafeHostnameVerification`、`ArithmeticWithExtremeValues`、`InsufficientKeySize` (FlowState) |
| **3. 局部数据流 + 守卫类** | `3a. 过程内流 + Guard/CFG` | **4** (3.3%) | `DataFlow::localFlow` / `TaintTracking::localTaint` + 条件分支/守卫校验（`Guards`），不走全局图 | `PartialPathTraversal`、`NettyResponseSplitting`、`AndroidInsecureKeys`、`AndroidInsecureLocalAuthentication` |
| **4. 纯 AST / 类型 / 算法类** | `4a. AST / 类型 / API 误用`<br>`4b. 正则复杂度分析 (ReDoS)` | **24** (19.8%)<br>**2** (1.7%) | 直接基于 AST 语法树、类型系统、方法签名或正则自动机检测，不依赖全局数据流或 `.model.yml`（`Likely Bugs/Arithmetic/InformationLoss.ql` 也属此类） | `ExecRelative`、`ComparisonWithWiderType`、`AndroidWebViewAddJavascriptInterface`、`MavenPomDependsOnBintray`、`ReDoS` |
| **5. 配置文件静态解析类** | `5. XML / Manifest / Properties` | **4** (3.3%) | 解析 `XmlFile`、`AndroidManifestXmlFile`、Spring/Properties 配置文件，不涉及 Java 代码数据流 | `SpringBootActuatorsConfig`、`DebuggableAttributeEnabled`、`ContentProviderIncompletePermissions`、`ImplicitlyExportedAndroidComponent` |

- **值得注意的一个关键数字**：如果合并第 1 类与第 2 类，**全局跨过程数据流/污点类合计占 87 / 121（71.9%）**（高于按 `@kind path-problem` 统计的 69 条，因为有约 18 条 `@kind problem`/`table` 查询内部同样调用了 `TaintTracking::Global` 或 `DataFlow::Global`）。因此优先攻克污点/数据流这一主范式，能够直接覆盖官方 Java 安全规则库 **超过 70%** 的问题形态。

---

