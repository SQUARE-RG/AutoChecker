# AutoQL 方法章节（Section 4）定稿框架：3 阶段 × 4 Agent

> 用途：作为重画 `Figure 2 (autoql_overview)` 与同步改写 `sections/approach.tex` 的定稿蓝图。

---

## 一、总体设计原则

1. **4 个独立的两词命名 Agent**：`Analysis Agent` $\to$ `Drafting Agent` $\to$ `Variant Agent` $\to$ `Refinement Agent`，单向流水线推进，职责清晰无交叉。
2. **不单立任何验证 Agent**：
   - **硬验证与系统门控（确定性代码/外部工具）**：Git 原文代码切片、`javac` 编译、CodeQL 执行、原仓库 $(P_{\text{vuln}}, P_{\text{fix}})$ 差分/回归检查与告警控制、安全 API 目录过滤、验证反馈构造与单调择优。
   - **语义核查（内化为对应 Agent 内置步骤）**：种子对齐差异归因、变体标签核查均内置于 `Variant Agent`。
3. **3 个紧凑小节（合并原 4.2 种子提取与 4.3 变体构造）**：结构更聚焦，直接呼应 4 个 Agent 与 `Figure 2` 分块，同时利于满足 ISSTA 2027 的 18 页硬上限。
4. **全篇术语统一**：
   - `spec` 字段统一为 **`Vulnerability Summary`**（简称 `Summary`）与 **`Code Evidence`**（简称 `Evidence`）；
   - Stage 4 反馈统一与 Abstract / Introduction 对齐，称为 **`Validation Feedback`**（基于策略与四元组 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 的对应关系给出组件级失败归因与简短场景描述，**不提供变体源码**）。

---

## 二、4 个独立 Agent 的职责、输入与输出

| # | Agent 名称 | 所属阶段 | 核心职责 | 精确输入（Input） | 精确输出（Output） |
| :-: | :--- | :--- | :--- | :--- | :--- |
| **1** | **Analysis Agent** | 4.1 漏洞分析与初始规则起草 | 阅读 CVE 描述、补丁 diff 与原仓库上下文，归纳漏洞成因与修复机制，并定位原仓库关键代码片段（由系统原文切片）。 | • CVE 描述 $D$<br>• 补丁 diff<br>• 原仓库代码快照 $(P_{\text{vuln}}, P_{\text{fix}})$ | • 结构化漏洞规范 $\textit{spec}$：<br>&nbsp;&nbsp;1) **Vulnerability Summary**（单段技术摘要）<br>&nbsp;&nbsp;2) **Code Evidence**（原文源码切片列表） |
| **2** | **Drafting Agent** | 4.1 漏洞分析与初始规则起草 | 基于 $\textit{spec}$ 起草初始数据流规则；借助 AST/文档工具，依据静态分析器的语法报错与原仓库差分执行结果迭代修复（$\le T_1$ 轮），直至通过单提交验证。 | • $\textit{spec}$<br>• 原仓库验证反馈（语法/类型报错、`vul` 漏报、`fix` 误报）<br>• AST 与规则语言文档工具 | • 单提交验证通过的初始规则 $Q_0$<br>（满足 $Q_0(P_{\text{vuln}})=1 \land Q_0(P_{\text{fix}})=0$；超 $T_1$ 轮返回 `FAIL`） |
| **3** | **Variant Agent** | 4.2 策略引导的变体集构造 | 为当前 CVE 构造可靠、冻结的泛化变体集：<br>① **种子提取与行为对齐**：提炼自包含种子对 $(S_{\text{vuln}}, S_{\text{fix}})$，核对其与 $Q_0$ 的行为一致性（内置差异归因与修复，$\le K_{\max}$ 轮）；<br>② **条件驱动策略选择**：依据补丁结构、Sink API/类型特征、Source 语义从 13 条策略中选出适用子集 $\mathcal{T}_{\text{act}}$；<br>③ **API 目录锚定生成与变体验证**：基于安全 API 目录生成可编译变体，并内置标签核查过滤误标或模糊样本。 | • $\textit{spec}$、原仓库快照 $(P_{\text{vuln}}, P_{\text{fix}})$<br>• $Q_0$ 在种子上的行为校验结果（用于对齐）<br>• 13 条策略目录 $\mathcal{T}$<br>• 安全 API 目录（按项目构建环境过滤） | • 经编译与标签核查后冻结的变体测试集 $\mathcal{V}$（含 TP/TN 变体及目标函数位置）<br>• *(安全回退)* 若 $K_{\max}$ 轮内无法对齐，跳过精炼直接返回 $Q_0$ |
| **4** | **Refinement Agent** | 4.3 变体驱动的规则精炼 | 在**不接触变体源码**的前提下，读取系统给出的 **Validation Feedback**（各失败变体映射到的 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 组件级归因 + 简短场景描述），定向修正当前最优规则 $Q_{\text{best}}$ 的谓词逻辑，闭环强化泛化能力（$\le T_2$ 轮）。 | • 当前最优规则 $Q_{\text{best}}$（初始为 $Q_0$）<br>• **Validation Feedback**（TP/TN 通过统计 + 基于策略的四元组组件归因 + 简短场景描述，**无变体源码与标识符**）<br>• 规则语法/类型错误反馈 | • 候选改进规则 $Q_t$<br>（经确定性原仓回归/告警门控与变体评估单调择优后，循环结束输出最终规则 $Q^*$） |

