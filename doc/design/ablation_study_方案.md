# AutoQL 泛化性验证与自修复系统 — 学术论文消融实验设计方案

## 1. 实验定位与核心设计原则

在学术论文（面向 ICSE / FSE / ASE / USENIX Security / CCS 等软件工程与安全顶会）中，本消融实验对应 **RQ3（Ablation Study: Contribution of Key Components）**，旨在定量回答以下两个核心科学问题：
1. **RQ3-a（变体维度有效性）**：不同语义维度的等价变体生成策略（词法/局部语法脱敏、跨函数过程间拆分，以及后续扩展的多态/API 与守卫完备性维度）各自解决了哪类查询过拟合问题？多维协同是否具备正交互补性？
2. **RQ3-b（闭环机制稳定性）**：最小 Seed 蒸馏与双向归因路由（`AlignmentRouter`）、单调最优查询择优（`best_query`）及停滞早停机制（`Early-Stop`），是否有效避免了闭环修复中的“误导退化”与“预算浪费”？

### 三条学术严谨性铁律（防审稿人质疑）

1. **提示词中立原则（不将 Prompt 工程列为消融项）**
   - 提示词措辞属于基础工程配置，而非论文核心方法贡献。
   - **统一基线配置**：`AutoQL-Base` 与所有消融组必须共享**完全相同的、简洁中立的 `QueryAgent` 初始系统提示词**（仅保留常规声明：*“编写针对底层安全缺陷机理的通用 CodeQL 规则，禁止硬编码文件路径、行号或特定业务标识符”*，**不在初始提示词中提前剧透各变体维度的具体解法**）。
   - 具体维度的诊断信息**仅在变体评估失败后通过 `repair_feedback` 动态注入**。这样可确保基线暴露出大模型的真实初始过拟合分布，且 `Ours` 相对 `Base` 的全部增益 100% 归因于变体生成与闭环修复方法本身。
2. **上游输入冻结原则（Eliminating Upstream Variance）**
   - 对每个待测 CVE，预先运行一次 Stage 1（`AnalysisAgent`）并冻结产出的 `vuln_spec.json`。
   - 所有消融组统一挂载同一份冻结的 `vuln_spec.json` 启动 Stage 2~5，彻底消除上游漏洞根因分析随机波动对下游查询泛化对比的干扰，同时节省约 30% 实验开销。
3. **反自证循环原则（Anti-Circularity in Evaluation）**
   - 严禁仅用各消融组自身运行期间生成的变体“自己出题考自己”（否则审稿人会质疑 Goodhart's Law）。
   - 必须采用**“外部跨项目真实同机理 CVE 盲测（主指标） + 统一预冻结标准变体靶场诊断（辅指标）”**的双轨评测体系。

---

## 2. 消融实验分组设计

### 2.1 主消融实验（RQ3-a）：变体生成策略与泛化维度消融

以下设计同时兼容当前已实现的二维阶段（Dim 1 + Dim 2）与后续四维完整阶段（Dim 1 ~ Dim 4）：

| 实验组代号 | 最小 Seed 对齐 | 启用的变体生成维度 | 对应系统配置说明 | 核心验证假设 |
| :--- | :---: | :---: | :--- | :--- |
| **`AutoQL-Base`** | ✗ | 无（仅原库验证） | `--run-mode full`（过原仓库 `buggy/fixed` 即停） | 传统 Patch-Pair 验证基线；暴露仅靠原补丁对验证时的名称硬编码、单函数局域匹配与修复侧过拟合问题 |
| **`AutoQL-Seed`** | ✓ | 无变体变异 | `--run-mode full --enable-seed-gate` | 控制组：证明仅将大仓库蒸馏为最小可执行 Seed 只能过滤极端路径依赖，**真正的泛化跃升源于后续语义变异维度** |
| **`AutoQL-Dim1`**<br>*(或二维阶段 `w/o Dim2`)* | ✓ | 仅 **Dim 1**<br>（词法改名 + 局部 AST 重写） | `--enable-generalization --variant-dimensions dim1_context_syntax` | 验证仅靠词法/局部语法脱敏可消除业务类名/方法名硬编码，但无法促使查询升级为跨函数（Interprocedural）追踪 |
| **`AutoQL-Dim2`**<br>*(或二维阶段 `w/o Dim1`)* | ✓ | 仅 **Dim 2**<br>（跨函数调用链拆分） | `--enable-generalization --variant-dimensions dim2_interproc_dependency` | 验证仅靠跨函数拆分可增强全局数据流/调用闭包能力，但查询仍可能依赖原业务类名或僵化局部语法 |
| **`AutoQL-Full`** | ✓ | **全部启用维度**<br>（当前 Dim 1 + Dim 2；后续 + Dim 3 + Dim 4） | `--enable-generalization`（默认启用全部活跃维度） | 完整方法；验证正交泛化维度在漏洞检出侧与修复识别侧的协同互补效应 |

