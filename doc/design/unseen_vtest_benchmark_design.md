# 离线未见变体测试基准（$\mathcal{V}_{\text{test}}$）构建与评测模块设计稿

> **文档状态**：Draft v1.0（待审查后实施）
> **对应论文环节**：ISSTA 2027 — RQ1（Unseen Variant Suite $\mathcal{V}_{\text{test}}$）、RQ4（5 组机制消融未见测试集）
> **关联文档**：[eval_plan.md](file:///root/code_check/autoql_issta27/eval_plan.md)、[variant_strategy_v2_implementation_plan.md](file:///root/code_check/doc/design/variant_strategy_v2_implementation_plan.md)

---

## 1. 设计目标与方法论边界

本模块用于**完全独立于主实验之外**，一次性离线构建并永久冻结 **未见变体测试基准 $\mathcal{V}_{\text{test}}$**（存放于 `/root/code_check/experiment/rq1_vtest/`），供 `QLCoder`、`AutoQL-Init`、`AutoQL`、`Official CodeQL` 及 RQ4 全部 5 组消融实验统一调用。

### 必须严格遵守的 5 条学术与工程不变量

| 编号         | 原则                                            | 硬性约束                                                                                                                                                                                                                                                                                                                       |
| :----------- | :---------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **I1** | **Rule-Blind（规则全盲）**                | 构建全流程**严禁读取**任何 `.ql` 规则文件、SARIF 输出或 Stage 3 反馈日志；所用 Seed 必须从未经过 $Q_0$ 触发的 `seed_regen` 修改。                                                                                                                                                                                  |
| **I2** | **Train-Blind（训练隔离）**               | 构建全流程**严禁读取** AutoQL 的 `V_train`（`v2_strategy_plan.json`、`packed_*_src/`、`variant_suite_lock.json`），不将 `V_train` 耦合进测试集生成；通过**独立跨模型 + 洁净室重写 + 充分数量**降低重合，并在主实验结束后用**事后重叠审计（Post-hoc Overlap Audit）**量化披露重合率及严格低重叠子集指标。 |
| **I3** | **Cross-Model（跨模型出题）**             | 测试变体生成与独立语义 Critic 均采用**与 AutoQL/QLCoder 主实验底座不同的前沿 LLM**（通过独立 CLI 参数 `--builder-model` / `--builder-base-url` / `--builder-api-key-env` 指定），消除“同模型自考”偏置。                                                                                                          |
| **I4** | **Clean-Room Rewrite（洁净室脱壳）**      | 以干净 Seed 为“漏洞/修复机理原型 + 可编译依赖模板”，但要求每个测试类彻底更换业务上下文、类名、方法名与局部变量名；自然覆盖多样输入、同类危险 API/子类多态、跨方法/集合/包装类传播、缺陷/等价防御，以及多因子复合改写场景，不强制按训练期 13 条策略编号单维分桶。                                                             |
| **I5** | **Frozen & Reproducible（编译建库锁定）** | 每个测试类必须通过独立 `javac` 编译校验 + 独立语义 Critic 质检，再打包为单 CVE 冻结 CodeQL DB（CodeQL 2.23.3）与带 SHA256 校验的 `vtest_manifest.json`，并支持分层随机抽样导出 60 条人工双审表格（算 Cohen's $\kappa$）。                                                                                                |

---

## 2. 端到端数据流架构

```mermaid
flowchart LR
    A["CVE 列表 + 原仓库元数据"] --> B["Step 1: 干净 Seed 供给器\n(CleanSeedProvider)"]
    B -->|"regen_count==0 直接复用\n否则离线无Q0重提"| C["Rule-Blind Seed\n(seed_buggy/fixed + classpath)"]
    C --> D["Step 2: 跨模型洁净室生成器\n(VTestGeneratorAgent)"]
    D -->|"每次 write 后即时 javac\n(~0.5s 隔离编译校验)"| E["单类编译通过池\n(TP 10 + TN 6)"]
    E --> F["Step 3: 独立语义质检器\n(VTestCritic)"]
    F -->|"剔除极性反转/有歧义样本"| G["Step 4: 单库打包建库\n(VTestDBPacker)"]
    G --> H["冻结基准目录\nexperiment/rq1_vtest/<CVE>/"]
    H --> I["Step 5: 人工抽检导出 (60条)\n& 修订锁库"]
    H --> J["Step 6: 统一离线评测\n(run_rq1_vtest_eval)"]
    H --> K["Step 7: 事后重叠审计\n(audit_vtest_overlap)"]
```

---

## 3. 模块划分与代码复用规划

为避免复制脆弱的 Java 编译、classpath 解析和 CodeQL DB 构建代码，新建独立包 `src/autoql/vtest_builder/`，深度复用 `src/autoql/variant_gen/` 中已经过单元测试和实测验证的底层基础设施。

### 3.1 拟新建文件清单

```text
src/autoql/vtest_builder/
├── __init__.py
├── schemas.py           # Pydantic 数据模型：VTestCaseSpec、VTestManifest、CriticReview、OverlapReport
├── llm_client.py        # 跨模型独立客户端工厂（与主实验 MODEL_NAME 解耦，支持 OpenAI 兼容任意前沿模型）
├── seed_provider.py     # Step 1：干净 Rule-Blind Seed 解析与离线无 Q0 补建
├── generator.py         # Step 2：DeepAgent 洁净室变体生成器 + 隔离单类 javac 编译校验器
├── critic.py            # Step 3：独立跨模型语义质检器（TP 可达性 / TN 不可绕过性审查）
├── packer.py            # Step 4：冲突隔离打包 + CodeQL 2.23.3 建库 + callable 目标解析 + SHA256 冻结
├── evaluator.py         # Step 6：对任意 .ql 规则在冻结 vtest DB 上执行统一评测 + 失败归因汇总
├── overlap_audit.py     # Step 7：事后比对 V_test 与 AutoQL V_train 的 API 集 / 规范化 AST-Token 相似度
└── human_audit.py       # Step 5：分层抽样 60 条导出审核 CSV/Markdown + 导入双人标注计算 Cohen's κ 与修订锁库

autoql_scripts/
└── build_unseen_vtest.py   # 统一 CLI 入口（子命令：build / sample-audit / apply-audit / eval / audit-overlap）
```

### 3.2 复用既有组件清单（零重复造轮子）

| 能力                              | 直接复用的现有符号                                                                           | 所在文件                                                       |
| :-------------------------------- | :------------------------------------------------------------------------------------------- | :------------------------------------------------------------- |
| 离线无 $Q_0$ 补建干净 Seed      | `SeedAgent`、`SeedBuildVerifier`                                                         | `src/autoql/variant_gen/seed_agent.py`、`seed_verifier.py` |
| JDK 版本检测与 jar classpath 解析 | `parse_jdk_major_version`、`resolve_classpath_for_sources`、`parse_javac_missing_refs` | `src/autoql/variant_gen/seed_extractor.py`                   |
| 单文件编译与 CodeQL DB 建库       | `_compile_side`、`_create_seed_db`、`_list_java_files`                                 | `src/autoql/variant_gen/seed_verifier.py`                    |
| DB callable 抽取与目标方法定位    | `_query_db_callables`、`resolve_variant_target`、`_STUB_BODY_STATUSES`                 | `src/autoql/variant_gen/variant_verifier.py`                 |
| 极性词过滤检查                    | `is_neutral_variant_class_name`                                                            | `src/autoql/variant_gen/strategy_registry.py`                |
| 打包 DB 的 SARIF 精确判定         | `evaluate_seed_side_sarif`                                                                 | `src/autoql/variant_gen/seed_alignment.py`                   |
| CodeQL CLI 封装                   | `CodeQL`                                                                                   | `src/autoql/codeql.py`                                       |

---

## 4. 关键步骤详细设计

### 4.1 Step 1：干净 Seed 供给器（`seed_provider.py`）

给定一条 `cve_id` 与可选的 `--reuse-clean-seeds-from <autoql_batch_dir>`：

1. **优先零成本复用 100% Rule-Blind 的既有 Seed**：
   - 检查 `<autoql_batch_dir>/runs/*-<cve_id>/variants/seed_verification.json` 与 `seed_lock.json`；
   - **仅当同时满足**：
     - `seed_verification.json["regen_count"] == 0`（证明该 Seed 从未因为 $Q_0$ 对齐失败而做过任何修改）；
     - `seed_buggy_src` 与 `seed_fixed_src` 目录完整存在且包含有效 `.java` 文件；
     - `vuln_spec.json` 存在（注意：`vuln_spec.json` 是 Stage 1 AnalysisAgent 纯基于 git diff 生成的，不含任何 `.ql` 信息）；
   - 将 `seed_buggy_src`、`seed_fixed_src`、`seed_*_classes`（预编译 stub）、`vuln_spec.json` 复制到 `experiment/rq1_vtest/<cve_id>/seed_snapshot/`，并在 manifest 中记录 `seed_origin = "reused_clean_regen0"`。
2. **否则（`regen_count > 0`、无现有 batch、或 AutoQL Stage 1 失败的 CVE）**：
   - 使用独立配置直接跑一次 **无 $Q_0$、无 `seed_align_check` 的离线 Seed 提取**：
     - 若缺乏 `vuln_spec.json`，从 `/root/code_check/cves/<cve_id>/` 读取原始 diff 与双版本源码跑精简摘要，或直接调用 AnalysisAgent；
     - 调用 `SeedAgent` + `SeedBuildVerifier` 产出一对可编译的 `seed_buggy_src` / `seed_fixed_src`（仅做编译与结构保真验证，不接触任何 `.ql`）；
   - 记录 `seed_origin = "standalone_rule_blind"`。

> **关键隔离保证**：`seed_provider.py` 永远不访问 `runs/*/variants/packed_*`、`runs/*/variants/v2_*`、`runs/*/ql/` 或 `runs/*/final.ql`。代码层面可用断言检查输入路径白名单，防止误读。

---

### 4.2 Step 2：跨模型洁净室生成器（`generator.py`）

#### A. 生成配额与多样化目标（每条 CVE）

默认目标每条 CVE 生成 **16 个** 编译通过的独立测试类（软目标，可通过 CLI `--target-tp 10 --target-tn 6` 调整；对纯删除补丁等不适用子场景允许自然跳过而不硬凑，经 Critic 质检后预计净留存 **13–15 个**有效测试类，70 条 CVE 总规模约 **950–1,050 个**未见变体）：

* **TP 批（`vtest_tp`，默认目标 10 个）** — 必须是**真实可触发漏洞**的独立代码，覆盖以下多样性引导（不强求 1 对 1 编号，鼓励真实业务场景组合）：
  1. **输入形态变化（2 个）**：在合法威胁边界内更换输入入口或载体（如 Web/CLI/网络/同类文件或档案载体/字段注入），允许同时附带轻量传播；
  2. **危险操作与多态变化（2 个）**：同类危险重载、JDK/本地 jar 等价危险 API、或通过子类/接口多态调用 sink；
  3. **复杂传播路径（2 个）**：跨方法辅助调用链、POJO/DTO 包装类、集合/Map/数组/Stream/Lambda 或字符串拼接转换；
  4. **不充分或失效防御（2 个，仅当原补丁非纯删除时）**：可绕过的薄弱校验（如未规范化的前缀检查、单次替换、错误参数位）、控制流错误（检查后未 `return`/`throw` 落空、检查另一个变量、或在 sink 执行**之后**才校验）；
  5. **多因子复合真实场景（2 个）**：同时组合上述 2–3 类变化（如新入口 + 包装类跨方法传递 + 子类/等价 API + 可绕过校验），模拟真实开源项目中的复杂漏洞变体（若原补丁为纯删除，可将第 4 类空出配额自然转移到传播/多态/复合场景或允许略低于软目标）。
* **TN 批（`vtest_tn`，默认目标 6 个）** — 必须是**100% 真实安全、不可被攻击绕过**的易混淆代码：
  1. **良性/常量输入控制（2 个）**：下游保留与漏洞高度相似的危险调用结构，但输入全部来自编译期常量、受信任配置枚举或非敏感元数据；
  2. **等价完整防御（3 个）**：使用与原补丁写法不同的等价安全防御（如规范化 + 目录边界校验、`Path.startsWith`、跨方法抛异常校验 helper、安全解析器禁用外部实体、白名单/转义编码等），且控制流严格支配 sink；
  3. **复合安全场景（1 个）**：经多层跨方法/包装类传递后通过完整防护或调用结构化安全重载（如非 shell 分离参数执行）。

> **为什么拆成 TP 和 TN 两小批调用？**
> 复用 `BatchVariantAgent` 已被验证的经验：单批 6–10 个文件上下文最清爽、DeepAgent 不会中途注意力衰减，而且两批可分别挂载 `seed_buggy` / `seed_fixed` 依赖，也能并发执行提速。

#### B. 洁净室重写（Clean-Room Rewrite）与包名策略

为避免与 Seed / `V_train` 表面雷同，同时避免 Java `package-private` 编译踩坑：

1. **命名规范**：
   - 顶层类名采用中性业务风格命名（如 `ArchiveImportService`、`ReportTemplateLoader`、`XmlConfigReader`、`WorkspacePathHelper`），通过 `is_neutral_variant_class_name()` 硬拦截所有含 `Buggy/Fixed/Vuln/Safe/Good/Bad/TestCase/VarK1` 等极性或策略泄漏词的类名；
   - 文件名与主类一致，置于 `vtest_src/tp/` 或 `vtest_src/tn/` 下，每个测试类完全独立，严禁测试类之间互相引用。
2. **包名自适应策略**：
   - **默认优先使用独立合成包名**（`package eval.vtest.<cve_slug>.<case_slug>;`），彻底脱离原项目 package 命名空间；
   - **包私有依赖自动降级**：若 `seed_provider` 检测到原 Seed 依赖了 `seed_*_classes` 中的非 `public`（package-private）类型或受保护框架 stub，则在 prompt 中显式告知可保留原 package 声明，但仍严格禁止复用原 Seed 的顶层类名、非 `@Override` 方法名和局部变量名。
3. **框架契约保留准则**：
   - 若漏洞本身依赖特定框架入口语义（例如 Jenkins `@DataBoundConstructor`、Spring `@RequestMapping`），在未明确替换入口的场景中保留等价框架注解/接口契约（已由 `seed_*_classes` 挂在 `-cp` 上），避免因为删掉注解造成不公平的漏报。

#### C. 即时单类校验工具（`verify_vtest_case`）

生成器每写 1–2 个 `.java` 文件即调用 `verify_vtest_case(case_id, expected_alert, primary_aspect, is_composite, file, class_name, targets, scenario_summary)`：

1. **Schema & 洁净室硬检**：
   - `class_name` 通过中性命名检查且不与 `seed` 原类名重名；
   - `file` 与 `class_name` 匹配；
   - **与 Seed 源码逐行查重门控**：去除空白与注释后，若测试类与 `seed_buggy` / `seed_fixed` 的行级 Jaccard 相似度 $> 0.70$，直接返回 `TOO_SIMILAR_TO_SEED`，强制模型重写业务壳子与控制流。
2. **隔离 `javac` 编译检查（~0.5s）**：
   - 复用 `resolve_classpath_for_sources` 自动解析 JDK 兼容本地 jar + `seed_*_classes` 预编译 stub；
   - 编译失败返回精准 `javac` stderr，单类最多允许 2 次编译修复，仍不过则调用 `skip_vtest_case(case_id, reason)` 跳过，不拖垮整批。

---

### 4.3 Step 3：独立跨模型语义质检器（`critic.py`）

全部单类编译通过后，使用**独立上下文的跨模型 Critic**（看不到生成过程对话历史，仅看到 `vuln_summary`、`seed_buggy`、`seed_fixed` 和待审测试类完整源码）逐类审查，输出结构化 `VTestCriticDecision`：

```python
class VTestCaseVerdict(BaseModel):
    case_id: str
    verdict: Literal["KEEP", "DROP"]
    verified_expected_alert: bool   # Critic 独立判定的真实极性
    polarity_consistent: bool       # 是否与生成标注一致
    clean_room_ok: bool             # 是否充分脱壳、非原 Seed 拷贝
    rationale: str                  # 1-2 句严格基于代码流与安全语义的判定理由
```

**强裁决规则**：

- 仅当 `verdict == "KEEP"` **且** `polarity_consistent == True` **且** `clean_room_ok == True` 时保留；
- **严禁静默翻转标签**（例如标为 TP 但 Critic 发现其实安全，直接 `DROP`，绝不偷偷改成 TN）；
- 典型 `DROP` 条件：
  - TP 实际不可触发（如把 `bash -c` 改成了非 shell 分离参数 `ProcessBuilder(cmd, arg)`，或者误保留了原补丁的有效 barrier，或目标方法退化成空壳/无可达数据流）；
  - TN 实际可被绕过（如 `startsWith` 没做 `normalize()` 或缺少目录分隔符边界、或黑名单替换可双写绕过、或仅对错误变量校验）；
  - 只是把 Seed 改了个变量名，没有实质语义变化。

---

### 4.4 Step 4：冻结建库与 Manifest 规范（`packer.py`）

复用 `PackedVariantDBBuilder` 的冲突隔离打包逻辑，将所有通过 Critic 的测试类按 `tp` / `tn`（或单库 `vtest_all_db`，若存在极少数 jar 版本冲突则自动拆为 `vtest_main_db` + `vtest_iso_*_db`）构建为 **CodeQL 2.23.3** 数据库。

#### 冻结目录结构

```text
experiment/rq1_vtest/
├── benchmark_index.json             # 全基准总索引（CVE 列表、版本、模型信息、锁定时间、整体 SHA256）
├── human_audit/
│   ├── audit_sample_60.csv          # 分层随机抽取的 60 条人工双审模板
│   ├── audit_sample_60_preview.md   # 带完整源码高亮的人工审阅册（便于双人快速核对）
│   └── audit_adjudication.json      # 双人标注结果、Cohen's κ、修订记录
└── cves/
    └── CVE-2022-26049/
        ├── seed_snapshot/           # 所用干净 Seed 副本（供可复现审计）
        ├── src/                     # 所有通过门控的独立 .java 测试源码
        │   ├── tp/
        │   └── tn/
        ├── dbs/
        │   └── vtest_main_db/       # 冻结的 CodeQL 2.23.3 数据库（含 callables 缓存）
        ├── critic_report.json       # Critic 全部裁决与剔除理由
        ├── build_usage.json         # 离线出题与质检的独立模型/Token/耗时账单（与 RQ3 严格隔离）
        └── vtest_manifest.json      # 该 CVE 冻结清单（含每个测试类源码 SHA256 与解析后的 targets）
```

#### `vtest_manifest.json` 核心字段 Schema

```json
{
  "schema_version": "vtest-v1",
  "cve_id": "CVE-2022-26049",
  "cwe_id": "CWE-022",
  "locked": true,
  "locked_at": "2026-12-29T10:00:00Z",
  "builder_model": "<cross_model_id>",
  "critic_model": "<cross_model_id>",
  "codeql_version": "2.23.3",
  "seed_origin": "reused_clean_regen0",
  "seed_version": "<sha256>",
  "databases": {
    "vtest_main": {
      "db_path": "dbs/vtest_main_db",
      "src_root": "src",
      "case_ids": ["TP-01", "TP-02", "...", "TN-01", "..."],
      "callables_path": "dbs/vtest_main_callables.json"
    }
  },
  "cases": {
    "TP-01": {
      "case_id": "TP-01",
      "expected_alert": true,
      "primary_aspect": "propagation",
      "aspects": ["propagation", "sink"],
      "is_composite": true,
      "db_id": "vtest_main",
      "file": "tp/eval/vtest/cve_2022_26049/ArchiveStagingHelper.java",
      "class_name": "ArchiveStagingHelper",
      "source_sha256": "<sha256>",
      "scenario_summary": "Unpacks zip entry via a staging DTO and helper method into a custom File subclass without normalization.",
      "resolved_targets": [
        {
          "seed_file": "tp/eval/vtest/cve_2022_26049/ArchiveStagingHelper.java",
          "class_name": "ArchiveStagingHelper",
          "method": "extractEntry",
          "signature": "extractEntry(ZipEntry, File)",
          "start_line": 28,
          "end_line": 44
        }
      ],
      "human_audit_status": "unreviewed | confirmed | dropped_by_human"
    }
  }
}
```

> **说明**：字段 `primary_aspect` ∈ `{"source", "sink", "propagation", "barrier", "composite"}` 仅作为轻量元数据，**不用于强制出题分桶**，而是在 RQ1 评测后自动生成“基线失败原因归因分布图（Failure Case Breakdown）”。

---

### 4.5 Step 5：60 条分层人工双审与锁库流程（`human_audit.py`）

1. **导出抽样（`sample-audit`）**：
   - 固定随机种子（默认 `--seed 2027`），从全基准所有 `active` 测试类中按 `(expected_alert, cwe_id)` 分层随机抽取 **60 条**（例如 36 TP + 24 TN）；
   - 输出 `audit_sample_60.csv`（含 `rater1_label`、`rater2_label`、`adjudicated_label`、`notes` 空列）及带完整源码与原 CVE 摘要对照的 `audit_sample_60_preview.md`。
2. **回灌与计算一致率（`apply-audit`）**：
   - 读取两位作者填好的标注 CSV，自动计算 **原始一致率（Raw Agreement）**、**Cohen's $\kappa$**、**TP/TN 各自标签准确率**；
   - 若人工审出极少数歧义或极性错误样本，将其在对应 `vtest_manifest.json` 中标记 `human_audit_status = "dropped_by_human"`（**不删文件、只打软删除标记**，保证完整审计链），然后重新计算全基准校验和并写入 `benchmark_index.json` 完成最终锁库。

---

### 4.6 Step 6：统一离线评测器（`evaluator.py`）

输入任意工具（`QLCoder` / `AutoQL-Init` / `AutoQL` / `Official CodeQL` / RQ4 消融组）的 `.ql` 路径与对应 `cve_id`，在 `experiment/rq1_vtest/cves/<cve_id>/` 上执行一次 `codeql database analyze`：

1. **判定口径（严格沿用 `evaluate_query_on_packed_suite`）**：
   - 跳过 `human_audit_status == "dropped_by_human"` 的样本；
   - **TP 样本（`expected_alert = true`）**：调用 `evaluate_seed_side_sarif(..., granularity="function")` 检查告警是否命中该测试类的 `resolved_targets` 方法范围（命中 → `TP`，未命中 → `FN`）；
   - **TN 样本（`expected_alert = false`）**：调用 `evaluate_seed_side_sarif(..., granularity="file")` 检查该测试类**整个文件内**是否零告警（零告警 → `TN`，任何位置报警 → `FP`）；
2. **输出指标**：
   - 单 CVE 明细：`per_case` 状态 + `tp / fp / fn / tn / P / R / F1`；
   - 全局汇总（用于论文 Table 4）：仅在通过原仓库验证的 CVE 上汇总总体 `FP / FN / P / R / F1`（并支持 `--cve-subset` 跑 `Both-Verified Subset` 和 `Strict Disjoint Subset`）；
   - 失败归因汇总（用于 RQ1 Failure Breakdown）：按 `(method, failure_kind[FN/FP], primary_aspect)` 统计各方法失败占比。

---

### 4.7 Step 7：事后重叠审计器（`overlap_audit.py`）

在 AutoQL 主实验完成后独立运行，**定量核验 $\mathcal{V}_{\text{test}}$ 与 AutoQL $\mathcal{V}_{\text{train}}$ 的独立性**（不修改测试集）：

对每个 CVE，将 `experiment/rq1_vtest/cves/<cve_id>/src/` 中的每个测试类与 `autoql_runs/<batch>/runs/*-<cve_id>/variants/packed_*_src/` 中的全部训练变体两两比对，计算两个互补指标：

1. **规范化 Token / AST 结构相似度（`norm_token_jaccard`）**：
   - 去除注释、包名、import 与字符串字面量，将所有非 JDK 标识符归一化为占位符 `ID`，提取 4-gram token 集合计算与同 CVE 任意 `V_train` 文件的最大 Jaccard 相似度；
2. **调用 API 签名重叠度（`api_call_overlap`）**：
   - 提取每个文件调用的 JDK / 第三方库类型与方法名集合（排除基础 `Object`/`String.equals` 等高频方法），剔除 Seed 本身已共有的基础 API 后，计算新增调用 API 集合的 Jaccard 相似度；
3. **审计报告与严格子集输出**：
   - 生成 `overlap_audit_report.json` 与 Markdown 摘要表：汇报全集相似度分布（Mean / Median / P90）及标记 `high_overlap = (norm_token_jaccard >= 0.55 or (api_call_overlap >= 0.70 and same_polarity))` 的比例；
   - 自动导出 `strict_disjoint_case_ids.json`，可直接传给 `evaluator.py --exclude-cases` 一键输出**剔除高相似样本后的严格低重叠子集 F1**，写入论文 RQ1 正文对照。

---

## 5. CLI 接口规划（`autoql_scripts/build_unseen_vtest.py`）

```bash
# 1. 离线批量构建 V_test（跨模型，自动复用 regen_count==0 的干净 Seed，缺失则独立补建）
python autoql_scripts/build_unseen_vtest.py build \
  --cve-list autoql_data/run_batch_cve/final_eval_cves.txt \
  --output-dir experiment/rq1_vtest \
  --reuse-clean-seeds-from autoql_runs/<autoql_main_batch> \
  --builder-model <cross_frontier_model> \
  --builder-base-url-env VTEST_BASE_URL \
  --builder-api-key-env VTEST_API_KEY \
  --target-tp 10 --target-tn 6 \
  --resume

# 2. 导出 60 条分层人工双审包
python autoql_scripts/build_unseen_vtest.py sample-audit \
  --vtest-dir experiment/rq1_vtest \
  --sample-size 60 --seed 2027

# 3. 回灌人工双审结果、计算 Cohen's κ 并锁定基准
python autoql_scripts/build_unseen_vtest.py apply-audit \
  --vtest-dir experiment/rq1_vtest \
  --audit-csv experiment/rq1_vtest/human_audit/audit_sample_60.csv

# 4. 统一评测（支持 QLCoder / AutoQL-Init / AutoQL / Official CodeQL / RQ4 消融）
python autoql_scripts/build_unseen_vtest.py eval \
  --vtest-dir experiment/rq1_vtest \
  --rules-manifest <method_rules_manifest.json> \
  --output-dir experiment/rq1_eval_results/<method_name> \
  --exclude-cases <optional_high_overlap_cases.json>

# 5. 主实验后执行 V_test vs. V_train 事后重叠审计
python autoql_scripts/build_unseen_vtest.py audit-overlap \
  --vtest-dir experiment/rq1_vtest \
  --autoql-batch-dir autoql_runs/<autoql_main_batch> \
  --output-dir experiment/rq1_vtest/overlap_audit
```

---

## 6. 成本、耗时与开发实施计划

### 预估开销（按每条 CVE 目标 16 个测试类估算）

- **单 CVE 离线构建**：Seed 复用（0 调用）+ TP 批生成（~6–10 次调用）+ TN 批生成（~4–6 次调用）+ Critic 质检（1 次调用）+ 单库建库（~15s）≈ **2–4 分钟 / CVE**；
- **60–80 条 CVE 全量冻结库**：约 **3–5 小时**（支持 `--resume` 断点续跑与并发控制），一次性建成后永久复用，不再产生任何构建费用；
- **单方法全量评测耗时**：每 CVE 只需对冻结 `vtest_main_db` 扫 1 次（~8–15s），全部 CVE 评测完约 **10–15 分钟**。

### 分步开发与验证顺序（供后续编码阶段执行）

1. **Phase 1（骨架 + Seed 供给 + 跨模型客户端）**：实现 `schemas.py`、`llm_client.py`、`seed_provider.py` 及单测（验证绝不读取 `.ql` 与 `V_train`、且能正确识别 `regen_count == 0` 与离线补建）；
2. **Phase 2（生成器 + Critic + 打包建库）**：实现 `generator.py`、`critic.py`、`packer.py` 与 `build` 子命令，在 `CVE-2022-26049` 与 `CVE-2022-23457` 两条已跑通的 CVE 上端到端冒烟验证（检查编译通过率、Critic 留存率、DB 建库与 target 解析）；
3. **Phase 3（统一评测 + 重叠审计 + 人工抽检）**：实现 `evaluator.py`、`overlap_audit.py`、`human_audit.py` 及剩余 CLI 子命令，用 `CVE-2022-26049` 的 `AutoQL-Init ($Q_0$)`、`AutoQL (final.ql)` 与 `Official CodeQL` 跑通完整评测与重叠审计闭环；
4. **Phase 4（全量冻结）**：在正式评测 CVE 集上运行 `build` → `sample-audit` → 人工双审 → `apply-audit` 锁库。
