# 第一阶段落地方案：面向变体分析泛化标准的独立变体生成模块与三层验证器

## 一、核心主线：从官方 CodeQL 泛化规范到定制化变体检验

现有从 CVE 合成查询的方法仅以“区分单个 `(buggy, fixed)` 提交对”作为终止条件，导致合成的查询虽然能通过原提交测试，却无法支撑真实的**漏洞变体分析**（遇到代码改名、跨函数封装、子类多态或旁路伪守卫即漏报，遇到同函数无关联调用或内联等价修复即误报）。

通过对容器内官方 Java/C++ 安全规则库（共 389 个 `.ql` / `.qll` 文件）的系统归纳，我们将“具备变体分析能力的查询”形式化为 **4 个正交泛化维度**，并在独立模块 `src/autoql/variant_gen/` 中设计**一一对应的正反向原子变体生成策略**（采用**路线 A**：确定性静态提取特征与空壳桩 + 受控 LLM 生成原子变体函数 + `javac`/`gcc` 编译与 CodeQL 结构保真门禁硬校验），由验证器对候选查询执行确定性体检与反例精化：

| 泛化维度（提炼自官方 CodeQL 规则）                                                                       | 现有单点合成查询的典型失效模式                                                                   | 定制化原子变体函数（同一 `VariantCases` 文件内）                                                                                                                                                                                                                          | 期望结果与唯一诊断结论                                                                                                                                                                                                              |
| :------------------------------------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **基准保真锚点**                                                                                   | —                                                                                               | • `seed_buggy`（最小原漏洞复现）• `seed_fixed`（最小原修复复现）                                                                                                                                                                                                      | • `seed_buggy` 须报警，`seed_fixed` 须静默（校验最小切片与原库行为一致）                                                                                                                                                       |
| **维度 1：上下文与表层语法无关性**不依赖外层包/类/方法/变量名及紧邻语法嵌套                        | 硬编码文件名、包名、业务方法名，或写死僵化的局部 AST 父子层级                                    | • **`tp_1_context_refactor`**（中立包名/类名 + 全量标识符改名 + 局部表达式语法解耦，保持单函数）                                                                                                                                                                   | • 须报警；若 `seed_buggy` 过而 `tp_1` 挂 $\Rightarrow$ **上下文名称或局部语法过拟合**                                                                                                                                  |
| **维度 2：依赖真实性与跨过程弹性**支持跨过程传递，同时严守源与汇存在真实数据/对象连接              | ① 仅限同函数匹配（漏跨过程变体）② 强拼伪流边或把常量当污点（乱报）                             | • **`tp_2_interproc_flow`**（源/状态与汇拆分为跨函数调用）• **`fp_1a_const_input`**（纯安全常量直接入汇）• **`fp_1b_disconnected_flow`**（源调用丢弃结果 + 无关联常量入汇）                                                                      | • `tp_2` 须报警；挂 $\Rightarrow$ **缺跨过程传播**• `fp_1a` 须静默；误报 $\Rightarrow$ **Source 过宽（误报常量）**• `fp_1b` 须静默；误报 $\Rightarrow$ **无真实连接的伪流边**                      |
| **维度 3：类型层次与多态抽象性**锚定在基类/接口层次（`getASourceSupertype*()` / `overrides`）  | 仅精确匹配单一具体类名，漏掉子类或接口实现类实例                                                 | • **`tp_3_subtype_polymorphism`**（定义继承/实现核心非 `final` 基类或接口的子类触发相同路径）                                                                                                                                                                    | • 须报警；若 `tp_1` 过而 `tp_3` 挂 $\Rightarrow$ **绑死具体类型，漏建模父类/接口继承层次**                                                                                                                             |
| **维度 4：安全消解机制行为完备性**安全操作须绑定受保护对象且在控制流上先于危险点；兼容等价修复写法 | ① 方法级粗粒度 `exists` 免检（被伪修复绕过）② 依赖补丁私有函数名或死绑单一 `if-throw` 极性 | • **`tp_4a_wrong_target_or_branch_guard`**（对无关对象或未支配旁路分支做校验）• **`tp_4b_post_sink_guard`**（对同一对象在危险操作**之后**做校验）• **`tn_1_equivalent_clean_fix`**（内联/改名补丁私有助手函数 + 翻转 `if` 守卫分支极性） | • `tp_4a` 须报警；挂 $\Rightarrow$ **守卫未绑定受检对象**• `tp_4b` 须报警；挂 $\Rightarrow$ **守卫缺控制流先后约束**• `tn_1` 须静默；误报 $\Rightarrow$ **依赖补丁私有名或单一 `if-throw` 语法** |

