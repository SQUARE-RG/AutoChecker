# AutoQL 论文实验设计方案与 Baseline 采集规范（ISSTA 2027）

> 用途：
>
> 1. 作为论文 **Section 5（Experimental Design）** 与 **Section 6（Results）** 的直接写作蓝图；
> 2. 作为运行 **`qlcoder-baseline`**、**`AutoQL`** 与 **RQ4 消融实验** 的统一数据落盘与评测规范，保证 Baseline 只跑一轮即可支撑全部 RQ、无需返工。

---

## 一、评测数据集与客观筛选准则

### 1.1 数据来源（双源互补，零重叠）

| 数据源                                                                           |            原始规模            |       年份覆盖       | 主要数据流 CWE 分布（亮点）                                                                                                 | 学术价值                                                                                              |
| :------------------------------------------------------------------------------- | :-----------------------------: | :------------------: | :-------------------------------------------------------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------- |
| **现有数据集**（`autoql_data/project_info.csv`，`cves/` 已建库 86 条） |        216（已建库 86）        | 含 2024–2025 新 CVE | `CWE-022` (28)、`CWE-079` (16)、`CWE-094` (10)、`CWE-078` (7)、`CWE-502` (3)、`CWE-611` (3)、`CWE-918` (2) 等 | 包含最新 2024–2025 CVE，有效缓解 LLM 预训练数据污染质疑                                              |
| **ChainVul-Java**（`reference/ChainVul/dataset/ChainVul_java.json`）     | 69（与现有集 **0 重叠**） |      2014–2023      | `CWE-611` (12)、`CWE-079` (9)、`CWE-502` (5)、`CWE-089` (5)、`CWE-022` (5)、`CWE-094` (2)、`CWE-078` (1) 等   | 外部公开基准，大幅补齐 `CWE-611`、`CWE-089`、`CWE-502` 短板，且已在部分最新版仓库发现真实新漏洞 |

### 1.2 预先固定的筛选准则（防审稿人质疑 Cherry-Picking）

所有筛选在运行任何工具**之前**按客观条件执行，并在论文 Section 5 以漏斗统计表如实披露（原始总数 $\to$ 双版本成功构建 CodeQL DB $\to$ 符合代码级数据流漏洞条件 $\to$ 最终实验集）：

- **纳入标准（Inclusion Criteria）**：
  1. Java 开源项目，漏洞版本与修复版本均能正常构建完整 CodeQL 数据库 $(P_{\text{vuln}}, P_{\text{fix}})$；
  2. 漏洞属于代码级数据流/校验缺陷，适合以规则四元组 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 建模（覆盖典型数据流 CWE，如 `CWE-022 / 078 / 079 / 089 / 094 / 190 / 502 / 532 / 611 / 918 / 1333`）；
  3. 安全补丁修改了可执行 Java 方法逻辑（增加校验/消毒、替换危险 API 或删除漏洞函数）。
- **排除标准（Exclusion Criteria）**：
  1. **非代码/纯配置补丁**：修复仅改动 XML/YAML/策略配置文件、构建依赖版本或 `import` 语句（如 `CVE-2017-14735`、`CVE-2022-24891`、`CVE-2025-48059`）；
  2. **非数据流或强业务特异修改**：仅调整类/方法可见性修饰符、仅更新静态黑名单常量或强绑定单一业务 RBAC 权限逻辑（如 `CVE-2025-27508`、`CVE-2025-27818`）；
  3. **元数据/构建异常**：记录的 fix commit 非完整安全修复且无法定位对应安全提交，或项目无法构建有效双版本数据库。

---

## 二、对比方法（Baselines & Reference）

1. **QLCoder（主对比 Baseline）**：已发表的代表性 LLM-Agent CodeQL 规则合成框架（基于单提交验证 + CodeQL LSP + RAG，仓库路径 `reference/qlcoder-baseline`），运行其完整配置（`--ablation-mode full`）。
2. **AutoQL-Init ($Q_0$)（同底座单提交基线）**：AutoQL Stage 1 输出的初始单提交验证规则（零额外运行成本），用于隔离前端分析/起草差异，纯粹衡量“变体引导强化”带来的净增益。
3. **Official CodeQL Queries（人类专家参考线）**：同版本 CodeQL 官方 `codeql/java-queries` 中对应的 CWE 安全查询（0 LLM 开销），用于对比自动化规则与专家规则在真实 CVE 及最新版仓库上的表现。

---

## 三、研究问题（RQ1–RQ4）与评测设计

### RQ1：泛化有效性对比（AutoQL vs. QLCoder）

> *AutoQL 合成的规则相比 QLCoder（及 AutoQL-Init），在未见代码上的泛化表现如何？各方法主要在哪些失效模式上拉开差距？*

#### 1. 整体评测流程与口径

RQ1 采用**“先筛原仓库通过率，再在两套未见测试集上考泛化”**的两步流程：
- **前置准入**：仅对**通过原 CVE 仓库验证**的有效规则检验泛化性能；超时、编译失败或未通过原仓库验证的规则直接计入原仓库未通过，不参与后续泛化指标计算。
- **公平性补充核验（Both-Verified Subset）**：由于 QLCoder 与 AutoQL 通过原仓库验证的 CVE 集合可能不完全重合，除主表按“各自通过原仓库验证的规则”汇报外，还在正文补充报告**“QLCoder 与 AutoQL 共同通过原仓库验证的 CVE 子集”**上的 F1 对比，排除对比集合差异的干扰。

#### 2. 三个评测维度与指标计算公式

1. **原 CVE 仓库验证（Original-Commit Fidelity）**
   - **统计口径**：对于数据集中的每个 CVE，检查合成规则是否在漏洞版本补丁区域 $L_{\text{cve}}$ 报警且在修复版本 $L_{\text{cve}}$ 消除报警（即满足公式 (1)：$Q(P_{\text{vuln}})|_{L_{\text{cve}}} \neq \emptyset \land Q(P_{\text{fix}})|_{L_{\text{cve}}} = \emptyset$）。
   - **汇报指标**：仅汇报 **`Verified (%)`**（通过数 / 总 CVE 数及百分比）。*（不汇报编译成功率，也不汇报原仓库非目标告警中位数。）*
   - **在论文中的作用**：一方面展示单提交通过率并作为泛化评测的前置门槛；另一方面与右侧两套未见测试集形成鲜明对比，用数据证明“单提交验证通过 $\neq$ 规则真正泛化”。

