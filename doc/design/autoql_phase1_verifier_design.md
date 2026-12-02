# AutoQL 整体架构与泛化验证闭环设计方案

## 一、设计目标与核心主线

仅以“在原仓库单个 `(buggy, fixed)` 提交对上复现补丁前报警、补丁后消警”作为终止条件，合成的 CodeQL 查询容易过拟合原项目命名、偶发提交噪音或单函数局部结构，缺乏跨代码写法的漏洞变体发现能力。

本方案将 AutoQL 的端到端流程重构为 **“原仓库硬底线 → Seed 锚点双向路由对齐 → 冻结标尺生成多维变体 → `best_query` 单调寻优与三点停止”** 的闭环体系：

1. **原仓库硬底线优先**：任何候选查询必须先通过完整原仓库 `(orig_buggy_db, orig_fixed_db)` 的目标差分验证，未通过则直接在原库反馈下继续迭代。
2. **Seed 双库对齐 + 双向归因路由（`AlignmentRouterAgent`）**：通过原仓库硬底线的查询继续扫描最小复现库 `(seed_buggy_db, seed_fixed_db)`；若未对齐，不再盲目单向重做 Seed，而是由路由 Agent 诊断究竟是 **Seed 精简失真**（重生成 Seed）还是 **Query 过拟合原仓噪音**（重生成 Query），并执行严格单向脱敏反馈。
3. **一次对齐、双重冻结（标尺不漂移）**：一旦候选查询同时通过原全库与 Seed 双库（四库对齐），立即**永久锁定当前 Seed**，并调用独立变体生成模块一次性构建变体套件（当前已落地维度 1 与维度 2，预留维度 3、4 插槽）后**永久锁定变体套件**——后续所有轮次中 Seed 与变体均只读复用，绝不再改动。
4. **`best_query` 历史最优追踪与三大停止点**：全程维护通过硬底线的最高分查询 `best_query`，通过**满分即停**、**连续 2 轮不涨分提前停止**与**满 5 轮语义修复强制停止（有保底出保底、无保底判失败）**三条规则兼顾泛化上限与成本控制。

---

## 二、端到端总体验证与寻优流程