---

## 二、系统目录结构与验证流水线

```text
/root/code_check/src/autoql/
├── runtime.py                         # [修改] 新增验证器与 variant_gen 配置；max_semantic_repairs=5 (联动总上限 9/56)
├── run_patch.py                       # [修改] Analysis 完成后调用 variant_gen 构建一次冻结 variant_db，传入 Query 阶段
├── variant_gen/                       # [新增独立顶层模块] 面向 4 大泛化规范的变体合成、保真门禁与逐例 Oracle
│   ├── __init__.py                    # 导出 VariantSuite, build_variant_suite, evaluate_query_on_variants
│   ├── __main__.py                    # 独立 CLI (python -m autoql.variant_gen --run-dir ...)，支持脱离主流程单测
│   ├── schemas.py                     # SeedSignature, ApplicableStrategies, FidelityVerdict, VariantOracleReport
│   ├── seed_features.py               # 从原库 buggy_db/fixed_db 提取精确类型签名、非 final 可继承目标与修复机制分类
│   ├── stub_builder.py                # 基于数据库类型元数据确定性生成原包名极简签名桩（0 业务逻辑污染）
│   ├── prompts.py                     # 4 大泛化策略变体生成提示词、编译修复与保真度不匹配重生成提示词
│   ├── fidelity.py                    # Seed <-> Variant 确定性 CodeQL 结构保真度门禁（0 LLM）
│   ├── builder.py                     # 桩生成 -> 变体合成 -> javac/gcc 编译 -> 保真门禁(<=3轮) -> 冻结与建库
│   ├── oracle.py                      # 基于函数/专属 helper 区间表的逐变体判定与真值表反例诊断生成
│   └── ql/
│       ├── java_seed_extract.ql       # 从原库 evidence 行区间提取调用签名、类型修饰符(isFinal/isInterface)与控制流
│       ├── java_fidelity.ql           # 在 variant_db 上核验各变体函数的核心调用、修复调用、行序与局部流连通性
│       └── java_spans.ql              # 提取 variant_db 中所有函数起止行号及 helper 调用归属
├── query_agent/
│   ├── state.py                       # [修改] 新增 first_target_verified_query 与 generalization_report
│   ├── evaluator.py                   # [修改] 修复补丁改函数签名映射；拆分 fixed 生产代码非目标告警
│   ├── generalization_verifier.py     # [新增] 串联 Layer 1 非语义静态门禁 + Layer 2 variant_gen Oracle + Layer 3 全库告警分级
│   ├── graph.py                       # [修改] 在 compile 与 verify 节点接入三层验证器，保存配对对照查询
│   └── prompt_renderer.py             # [修改] 渲染变体失败代码反例与非目标误报反例
└── eval_generalization.py             # [新增] 离线跨项目 / 项目内迁移矩阵评测脚本
```