2. **无偏外部基准 A：未见过的 CodeQL 官方安全测试套件（Official Test Suites）**
   - **测试对象**：`experiment/rq1_benchmark/suites/` 中与各 CVE 的 CWE 对应的官方 Java 安全测试套件（包含官方维护的正例漏洞方法和负例安全方法）。
   - **对比对象（重要）**：**仅在三家自动化规则合成方法之间公平对比——`QLCoder`、`AutoQL-Init`、`AutoQL`**（三者在合成规则全程均严格隔离官方测试套件，完全未见过其中的任何测试用例）。`Official CodeQL` 作为专家参考线放在表底，由于官方测试套件本身就是官方规则的回归测试集（属于“自己考自己”），其在官方测试套件列标注为 **`—`（N/A）**，仅参与原 CVE 仓库、未见变体集 $\mathcal{V}_{\text{test}}$ 及 RQ2 的参考对比。
   - **指标与算式**：对每个通过原仓库验证的 CVE，将其规则跑在对应 CWE 的官方测试套件上，统计 `TP / FP / FN`，算得该 CVE 的 `Precision`、`Recall`、`F1`，再对所有通过原仓库验证的 CVE 取 **Macro-Average**（避免用例极多的单个 CWE 淹没其他 CWE）。

3. **无偏未见变体基准 B（Unseen Variant Suite, $\mathcal{V}_{\text{test}}$）+ 失效模式归因分析**
   - **基于干净最小种子的独立离线构建与永久冻结（Rule-Blind + Train-Blind + Cross-Model + Clean-Room）**：
     - 正式实验中 AutoQL Stage 2 每条适用策略仅生成 **1 个**训练变体构成 $\mathcal{V}_{\text{train}}$（保持 RQ3 耗时与费用 100% 纯净）；
     - 主实验外通过**独立离线构建模块**（`autoql_scripts/build_unseen_vtest.py`，详见设计稿 `doc/design/unseen_vtest_benchmark_design.md`）一次性生成并冻结 $\mathcal{V}_{\text{test}}$ 至 `experiment/rq1_vtest/`（覆盖任意方法在原仓库验证通过的 CVE，复用于全部 RQ1 与 RQ4 评测）：
       1. **干净 Seed 起点（Rule-Blind Seed）**：从最小可复现原型（Seed）出发以保证编译可靠与漏洞机理保真；直接复用未受 $Q_0$ 介入修改（`regen_count == 0`）的原始 Seed，仅对触发过 `seed_regen` 或 AutoQL 未产出 Seed 的少数 CVE 离线单独构建不接 $Q_0$ 对齐的独立 Seed，确保测试基准 100% 规则盲；
       2. **完全解耦训练变体（Train-Blind）**：构建全程**严禁读取**任何 `.ql` 规则与 AutoQL 的 `V_train`（不把 `V_train` 当黑名单，消除基准与单次实验运行的耦合），每条 CVE 生成更大规模的多样化独立变体（默认目标 **16 个**：10 个真实漏洞变体 TP + 6 个易混淆安全变体 TN，经编译与 Critic 质检后预计净留存 13–15 个），依靠**跨模型独立出题 + 洁净室重写 + 充分数量**天然分散语法与实现形态；
       3. **跨模型 + 洁净室重写（Cross-Model & Clean-Room Rewrite）**：采用与 AutoQL 底座不同的独立前沿模型生成与 Critic 质检；要求彻底更换业务场景、类名、方法名与变量名，自然覆盖多样的输入来源、同类危险 API/子类多态、跨方法/集合/包装类传播、不完整/被绕过的防护与等价完整防御，并**自然包含多因子复合改写的真实场景变体**，不强行按训练策略编号分桶；
       4. **两道自动质量门控 + 人工抽检 + 事后重叠审计**：
          - 每条变体必须通过 `javac` 独立编译校验与独立语义 Critic 质检，打包为冻结 CodeQL DB；
          - 从冻结后的 $\mathcal{V}_{\text{test}}$ 中按正/负极性及 CWE 随机分层抽检 **60 条**，由两名作者独立人工复核标签正确率并计算一致率（Cohen's $\kappa$），修正极少数歧义样本后最终锁库，并以 `Official CodeQL` 在 $\mathcal{V}_{\text{test}}$ 上的表现作为合理性校验（Sanity Check）；
          - **事后重叠审计（Post-hoc Overlap Audit）**：在主实验跑完后自动比对 $\mathcal{V}_{\text{test}}$ 与 AutoQL $\mathcal{V}_{\text{train}}$ 的核心 API 集与规范化 AST/Token 相似度，在论文中同时汇报全量 $\mathcal{V}_{\text{test}}$ 结果及剔除高相似样本后的严格低重叠子集（Strict Disjoint Subset）结果，杜绝数据泄露质疑。
   - **单条变体判定规则**：
     - **正例变体（Pos，真实存在漏洞）**：规则在目标方法/文件位置报警记为 **TP（通过）**，未报警记为 **FN（漏报/失败）**；
     - **负例变体（Neg，真实安全代码）**：规则在该变体文件内零告警记为 **TN（通过）**，任何位置报警记为 **FP（误报/失败）**。
   - **总体指标与失效模式归因分析**：
     - **总体指标（填入样例表 1 右侧）**：汇总所有通过原仓库验证的 CVE 在 $\mathcal{V}_{\text{test}}$ 上的 `TP / FP / FN / TN`，汇报 **`FP`、`FN`、`P (%)`、`R (%)`、`F1 (%)`**（同时在正文报告剔除与 `V_train` 高相似样本后的严格子集一致性验证）。
     - **失效模式归因分析（替代强制四元组分桶表）**：不在主表强行按训练四元组分桶造表，而是在 RQ1 正文配合轻量失败分布图/小表，对 `QLCoder` 与 `AutoQL-Init` 在 $\mathcal{V}_{\text{test}}$ 上的实际失败样本（`FN`/`FP`）按高阶场景标签与根因进行归因统计（如：*Source 过窄/过宽*、*Sink 多态或等价 API 缺失*、*跨过程/容器传播断链*、*Barrier 过松或控制流支配错误*、*多因子复合场景失效*），直观揭示 AutoQL 相比基线到底消除了哪几类典型失败。