```mermaid
flowchart TD
    IN["输入: CVE / 修复 Commit + 原代码仓库 (/buggy, /fixed)"] --> AA["Stage 1: AnalysisAgent 产出 vuln_spec.json<br>(buggy 完整根因链片段 + fix 改动修复片段)"]
    AA --> QA["Stage 2: QueryAgent 生成/修复候选 query.ql"]
    QA --> COMP{"CodeQL 编译通过?"}
    COMP -- "否 (compile_repairs < 3)" --> QA
    COMP -- "否 & 编译预算耗尽" --> FINISH_CHECK["终止结算: 若已有 best_query 则回退输出 best_query,<br>否则记为 budget_exhausted"]
    COMP -- "是" --> ORIG["扫描原全库 (orig_buggy_db, orig_fixed_db)<br>检验硬底线: buggy 命中目标 & fixed 目标消警"]

    ORIG -- "未通过" --> STAG_ORIG["若已有 best_query: stagnant_rounds += 1<br>检查停止点 2 / 停止点 3"]
    STAG_ORIG -- "未触发停止" --> QA
    STAG_ORIG -- "触发停止点 2 或 3" --> FINISH_CHECK

    ORIG -- "通过原仓库硬底线<br>(首次通过时备份 target_only_verified.ql 并初始化 best_query)" --> SEED_ENSURE["Stage 3: 确保存在 Seed 双库<br>(首次按需调用 SeedAgent 生成; 已锁定则直接复用)"]
    SEED_ENSURE --> SEED_SCAN["扫描 (seed_buggy_db, seed_fixed_db)"]

    SEED_SCAN -- "未命中 & Seed 已锁定" --> SEED_REG["判定候选退化 (不改已锁定 Seed):<br>stagnant_rounds += 1, 检查停止点 2 / 3 后打回 QueryAgent"]
    SEED_REG -- "未触发停止" --> QA
    SEED_REG -- "触发停止点 2 或 3" --> FINISH_CHECK

    SEED_SCAN -- "未命中 & Seed 未锁定" --> ROUTER{"AlignmentRouterAgent 归因路由<br>(Seed 问题 vs Query 问题)"}
    ROUTER -- "REGEN_SEED (seed_regens < 2)<br>[仅发原仓语义缺失反馈, 不泄 QL]" --> SA_REGEN["SeedAgent 重新生成 seed_buggy / seed_fixed"]
    SA_REGEN --> SEED_SCAN
    ROUTER -- "REPAIR_QUERY<br>[仅发过拟合/逻辑诊断, 不泄 Seed 源码]" --> STAG_Q["stagnant_rounds += 1 (若已有 best_query)<br>检查停止点 2 / 3"]
    STAG_Q -- "未触发停止" --> QA
    STAG_Q -- "触发停止点 2 或 3" --> FINISH_CHECK
    ROUTER -- "UNDETERMINED 或 路由/重生耗尽" --> FALLBACK_SEED["标记 anchor_unaligned_undetermined,<br>保留并输出已过原库的 best_query (变体记 not_evaluated)"]

    SEED_SCAN -- "四库对齐通过 (anchor_aligned)" --> LOCK_GEN["Stage 4: 首次对齐时锁定 Seed (seed_lock.json)<br>并调用 VariantAgent 一次性生成并冻结变体套件;<br>后续轮次直接复用冻结的 Seed 与变体"]
    LOCK_GEN --> VAR_SCAN["Stage 5: 并行扫描全部已启用变体库, 计算变体得分"]
    VAR_SCAN --> UPDATE_BEST["更新 best_query 与 stagnant_rounds:<br>得分刷新最高分 -> 更新 best_query 且 stagnant_rounds = 0<br>未刷新最高分 -> stagnant_rounds += 1"]
    UPDATE_BEST --> STOP1{"停止点 1: 所有启用变体全部通过?"}
    STOP1 -- "是 (满分达标)" --> OUT_BEST["输出 best_query 为 final.ql (query_verified)"]
    STOP1 -- "否" --> STOP2{"停止点 2: stagnant_rounds >= 2?<br>(连续 2 轮未刷新最高变体得分)"}
    STOP2 -- "是 (触顶提前停止)" --> OUT_BEST
    STOP2 -- "否" --> STOP3{"停止点 3: semantic_repairs >= 5?"}
    STOP3 -- "是 (满 5 轮保底停止)" --> OUT_BEST
    STOP3 -- "否 (组装未通过变体诊断反馈)" --> QA
```

---

## 三、分阶段核心机制设计

### 3.1 Stage 1 & Stage 2：漏洞规约生成与原仓库硬底线验证

1. **`AnalysisAgent`（已落地）**：
   * 产出 `vuln_spec.json`：`buggy` 侧提供完整、不断链的漏洞根因代码片段链（入口 → 传播/状态流转 → 危险汇点）；`fix` 侧仅提供实际修改/新增的修复片段（纯删除式修复不填 `fix` 片段，禁止凑数）。