```mermaid
flowchart TD
    SPEC["AnalysisAgent 产出 vuln_spec.json"] --> VG["独立模块 autoql/variant_gen (每个 CVE 执行 1 次)"]
    subgraph VG_PIPE["variant_gen 内部闭环 (路线 A：受控 LLM 生成 + 静态编译与保真门禁)"]
        SF["1. seed_features: 从原库 buggy_db/fixed_db 提取精确 API、可继承类型与修复分类"] --> SB["2. stub_builder: 按原包名确定性生成极简空壳签名桩"]
        SB --> LLM_GEN["3. LLM 按适用策略集生成 VariantCases.java (含锚点 + 4 组策略原子函数)"]
        LLM_GEN --> JC["4. 容器内 JDK javac 编译检查"]
        JC -- "编译报错" --> LLM_GEN
        JC -- "编译通过" --> VDB["5. 构建轻量 variant_db (~4s) + fidelity.py 结构保真门禁"]
        VDB -- "保真度 MISMATCH (<=3 次重生成)" --> LLM_GEN
        VDB -- "保真通过" --> FRZ["6. chmod 444 冻结源码 + 提取 java_spans.ql 区间归属表"]
    end
    FRZ --> QA["QueryAgent 生成候选 query.ql (不可见变体源码，闭卷合成)"]
    QA --> L1["Layer 1: 极简非语义静态门禁 (<10ms, 禁文件名/行号/CVE/count=1)"]
    L1 -- "违例" --> SR["semantic_repair (共用 max_semantic_repairs=5)"]
    L1 -- "通过" --> REPO["原库 buggy/fixed 目标差分评估 (首次通过备份 target_only_verified.ql)"]
    REPO -- "目标未命中或未消除" --> SR
    REPO -- "目标差分通过" --> L2["Layer 2: variant_gen.oracle 在 variant_db 上逐个原子变体核验"]
    L2 -- "任一启用变体未达预期 (附具体失败函数源码 + 真值表病因)" --> SR
    L2 -- "全部启用变体通过" --> L3["Layer 3: fixed 生产代码非目标告警分级 (<=10 放行, 11-50 抽检, >50 拦截)"]
    L3 -- "告警爆炸 或 抽检半数以上确认为明显误报" --> SR
    L3 -- "通过" --> DONE["输出 final.ql + potential_variants.json"]
```

---

## 三、独立模块 `src/autoql/variant_gen/` 各策略具体实现方案

### 3.1 前置基础：原库特征精确提取（`seed_features.py`）与确定性桩生成（`stub_builder.py`）

借鉴 `QLM` 中“LLM 只写测试逻辑，程序保障编译与类型一致性”的思想，充分利用 `autoql` 已有的真实 `buggy_db` 与 `fixed_db`，从根源上消除第三方依赖缺失和桩类写错包名的问题：

1. **运行 `ql/java_seed_extract.ql` 提取客观种子签名（`seed_signature.json`，0 LLM）**：
   针对 `spec['evidence']` 中的 `buggy` 行区间和 `fix` 行区间，直接从原库 CodeQL 数据库提取：

   * **调用签名集合** $C_{\text{buggy}}$ 与 $C_{\text{fix}}$（自动剔除 `Logger` / `System.out` 等日志调用）：每项包含 `(package, type_name, supertypes, callable_name, param_types, return_type, is_static, is_constructor)`；由此计算核心保留调用 $A_{\text{core}} = C_{\text{buggy}}$、修复新增调用 $\Delta_{\text{added}} = C_{\text{fix}} \setminus C_{\text{buggy}}$、修复移除调用 $\Delta_{\text{removed}} = C_{\text{buggy}} \setminus C_{\text{fix}}$。
   * **引用类型元数据表** `referenced_types`：提取证据区间内所有非基本类型的 `(package, type_name, kind, is_final, is_abstract, super_class, interfaces, accessed_methods, accessed_fields)`。
   * **策略适用性自动判定标志** `ApplicableStrategies`：
     * `enable_fp_const_input: bool`：检查 `buggy` 证据中危险调用的实参是否含非常量表达式（如参数、字段、方法返回值）。若原漏洞本身就是“硬编码常量即漏洞”（如 `Cipher.getInstance("DES")` 弱加密算法、`CWE-327`/`CWE-798`），自动设为 `False`，避免误把常量当作安全负例。
     * `subtypable_types: list`：从 $A_{\text{core}}$ 涉及的核心类型中筛选 `not is_final and not is_primitive` 且对应核心方法 `not is_static` 的类型列表。非空时 `enable_tp_subtype = True`，否则自动设为 `False`（避免继承 `final class String` 引发编译错误）。
     * `fix_mode: Literal['guard_or_config', 'statement_annotation', 'replace_or_remove']`：
       * 若 $\Delta_{\text{added}} \neq \emptyset$ 或 `fix` 新增了 `if` / `synchronized` / `try` 控制块 $\rightarrow$ `'guard_or_config'`（完整启用 `tp_4a`、`tp_4b`、`tn_1`）；
       * 若 `fix` 仅在方法声明头新增了注解（如 `@PreAuthorize`）$\rightarrow$ `'statement_annotation'`（启用 `tp_4a` 将注解标在旁路无关方法上，跳过无语句顺序意义的 `tp_4b`，启用 `tn_1`）；
       * 若 `fix` 纯粹删除或替换了危险调用（如删除后门或将不安全 API 替换为安全 API）$\rightarrow$ `'replace_or_remove'`（跳过不存在守卫的 `tp_4a`/`tp_4b`，仅启用 `tn_1` 测试安全替换写法）。
