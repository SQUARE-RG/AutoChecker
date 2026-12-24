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

> *AutoQL 合成的规则相比 QLCoder（及 AutoQL-Init、官方查询），在未见代码上的泛化表现如何？在四元组各维度上的差异体现在哪里？*

采用**原仓库准入 + 两套“双方完全未见过”的泛化测试集**（彻底消除自证循环质疑）：

1. **基本盘：原 CVE 仓库双库验证**
   - 指标：原仓库验证通过率（`Verified`：$Q(P_{\text{vuln}})=1 \land Q(P_{\text{fix}})=0$）与原仓库非目标告警数（NT）。*（不汇报编译成功率，紧扣泛化主叙事。）*
2. **无偏外部基准 A：未见过的 CodeQL 官方安全测试套件**
   - 对象：`experiment/rq1_benchmark/suites/` 中与各 CWE 对应的官方 Java 安全测试套件（含正例 TP 与负例 TN 测试方法，合成过程全程隔离不可见）。
   - 指标：TP、FP、FN、TN、Precision、Recall、F1（按 CVE 均值及按 CWE 分组汇报）。
3. **无偏未见变体基准 B + 四元组细粒度诊断（$\mathcal{V}_{\text{test}}$）**
   - **训练/测试划分协议**：在 Stage 2 对每条适用变体策略生成**不止一个**具体实现有实质差异的变体（例如不同的替代库 API、不同的跨函数传播结构、不同的安全校验写法，而非简单改变量名）；仅选取 **1 个**进入变体训练集 $\mathcal{V}_{\text{train}}$ 驱动 AutoQL Stage 3 精炼，其余全部划入**未见变体测试集 $\mathcal{V}_{\text{test}}$**（对 AutoQL 与 QLCoder 均完全不可见）。
   - **测试集可靠性背书**：从 $\mathcal{V}_{\text{test}}$ 中随机分层抽检 **50–80 条**，由两名作者独立人工核验其 TP/TN 标签准确率与一致率（Cohen's $\kappa$），杜绝“测试变体本身误标”质疑。
   - **核心指标与诊断分析**：
     - 整体指标：QLCoder vs. AutoQL 在 $\mathcal{V}_{\text{test}}$ 上的误报（FP）、漏报（FN）、Precision、Recall、F1；
     - **四元组诊断拆解**：按 Source ($\mathcal{S}$)、Sink ($\mathcal{K}$)、Propagation ($\mathcal{P}$)、Barrier ($\mathcal{B}$) 四个维度分别统计通过率与 F1，直观定位 QLCoder 的泛化短板与 AutoQL 在四维上的提升来源。

---

### RQ2：真实世界最新版代码仓库漏洞变体检测（实用价值与新漏洞发现）

> *在 CVE 对应开源仓库的最新版本上，AutoQL、QLCoder 与官方查询各自报出多少告警、检出多少真实漏洞变体（含新发现漏洞）？*

- **评测对象**：选取数据集（含 ChainVul 与现有数据集）中对应开源 Java 仓库的**最新主分支快照**（固定记录每个仓库的 `latest_commit_sha` 与构建日期），统一构建最新版 CodeQL 数据库。
- **评测方法**：分别运行 **Official CodeQL**、**QLCoder** 与 **AutoQL** 合成的规则，记录所有告警，并进行人工安全审计确认。
- **核心指标**：
  - **Total Alerts**（总告警数，反映实际审计负担）；
  - **Confirmed Vulnerabilities / Variants (TP)**（人工确认为真实漏洞/变体的数量，**重点单独标出新发现的未报告漏洞数**）；
  - **False Positives (FP)**（人工确认的误报数）；
  - **Precision**（$\text{TP} / (\text{TP} + \text{FP})$）；
  - **代表性新漏洞案例表**（仓库名、来源 CVE、发现的新漏洞位置/简述、所属三方工具命中对比、负责任披露状态——匿名投稿阶段隐藏提交者身份）。