4. **（可选加分项）无偏真实项目基准 C：同机理簇跨 CVE 迁移评测（Cross-CVE Real-World Transfer）**
   - **定位与价值**：完全基于数据集内已构建的真实开源项目双版本 CodeQL 数据库（零新数据集收集、零合成偏置、零人工标注成本），检验由某一真实 CVE 合成的规则能否直接泛化检出**其他完全未见过的真实开源项目**中的同类漏洞，作为对官方测试套件与 $\mathcal{V}_{\text{test}}$ 的强力补充证据。
   - **聚类与配对口径**：按**漏洞细类机理**而非宽泛大类 CWE 组织同机理簇（仅对样本数 $\ge 2$ 且 API 语义可比的簇执行，例如 `CWE-022 ZipSlip`、`CWE-022 HTTP Path Traversal`、`CWE-611 XXE`、`CWE-078 OS Command Injection`、`CWE-089 JDBC SQLi` 等，避免把自研框架特异漏洞强行混配）。
   - **留一交叉扫描（Leave-One-Out）**：在每个同机理簇 $\{C_1, \dots, C_m\}$ 内，对每个在源 CVE $C_i$ 上通过原仓库验证的规则 $Q_{C_i}$（分别来自 `QLCoder`、`AutoQL-Init`、`AutoQL`），直接扫描同簇其余 $m-1$ 个未见真实项目 $C_j\ (j \neq i)$ 的 $(P_{\text{vuln}}^{(j)}, P_{\text{fix}}^{(j)})$ 双版本数据库，按 `fix_info.csv` 既有 Ground Truth 自动判定是否满足跨项目通过（$C_j$ 漏洞版命中且修复版消警），汇总汇报**跨项目真实 CVE 迁移通过率（Cross-CVE Transfer Rate, %）**与按簇拆解结果。

#### 3. RQ1 样例表格（与论文 Section 6 Table 4 对齐）

**样例表 1（对应论文 Table 4）：RQ1 原仓库通过率与两套未见测试集总体泛化对比**

| Method | Orig. Repo: Verified (%) | Official Test Suites (Unseen): P (%) | Official Test Suites: R (%) | Official Test Suites: F1 (%) | Unseen Variants $\mathcal{V}_{\text{test}}$: FP | Unseen Variants: FN | Unseen Variants: P (%) | Unseen Variants: R (%) | Unseen Variants: F1 (%) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| QLCoder | --.- (--/N) | --.- | --.- | --.- | -- | -- | --.- | --.- | --.- |
| AutoQL-Init ($Q_0$) | --.- (--/N) | --.- | --.- | --.- | -- | -- | --.- | --.- | --.- |
| **AutoQL** | **--.- (--/N)** | **--.-** | **--.-** | **--.-** | **--** | **--** | **--.-** | **--.-** | **--.-** |
| *Official CodeQL (Ref.)* | --.- (--/N) | — | — | — | -- | -- | --.- | --.- | --.- |

> *表注*：① `Official Test Suites` 与 `Unseen Variants` 列仅对通过 `Orig. Repo` 验证的有效规则评测（正文同时报告 QLCoder 与 AutoQL 共同通过子集以及 $\mathcal{V}_{\text{test}}$ 剔除高相似样本后的严格子集一致性对比）；② `Official Test Suites` 汇报跨验证通过 CVE 的 Macro-Average；③ `Official CodeQL (Ref.)` 在官方测试套件列标 `—`（因官方套件即其自身回归测试），仅作原仓库与 $\mathcal{V}_{\text{test}}$ 参考。
>
> *正文配套分析（Failure Case Breakdown）*：紧随 Table 4 之后，在正文用 1 段文字 + 轻量失败归因柱状图，统计 `QLCoder` 与 `AutoQL-Init` 在 $\mathcal{V}_{\text{test}}$ 上落败样本的失效原因占比（Source / Sink / Propagation / Barrier / Composite），并结合可选加分项展示同机理簇 Cross-CVE 真实项目迁移通过率。

---

### RQ2：真实世界最新版代码仓库漏洞变体检测（实用价值与新漏洞发现）

> *在 CVE 对应开源仓库的最新版本上，AutoQL、QLCoder 与官方查询各自产生多少告警、检出多少独立确认的真实漏洞变体与新漏洞？*

#### 1. 评测口径与无 Ground Truth 说明

- **无 Ground Truth 说明**：在开源项目最新主分支快照上，未知漏洞总数不可预先获知，不存在完整 Ground Truth，因此 RQ2 **不汇报绝对 Recall、FN、TP、FP 或 Precision**，聚焦实战价值的核心指标：**总告警数（`Total Alerts`，证明不是靠告警爆炸大海捞针）**、**独立确认的真实漏洞变体数（`Confirmed Vulns`）**与**新发现的未公开漏洞数（`New Vulns`）**，通过三方工具横向对比证明 AutoQL 能以可控告警量发现更多真实漏洞变体与新漏洞。*(不比较最新仓库扫描耗时；仅在正文说明所有规则均在常规超时内完成扫描。)*
- **评测对象与对比方法**：
  - 抓取数据集对应开源 Java 仓库的**最新主分支快照**（本地实验日志记录每个仓库的 `latest_commit_sha` 与构建日期以便复现，**论文正文中对未修复漏洞遵循负责任披露规范隐去仓库与提交信息**），统一用 CodeQL 2.23.3 建库；
  - 分别运行 **`Official CodeQL`**、**`QLCoder`** 与 **`AutoQL`**（自动化方法仅运行 RQ1 中通过原仓库验证的有效规则；RQ2 不包含 `AutoQL-Init` 以控制人工审计工作量）。
- **人工安全审计与负责任披露协议**：
  - **双人独立确认**：由两名有安全背景的作者独立复核告警的可达性与可利用性，分歧项讨论达成一致；同一漏洞点被多条路径重复触发时，按独立漏洞位置去重计为 **1 个 `Confirmed Vuln`**；
  - **大告警量预案**：若单条规则在单个仓库上报出 $> 50$ 条告警，先按 `(文件, sink 方法)` 去重，仍超限则随机抽审 50 条确认漏洞；
  - **负责任披露脱敏（安全规范）**：对于尚未修复的新漏洞，论文案例表（Table 7）**不披露具体代码仓库名、commit SHA 及精确源码路径**，仅以匿名案例编号（`Case 1`, `Case 2`, ...）、`CWE`、脱敏后的漏洞变体模式简述、三方命中情况（✓/✗）及披露状态（`Reported` / `Confirmed` / `Patched`）呈现。