> **后续接入维度 3（多态/等价 API）与维度 4（守卫完备性/不完整修复）后的排表建议**：
> - **方案 A（Leave-One-Out 留一法，顶会最推荐）**：展示 `AutoQL-Base`、`AutoQL-Seed`、`w/o Dim1`、`w/o Dim2`、`w/o Dim3`、`w/o Dim4`、`AutoQL-Full`。优势是能直接体现**拿掉任意一个维度会导致哪一类真实跨项目 CVE 漏报或误报上升**，正交性一目了然。
> - **方案 B（Cumulative 累加演进法）**：展示 `Base -> +Seed -> +Dim1 -> +Dim1,2 -> +Dim1,2,3 -> Full`。优势是直观呈现每增加一层语义变异策略带来的边际泛化收益与边际成本。

---

### 2.2 次消融实验（RQ3-b）：闭环控制机制消融

针对多 Agent 闭环中审稿人最关注的两个工程鲁棒性问题（“Seed 提取得不好会不会把好 Query 修坏？”、“多轮 LLM 修复会不会震荡退化？”），设立两组机制消融（可在全量或代表性子集上执行）：

| 机制消融组 | 被移除/替换的机制 | 对照行为定义 | 预期观测指标与学术结论 |
| :--- | :--- | :--- | :--- |
| **`w/o AlignmentRouter`** | 移除 `AlignmentRouterAgent` 与 `REGEN_SEED` 分支 | 当候选查询已通过原全仓库但在 Seed 上失配时，不分析 Seed 是否丢失关键继承/上下文，一律判定为 Query 过拟合并强制触发 `REPAIR_QUERY` | 对比 **Seed 锁死成功率**、**原库退化率**与**最终泛化率**：证明双向归因路由能拦截“因 Seed 蒸馏失真导致的错误修复”，保护已过原库的正确查询逻辑 |
| **`w/o BestTrack & EarlyStop`** | 移除 `best_query` 单调基座回退与连续 2 轮停滞早停（Stop Point 2） | 采用朴素链式修复（Linear Repair）：每轮直接基于上一轮候选修改，若未满分则固定跑满 `max_semantic_repairs = 5`，输出最后一轮结果 | 对比 **多轮修复震荡退化率（Score Drop Rate）**、**原库底线跌破率**以及**平均 Token/时间消耗**：证明单调基座保证了性能下界单调不降，且停滞早停显著降低了无效修复开销 |

---

## 3. 评测数据集与跨 CVE 聚类方案

为了在避免自证循环的前提下检验“生成的规则能否发现其他项目中的同类漏洞”，评测集需区分**“生成端任务集”**与**“外部跨项目验证簇”**。

### 3.1 科学区分两类 CWE 的泛化评测口径
实测表明，直接按顶层 CWE 编号做全量两两交叉扫描在学术上是不严谨的，论文中应明确按 CWE 语义内聚度分层评测：
- **机理内聚型 CWE（Mechanism-Specific CWEs，适合跨项目交叉扫描）**：同一 CWE 下共享明确的代码级数据流/控制流模式（如 CWE-022 归档解压/路径穿越、CWE-502 不安全反序列化、CWE-078 命令注入、CWE-089 SQL 注入、CWE-094 代码注入、CWE-611 XXE、CWE-918 SSRF、CWE-1333 ReDoS、CWE-190 尺寸溢出）。
- **宽泛伞状型 CWE（Umbrella / Symptom CWEs，重点评测同子机理簇与统一变体集）**：如 CWE-284（访问控制不当）、CWE-200（信息泄露）、CWE-862/863（缺失/错误鉴权）往往包含大量项目强耦合的业务权限逻辑（例如 OIDC 组织成员校验 vs JavaBean 反射属性抑制）。此类漏洞只在**相同技术子机理簇内**做跨 CVE 评测，不跨异构业务逻辑强行配对。