- **大告警量人工审计预案**：若单个规则在某一仓库上触发海量告警（例如 $> 50$ 条），约定统一透明的审计上限（如 $\le 50$ 条全审；$> 50$ 条先按函数/路径去重，仍超限则随机抽审 50 条估算精度，并在论文说明）。

---

### RQ3：成本与效率对比（AutoQL vs. QLCoder）

> *AutoQL 相比 QLCoder 的时间、Token 与货币成本开销如何？*

对比 **QLCoder**、**AutoQL-Init** 与 **AutoQL**，每条 CVE 均记录原始值并统计 **Mean / Median / P90**：

| 指标类别 | 具体指标（与 `AutoQL` 的 `usage_summary.json` / `budget.json` 对齐） | 统计目的与口径说明 |
| :--- | :--- | :--- |
| **1. 时间效率** | • `total_wall_time_sec`（单 CVE 端到端总耗时）<br>• `llm_time_sec`（LLM API 调用累计等待耗时）<br>• `analysis_build_time_sec`（CodeQL 编译/运行 + 变体构建耗时）<br>• **分阶段耗时**：QLCoder（Phase 1/2/3）；AutoQL（Stage 1/2/3） | 拆解耗时瓶颈（LLM 推理 vs. 静态分析/构建），展示各阶段时间占比 |
| **2. LLM 调用与 Token** | • `llm_calls`（**逻辑大模型调用次数**，不含底层网络重试：AutoQL 取 `budget.json` 的 `logical_calls`，QLCoder 取各阶段 `phase*_output.txt` 末尾 `result.num_turns`）<br>• `rule_iterations`（规则生成/修复总迭代轮数）<br>• `known_input_tokens`（**总输入 Token，含缓存命中部分**）<br>• `known_cached_tokens`（缓存命中读取 Token，`input_token_details.cache_read`，为 `known_input_tokens` 的子集；未命中输入按 `max(0, known_input_tokens - known_cached_tokens)` 计算）<br>• `known_output_tokens`（**总输出 Token，含思考部分**）<br>• `known_reasoning_tokens`（思考过程 Token，`output_token_details.reasoning`，为 `known_output_tokens` 的子集）<br>• `known_total_tokens`（总 Token = `known_input_tokens + known_output_tokens`）<br>• **以上 `llm_calls` 与全部 Token 字段均先按阶段分别统计，再累加求总和** | 与 `AutoQL` 当前 `usage_summary.json` / `budget.json` 严格对齐；`llm_calls` 与 Token 同粒度分阶段拆解（QLCoder：`phase1` / `phase2` / `phase3`；AutoQL：`analysis` / `query` / `seed` / `router` / `variant` / `query_generalization`）。注意 QLCoder（Claude CLI 口径）的 `total_input_tokens` **不含**缓存读写，汇总时必须按第 4.3 节公式逐阶段换算后再求和比较 |
| **3. 货币成本** | • `cost_cny`（按同一份 `DEEPSEEK_PRICE_PER_1M_TOKENS` 单价表逐阶段重算并求总和：`(cached * cache_hit + max(0, input - cached) * cache_miss + output * output_rate) / 1e6`；对应 AutoQL `usage_summary.json` 的 `known_cost_by_currency.CNY`）<br>• 各阶段费用及占比（与 `llm_calls` / Token 采用完全一致的分阶段键） | **重要防坑**：`qlcoder-baseline/src/pricing.py` 对 DeepSeek 填入的单价 `0.04 / 2.0 / 8.0` 与 AutoQL `llm_provider.py` 的 **CNY** 单价数值完全相同，只是字段误标成了 `total_cost_usd`；论文汇报时必须统一币种（同按 CNY 核算，或在论文表内按同一汇率统一换算 USD） |
| **4. 性价比与扫描效率** | • **单条有效规则成本**（`Total Cost / #Verified Rules`）• **规则扫描耗时**（`latest_scan_time_sec`：在 RQ2 最新版仓库上执行 `codeql analyze` 的耗时）                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | 说明“一次离线合成、长期反复扫描”的摊销成本，并验证泛化规则无查询性能退化                                                                                                                                                                                                            |

---

### RQ4：消融实验（四元组策略维度贡献 + 可选机制消融）