#### 2. RQ2 样例表格（与论文 Section 6 Table 6 / Table 7 严格对齐）

**样例表 1（对应论文 Table 6）：最新版开源仓库扫描汇总**

| Method | Repos | Total Alerts | Confirmed Vulns | New Vulns |
| :--- | :---: | :---: | :---: | :---: |
| Official CodeQL | -- | -- | -- | -- |
| QLCoder | -- | -- | -- | -- |
| **AutoQL** | **--** | **--** | **--** | **--** |

> *表注*：`Repos` 为参与最新版扫描的开源仓库数；`Total Alerts` 为该工具规则在最新版仓库上报出的原始告警总数；`Confirmed Vulns` 为经双人人工安全审计确认并按独立漏洞位置去重后的真实漏洞变体总数；`New Vulns` 为其中此前未公开报告的新漏洞数。

**样例表 2（对应论文 Table 7）：代表性新发现漏洞变体案例（按负责任披露规范脱敏）**

| Case | CWE | Discovered Variant Pattern (Anonymized) | Off. | QLC. | AutoQL | Status |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: |
| `V1` | `CWE-022` | 经辅助方法拼接路径后写入，缺少目录穿越校验 | ✗ | ✗ | ✓ | Reported |
| `V2` | `CWE-611` | 使用同类 XML 解析 API 但未禁用外部实体解析 | ✗ | ✗ | ✓ | Confirmed |
| `V3` | `CWE-502` | 经跨方法包装流传递后触发不安全反序列化 | ✓ | ✗ | ✓ | Reported |
| `V4` | `CWE-079` | 仅做不完整转义即写入 HTTP 响应输出 | ✗ | ✓ | ✓ | Patched |

> *表注*：为遵守负责任漏洞披露规范，表中隐去未修复漏洞对应的仓库名、提交哈希与精确文件路径；`Off.` / `QLC.` / `AutoQL` 表示 Official CodeQL、QLCoder 与 AutoQL 是否检出该漏洞变体（✓/✗）；`Status` 为匿名披露状态。

---

### RQ3：成本与效率对比（AutoQL vs. QLCoder）

> *AutoQL 相比 QLCoder 的时间、Token 与货币成本开销如何？*

对比 **QLCoder**、**AutoQL-Init** 与 **AutoQL**，每条 CVE 均记录原始值并统计 **Mean / Median / P90**：

| 指标类别 | 具体指标（与 `AutoQL` 的 `usage_summary.json` / `budget.json` 对齐） | 统计目的与口径说明 |
| :--- | :--- | :--- |
| **1. 时间效率** | • `total_wall_time_sec`（单 CVE 端到端总耗时）<br>• `llm_time_sec`（LLM API 调用累计等待耗时）<br>• `analysis_build_time_sec`（CodeQL 编译/运行 + 变体构建耗时）<br>• **分阶段耗时**：QLCoder（Phase 1/2/3）；AutoQL（Stage 1/2/3） | 拆解耗时瓶颈（LLM 推理 vs. 静态分析/构建），展示各阶段时间占比 |
| **2. LLM 调用与 Token** | • `llm_calls`（**逻辑大模型调用次数**，不含底层网络重试：AutoQL 取 `budget.json` 的 `logical_calls`，QLCoder 取各阶段 `phase*_output.txt` 末尾 `result.num_turns`）<br>• `rule_iterations`（规则生成/修复总迭代轮数）<br>• `known_input_tokens`（**总输入 Token，含缓存命中部分**）<br>• `known_cached_tokens`（缓存命中读取 Token，`input_token_details.cache_read`，为 `known_input_tokens` 的子集；未命中输入按 `max(0, known_input_tokens - known_cached_tokens)` 计算）<br>• `known_output_tokens`（**总输出 Token，含思考部分**）<br>• `known_reasoning_tokens`（思考过程 Token，`output_token_details.reasoning`，为 `known_output_tokens` 的子集）<br>• `known_total_tokens`（总 Token = `known_input_tokens + known_output_tokens`）<br>• **以上 `llm_calls` 与全部 Token 字段均先按阶段分别统计，再累加求总和** | 与 `AutoQL` 当前 `usage_summary.json` / `budget.json` 严格对齐；`llm_calls` 与 Token 同粒度分阶段拆解（QLCoder：`phase1` / `phase2` / `phase3`；AutoQL：`analysis` / `query` / `seed` / `router` / `variant_planner` / `variant_v2_buggy` / `variant_v2_fixed` / `variant_critic`（或 V1 `variant`）/ `query_generalization`）。注意 QLCoder（Claude CLI 口径）的 `total_input_tokens` **不含**缓存读写，汇总时必须按第 4.3 节公式逐阶段换算后再求和比较 |
| **3. 货币成本** | • `cost_cny`（按同一份 `DEEPSEEK_PRICE_PER_1M_TOKENS` 单价表逐阶段重算并求总和：`(cached * cache_hit + max(0, input - cached) * cache_miss + output * output_rate) / 1e6`；对应 AutoQL `usage_summary.json` 的 `known_cost_by_currency.CNY`）<br>• 各阶段费用及占比（与 `llm_calls` / Token 采用完全一致的分阶段键） | **重要防坑**：`qlcoder-baseline/src/pricing.py` 对 DeepSeek 填入的单价 `0.04 / 2.0 / 8.0` 与 AutoQL `llm_provider.py` 的 **CNY** 单价数值完全相同，只是字段误标成了 `total_cost_usd`；论文汇报时必须统一币种（同按 CNY 核算，或在论文表内按同一汇率统一换算 USD） |
| **4. 性价比** | • **单条有效规则成本**（`Total Cost / #Verified Rules`） | 说明“一次离线合成、长期反复扫描”的摊销成本 |