### 3.2 基于现有代码库（`cve_pro.txt` / `cve_bak.txt`）的跨 CVE 同机理测试簇
结合本地已构建完成的双版本数据库（`cves/` 共 34 组 CVE 对），可直接组建以下**留一交叉验证簇（Leave-One-CVE-Out Clusters）**——即用簇内 `CVE_i` 生成的 `final.ql` 盲扫同簇其他 `CVE_j (j != i)` 的 `(vul_db, fix_db)`：

1. **Cluster 1 — 归档解压与路径穿越（CWE-022）**：`CVE-2022-25842` (`one-java-agent`) ↔ `CVE-2022-32287` (`uima-uimaj`) *(可从 `project_info.csv` 继续扩充 `plexus-archiver`、`zt-zip`、`zip4j` 等)*
2. **Cluster 2 — 不安全反序列化（CWE-502）**：`CVE-2025-27522` ↔ `CVE-2025-27531` *(可扩展 `CVE-2025-27818`、`CVE-2025-32897`、`CVE-2025-47771`)*
3. **Cluster 3 — 代码/表达式注入（CWE-094）**：`CVE-2021-30181` ↔ `CVE-2023-34468` ↔ `CVE-2025-30067`
4. **Cluster 4 — 服务端请求伪造（CWE-918）**：`CVE-2023-51441` (`axis1`) ↔ `CVE-2024-48944` (`kylin`)
5. **Cluster 5 — 正则表达式拒绝服务（CWE-1333）**：`CVE-2025-48058` ↔ `CVE-2025-48059`
6. **Cluster 6 — 同框架/同组件信息泄露与鉴权簇（CWE-200 / CWE-862）**：`CVE-2025-26795` ↔ `CVE-2025-26864`；`CVE-2025-31720` ↔ `CVE-2025-31721`

此外，单样本特异型漏洞（如 `CVE-2025-52520` CWE-190、`CVE-2025-48734` Bean 自省、`CVE-2025-30177` CWE-164 等）全部纳入**原库验证 + 统一冻结变体基准评测 + 跨异构大仓库误报压力测试**。

---

## 4. 评估指标体系（Metrics）

论文消融对比表统一统计以下四组正交指标：

```mermaid
flowchart LR
    Q["各消融组最终产出 final.ql"] --> M1["L1: 原仓库保真度<br>(Origin Pass & Extra Alerts)"]
    Q --> M2["L2: 统一冻结变体基准<br>(Dim-1/2/3/4 Pass & Lexical Overfit)"]
    Q --> M3["L3: 外部跨项目真实 CVE 盲测<br>(Cross-CVE Recall / Fix-FP / Precision)"]
    Q --> M4["L4: 收敛与资源开销<br>(Repairs / Time / Cost)"]
```

### L1：原漏洞保真度指标（Hard Baseline Fidelity）
- **Origin Verification Rate (`Orig-Pass%`)**：在源 CVE 全仓库上同时满足 `orig_buggy` 命中补丁目标函数/文件且 `orig_fixed` 目标告警消除的比率。
- **Origin Non-Target Alerts (`Orig-Extra`)**：在 `orig_fixed` 全仓库上的非目标残留告警中位数，监控规则是否因过度放宽而丧失基本精度。

### L2：统一冻结变体诊断指标（Controlled Generalization Probes）
为每个 CVE 预先用独立流程生成并人工/规则复核锁死一套**黄金标准测试变体库** $\mathcal{V}^* = \{v_1^*, v_2^* (, v_3^*, v_4^*)\}$，对所有消融组产出的 `final.ql` 统一执行评测：
- **Per-Dimension Pass Rate (`Dim1-Pass%`, `Dim2-Pass%`, ...)**：各维度满足“`v_k_buggy` 命中真实目标且 `v_k_fixed` 零目标误报”的比率。
- **Joint Variant Pass Rate (`All-Var-Pass%`)**：通过该 CVE 全部适用标准变体维度的比率。
- **Lexical Overfit Rate (`Overfit%`)**：静态扫描 `final.ql` AST/字符串字面量，统计包含原项目专有包名、业务类名、非标准库业务方法名或正则硬编码的查询占比（越低越好）。