> *四元组 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 各自的变体策略对规则泛化有多大贡献？*

- **控制变量（消除上游随机方差）**：对每个消融实验 CVE，**冻结 Stage 1 产出的 `spec` 和 $Q_0$，以及 Stage 2 产出的完整训练变体集 $\mathcal{V}_{\text{train}}$**，**仅重跑 Stage 3（Refinement）**，极大节省成本且保证严格公平。
- **消融分组（Leave-One-Dimension-Out 留一法）**：
  1. **`AutoQL-Init` ($Q_0$)**：不做任何变体精炼（下界基线）；
  2. **`w/o Source (S)`**：在 Stage 3 反馈中移除 `S1`、`S2`；
  3. **`w/o Sink (K)`**：在 Stage 3 反馈中移除 `K1`、`K2`、`K3`、`K4`；
  4. **`w/o Propagation (P)`**：在 Stage 3 反馈中移除 `P1`、`P2`、`P3`、`P4`；
  5. **`w/o Barrier (B)`**：在 Stage 3 反馈中移除 `B1`、`B2`、`B3`；
  6. **`AutoQL (Full)`**：全部四维策略启用；
  7. *(推荐附加 1–2 组低成本机制消融，仅需各多跑 1 轮 Stage 3)*：
     - **`w/o Source-Hiding`**：将 $\mathcal{V}_{\text{train}}$ 源码直接提供给 Refinement Agent，检验是否在 $\mathcal{V}_{\text{train}}$ 得分更高但在 $\mathcal{V}_{\text{test}}$ / 官方套件上泛化更差（二次过拟合）；
     - **`w/o TN Variants`**：在 Stage 3 反馈中移除全部负例策略（`S2`、`K4`、`B3`），检验精炼是否引发误报激增。
- **消融产出的测试集（严禁只在 $\mathcal{V}_{\text{train}}$ 上自测！）**：
  所有消融组生成的规则统一在以下**两套双方均未见过的测试集**上评估：
  1. **未见变体测试集 $\mathcal{V}_{\text{test}}$**（按 $\mathcal{S}/\mathcal{K}/\mathcal{P}/\mathcal{B}$ 四个维度分别汇报通过率与 F1，形成 **4×4 正交影响矩阵**，证明去掉哪一维就主要掉哪一维的未见泛化分）；
  2. **未见过的 CodeQL 官方安全测试套件**（汇报 Precision / Recall / F1，证明去掉任一维度均会损害真实外部基准上的泛化精度或召回率）。
     *(同时确认各消融组仍满足原 CVE 仓库验证与无关告警约束。)*

---

## 四、实验超参数设置与 `qlcoder-baseline` 采集规范

> **目标**：锁定公平可复现的超参数，只跑一轮 `qlcoder-baseline`，所有产出文件与日志直接支撑 RQ1、RQ2、RQ3，绝不返工。

### 4.1 超参数对照表（QLCoder 官方默认 vs. AutoQL 代码默认）

#### A. 公共对齐参数（两边完全一致）

| 参数                       |                       设定值                       | 说明                                                          |
| :------------------------- | :------------------------------------------------: | :------------------------------------------------------------ |
| **底层 LLM 模型**    |          两边完全一致（同一精确模型 ID）          | 禁止不同模型对比                                              |
| **CodeQL 版本**      | `2.23.3`（同版 `java-queries` / `java-all`） | 同步修改 `qlcoder-baseline/src/config.py`                   |
| **单 CVE 墙钟超时**  |           **`3600s`（60 分钟）**           | 批处理外层统一设置 `--timeout 3600`，避免 45 分钟误杀大仓库 |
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