> **采集与呈现分离原则**：代码与日志落盘层（见第 4.3 节 `baseline_summary.jsonl`）严格保留上表全部细粒度字段（含 `llm_time_sec`、`analysis_build_time_sec`、`rule_iterations`、5 类拆分 Token、各工具分阶段明细、`P90` 及精确的 `cost_cny`），便于核算校验与正文按需补充；**论文主表（Table 8）采用下方精简格式**：将输入与输出 Token 合并为单列 `Total Tokens (k)`，货币按统一官方单价表与固定汇率由 `CNY` 换算为 **`USD ($)`**，Panel B 仅拆解 **AutoQL 的 3 个 Stage**，且 Panel A 采用“方法放行”结构以便后续无痛追加更多 Baseline。

#### RQ3 样例表格（对应论文 Section 6 Table 8）

**Panel A：端到端单 CVE 成本与效率对比（单元格为 `Mean (Med.)`）**

| Method | Wall Time (s) | LLM Calls | Total Tokens (k) | Cost (USD) | Cost / Verified (USD) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| QLCoder | --.- (--.-) | --.- (--.-) | --.- (--.-) | --.-- (--.--) | --.-- |
| AutoQL-Init ($Q_0$) | --.- (--.-) | --.- (--.-) | --.- (--.-) | --.-- (--.--) | --.-- |
| **AutoQL** | **--.- (--.-)** | **--.- (--.-)** | **--.- (--.-)** | **--.-- (--.--)** | **--.--** |

**Panel B：AutoQL 分阶段均值开销拆解（各阶段严格累加等于 Total）**

| AutoQL Stage | Time (s) | Time Share (%) | LLM Calls | Total Tokens (k) | Cost (USD) | Cost Share (%) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Stage 1 (Drafting) | --.- | --.- | --.- | --.- | --.-- | --.- |
| Stage 2 (Variants) | --.- | --.- | --.- | --.- | --.-- | --.- |
| Stage 3 (Refinement) | --.- | --.- | --.- | --.- | --.-- | --.- |
| **Total** | **--.-** | **100.0** | **--.-** | **--.-** | **--.--** | **100.0** |

> *表注*：① `Total Tokens (k)` = 统一口径后的总输入 Token（含缓存读/写）+ 总输出 Token（含思考过程）；② 货币成本底层按同一 DeepSeek 单价表以 CNY 精准计费，出表时按固定汇率（如 `1 USD = 7.20 CNY`，定稿时锁定具体汇率）统一换算为 USD；③ `Cost / Verified` = 总费用 / 通过原仓库验证的规则数。

加入更多Baseline,比如MoCQ，QLPro等等。
---

### RQ4：消融实验（核心机制贡献与防过拟合/防过泛化验证）

> *AutoQL 的三项核心设计——（1）四元组策略体系与 MaD 引导的变体生成、（2）正负双极性（TP+TN）变体约束、（3）黑盒组件归因反馈（隐藏变体源码）——各自对规则泛化有多大贡献？*

- **控制变量（消除上游随机方差、低成本精准对比）**：
  - 对每个消融实验 CVE，**冻结主实验 Stage 1 产出的 `vuln_spec.json` 与初始规则 $Q_0$，以及 Stage 2 锁定的最小种子 `seed_lock`**；
  - 对不改变变体集合的消融组（`AutoQL w/o TN`、`AutoQL-WhiteBox`），进一步**直接复用主实验冻结的训练变体集 $\mathcal{V}_{\text{train}}$**，**仅重跑 Stage 3（Refinement）**；
  - 对 `AutoQL-Unstructured`，复用同一最小种子 `seed_lock` 与**相同的总变体数量预算**（且同样要求通过 `javac` 编译校验），仅移除四元组策略清单与 MaD 兼容 API 引导，让 LLM 自由构造等价漏洞与安全变体后运行相同的 Stage 3 精炼。
- **消融分组（5 组核心机制消融）**：
  1. **`AutoQL-Init`（w/o Variant Refinement）**：去掉整个 Stage 2 + Stage 3，仅保留 Stage 1 单提交验证规则 $Q_0$（下界基线；零额外成本，直接取主实验结果）；
  2. **`AutoQL-Unstructured`（w/o Taxonomy & MaD，无指导/随机变体优化）**：移除四元组 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 策略体系与 MaD 引导，由 LLM 基于同一最小种子自由构造同等数量的编译通过变体再跑 Stage 3，验证系统化四元组策略与 MaD 跨库引导的必要性；
  3. **`AutoQL w/o TN`（w/o Negative Variants）**：复用冻结 $\mathcal{V}_{\text{train}}$，但在 Stage 3 反馈中移除全部负例变体（`S2`、`K4`、`B3`），验证双极性负例约束对抑制过度泛化（Precision 崩塌 / FP 飙升）的必要性；
  4. **`AutoQL-WhiteBox`（w/o Source-Hiding，泄露变体源码）**：复用冻结 $\mathcal{V}_{\text{train}}$，但在 Stage 3 反馈中将失败变体的**完整 Java 源码直接暴露给 Refinement Agent**，验证黑盒组件归因隔离对防止**二次过拟合**（$\mathcal{V}_{\text{train}}$ 得分虚高、未见测试集掉分）的关键作用；
  5. **`AutoQL`（Full，完全体）**：完整启用四元组策略+MaD、正负双极性约束与黑盒源码隐藏（零额外成本，直接取主实验结果）。
- **评测指标与测试集（可见集 vs. 双未见集对照）**：
  所有 5 组消融产出的规则统一在以下三组指标上评估（同时确认仍满足原 CVE 仓库验证约束）：
  1. **可见训练变体集 $\mathcal{V}_{\text{train}}$ 通过率（`Seen V_train Pass (%)`）**：专门用于与右侧未见基准对照，量化揭示 `AutoQL-WhiteBox` 暴露源码引发的“训练虚高、测试掉分”二次过拟合现象；
  2. **未见过的 CodeQL 官方安全测试套件**（Macro-Average `P / R / F1`）；
  3. **冻结的未见变体测试集 $\mathcal{V}_{\text{test}}$**（汇总 `P / R / F1`，正文可附失效原因对比）。

#### RQ4 样例表格（对应论文 Section 6 Table 9）