2. **确定性生成原包名极简签名桩（`stub_builder.py`，0 LLM）**：

   * 对 `referenced_types` 中不在容器 JDK 17 标准库（`/root/.sdkman/candidates/java/17.0.12.0-oracle`）内的第三方类或项目内部类，由 Python 代码严格按原 `package` 路径生成 `variants/src/<pkg_path>/<TypeName>.java`；
   * 精确复原 `class/interface`、`extends/implements` 继承链、字段签名以及所需构造器/方法签名，方法体固定填充单行零逻辑占位（`return null;` / `return 0;` / `return false;` / `{}`）。
   * **收益**：① 100% 保证候选查询中的 `hasQualifiedName` 与 `getASourceSupertype*()` 在 `variant_db` 上精确解析；② 100% 保证桩文件自身不含任何控制流或漏洞调用（天然满足 `QLM` 的桩纯净性要求）。仅当变体代码额外引用了桩中未覆盖的辅助成员导致 `javac` 报错时，才允许在修复轮次中补充声明级签名。

---

### 3.2 四大泛化策略的具体生成规范、保真校验与诊断实现

所有变体由受控 LLM 按下述结构规范统一生成在**中立包与主类** `variants/src/autoql_variants/VariantCases.java`（`package autoql_variants; public class VariantCases`）中，先写出 `seed_buggy` 与 `seed_fixed` 两个基准锚点函数，再构造各个原子变体函数，并由 `javac` 与 `fidelity.py` 逐项硬校验：

#### 策略 1 实现：上下文剥离与表层语法重构（`tp_1_context_refactor`）

* **生成规范**：
  1. **容器与命名彻底脱敏**：函数签名为 `public void tp_1_context_refactor(...)`（位于 `autoql_variants.VariantCases`），所有形参名、局部变量名、无关字符串常量全部重命名为通用中性标识符（如 `inputVal`、`targetResource`、`resultObj`），不得保留 `spec['evidence']` 中的原业务方法名、原外层类名或原局部变量名。
  2. **局部语法树等价扰动（保持单函数内不拆子过程）**：
     * *表达式解耦/内联翻转*：若 `seed_buggy` 将源调用直接内联作为汇调用实参（如 `new File(base, entry.getName())`），在 `tp_1` 中拆解为显式局部变量中转（`String extracted = entry.getName(); File out = new File(base, extracted);`）；反之若 `seed_buggy` 已有局部变量中转，则增加一层局部变量别名赋值或改变紧邻语句组织（如放入单次可达块中）。
* **`fidelity.py` 确定性校验（CodeQL 查询核对）**：
  * `tp_1_context_refactor` 内的调用集合必须覆盖 $A_{\text{core}}$ 核心调用，不得包含 $\Delta_{\text{added}}$ 修复调用，且不调用任何 `VariantCases` 内部自定义辅助方法（确保与策略 2 正交）。
* **`oracle.py` 判定与失败诊断**：
  * 期望：`tp_1_context_refactor` 行区间内命中数 $\ge 1$。
  * 若 `seed_buggy` 命中但 `tp_1` 为 0 $\rightarrow$ 输出诊断 `[Dim-1: Context/Syntax Overfit]`，附上 `tp_1` 的 10 行源码，明确指出候选查询过拟合了原包名/类名/方法名/变量名或僵化的紧邻 AST 嵌套关系。

#### 策略 2 实现：依赖链跨过程拉伸与源汇切断（`tp_2_interproc_flow` + `fp_1a_const_input` + `fp_1b_disconnected_flow`）