---

## 三、端到端流程图（对应 Figure 2: `autoql_overview`）

### 3.1 Mermaid 流程图

```mermaid
flowchart TD
    IN["输入: CVE 描述 D, 补丁 diff, 原仓库快照 (P_vuln, P_fix)"]

    subgraph S1["Stage 1 (§4.1): Vulnerability Analysis & Initial Rule Drafting"]
        A1(["1. Analysis Agent<br/>根因分析 + 原文代码证据定位"])
        SPEC["spec: Summary + Evidence"]
        A2(["2. Drafting Agent<br/>起草并迭代修复初始规则 (≤ T1 轮)"])
        G1{"确定性验证门控<br/>语法检查 + CodeQL(P_vuln)=1 ∧ (P_fix)=0"}
        FAIL["返回 FAIL"]

        A1 --> SPEC --> A2 --> G1
        G1 -- "未通过且未超 T1<br/>(语法/漏误报反馈)" --> A2
        G1 -- "超 T1 轮" --> FAIL
    end

    IN --> A1
    G1 -- "通过: 输出初始规则 Q0" --> CORE

    subgraph CORE["Variant-Guided Generalization Core (核心创新框)"]
        subgraph S2["Stage 2 (§4.2): Strategy-Guided Variant Suite Construction"]
            A3(["3. Variant Agent<br/>① 种子提取与对齐 (S_vuln, S_fix)<br/>② 条件驱动策略选择 (T_act ⊆ T)<br/>③ API 目录生成 + 编译与标签核查"])
            G2{"行为一致性对齐检查<br/>Q0(S_vuln)=1 ∧ Q0(S_fix)=0 (≤ K_max)"}
            CAT["输入: 13 条策略目录 T + 安全 API 目录"]
            FALLBACK["安全回退: 返回 Q0"]
            VSUITE["冻结变体测试集 V (TP + TN)"]

            CAT -.-> A3
            A3 <--> G2
            G2 -- "超 K_max 仍未对齐" --> FALLBACK
            A3 -- "编译通过 + 标签核查通过" --> VSUITE
        end

        subgraph S3["Stage 3 (§4.3): Variant-Driven Rule Refinement (≤ T2 轮)"]
            EVAL["确定性评估器<br/>在 V 上评估 Q_best → 映射四元组组件归因"]
            A4(["4. Refinement Agent<br/>依据 Validation Feedback 修正谓词 (无变体源码)"])
            G3{"确定性回归与择优门控<br/>① 原仓通过且无关告警不激增<br/>② 在 V 上优于 Q_best 则单调更新"}

            VSUITE --> EVAL
            EVAL -- "全部通过 / 停滞 / 达 T2" --> OUT["输出: 最终泛化规则 Q* (= Q_best)"]
            EVAL -- "Validation Feedback<br/>(⟨S,K,P,B⟩ 归因 + 场景描述, No Code)" --> A4
            A4 -- "候选规则 Q_t" --> G3
            G3 -- "更新 Q_best 并进入下一轮" --> EVAL
        end
    end

    G2 -. "若诊断为 Q0 过拟合原仓无关上下文" .-> A2
```

### 3.2 纯文本架构草图