| Variant | Seen $\mathcal{V}_{\text{train}}$: Pass (%) | Official Test Suites (Unseen): P (%) | Official Test Suites: R (%) | Official Test Suites: F1 (%) | Unseen $\mathcal{V}_{\text{test}}$: P (%) | Unseen $\mathcal{V}_{\text{test}}$: R (%) | Unseen $\mathcal{V}_{\text{test}}$: F1 (%) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `AutoQL-Init` *(w/o Refinement)* | --.- | --.- | --.- | --.- | --.- | --.- | --.- |
| `AutoQL-Unstructured` *(w/o Taxonomy & MaD)* | --.- | --.- | --.- | --.- | --.- | --.- | --.- |
| `AutoQL w/o TN` *(w/o Negative Variants)* | --.- | --.- | --.- | --.- | --.- | --.- | --.- |
| `AutoQL-WhiteBox` *(w/o Source-Hiding)* | --.- | --.- | --.- | --.- | --.- | --.- | --.- |
| **`AutoQL` (Full)** | **--.-** | **--.-** | **--.-** | **--.-** | **--.-** | **--.-** | **--.-** |

> *表注*：① `AutoQL-Unstructured` 使用其自身生成的自由变体集精炼，表中 `Seen V_train` 列为其各自精炼所见变体的最终通过率（或统一在共享 $\mathcal{V}_{\text{train}}$ 上评测以作参考，定稿时注明口径）；② 重点观察两处核心对比：`AutoQL w/o TN` 在未见集上 `P (%)` 显著下滑（过泛化），`AutoQL-WhiteBox` 在 `Seen V_train` 极高但未见集 `F1 (%)` 显著低于 `AutoQL (Full)`（二次过拟合）。

---

## 四、实验超参数设置与 `qlcoder-baseline` 采集规范

> **目标**：锁定公平可复现的超参数，只跑一轮 `qlcoder-baseline`，所有产出文件与日志直接支撑 RQ1、RQ2、RQ3，绝不返工。

### 4.1 超参数对照表（QLCoder 官方默认 vs. AutoQL 代码默认）

#### A. 公共对齐参数（两边完全一致）

| 参数                       |                       设定值                       | 说明                                                          |
| :------------------------- | :------------------------------------------------: | :------------------------------------------------------------ |
| **底层 LLM 模型**    |          两边完全一致（同一精确模型 ID）          | 禁止不同模型对比                                              |
| **CodeQL 版本**      | `2.23.3`（同版 `java-queries` / `java-all`） | 同步修改 `qlcoder-baseline/src/config.py`                   |
| **单 CVE 墙钟超时**  |      **不设单 CVE 墙钟上限（`0`，禁用）**      | AutoQL 默认 `task_wall_timeout_seconds = 0`、`generalization_task_wall_timeout_seconds = 0`；依靠各阶段调用/轮次上限与单次子进程超时兜底，避免误杀大仓库 |
| **单次 CodeQL 超时** |         编译 `180s` / 查询运行 `300s`         | 两边底层执行容忍度保持一致                                    |

#### B. QLCoder（Baseline）超参数 — 严格沿用其论文（`2511.08462v5.pdf` §3.2）官方默认值

| 参数                                              |                        设定值                        | 代码位置与依据                                                        |
| :------------------------------------------------ | :--------------------------------------------------: | :-------------------------------------------------------------------- |
| **最大迭代轮数** (`--max-iteration`)      |                   **`10`**                   | 论文官方默认值 $N = 10$（`src/ql_agent.py`）                      |
| **单轮最大对话/工具轮数** (`--max-turns`) |                   **`50`**                   | 论文官方默认值 $M = 50$（`src/agent_backends/claude_backend.py`） |
| **工具模式** (`--ablation-mode`)          |                  **`full`**                  | 开启 ChromaDB RAG + `codeql-lsp-mcp` + AST 提取                     |
| **Ground-Truth 隔离**                       |                    **开启**                    | 保持 `test_ground_truth_isolation.py` 的目录读隔离生效              |
| **理论最大调用上限**                        | **550 turns**（Phase 1: 50 + Phase 3: 10×50） | 严格宽于 AutoQL Stage 1，彻底避免“压低 Baseline”质疑                |

#### C. AutoQL 超参数 — 直接沿用 `src/autoql/runtime.py` (`Limits`) 当前默认值

| 代码阶段                                   | 参数名                                                                                    |        默认值        | 说明                                                                                                                    |
| :----------------------------------------- | :---------------------------------------------------------------------------------------- | :-------------------: | :---------------------------------------------------------------------------------------------------------------------- |
| **Stage 1（`analysis` + `query`）**        | `analysis_max_model_calls` / `analysis_max_tool_calls`                                |   **30 / 60**   | Analysis Agent 调用上限（`spec_repair_limit=2`, `evidence_refresh_limit=3`）                                        |
| **Stage 1（`analysis` + `query`）**        | `max_query_attempts` ($T_1$) / `max_compile_repairs` / `max_semantic_repairs`         |  **7 / 3 / 3**  | $Q_0$ 最大候选尝试数：1 次 `initial` + 最多 3 次编译修复 + 最多 3 次语义修复                                            |
| **Stage 1（`analysis` + `query`）**        | `query_model_calls_per_attempt` / `max_query_model_calls`                             |  **14 / 100**  | 单次尝试统一 14 次模型调用（前 9 轮检索+编辑，后 5 轮关闭检索收尾提交）；`query` 阶段网关总封顶 100 次                  |
| **Stage 2（`seed` + `router` + `variant_*`）** | `seed_max_model_calls` / `seed_max_tool_calls` / `seed_semantic_max_regens`         | **25 / 60 / 2** | 种子提取与重提预算（`seed` 阶段网关总上限 `25 × 3 = 75`）                                                              |
| **Stage 2（`seed` + `router` + `variant_*`）** | `router_max_rounds` ($K_{\max}$) / `router_max_model_calls`                         |    **3 / 6**    | 行为一致性对齐最大轮数与模型调用上限                                                                                    |
| **Stage 2（`seed` + `router` + `variant_*`）** | `variant_max_active_strategies`                                                       | **0（不设截断上限）** | 从 13 条活跃单标签策略（$\mathcal{S}/\mathcal{K}/\mathcal{P}/\mathcal{B}$）中按适用性、纯删除约束与非冗余原则自然选取全部真正适用策略，不设任意条数硬截断（不含额外构造的评测集 $\mathcal{V}_{\text{test}}$） |
| **Stage 2（`seed` + `router` + `variant_*`）** | `variant_v2_batch_max_model_calls` / `variant_v2_batch_max_tool_calls`               | **24 / 48（每侧）** | V2 变体按 `buggy`（`variant_v2_buggy`）与 `fixed`（`variant_v2_fixed`）两批独立构建，每批上限 24 次模型调用 / 48 次工具调用；另加 `variant_planner`（≤ 4，常规 1 次）与 `variant_critic`（≤ 4，常规 1 次） |
| **Stage 3（`query_generalization`）**      | `generalization_max_query_attempts` ($T_2$) / `compile` / `semantic`                  |  **7 / 3 / 4**  | Stage 3 独立精炼预算（无 `initial`，直接基于已验证 $Q_0$ 增量精炼：最多 3 次编译修复 + 4 次语义修复）                    |
| **Stage 3（`query_generalization`）**      | `refinement_model_calls_per_attempt` / `generalization_max_query_model_calls`         |  **14 / 100**  | 单次尝试预算与 Stage 1 完全对齐（统一 14 轮 = 前 9 轮检索+编辑 + 后 5 轮收尾）；Stage 3 网关总封顶 100 次               |
| **Stage 3（`query_generalization`）**      | `early_stop_stagnant_rounds`                                                          |      **2**      | 连续 2 轮无法刷新 `best_query` 得分即早停并回退输出最优候选                                                             |
| **Stage 3（`query_generalization`）**      | `orig_alert_explosion_factor` / `orig_alert_explosion_floor`                          |   **5 / 50**   | 原仓库非目标告警爆炸熔断阈值 $\max(5 \times \text{alerts}_{\text{non-target}}(Q_0) + 20, 50)$                            |