### L3：外部跨项目真实漏洞泛化指标（External Cross-CVE Generalization —— 主说服力指标）
在同机理测试簇内，对有序跨项目对 $(i \to j), i \neq j$ 统计：
- **Cross-CVE Vuln Recall (`X-Recall%`)**：查询 $q_i$ 在目标漏洞库 `CVE_j-vul` 上精准命中真实漏洞函数/行的比例。
- **Cross-CVE Fix Clean Rate (`X-FixClean%`)**：在已命中 `CVE_j-vul` 的前提下，在修复库 `CVE_j-fix` 上对应目标告警成功归零的比例（直接反映修复/Sanitizer 识别的跨项目泛化能力）。
- **Strict Cross-CVE Pair Success (`X-Strict%`)**：同时满足 `CVE_j-vul` 命中且 `CVE_j-fix` 归零的严格成功比例。
- **Cross-Repo Noise (`X-Alerts` 中位数)**：将 $q_i$ 扫描 3 个大型无关仓库（如 `tomcat`、`camel`、`uima` 修复库）产生的平均告警数，证明高跨项目召回率并非通过写出泛滥告警（如无约束匹配所有文件写操作）换取。

### L4：闭环效率与开销指标（Efficiency & Overhead）
- **Avg. Semantic Repairs**：平均触发语义修复轮数。
- **Degradation Rate（仅机制消融对比）**：修复结束时最终输出查询得分低于历史曾达到最高得分的比例（`Ours` 因单调 `best_query` 理论上为 `0%`）。
- **Avg. Time (min) & Cost (CNY / Tokens)**：单 CVE 平均端到端耗时与 Token 消耗。

---

## 5. 标准实验执行流水线（Execution Protocol）

为保证可复现性与零污染，正式实验按以下 4 步顺序执行：

1. **Step 1 — 提示词基线对齐（Pre-Experiment Freeze）**
   - 将 `QueryAgent` 初始生成与编译修复系统提示词固定为不剧透变体维度的简洁通用规则要求；维度级脱敏/跨函数指引仅由 `variant_evaluator.py` 在变体失败时通过 `repair_feedback` 返回。
2. **Step 2 — 冻结 Stage 1 分析产物与统一评测靶场**
   - 对实验集所有 CVE 运行一次 `--run-mode analysis`，归档冻结 `frozen_specs/<CVE>/vuln_spec.json`；
   - 对每个 CVE 构建并校验锁死一套只读的**标准评测变体集** `benchmark_variants/<CVE>/{seed,v1,v2}_db`（供所有消融组事后统一盲测打分，与各组运行期自身生成的内部变体物理隔离）。
3. **Step 3 — 批量运行消融实验矩阵**
   - 加载同一份 `frozen_specs/<CVE>/vuln_spec.json`，在独立输出目录 `ablation_runs/<group>/<CVE>/` 下分别运行：
     - 主消融组：`AutoQL-Base`、`AutoQL-Seed`、`AutoQL-Dim1`、`AutoQL-Dim2`、`AutoQL-Full`；
     - 机制消融组：`w/o AlignmentRouter`、`w/o BestTrack & EarlyStop`。
   - 为降低 LLM 采样随机性，核心对比组建议采用固定低温度或重复 `k=3` 次报告均值/标准差（或 `Pass@1`）。
4. **Step 4 — 离线统一盲测与报表汇总**
   - 使用统一评测脚本收集所有组产出的 `final.ql`（无 `final.ql` 记未通过），一次性在**原仓库双库**、**`benchmark_variants` 标准变体库**以及**跨 CVE 同机理测试簇**上跑分，自动导出论文所需的汇总表（RQ3-a 主表、RQ3-b 机制表）与典型修复前后对比案例（Case Study）。