| 代码阶段                                | 参数名                                                                                    |        默认值        | 说明                                                                                                                    |
| :-------------------------------------- | :---------------------------------------------------------------------------------------- | :-------------------: | :---------------------------------------------------------------------------------------------------------------------- |
| **Stage 1（`initial`）**        | `analysis_max_model_calls` / `analysis_max_tool_calls`                                |   **30 / 60**   | Analysis Agent 调用上限（`spec_repair_limit=2`, `evidence_refresh_limit=3`）                                        |
| **Stage 1（`initial`）**        | `max_query_attempts` ($T_1$)                                                          |      **7**      | $Q_0$ 最大候选尝试数（含最多 `max_compile_repairs=3`、`max_semantic_repairs=3`）                                  |
| **Stage 1（`initial`）**        | `query_model_calls_per_attempt` / `max_query_model_calls`                             |  **14 / 100**  | 单次尝试 14 次模型调用（末 5 轮关闭检索确保提交）；Stage 1 Query 封顶 100 次                                            |
| **Stage 2（`generalization`）** | `seed_max_model_calls` / `seed_max_tool_calls` / `seed_semantic_max_regens`         | **25 / 60 / 2** | 种子提取与重提预算（`seed` 阶段总上限 `25 × 3 = 75`）                                                              |
| **Stage 2（`generalization`）** | `router_max_rounds` ($K_{\max}$) / `router_max_model_calls`                         |    **3 / 6**    | 行为一致性对齐最大轮数与模型调用上限                                                                                    |
| **Stage 2（`generalization`）** | `variant_max_active_strategies` / `variant_v2_batch_max_model_calls` / `tool_calls` | **8 / 24 / 48** | 单 CVE 最多 8 条活跃策略；`variant` 阶段总封顶 `20 × 4 = 80`（不含额外构造的评测集 $\mathcal{V}_{\text{test}}$） |
| **Stage 2（`generalization`）** | `generalization_max_query_attempts` ($T_2$) / `compile` / `semantic`              |  **7 / 3 / 4**  | Stage 2 独立精炼预算；`generalization_max_query_model_calls=100`                                                      |
| **Stage 2（`generalization`）** | `early_stop_stagnant_rounds`                                                            |      **2**      | 连续 2 轮无变体得分提升即早停                                                                                           |
| **Stage 2（`generalization`）** | `orig_alert_explosion_factor` / `orig_alert_explosion_floor`                          |   **5 / 50**   | 原仓库无关告警门控阈值 $\max(5 \times \text{alerts}(Q_0), 50)$                                                        |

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
  - 阶段键：`analysis`、`query`、`seed`、`router`、`variant`、`query_generalization`（论文汇报时归并为 Stage 1 = `analysis + query`，Stage 2 = `seed + router + variant`，Stage 3 = `query_generalization`）；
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

> 注：AutoQL 侧采用完全一致的 `usage.by_phase` + `usage.total` 结构，仅将 `by_phase` 的键替换为 AutoQL 各阶段（`analysis`、`query`、`seed`、`router`、`variant`、`query_generalization`）；`total` 始终严格等于 `by_phase` 所有子项的逐字段之和。QLCoder 的 `phase3` 各项等于所有 `phase3_iter_1..k` 对应字段之和（如需回溯单轮明细，可直接从保留的 `phase3_iter_*_{metrics.json,output.txt}` 读取）。

### 4.4 独立统一离线评测（消除口径偏差）

所有方法（`QLCoder`、`AutoQL-Init`、`AutoQL`、`Official CodeQL`、以及 RQ4 各消融组）生成最终 `.ql` 后，**全部交由同一套独立离线评测脚本**在相同 CodeQL 2.23.3 环境下执行：

- **评测 1（原 CVE 仓库）**：输出 `orig_verified`、`orig_non_target_alerts`、`orig_sarif_path`；
- **评测 2（官方安全测试套件）**：输出 `suite_id`、`tp / fp / fn / tn`、`precision / recall / f1`；
- **评测 3（未见变体测试集 $\mathcal{V}_{\text{test}}$）**：输出逐策略 PASS/FAIL、`precision / recall / f1` 及 $\mathcal{S}/\mathcal{K}/\mathcal{P}/\mathcal{B}$ 四维分项得分；
- **评测 4（最新版真实仓库）**：输出 `latest_commit_sha`、`latest_scan_time_sec`、`total_alerts`、`sarif_path`，再交人工复核标注 `confirmed_tp`（区分 `new_vuln`）、`fp`、`precision`。