### 4.2 开跑前必检的 5 项公平性对齐

- [ ] **同底座 LLM**：确认 `qlcoder-baseline --model` 与 `AutoQL` 使用**完全相同的底层模型**（及一致的推理配置）。
- [ ] **同版本 CodeQL**：确认 `qlcoder-baseline/src/config.py` 中的 `CODEQL_HOME`、`SECURITY_QLPACK_PATH`、`LIBRARY_QLPACK_PATH` 全部指向本机 **CodeQL 2.23.3**（与 AutoQL 完全一致，避免默认的 `1.6.1 / 7.4.0`）。
- [ ] **同一套双版本 DB 与元数据**：确保 `qlcoder-baseline` 读取与 AutoQL 完全相同的 `/root/code_check/cves/<CVE>/{CVE-vul, CVE-fix, CVE.diff}`，并同步修正后的 `fix_info.csv` / `project_info.csv`（如 `CVE-2022-32287` 等已校正提交）。
- [ ] **满配工具 + 防泄露隔离**：启用 `--ablation-mode full --max-iteration 10`（内部 `--max-turns 50`），确认 ChromaDB 服务与 `codeql-lsp-mcp` 正常运行，且 `test_ground_truth_isolation.py` 对应的 Ground-Truth 路径隔离机制处于生效状态。
- [ ] **1 条 CVE 冒烟验证**：正式批量前先跑 1 条（如 `CVE-2022-25842`），核实输出目录里成功落盘了最终 `.ql` 以及**非零**的 `total_input_tokens`、`total_cache_read_tokens`、`total_output_tokens`、`duration_seconds`。

### 4.3 Token、LLM 调用次数口径换算与统一落盘 Schema（严格对齐 `src/autoql/llm.py`）

#### A. 关键口径差异与逐阶段换算规则（严防 RQ3 算错！）

**统一原则**：`llm_calls`、各 Token 项与 `cost_cny` **全部先按阶段（`by_phase`）分别统计，再严格累加求总和（`total`）**。

- **AutoQL（OpenAI / LangChain 口径，`usage_summary.json` + `budget.json`）**：
  - 阶段键：`analysis`、`query`、`seed`、`router`、`variant_planner`、`variant_v2_buggy`、`variant_v2_fixed`、`variant_critic`（若启用 V1 变体则为 `variant`）、`query_generalization`（论文汇报时归并为 Stage 1 = `analysis + query`，Stage 2 = `seed + router + variant_planner + variant_v2_buggy + variant_v2_fixed + variant_critic [+ variant]`，Stage 3 = `query_generalization`）；
  - `llm_calls` = `budget.json` 中对应阶段的 `logical_calls`（一次模型推理计 1 次，排除底层 HTTP 网络重试），总和 `total.llm_calls = sum(by_phase[*].llm_calls)`；
  - `known_input_tokens` = **总输入 Token（已包含 `known_cached_tokens`）**；
  - `known_cached_tokens` = `input_token_details.cache_read`（缓存命中读取）；未命中缓存输入 = `max(0, known_input_tokens - known_cached_tokens)`；
  - `known_output_tokens` = **总输出 Token（已包含 `known_reasoning_tokens`）**；
  - `known_total_tokens` = `known_input_tokens + known_output_tokens`；
  - `cost_cny`（对应 `known_cost_by_currency.CNY`）：`(known_cached_tokens * input_cache_hit + max(0, known_input_tokens - known_cached_tokens) * input_cache_miss + known_output_tokens * output) / 1_000_000`。
- **QLCoder（Anthropic / Claude CLI 口径，`claude_backend.py` + `phase*_output.txt`）**：
  - 阶段键：`phase1`、`phase2`（纯脚本无 LLM 调用时记为 `0`）、`phase3`（由所有 `phase3_iter_1..k` 逐轮累加得到）；
  - `llm_calls` = 对应阶段 `phase*_output.txt` 末尾 `"type": "result"` 对象中的 `num_turns`（`phase3.llm_calls = sum(phase3_iter_k.num_turns)`，`total.llm_calls = sum(by_phase[*].llm_calls)`）；若某轮因超时中断缺失 `result` 对象，则兜底统计已落盘事件流中去重后的 `assistant` 消息 ID 数，并标记该轮数据不完整；
  - Token 口径换算：Claude CLI 的 `total_input_tokens` **不包含**缓存读（`total_cache_read_tokens`）和缓存写（`total_cache_creation_tokens`）！每个阶段必须先按以下公式换算后再求和（`cache_creation` 按 `pricing.py` 计入非缓存命中输入成本）：
    - `known_cached_tokens = total_cache_read_tokens`
    - `known_input_tokens = total_input_tokens + total_cache_read_tokens + total_cache_creation_tokens`
    - `known_output_tokens = total_output_tokens`
    - `known_reasoning_tokens = 0`（如 CLI 未拆分）
    - `known_total_tokens = known_input_tokens + known_output_tokens`
  - **币种注意**：`qlcoder-baseline/src/pricing.py` 中 DeepSeek 的 `0.04 / 2.0 / 8.0` 与 AutoQL `src/llm_interface/llm_provider.py` 中 `DEEPSEEK_PRICE_PER_1M_TOKENS` 的 **CNY** 数值完全一致，汇总时统一按 **CNY** 归档为 `cost_cny`，切勿误当 USD 乘汇率！