```text
输入: CVE 描述 D, 补丁 diff, 原仓库快照 (P_vuln, P_fix)
   │
   ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Stage 1 (§4.1): Vulnerability Analysis & Initial Rule Drafting          │
│                                                                         │
│  [1. Analysis Agent] ──► spec (Summary + Evidence)                      │
│                              │                                          │
│                              ▼                                          │
│  [2. Drafting Agent] ◄──(语法/原仓库差分反馈, ≤ T1 轮)──┐               │
│              │                                          │               │
│              ▼                                          │               │
│      { 确定性校验: 语法检查 + CodeQL(P_vuln)=1 ∧ (P_fix)=0 } ──┘       │
└──────────────────────────────┬──────────────────────────────────────────┘
                               │ 输出初始规则 Q0
                               ▼
╔═════════════════════════════════════════════════════════════════════════╗
║  ★ Variant-Guided Generalization Core                                   ║
║                                                                         ║
║  Stage 2 (§4.2): Strategy-Guided Variant Suite Construction             ║
║  ┌───────────────────────────────────────────────────────────────────┐  ║
║  │ [3. Variant Agent]   ◄── 输入: spec, (P_vuln, P_fix), 策略集 T,   │  ║
║  │   ① 种子提取与行为对齐 (S_vuln, S_fix)  ◄──{对齐检查: CodeQL(Q0)} │  ║
║  │      (若 Q0 过拟合则回流至 Drafting Agent; 超 K_max 返回 Q0)      │  ║
║  │   ② 条件驱动策略选择 (T_act ⊆ T)        ◄── 输入: 安全 API 目录    │  ║
║  │   ③ API 目录锚定生成 + 编译与内置标签核查                          │  ║
║  └───────────────────────────────┬───────────────────────────────────┘  ║
║                                  │ 输出冻结变体集 V (TP + TN)           ║
║                                  ▼                                      ║
║  Stage 3 (§4.3): Variant-Driven Rule Refinement (≤ T2 轮)               ║
║  ┌───────────────────────────────────────────────────────────────────┐  ║
║  │ { 确定性评估器 }: 在 V 上执行 Q_best → 按失败策略映射 ⟨S,K,P,B⟩  │  ║
║  │                                              │                    │  ║
║  │                    Validation Feedback       ▼ (无变体源码)       │  ║
║  │                    (组件归因 + 场景描述)  [4. Refinement Agent]   │  ║
║  │                                              │ 输出候选 Q_t       │  ║
║  │                                              ▼                    │  ║
║  │ { 确定性回归与择优门控 }:                                          │  ║
║  │   1. 必须通过原仓 (P_vuln=1, P_fix=0) 且无关告警不激增             │  ║
║  │   2. 在 V 上评分，仅当优于 Q_best 时单调更新 Q_best ──(循环)──┘    │  ║
║  └───────────────────────────────┬───────────────────────────────────┘  ║
╚══════════════════════════════════╪══════════════════════════════════════╝
                                   │ 全部通过 / 停滞 / 达上限 T2
                                   ▼
                     输出: 最终泛化规则 Q* (= Q_best)
```

---

## 四、Section 4（`sections/approach.tex`）合并后的小节结构对照

1. **Section 4 总览 + Figure 2 (`autoql_overview`) + Algorithm 1**
   - 简要交代 **3 阶段 × 4 独立 Agent**（`Analysis Agent`、`Drafting Agent`、`Variant Agent`、`Refinement Agent`）与确定性校验/工具的分工。
2. **`\subsection{Vulnerability Analysis and Initial Rule Drafting}`（§4.1）**
   - `\paragraph{Structured Vulnerability Specification.}`：`Analysis Agent` 输出 `spec`（**Vulnerability Summary** + **Code Evidence**）+ Table 1 示例。
   - `\paragraph{Iterative Drafting of $Q_0$.}`：`Drafting Agent` 迭代生成与修复 $Q_0$（$\le T_1$ 轮）。
3. **`\subsection{Strategy-Guided Variant Suite Construction}`（§4.2，合并原 4.2 与 4.3）**
   - `\paragraph{Seed Extraction and Consistency Alignment.}`：`Variant Agent` 提取 $(S_{\text{vuln}}, S_{\text{fix}})$ 并通过行为一致性检查对齐 $Q_0$（$\le K_{\max}$ 轮；失败安全返回 $Q_0$）。
   - `\paragraph{Condition-Driven Strategy Selection.}`：`Variant Agent` 依据补丁结构、Sink API/类型特征、Source 语义三类条件筛选适用策略子集 $\mathcal{T}_{\text{act}}$。
   - `\paragraph{API-Catalog-Guided Generation and Verification.}`：`Variant Agent` 结合安全 API 目录生成可编译变体并内置语义标签核查，冻结为 $\mathcal{V}$。
4. **`\subsection{Variant-Driven Rule Refinement}`（§4.3）**
   - `\paragraph{Asymmetric Evaluation and Validation Feedback.}`：TP/TN 非对称评估 + 基于失败策略直接映射到 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 的组件级归因与场景说明（不暴露变体源码）。
   - `\paragraph{Targeted Revision, Regression Guard, and Termination.}`：`Refinement Agent` 基于 $Q_{\text{best}}$ 与 `Validation Feedback` 修正谓词 $\to$ 原仓回归与无关告警门控 $\to$ 单调择优输出 $Q^*$。
   - `\paragraph{Instantiation on Java and CodeQL.}`：Java / CodeQL / Models-as-Data / `javac` / 合包数据库实例化说明。