2. **`QueryAgent` 提示词前置注入泛化维度规范（`src/autoql/query_agent/prompt_renderer.py`）**：
   * **设计动机**：现有 `prompt_renderer.py` 仅有一句宽泛的 *"Generalize from the evidence rather than matching incidental syntax"*，未向模型交代具体的泛化评估维度，导致首轮查询容易写出类名/方法名正则硬凑或修复侧单函数死卡，白白浪费后续修复轮次。
   * **注入方式**：定义与当前已启用变体维度保持同步的模块化规范块 `GENERALIZATION_REQUIREMENTS_BLOCK`，同时注入 `QUERY_SYSTEM_PROMPT`（首轮直接按泛化标准合成）、`COMPILE_REPAIR_SYSTEM_PROMPT`（修编译时禁止退化为硬编码）以及 `SEMANTIC_REPAIR_SYSTEM_PROMPT`（语义修复时按维度要求重构）。
   * **当前明确考量的两大泛化维度要求（漏洞匹配侧与修复/防护识别侧同等适用）**：
     1. **维度 1：外层命名与局部语法无关性（`dim1_context_syntax`）**
        * 只锚定底层 JDK / 第三方库 / 框架契约 API、超类型/接口继承关系（优先使用 `getASourceSupertype*()` / `getAnAncestor()`）以及核心数据流/控制流语义；
        * **严禁硬编码或用名称正则拟合原项目的外层业务类名、非 `@Override` 业务方法名、形参名、局部变量名或私有字段名**（例如禁止用 `.*introspector.*` 代替 `BeanIntrospector` 接口判断，禁止用 `(get|set).*Property` 写死业务入口方法名）；
        * **严禁死绑紧邻 AST 父子嵌套关系**：当代码引入显式中间局部变量/别名中转、改换等价循环结构（`while` ↔ `for` ↔ 索引循环）或增加普通代码块包裹时，漏洞检出与修复/屏障识别均须继续成立（修复谓词同样不得绑死原变量名或内联表达式形态）。
     2. **维度 2：跨函数传播与传递调用弹性（`dim2_interproc_dependency`）**
        * 当漏洞链路或修复/安全配置步骤跨辅助方法（`caller -> helper`）调用时，查询在**漏洞检出**与**修复识别**两侧均须保持有效；
        * 对数据流/污点传递型漏洞，优先使用全局跨过程追踪（`TaintTracking::Global` / `DataFlow::Global`），而非仅限单函数的局部流；
        * 对初始化/配置/注册缺失型漏洞，使用跨方法传递调用关系（如构造器/初始化入口可达的传递调用闭包 `calls*`，或按所属类型聚合配置调用）识别危险配置与安全修复配置，**避免将判断死卡在单一 `getEnclosingCallable()` 内**（仅当漏洞本质确系循环内局部变量累加与同循环边界比较等不可拆分的局部惯用法时，才保留必要的局部循环结构约束）。
   * **提示词规范模板（嵌入 `prompt_renderer.py`）**：
     ```markdown
     # Generalization Requirements (Evaluated Across Both Vulnerability & Fix Variants)
     Your query will be evaluated not only on the original repository, but also on semantic-preserving variants. Both your positive vulnerability logic AND your fix/sanitizer/guard recognition logic MUST satisfy the active generalization dimensions:
     1. **Dimension 1 — Naming & Local-Syntax Independence**:
        - Anchor predicates on underlying JDK/library/framework contract APIs, supertypes/interfaces (`getASourceSupertype*()` / `getAnAncestor()`), and program semantics — NEVER hard-code or regex-match project-specific outer class names, non-`@Override` business method names, field names, or variable names.
        - Do NOT require rigid adjacent AST parent-child nesting; tolerate intermediate local variables/aliases, equivalent loop forms (`for` / `while` / indexed loops), and statement-block wrappers on both vulnerable and fixed code.
     2. **Dimension 2 — Interprocedural Propagation Awareness**:
        - Support cross-method helper delegation (`caller -> helper`) on BOTH the vulnerability path and the fix/configuration path:
          * For taint/dataflow bugs, prefer `TaintTracking::Global` / `DataFlow::Global` over intraprocedural-only matching.
          * For configuration/registration bugs, track helper calls transitively from constructors/initializers (or aggregate across the configuring type) rather than restricting checks to a single `getEnclosingCallable()` (keep local loop/block constraints only when the bug is intrinsically a loop-local arithmetic/lock idiom).
     ```
   * **可扩展性**：后续接入维度 3（子类多态覆盖）与维度 4（守卫对象绑定、控制流先后顺序与等价修复兼容）时，直接在 `GENERALIZATION_REQUIREMENTS_BLOCK` 追加第 3、4 条即可。