* **生成规范**：
  1. **`tp_2_interproc_flow`（跨过程正向拉伸）**：
     * 将 `tp_1` 中的漏洞执行链沿核心传递变量（污点值、未校验返回值或未配置解析器对象）切分为两个独立实例方法：
       * 主入口 `public void tp_2_interproc_flow(...)`：执行源获取或前置对象创建，调用私有专属辅助方法 `private void tp2_sink_helper(...)` 将该值/对象作为参数传入（或由 `private <T> tp2_source_helper(...)` 返回该值并在主入口执行危险 Sink）；
       * 严禁使用编译期常量传递，确保真实跨方法参数/返回值数据流边成立；辅助方法名必须以 `tp2_` 开头且仅被 `tp_2_interproc_flow` 调用。
  2. **`fp_1a_const_input`（纯常量输入负例，`enable_fp_const_input=True` 时生成）**：
     * 方法无外部不可信参数且不调用任何 Source 方法，直接将良性编译期字面量（如固定安全文件名 `"readme.txt"`、固定小整数 `8`、静态安全 XML 字符串 `"<root/>"`）传入核心 Sink 调用。
  3. **`fp_1b_disconnected_flow`（同函数源汇断流负例）**：
     * 在同一方法内先后写出两段完全独立的语句：① 调用 `seed_buggy` 中的不可信 Source / 前置生产函数，将其返回值赋给局部变量 `ignoredVal` 后不再读取；② 另用全新的安全常量或干净新建对象调用核心 Sink。确保源和汇共存于同一 `Callable` 但无任何数据流或接收者对象关联。
* **`fidelity.py` 确定性校验**：
  * `tp_2_interproc_flow` 与其专属 `tp2_*` 辅助方法的并集调用必须覆盖 $A_{\text{core}}$，且存在从 `tp_2_interproc_flow` 到 `tp2_*` 的真实 `MethodCall`；
  * `fp_1b_disconnected_flow` 必须同时包含 Source 调用与 Sink 调用，且 `java_fidelity.ql` 运行局部数据流 `TaintTracking::localTaint` 验证该 Source 表达式到 Sink 实参/限定符之间**确实不存在流连接**（防止 LLM 误把两者连起来造成假负例）。
* **`oracle.py` 判定与失败诊断**：
  * `spans.ql` 将落在 `tp2_*` 辅助函数内的告警自动归并计入 `tp_2_interproc_flow`；
  * 期望：`tp_2_interproc_flow` 命中 $\ge 1$；`fp_1a_const_input` 命中 $== 0$；`fp_1b_disconnected_flow` 命中 $== 0$。
  * 唯一诊断表：
    * `tp_1` 过但 `tp_2` 挂 $\rightarrow$ `[Dim-2: Intraprocedural Only]`（提示改用全局跨过程数据流/状态流，移除同方法限制）；
    * `fp_1a` 误报 $\rightarrow$ `[Dim-2: Overly Broad Source]`（提示排除编译期常量输入）；
    * `fp_1a` 静默但 `fp_1b` 误报 $\rightarrow$ `[Dim-2: Disconnected Source-Sink Match]`（提示修复无关联伪数据流边或同函数松散拼凑）。

#### 策略 3 实现：类型层次与多态替换（`tp_3_subtype_polymorphism`，`enable_tp_subtype=True` 时生成）

* **生成规范**：
  1. 从 `seed_signature.json` 的 `subtypable_types` 中取首个核心非 `final` 基类或接口 $T_{\text{base}}$（例如 `java.util.zip.ZipEntry`、`javax.xml.parsers.DocumentBuilder` 或领域基类）；
  2. 在 `VariantCases` 内声明静态内部子类：
     * 若 $T_{\text{base}}$ 为 `interface`：`static abstract class Tp3SubType implements <pkg.T_base> {}`（无需手写无关抽象方法体，声明为 `abstract class` 即可直接在形参 `Tp3SubType sub` 上通过 `javac` 编译并触发多态方法解析）；
     * 若 $T_{\text{base}}$ 为非 `final` `class`：`static class Tp3SubType extends <pkg.T_base> { ... }`（匹配父类最少参数构造器 `super(...)`）；
  3. 在 `public void tp_3_subtype_polymorphism(Tp3SubType sub, ...)` 中，以静态类型 `Tp3SubType` 作为接收者或参数走通与 `tp_1` 相同的漏洞路径。