- **数据完整性自检（不写入对比 Schema）**：汇总脚本在归档前校验 AutoQL 的 `unknown_usage_requests == 0`、`unknown_cost_requests == 0` 以及 QLCoder 的 `parsing_errors == []`；一旦非零即告警排查，避免静默漏记污染统计。

#### B. 原始文件留存与最终 `.ql` 选取口径

1. **原始文件留存**（每条 CVE 独立目录，严禁覆盖清理）：
   - 每轮生成的 `.ql`（`CVE-*-query-iter-N.ql`）与明确选定的最终 `.ql`；
   - `phase1_metrics.json`、`phase2_metrics.json`、`phase3_iter_*_metrics.json`；
   - `phase1_output.txt`、`phase3_iter_*_output.txt`（含 Claude CLI 原始 JSON 事件流，用于提取逐阶段 `num_turns` 及超时兜底解析）；
   - `iterative_metadata.json`、`token_usage_summary.txt` 与完整运行日志 `.log`。
2. **最终 `.ql` 选取口径（提前写死，两边统一）**：
   - 若在第 $k \le 10$ 轮通过单提交验证，取 `iter-k.ql` 作为最终产出（`final_status = "verified"`）；
   - 若跑满 10 轮仍未通过验证，标记 `final_status = "unverified"`（或 `"timeout"` / `"crash"`），同时保留最后一个可编译的 `.ql` 路径备查（主表口径：未通过原仓库单提交验证的规则按失败计，或在附录做敏感性说明，保证 QLCoder 与 AutoQL 判定规则完全一致）。

#### C. 统一结构化汇总字段（`baseline_summary.jsonl`，`llm_calls` 与 Token/费用同结构分阶段统计并求总和）

```json
{
  "cve_id": "CVE-2022-25842",
  "cwe_id": "CWE-022",
  "dataset_source": "existing | chainvul",
  "tool": "qlcoder",
  "model": "<exact_model_id>",
  "agent_backend": "claude | codex | gemini",
  "codeql_version": "2.23.3",
  "max_iteration": 10,
  "max_turns": 50,
  "final_status": "verified | unverified | timeout | crash",
  "stop_reason": "passed_both_dbs | max_iteration_reached | ...",
  "final_ql_path": "path/to/CVE-2022-25842-query-iter-k.ql",
  "rule_iterations": 3,
  "verified_iter": 3,
  "timing": {
    "total_wall_time_sec": 0.0,
    "llm_time_sec": 0.0,
    "analysis_build_time_sec": 0.0,
    "by_phase_sec": {
      "phase1": 0.0,
      "phase2": 0.0,
      "phase3": 0.0
    }
  },
  "usage": {
    "by_phase": {
      "phase1": {
        "llm_calls": 0,
        "known_input_tokens": 0,
        "known_cached_tokens": 0,
        "known_output_tokens": 0,
        "known_reasoning_tokens": 0,
        "known_total_tokens": 0,
        "cost_cny": 0.0
      },
      "phase2": {
        "llm_calls": 0,
        "known_input_tokens": 0,
        "known_cached_tokens": 0,
        "known_output_tokens": 0,
        "known_reasoning_tokens": 0,
        "known_total_tokens": 0,
        "cost_cny": 0.0
      },
      "phase3": {
        "llm_calls": 0,
        "known_input_tokens": 0,
        "known_cached_tokens": 0,
        "known_output_tokens": 0,
        "known_reasoning_tokens": 0,
        "known_total_tokens": 0,
        "cost_cny": 0.0
      }
    },
    "total": {
      "llm_calls": 0,
      "known_input_tokens": 0,
      "known_cached_tokens": 0,
      "known_output_tokens": 0,
      "known_reasoning_tokens": 0,
      "known_total_tokens": 0,
      "cost_cny": 0.0
    }
  }
}
```

> 注：AutoQL 侧采用完全一致的 `usage.by_phase` + `usage.total` 结构，仅将 `by_phase` 的键替换为 AutoQL 各阶段（`analysis`、`query`、`seed`、`router`、`variant_planner`、`variant_v2_buggy`、`variant_v2_fixed`、`variant_critic`、可选 V1 `variant`、`query_generalization`）；`total` 始终严格等于 `by_phase` 所有子项的逐字段之和。QLCoder 的 `phase3` 各项等于所有 `phase3_iter_1..k` 对应字段之和（如需回溯单轮明细，可直接从保留的 `phase3_iter_*_{metrics.json,output.txt}` 读取）。

### 4.4 独立统一离线评测（消除口径偏差）

所有方法（`QLCoder`、`AutoQL-Init`、`AutoQL`、`Official CodeQL`、以及 RQ4 各消融组）生成最终 `.ql` 后，**全部交由同一套独立离线评测脚本**在相同 CodeQL 2.23.3 环境下执行：

- **评测 1（原 CVE 仓库）**：输出 `orig_verified`、`orig_non_target_alerts`、`orig_sarif_path`；
- **评测 2（官方安全测试套件）**：输出 `suite_id`、`tp / fp / fn / tn`、`precision / recall / f1`；
- **评测 3（未见变体测试集 $\mathcal{V}_{\text{test}}$）**：输出逐测试类 PASS/FAIL、总体 `TP / FP / FN / TN` 与 `precision / recall / f1`、按场景标签汇总的失效归因统计，以及事后与 AutoQL $\mathcal{V}_{\text{train}}$ 的重叠率审计及严格子集结果；
- **评测 4（最新版真实仓库）**：本地留档 `latest_commit_sha`、`total_alerts`、`sarif_path`，再交双人人工安全审计标注按独立漏洞位置去重后的 `confirmed_vulns`（区分 `new_vulns`）与负责任披露状态。