3. **原仓库硬底线检查（先跑全仓，不过不进 Seed）**：
   * `QueryAgent` 产出的候选查询编译通过后，**第一步固定扫描完整原仓库 `(orig_buggy_db, orig_fixed_db)`**，使用 `Evaluator` 按 `exact_signature`（及方法签名变更回退）判定 `buggy` 目标命中且 `fixed` 目标消警。
   * **首次通过备份**：第一条通过原全库硬底线的查询立即备份至 `target_only_verified.ql`（用于离线消融对比泛化优化前后的差异），并作为保底初始值写入 `best_query`。

---

### 3.2 Stage 3：Seed 双库验证与 `AlignmentRouterAgent` 双向归因路由

1. **按需懒加载 Seed（节省无效开销）**：
   * 仅当首次出现通过原全库硬底线的候选查询时，若 `variants/seed_buggy_db` 与 `variants/seed_fixed_db` 尚未构建，才启动 `SeedAgent`（直接读取 `vuln_spec.json` 并按需查阅只读 `/buggy`、`/fixed`，通过双侧隔离按需类路径编译建库）。若整个任务中没有任何查询通过原全库，则完全不消耗 Seed 与变体预算。
2. **Seed 双库目标匹配口径（已落地）**：
   * 在 `seed_buggy_db` 与 `seed_fixed_db` 上运行同一条候选查询，目标映射优先级为：`exact_signature` → `normalized_signature` → `class_name + method`（含跨文件回退）。要求 `seed_buggy` 目标命中、`seed_fixed` 目标消警（纯删除修复要求 `seed_fixed` 零告警）。
3. **未对齐时的双向归因路由（`AlignmentRouterAgent`，仅在 `seed_lock` 锁定前启用）**：
   * **为什么需要路由**：原库通过但 Seed 未通过，既可能是 `SeedAgent` 精简时漏了父类接口、构造初始化或上游入口（Seed 缺陷），也可能是 `QueryAgent` 写死了原仓库无关调用方、文件名或借提交中的无关重构侥幸过关（Query 缺陷）。
   * **输入上下文（仅对 Router 可见）**：`vuln_spec.json`、候选 `query.ql`、`seed_buggy_src`/`seed_fixed_src` 源码、原库与 Seed 库的告警位置摘要（必要时可只读检索 `/buggy`、`/fixed` 核实原代码事实）。
   * **严格单向脱敏输出契约（防止双向迎合作弊）**：
     ```python
     class AlignmentRouteDecision(BaseModel):
         model_config = ConfigDict(extra='forbid')
         verdict: Literal['REGEN_SEED', 'REPAIR_QUERY', 'UNDETERMINED']
         rationale: str                        # 内部审计日志（落盘至 router_decisions.jsonl）
         seed_feedback: str = ''               # 仅 verdict == 'REGEN_SEED' 时非空
         query_feedback: str = ''              # 仅 verdict == 'REPAIR_QUERY' 时非空
     ```

     * **红线 1（路由至 `REGEN_SEED`）**：`seed_feedback` **只能描述 Seed 相比 `/buggy`、`/fixed` 或 `vuln_spec` 遗漏/扭曲了哪项真实程序语义**（例如“遗漏了 `implements HttpServletRequest` 接口声明或 `FileUpload.parseRequest` 调用”），**严禁出现任何 CodeQL 谓词名、AST 类名或候选查询逻辑**；重生 Seed **不消耗** `QueryAgent` 的 `semantic_repairs` 预算（受 `seed_semantic_max_regens = 2` 独立限制），重生完成后直接用**当前同一条候选查询**复测 Seed。
     * **红线 2（路由至 `REPAIR_QUERY`）**：`query_feedback` **只能指出候选 `query.ql` 自身的过拟合假设或逻辑缺陷**（例如“查询限制了非核心外层调用方/文件名，或依赖了与安全修复无关的外围代码差异”），**严禁泄露 `seed_buggy_src` / `seed_fixed_src` 的文件名、行号或源码片段**；随后进入 `QueryAgent` 的 `semantic_repair`（消耗 1 次语义修复轮次）。
     * **兜底分支（`UNDETERMINED` 或 `router_rounds >= router_max_rounds` / `seed_regens` 耗尽仍未对齐）**：停止在 Seed 上继续拉锯，状态记为 `anchor_unaligned_undetermined`，四维变体结果记为 `not_evaluated`，直接输出手里已通过原仓库硬底线的 `best_query`。