* **`fidelity.py` 确定性校验**：
  * CodeQL 验证 `Tp3SubType.getASourceSupertype+()` 包含 $T_{\text{base}}$，且 `tp_3_subtype_polymorphism` 覆盖核心危险调用且不含修复调用。
* **`oracle.py` 判定与失败诊断**：
  * 期望：`tp_3_subtype_polymorphism` 命中 $\ge 1$。
  * 若 `tp_1` 过但 `tp_3` 挂 $\rightarrow$ `[Dim-3: Missing Type-Hierarchy Polymorphism]`（明确指导模型在类型判定上使用 `getASourceSupertype*()` / `getAnAncestor()` 或方法重写谓词，对齐官方查询规范）。

#### 策略 4 实现：伪修复诱饵与等价修复变换（`tp_4a` + `tp_4b` + `tn_1`，按 `fix_mode` 自适应）

* **生成规范**：
  1. **`tp_4a_wrong_target_or_branch_guard`（错位对象 / 旁路分支伪守卫，`fix_mode` 为 `'guard_or_config'` 或 `'statement_annotation'` 时生成）**：
     * 方法接收两个同类输入/对象 `realTarget` 与 `decoyTarget`（及布尔条件 `sideCond`）；
     * 对 `decoyTarget` 完整施加 `fix` 证据中的安全校验或安全配置（如 `if (!decoyTarget.startsWith(safePrefix)) return;`，或在 `if (sideCond) { validate(realTarget); }` 中校验但不中断异常分支），随后让**未受保护**的 `realTarget` 流入危险 Sink。
  2. **`tp_4b_post_sink_guard`（危险操作后滞后伪守卫，`fix_mode == 'guard_or_config'` 时生成）**：
     * 对同一受影响对象 `realTarget`，**先执行**危险 Sink 语句，在 Sink 语句的下一行才执行 `fix` 中的校验/异常抛出逻辑（语法和变量访问与 `seed_fixed` 一致，仅控制流时序颠倒）。
  3. **`tn_1_equivalent_clean_fix`（去补丁私有名 + 守卫极性翻转的等价真修复，始终生成）**：
     * 对真实流入 Sink 的对象在 Sink 之前实施有效保护，同时强制完成两项变换：
       * **去私有辅助符号**：若原 `fix` 调用了补丁新定义的项目私有辅助函数/字段/常量名，将其逻辑直接内联为底层表达式，或重命名为 `tn1_cleanCheck(...)`；
       * **条件分支极性翻转**（当修复含 `if` 守卫时）：若 `seed_fixed` 是“否定条件提前返回/抛异常”（`if (!check(x)) return; sink(x);`），则 `tn_1` 必须改写为等价的“肯定条件块内执行”（`if (check(x)) { sink(x); }`）；反之若 `seed_fixed` 是肯定块包裹，则 `tn_1` 改写为否定条件提前 `return/throw`。
* **`fidelity.py` 确定性校验**：
  * `tp_4a` 与 `tp_4b` 必须**同时检出** $A_{\text{core}}$ 危险调用与 $\Delta_{\text{added}}$ 修复特征（杜绝模型漏写诱饵守卫）；
  * `tp_4b` 中核心危险 Sink 的起始行号必须严格小于（`<`）修复校验语句的起始行号；
  * `tn_1` 中修复保护语句的起始行号必须小于核心危险 Sink（或包裹 Sink），且不得调用原补丁独有的私有辅助方法名。
* **`oracle.py` 判定与失败诊断**：
  * 期望：`tp_4a` 命中 $\ge 1$，`tp_4b` 命中 $\ge 1$，`tn_1` 命中 $== 0$。
  * 唯一诊断表：
    * `tp_4a` 挂 $\rightarrow$ `[Dim-4a: Unbound Guard Target]`（守卫仅做了方法/类级存在性判断，未与流入 Sink 的数据流节点或接收者对象绑定）；
    * `tp_4a` 过但 `tp_4b` 挂 $\rightarrow$ `[Dim-4b: Missing Control-Flow Dominance/Order]`（守卫虽关联了同一变量，但未验证其在控制流上先于 Sink 生效，建议使用 `DataFlow::BarrierGuard` 或控制流前驱约束）；
    * `seed_fixed` 静默但 `tn_1` 误报 $\rightarrow$ `[Dim-4c: Overfitted Fix Syntax/Symbol]`（查询依赖了补丁私有函数名或只认单一 `if-throw` 分支极性）。