---

### 3.3 Stage 4：Seed 锁定与独立变体套件一次性生成（冻结标尺）

当某条候选查询首次同时通过 `(orig_buggy_db, orig_fixed_db)` 与 `(seed_buggy_db, seed_fixed_db)`（即 `anchor_aligned`）时，依次执行以下一次性动作：

1. **锁定 Seed（`variants/seed_lock.json`）**：记录当前 `seed_version`（源码联合 `sha256`）、双库路径与目标映射表。
2. **调用独立变体生成模块构建变体套件（见 [variant_generation_方案.md](file:///root/code_check/doc/design/variant_generation_方案.md)）**：
   * 每个已注册的泛化维度独立调用一次通用 `VariantAgent`（输入仅为 `dimension` + `vuln_spec["vulnerability_summary"]` + 锁定的 `seed_buggy_src` / `seed_fixed_src` + 原目标锚点）：
     * **维度 1（已落地启用）**：`dim1_context_syntax`（`v1_rename_and_reformat`）→ 成对生成 `v1_buggy_db` / `v1_fixed_db` 与 `v1_ground_truth.json`（检验命名与局部语法无关性）；
     * **维度 2（已落地启用）**：`dim2_interproc_dependency`（`v2_cross_function`）→ 基于锁死 Seed 按规则 A 成对生成 `v2_buggy_db` / `v2_fixed_db` 与 `v2_ground_truth.json`（检验跨函数传播追踪能力，支持不适用类型 `SKIPPED`）；
     * **维度 3 & 维度 4（扩展插槽，待后续接入）**：`dim3_type_polymorphism`（子类/接口继承覆盖）与 `dim4_guard_completeness`（伪守卫防漏报与等价修复防误报），接入时仅需在 `DIMENSION_SPECS` 注册对应提示词与自检函数，主流程无需改动。
3. **冻结变体套件（`variants/variant_suite_lock.json`）**：
   * 记录本次运行启用的全部变体库路径、适用性状态与 `ground_truth`。
   * **不变性铁律**：自锁定时刻起，**`seed_buggy`、`seed_fixed` 以及全部变体源码与数据库在整个任务剩余生命周期内完全冻结，不再发生任何重生成或修改**。后续每一轮新候选查询均以这同一把固定标尺依次验证：`原全库 -> 锁定 Seed 双库 -> 冻结变体套件`。

---

### 3.4 Stage 5：`best_query` 最优维护、诊断反馈组装与三大停止点

#### 1. `best_query` 的分层排序与单调更新规则

系统在 `QueryState` 中全程维护 `best_query`（结构体含 `query_code`、`query_path`、`candidate`、`anchor_aligned`、`passed_variants`、`total_applicable_variants`、`orig_fixed_non_target_alerts`）以及连续未涨分轮数 `stagnant_rounds: int = 0`。

* **入选硬门槛**：只有 **`orig_verified == True`（通过原全库硬底线）** 的候选查询才有资格参与 `best_query` 评选；一旦 `seed_lock` 已锁定，欲凭变体得分刷新 `best_query` 的候选还必须满足 **`anchor_aligned == True`（通过锁定的 Seed 双库）**，杜绝“为了迎合某个变体而把原库或基准 Seed 改坏”的退化查询覆盖历史最优。
* **严格单调比较键**：
  ```text
  score_tuple(q) = (
      1 if q.anchor_aligned else 0,     # 已过四库对齐优先于仅过原双库
      q.passed_variants,                # 通过的适用变体对数量（核心主指标，如 0..N）
  )
  ```
* **`stagnant_rounds` 更新逻辑（每完成一次 `semantic_repair` 候选评估后更新）**：
  * **首次通过原仓库（尚未进入变体评估）**：初始化 `best_query = q`，`stagnant_rounds = 0`；
  * **首次达成四库对齐并完成首次变体扫描**：`score_tuple(q)` 从 `(0, 0)` 跃升为 `(1, passed_variants)`，更新 `best_query = q`，记录当前基准最高分 `best_variant_score = passed_variants`，重置 **`stagnant_rounds = 0`**；
  * **后续语义修复候选 `q_new`**：
    * 若 `q_new` 通过原全库 + 锁定 Seed 双库，且 **`q_new.passed_variants > best_query.passed_variants`** $\rightarrow$ **成功刷新最高变体得分！** 更新 `best_query = q_new`，重置 **`stagnant_rounds = 0`**；
    * 其他所有情况（原全库未过、锁定 Seed 未过、或 `q_new.passed_variants <= best_query.passed_variants`）$\rightarrow$ **本轮未涨分！** `best_query` 保持原历史最优不变，**`stagnant_rounds += 1`**。
      *(注：若在锁定 Seed 之前，`best_query` 已过原全库，但后续因 `REPAIR_QUERY` 连续 2 轮修出的新查询均未能推进到 `anchor_aligned`，同样累计 `stagnant_rounds += 1`，受停止点 2 保护。)*

#### 2. 三大停止点（按序判定）

每次完成候选验证与 `best_query` 更新后，按以下顺序判定是否终止寻优循环：

| 停止点                                        | 触发条件                                                                                                                                     | 终止动作与最终输出                                                                                                                                                                                                                                              | `stop_reason` 标记                                    |
| :-------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :------------------------------------------------------ |
| **停止点 1（满分达标停止）**            | 当前查询通过原仓库硬底线 + 锁定 Seed 双库，且**所有已启用且适用的变体对全部通过**（`passed_variants == total_applicable_variants`）  | 立即停止；输出当前查询（即满分 `best_query`）至 `final.ql`，状态记为 `query_verified`                                                                                                                                                                     | `all_variants_passed`                                 |
| **停止点 2（连续 2 轮不涨分提前停止）** | 手里已存在过原库硬底线的 `best_query`，但接下来**连续 2 轮语义修复均未能刷新 `best_query` 的最高得分**（`stagnant_rounds >= 2`） | 判定在当前证据下已触及泛化能力上限，不再消耗预算震荡；立即提前停止，**输出历史最高分的 `best_query` 至 `final.ql`**，状态记为 `query_verified`                                                                                                      | `early_stop_stagnation`                               |
| **停止点 3（最大修复轮次上限停止）**    | 已跑满最大语义修复轮次 **`semantic_repairs >= max_semantic_repairs`（`= 5`）**（或编译/总尝试上限耗尽）                            | • **若 `best_query` 非空**（至少过了原仓库硬底线）：**输出历史最高分的 `best_query` 至 `final.ql`**，状态记为 `query_verified`• **若 `best_query` 为空**（5 轮连原仓库硬底线都从未通过）：记为失败 **`budget_exhausted`** | `max_semantic_repairs_reached` / `budget_exhausted` |

#### 3. 面向下一轮 `QueryAgent` 的反馈组装原则（防泄露、给对锚点）

当未触发上述三个停止点、需要继续下一轮 `semantic_repair` 时：

* **以谁为修改基底**：始终将 **`best_query.query_code`**（而非上一轮可能改坏退化的失败候选！）作为下一轮 `QueryAgent` 的修改基线代码，防止模型在一条已经改坏的死胡同分支上越改越偏。
* **闭卷反馈内容**：仅汇总 `best_query`（及本轮尝试）尚未通过的维度诊断说明（如 `[Dim-1: Vulnerability Naming/Syntax Overfit]`、`[Dim-2: Intraprocedural-Only Fix Recognition]`），**不向 `QueryAgent` 泄露任何变体 `.java` 源码或变体类名/方法名**。

---

## 四、模块目录结构、状态扩展与参数配置

### 4.1 代码目录映射（基于现有 `src/autoql/` 演进）

```text
/root/code_check/src/autoql/
├── runtime.py                         # [更新] max_semantic_repairs=5, early_stop_stagnant_rounds=2, router_max_rounds=3 等
├── llm.py                             # [已支持/扩展] phase 计费与限额: analysis / seed / router / variant / query
├── run_patch.py                       # [更新] 默认在 full 模式下挂载 VariantOrchestrator (原库 -> Seed 路由 -> 变体 -> 停止点)
├── analysis_agent/                    # [已完成] 产出完整根因链片段 + 精简修复片段的 vuln_spec.json
├── query_agent/
│   ├── state.py                       # [更新] 新增 best_query, target_only_verified_path, stagnant_rounds, stop_reason, variant_suite_lock
│   ├── graph.py                       # [更新] verify/prep/finish 节点接入 best_query 基底回退与三大停止点判定
│   └── prompt_renderer.py             # [更新] 支持基于 best_query + 多维泛化诊断渲染 semantic_repair 提示词
└── variant_gen/
    ├── schemas.py                     # 状态常量、SeedBundle、SeedLock、VariantSuiteLock、AlignmentRouteDecision
    ├── seed_extractor.py              # [已完成] 轻量 JDK 检测与双侧按需隔离 CLASSPATH 解析 (0 前置 CodeQL)
    ├── seed_prompts.py                # [已完成] SeedAgent 提示词
    ├── seed_verifier.py               # [已完成] 双侧隔离编译 + 建库 + ground_truth 交集最小校验
    ├── seed_agent.py                  # [已完成] 基于 DeepAgent 的 SeedAgent
    ├── seed_alignment.py              # [已完成] Seed 双库目标对齐检查 (支持精确签名 -> 归一化签名 -> 类名+方法名降级)
    ├── alignment_router.py            # [新增] AlignmentRouterAgent: Seed vs Query 双向归因路由与单向脱敏反馈校验
    ├── variant_prompts.py             # [已完成 Dim 1 & 2, 预留 Dim 3 & 4] 多维度 VariantAgent 提示词与 VariantGroundTruth Schema
    ├── variant_verifier.py            # [已完成 Dim 1 & 2] 分库构建 + 维度专属确定性自检 + ground_truth 存在性核验
    ├── variant_agent.py               # [已完成] 参数化多维度通用 VariantAgent (DeepAgent)
    ├── variant_evaluator.py           # [已完成] 多维度双库并行扫描与四象限诊断生成
    ├── variant_gate.py                # [升级为统一编排门禁] 串联懒加载 Seed -> Router 路由 -> 锁定生成变体套件 -> 多维扫描汇总
    └── ql/
        ├── verify_seed.ql             # [已完成] 提取方法区间、签名与非空方法体状态
        └── verify_call_edges.ql       # [已完成] 核验维度 2 源内跨方法调用边
```

### 4.2 `Limits` 核心预算与门禁参数（`src/autoql/runtime.py`）

| 参数名                                                   |     默认值     | 说明                                                                                              |
| :------------------------------------------------------- | :-------------: | :------------------------------------------------------------------------------------------------ |
| `max_semantic_repairs`                                 |      `5`      | 停止点 3：最大语义修复轮次上限（联动 `max_query_attempts = 9`、`max_query_model_calls = 56`） |
| `early_stop_stagnant_rounds`                           |      `2`      | 停止点 2：存在 `best_query` 后连续未刷新最高变体得分的最大容忍轮数                              |
| `max_compile_repairs`                                  |      `3`      | 编译错误最大修复次数（耗尽时若已有 `best_query` 仍保底输出 `best_query`）                     |
| `seed_max_model_calls` / `seed_max_tool_calls`       | `25` / `60` | 单次 `SeedAgent` 构建/重生调用上限                                                              |
| `seed_semantic_max_regens`                             |      `2`      | 未锁定前由 Router 触发 `REGEN_SEED` 的最大重生成次数                                            |
| `router_max_rounds`                                    |      `3`      | 单任务 `AlignmentRouterAgent` 最大路由调用次数                                                  |
| `variant_max_model_calls` / `variant_max_tool_calls` | `20` / `40` | 每个维度 `VariantAgent` 的独立调用上限                                                          |

### 4.3 `QueryState` 新增核心状态字段（`src/autoql/query_agent/state.py`）

* `target_only_verified_path: str`：首次通过原全库硬底线的查询备份路径（`target_only_verified.ql`）。
* `best_query: dict | None`：当前历史最高分合法查询快照（含 `query_code`、`candidate`、`anchor_aligned`、`passed_variants`、`total_applicable_variants`、`dimension_verdicts`）。
* `stagnant_rounds: int`：自上次刷新 `best_query` 得分以来连续未涨分的语义修复轮数。
* `stop_reason: str`：终止原因枚举（`all_variants_passed` | `early_stop_stagnation` | `max_semantic_repairs_reached` | `anchor_unaligned_fallback` | `budget_exhausted`）。
* `seed_lock: dict | None` & `variant_suite_lock: dict | None`：一旦写入即只读冻结的 Seed 锁与变体套件锁。

---

## 五、标准落盘产物与分步实施计划

### 5.1 单次运行标准产物清单（`output/`）

* `vuln_spec.json`：`AnalysisAgent` 产出的漏洞根因链与修复片段规约。
* `target_only_verified.ql`：首次通过原全库硬底线的候选查询（优化前基线对照）。
* `final.ql`：终止时输出的最终最优查询（来自 `best_query`）。
* `result.json`：记录 `final_status`、`stop_reason`、`best_query` 得分摘要、总轮次与成本统计。
* `variants/`：
  * `seed_lock.json`、`seed_buggy_db/`、`seed_fixed_db/`、`seed_verification.json`
  * `router_decisions.jsonl`：`AlignmentRouterAgent` 历次归因判定与脱敏反馈审计记录
  * `variant_suite_lock.json`：冻结的变体套件清单与各维度得分汇总
  * `v1_{buggy,fixed}_db/`、`v1_ground_truth.json`、`v2_{buggy,fixed}_db/`、`v2_ground_truth.json`（及后续接入的 `v3_*`、`v4_*`）

### 5.2 分步编码实施顺序

1. **Step 1（实现 `alignment_router.py`）**：基于结构化输出实现 `AlignmentRouterAgent` 与单向脱敏校验器（拦截包含 `.ql` 关键字的 `seed_feedback` 或包含 Seed 代码块的 `query_feedback`），补齐单元测试。
2. **Step 2（升级 `variant_gate.py` 为完整生命周期门禁）**：串联“首次过原库懒加载 `SeedAgent` → Seed 对齐检查 → 未对齐调 Router 分流重生 Seed 或打回修 Query → 首次四库对齐锁定 Seed 并一次性调用 `VariantAgent` 生成冻结 Dim 1 + Dim 2 变体套件 → 后续候选直接并行扫描冻结变体套件”。
3. **Step 3（升级 `prompt_renderer.py`、`runtime.py`、`state.py`、`graph.py`、`run_patch.py`）**：在 `QueryAgent` 三阶段提示词中注入 `GENERALIZATION_REQUIREMENTS_BLOCK`（明确声明当前维度 1 与维度 2 泛化准则），并落地 `best_query` 单调更新、`best_query` 修改基底回退、`stagnant_rounds` 计数与三大停止点结算逻辑（含编译耗尽保底输出 `best_query`）。
4. **Step 4（端到端闭环验证）**：在 4 例代表性 CVE（特别是历史查询在 Dim 1 和 Dim 2 均被抓出真实缺陷的 `011-CVE-2025-48734`）上运行完整 `full` 模式，验证从 `target_only_verified.ql` 到 `final.ql` 的涨分轨迹与停止点触发行为。