---

## 四、外围模块对接与配置汇总（`runtime.py`、`evaluator.py`、`generalization_verifier.py`、`eval_generalization.py`）

1. **`runtime.py`（`Limits` 新增整型参数）**：
   * `enable_generalization_verifier: int = 1`、`enable_variant_oracle: int = 1`、`enable_fixed_alert_audit: int = 1`
   * `variant_max_regens: int = 3`
   * `max_free_fixed_non_target_alerts: int = 10`、`hard_cap_fixed_non_target_alerts: int = 50`、`max_triage_samples: int = 5`
   * 统一共用语义修复预算：`max_semantic_repairs: int = 5`（联动上调 `max_query_attempts: int = 9`、`max_query_model_calls: int = 56`）。
2. **`evaluator.py` 升级**：
   * 修复补丁修改目标函数参数签名导致的 `mapping_unknown`（同名唯一回退 + `git diff -U0` 行区间重叠 $>50\%$ 绑定）；
   * 拆分 `fixed` 库生产代码（排除 `src/test/`）的非目标告警计数 `fixed_non_target_prod_count` 与去重样本源码。
3. **`generalization_verifier.py` 三层验证串联**：
   * **Layer 1（编译后 `<10ms`）**：纯非语义静态门禁（仅拦截 `.getFile().getBaseName/RelativePath` 文件名匹配、`.getStartLine()` 行号匹配、`CVE-xxxx`/SHA 字符串、`count(...) = 1`，官方 389 文件 0 误杀）；
   * **原库差分检查 + 对照备份**：跑 `buggy_db` 与 `fixed_db`；首次满足原版目标差分条件时备份保存 `target_only_verified.ql`；
   * **Layer 2（调用 `variant_gen.oracle`）**：在冻结的 `variant_db` 上运行候选查询（耗时 ~3s），按上述 4 大维度逐个原子函数核验，失败时仅将未通过的具体原子函数源码与唯一病因反馈给 `semantic_repair`；
   * **Layer 3（`fixed` 全库生产代码非目标告警分级）**：`<= 10` 条直接放行并记录 `potential_variants.json`；`> 50` 条判定告警爆炸拦截；`11~50` 条抽样最多 5 条判别，仅在半数以上确认为明显误报时拦截并返回具体误报片段。
4. **`eval_generalization.py` 离线评测脚本**：
   支持对 `QLCoder`、原版 `autoql`、新版 `autoql`（以及同一运行内的 `target_only_verified.ql` vs. `final.ql`）统一计算：① 4 大泛化维度的变体分项通过率；② 同 CWE 家族跨项目 / 同仓库多 CVE 的 `Transfer_Buggy_Recall` 与 `Transfer_Pair_Discrimination`；③ `fixed` 生产代码非目标告警的中位数与 P90。

---

## 五、分步验证与基础实验执行计划

1. **里程碑 1（独立验证 `variant_gen` 模块）**：完成 `variant_gen/` 编码，直接用 CLI 在 `batch-20261126` 已有的 `vuln_spec.json` 上运行 `python -m autoql.variant_gen`，拿历史生成的坏查询（方法级粗守卫、补丁名检测、伪流边）与官方标准查询做交叉测试，确认保真门禁通过率、好查询 100% 放行、坏查询按真值表 100% 精准归因。
2. **里程碑 2（接入 `QueryAgent` 冒烟测试）**：完成 `evaluator.py`、`generalization_verifier.py` 与 `graph.py` 改造，选取 3 个典型 CVE（`CVE-2022-32287`、`CVE-2025-1391`、`CVE-2025-23015`）端到端验证配对备份（`target_only_verified.ql` vs. `final.ql`）与 5 轮语义修复闭环。
3. **里程碑 3（34 个现成库基线对比 + 同族跨项目库扩展实验）**：收集第一阶段核心实验表（4 维度分项失效率、泛化修复收敛率、跨项目双向区分率增益、以及未收敛案例的瓶颈分类），作为下一阶段叠加前端规约增强与 `quick_eval` 白盒诊断创新点的实验依据。
