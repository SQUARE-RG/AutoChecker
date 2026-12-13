# AutoQL 变体泛化策略 V2 工程落地方案（MaD 知识引导 + 单侧打包双库架构）

> **文档状态**：已定稿（Finalized v2，待按 Phase 1 启动实施）  
> **上游依据**：[official_test_suites_empirical_analysis.md](file:///root/code_check/doc/design/official_test_suites_empirical_analysis.md)、[variant_generation_strategies.md](file:///root/code_check/doc/design/variant_generation_strategies.md)、[官方query套件映射关系.md](file:///root/code_check/doc/design/官方query套件映射关系.md)  
> **目标代码库**：`src/autoql/variant_gen/`、`src/autoql/query_agent/`

---

## 一、方案核心变更与设计决策总览

在现有 `variant_gen`（`SeedAgent` + `AlignmentRouterAgent` + 双锁死门控 + `Dim 1/Dim 2`）底座之上，V2 方案做 **5 项关键升级**，在保持建库与评估耗时可控的前提下，将变体能力从“固定原 API 的 2 个结构维度”升级为“**面向 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 四要素的 13 条单标签实操策略 + MaD 领域知识引导**”：

| 决策项 | V1 现状 | V2 升级方案 | 核心收益 |
| :--- | :--- | :--- | :--- |
| **1. 策略范围与粒度** | 仅实现 `Dim 1`（改名）、`Dim 2`（跨函数）；`Dim 3/4` 占位 | 落地 **$\mathcal{S}/\mathcal{K}/\mathcal{P}/\mathcal{B}$ 共 13 条单标签策略**（拆分 `V-K1` 为 `V-K1a/K1b`、`V-P3` 为 `V-P3a/P3b`）；**$\mathcal{C}$ 类一期暂缓**（保留注册位，默认 `N/A`）；取消独立 `Dim 1`，改由所有变体类默认使用**中性命名**免费覆盖 | 每条策略预期标签唯一（纯 `TP` 或纯 `TN`），失败即可精确归因；省去 1 次低收益的独立改名 Agent 与双库开销 |
| **2. 跨入口 / 跨库知识源** | 禁止修改底层 API，无法检验 `Source`/`Sink` 泛化 | 构建离线 **CodeQL MaD 知识索引**（解析本机 548 个 `.model.yml`），按“反查 `kind` → 同 `kind` 扩展 → 交集过滤（JDK ∪ 本机 `.m2` 兼容版本）”为 `VariantAgent` 提供 100% 精确签名与参数槽位 | 消灭 LLM 编造 API 签名；自动防跨契约越界（如 `ZipEntry` 不被错换成 HTTP）；零泄露官方测试集 |
| **3. 变体编译与建库机制** | 坚持 `javac @argfile` 真实编译，但按维度各自建独立 `(buggy, fixed)` 双库 | **坚持 `javac @argfile` 真实编译（绝不用 `--build-mode=none`）**；在 `m2_jar_index` 中补齐 **Jar 字节码主版本号过滤**；先逐文件单编校验，合格后再按基准侧**合并打包为 2 个小 DB**（`variants_from_buggy_db` + `variants_from_fixed_db`） | 类型继承链与 MaD 签名 100% 真实有效；8~10 个变体总计仅建 **2 个小 DB**，每轮修复仅跑 **2 次 `codeql analyze`**（耗时与 V1 单维度相当） |
| **4. 变体建模范式** | 每个维度强行成对生成 `(v_buggy, v_fixed)` | **保留成对锁死 `(seed_buggy, seed_fixed)` 作为忠实锚点**；所有泛化变体统一为**单侧单标签变体单元**；特别支持**纯删除修复 CVE**（如 `CVE-2022-25842`、`CVE-2020-2261`）直接基于 `seed_buggy` 构造 `V-B1 (TN)` | 逻辑贴合反事实负例（`V-S2`/`V-K3`）与对抗假修复（`V-B2`/`V-B3`）；解决纯删除修复缺少 Sanitizer 验证的盲区 |
| **5. 质量与防漂移护栏** | 依赖 `Dim 1/2` 确定性自检 | 增加 **StrategyPlanner（每 CVE 精选 5–8 条高价值策略）** + **`V-B1`/`V-B2` 受控模式库** + **独立 VariantCritic 语义复核** + **原库告警膨胀门控** + **Precision 优先平局择优** | 压低 LLM 标错 `TP/TN` 导致的标签噪声；防止过度泛化引发原仓库误报爆炸 |

---

## 二、一期落地的 13 条单标签实操策略规范

> **通用底座约束（所有变体强制遵守，替代原独立 `Dim 1`）**：每个变体均写为独立的 `.java` 顶层类（保留原 `package` 以兼容 `-cp` 同包可见性），类名固定采用中性前缀（如 `VarVS2_BenignInput.java`、`VarVK2_NioFileWrite.java`），严禁复用原仓库业务类名、原非 `@Override` 方法名，且严禁出现 `Buggy`/`Fixed`/`Vuln`/`Safe`/`Good`/`Bad` 等泄露极性的命名。

| 编号 | 策略名称 | 类别 | 默认基准侧 | 预期标签 | MaD 知识支持 | 适用条件 / 跳过条件 | 失败时给 `QueryAgent` 的精确诊断 |
| :--- | :--- | :---: | :---: | :---: | :--- | :--- | :--- |
| **`V-S1`** | 更换同契约输入入口与对象写法 | $\mathcal{S}$ | `buggy` | **`TP`** | 按 Source 语义二分：① 通用不可信输入代理（含框架私有入口 + 通用注入 Sink）→ 查 `sourceModel` 换 `args[]`/`HttpServletRequest` 等通用入口；② 专项载体源（如 `ZipEntry`/`password`/`Throwable`）→ 仅限同载体族（如 `ZipEntry`→`JarEntry`/`ArchiveEntry`） | 仅在同语义边界内存在替代入口/写法时启用；纯零跳 API 或无合理替代时标 `N/A` | `[V-S1 \| FN]` Source 绑定了单一框架入口或对象实例化写法，应扩展覆盖同类不可信输入源或同载体父接口/抽象契约 |
| **`V-S2`** | 替换为安全输入（无害对照） | $\mathcal{S}$ | `buggy` | **`TN`** | 无（确定性替换为常量/本地可信值/非敏感字段） | **通用必选**（数据流/污点类几乎 100% 适用） | `[V-S2 \| FP]` Query 未验证数据来自不可信/敏感源，退化为“见到 Sink 就报”或 Source 范围过宽（含常量/无害变量） |
| **`V-K1a`** | 同族重载与危险参数位轮换 | $\mathcal{K}$ | `buggy` | **`TP`** | 查 `sinkModel` 同 `(pkg, type, kind)` 的兄弟签名 / 参数槽位 | 当 Sink 类存在其他危险重载或 `this`/次要参数槽位时启用；单方法单参类标 `N/A` | `[V-K1a \| FN]` Sink 死锁了单一方法签名或固定参数下标（如只认 `getArgument(0)`），应覆盖同族危险重载与对应槽位 |
| **`V-K1b`** | 自定义子类或接口实现多态调用 | $\mathcal{K}$ | `buggy` | **`TP`** | 优先挑 `subtypes=True` 的核心 Source/Sink 类型 | 核心类为非 `final` 类或接口时启用；全 `final`/纯静态工具类标 `N/A` | `[V-K1b \| FN]` 类型匹配只认单一具体类，漏掉了继承链（应使用 `getASourceSupertype*()` / `getAnAncestor()`） |
| **`V-K2`** | 换用等价标准库或兼容三方库 | $\mathcal{K}$ | `buggy` | **`TP`** | 查 `sinkModel` 同 `kind` 跨 `package` ∩ `JDK ∪ m2[major<=jdk]`（优先 JDK 内置切换） | 属于通用安全原语（文件/命令/SQL/日志/HTTP/XML/反序列化等）且存在兼容等价库时启用；项目独有业务逻辑标 `N/A` | `[V-K2 \| FN]` Sink 只覆盖原仓库使用的单一库 API，在等价标准库危险操作上漏报，请扩展 Sink 覆盖同类危险 API 族 |
| **`V-K3`** | 同一 API 改用安全参数位/重载/子类 | $\mathcal{K}$ | `buggy` | **`TN`** | 参考 `sinkModel` 非危险参数位 / 安全重载 | 当 Sink 存在无害参数角色（如非 Shell `ProcessBuilder("cmd", arg)`、模板上下文、Query 参数）或安全重载时启用；否则 `N/A` | `[V-K3 \| FP]` Sink 笼统匹配了 `getAnArgument()` 或整个调用，未区分危险参数位与安全参数位/安全重载 |
| **`V-P1`** | 跨方法、对象字段与回调传递 | $\mathcal{P}$ | `buggy` | **`TP`** | 可选（纯 Java 改写；沿用规则 A，循环局部算术题仅拆数据提供方） | **通用必选**（数据流型必选；不可拆极简 2 行局部惯用法标 `N/A`） | `[V-P1 \| FN]` 漏洞检测仅限单函数局部流，跨辅助方法/字段/Lambda 后断流，请改用全局跨过程数据流/污点追踪并补全字段流 |
| **`V-P2`** | 经集合、数组、字符串或流包装传递 | $\mathcal{P}$ | `buggy` | **`TP`** | 可参考 `summaryModel` 常见 JDK 包装器 | 涉及字符串/字节/对象传递时启用（数据流类普遍适用） | `[V-P2 \| FN]` 传播模型无法穿透常见容器（`List`/`Map`/数组）、`StringBuilder`/`String.format` 或流包装，请确认使用污点传播并补齐必要额外传播步 |
| **`V-P3a`** | 链式拆行加干扰 / 事后状态覆写 | $\mathcal{P}$ | `buggy` | **`TP`** | 无（纯 Java AST/状态改写） | 存在链式构造或可变对象 setter 时启用；否则 `N/A` | `[V-P3a \| FN]` 规则死匹配了紧邻链式 AST 结构，或未追踪先安全构造、后 setter 覆写的状态变化 |
| **`V-P3b`** | 安全校验/配置放在危险触发之后 | $\mathcal{P}$ | `fixed` | **`TP`** | 无（确定性语句顺序倒置） | `seed_fixed` 通过前置检查/配置修复且未删除目标方法时启用；纯删除修复标 `N/A` | `[V-P3b \| FN]` Barrier 未校验“检查必须在控制流上先于 Sink 生效”，导致先触发后检查也被放行，请改用控制流支配关系确保先检后用 |
| **`V-B1`** | 替换为等价安全修复或跨方法守卫 | $\mathcal{B}$ | `fixed`<br>*(纯删除修复用 `buggy`)* | **`TN`** | 无（受控安全修复模式库约束） | **通用必选**（有修复逻辑时改写 `seed_fixed` 抽跨方法 `validate()` 或换标准等价修复；**纯删除修复时直接给 `seed_buggy` 加标准有效防御**） | `[V-B1 \| FP]` Barrier 过拟合了原补丁的单一写法或私有函数名，无法识别跨方法校验或等价标准安全修复，请抽象为通用安全防御识别 |
| **`V-B2`** | 构造有缺陷的“假净化”或脆弱白名单 | $\mathcal{B}$ | `fixed` | **`TP`** | 无（受控假净化模板库约束，防标错标签） | `seed_fixed` 包含净化、解码、前缀/边界检查或白名单时启用；纯删除修复或无匹配安全模板时标 `N/A` | `[V-B2 \| FN]` Barrier 写得过于宽松（见 `replace`/`startsWith`/`contains` 即放行），被不完整/可绕过的假净化骗过，请收紧屏障充分性条件 |
| **`V-B3`** | 破坏校验控制流或校验无关变量 | $\mathcal{B}$ | `fixed` | **`TP`** | 无（确定性 CFG/变量绑定破坏：删 `return`/`throw` 穿透、分支写反、删半边 `&&`、或只校验无关变量 `otherObj`） | `seed_fixed` 包含 `if` 条件守卫时**必选**；纯删除修复标 `N/A` | `[V-B3 \| FN]` Barrier 仅做了方法级粗放免检，未将守卫绑定到流向 Sink 的具体变量及正确的支配分支极性（`branch = true/false`） |

> **关于 $\mathcal{C}$ 类（`V-C1`、`V-C2`）**：在策略注册表 `STRATEGY_REGISTRY` 中保留元信息，但一期置为 `enabled=False`（自动记 `DEFERRED / N/A`）。待当前批次在 RQ1 上验证收益后，若后续扩展到 XXE / 反序列化 / Android / TLS 配置型 CVE，再直接开启并实现。

---

## 三、端到端系统架构与运行流水线

完全复接现有 [graph.py](file:///root/code_check/src/autoql/query_agent/graph.py) 的状态机（原仓库验证 → `SeedLock` 锚点对齐 → 变体套件构建与锁死 → 候选打分与语义修复 → 单调 `best_query` + 早停/回滚），仅升级 `variant_gen` 内部引擎：

```mermaid
flowchart TD
    Q0["候选 Query 通过原全仓库 (buggy_db / fixed_db)"] --> SAlign["Step 0: Seed 双库锚点对齐 & 锁定<br/>(seed_lock.json — 现有逻辑完全复用)"]
    SAlign -->|"已对齐且尚无 suite_lock"| Planner["Step 1: StrategyPlanner (1 次结构化 LLM + MaD 反查)<br/>• 从 seed_buggy 反查 MaD kind<br/>• 结合 m2_jar_index (major<=jdk) 预筛可编译候选 API<br/>• 从 13 条策略中精选 5–8 条高置信策略 (其余标 N/A)"]

    Planner --> SideB["Step 2A: Buggy-Base Batch VariantAgent<br/>(处理 V-S1/S2, V-K1a/K1b/K2/K3, V-P1/P2/P3a, 纯删除 V-B1)<br/>每写完 1 个 Var_*.java 即调 verify_single_variant (0.5s javac)"]
    Planner --> SideF["Step 2B: Fixed-Base Batch VariantAgent<br/>(处理 V-B1/B2/B3, V-P3b)<br/>每写完 1 个 Var_*.java 即调 verify_single_variant (0.5s javac)"]

    SideB --> Critic["Step 3: 独立 VariantCritic 轻量复核 (1 次 LLM)<br/>核验每个编译通过变体的 TP/TN 标签忠实性，存疑直接剔除"]
    SideF --> Critic

    Critic --> Pack["Step 4: 双基座合并打包建库 (ThreadPool 并行 ~12s)<br/>• variants_from_buggy_db (挂 vul -cp ∪ 新增兼容 jar)<br/>• variants_from_fixed_db (挂 fix -cp ∪ 新增兼容 jar)<br/>• 极少数 jar 冲突变体自动退回独立小 DB<br/>• 跑 verify_seed.ql 解析并冻结 variant_suite_lock.json"]

    Pack --> Eval["Step 5: 候选 Query 评估 (并行跑 2 次 codeql analyze ~10s)<br/>按每个变体单元的 (file, class, method, expected_alert) 逐条判 PASS/FAIL"]

    Eval -->|"全部通过"| Done["输出最终 final.ql (Stop Point 1)"]
    Eval -->|"存在 FN / FP"| FB["生成脱敏的策略级诊断反馈<br/>(不泄露变体源码，防止 Query 背变体)"]
    FB --> Repair["QueryAgent semantic_repair (以 best_query 为基座)"]
    Repair --> OrigGate["回放原全仓库硬门控 + 原库告警膨胀检查"]
    OrigGate -->|"通过原库"| Eval
    OrigGate -->|"退化"| Rollback["回滚 best_query 并重试 / 早停"]
```

---

## 四、核心技术模块详细设计

### 4.1 离线 MaD 知识库与 JDK 主版本 Jar 过滤（`mad_index.py` + `seed_extractor.py` 增强）

#### 1. `m2_jar_index.json` 补齐字节码版本号（改动 `seed_extractor.py`）
- 在 `_index_jar_classes`（[seed_extractor.py](file:///root/code_check/src/autoql/variant_gen/seed_extractor.py#L94-L110)）扫描每个 `.jar` 时，顺手读取该 jar 内前若干个 `.class` 文件的前 8 字节（`struct.unpack('>HH', data[4:8])` 取出 `minor, major`），记录 `jar_max_major[jar_path] = max_major`（例如 JDK 8 = `52`、JDK 11 = `55`、JDK 17 = `61`、JDK 21 = `65`）。
- 升级 `_pick_best_jar(..., target_jdk_major=None)`：
  - 硬过滤掉 `jar_max_major > target_jdk_major` 的高版本不兼容 Jar；
  - 若同一类仅有高版本 Jar，直接视为不可用（避免编译期 `class file has wrong version`）。

#### 2. 离线 MaD 索引器（新增 `src/autoql/variant_gen/mad_index.py`，0 LLM）
- 首次运行自动扫描 `/root/code_check/reference/codeql/java/ql/lib/ext/**/*.model.yml`（548 个文件），解析并缓存到 `/root/code_check/.cache/codeql_mad_index.json`（按文件 mtime/数量校验缓存有效性）：
  ```json
  {
    "schema_version": 1,
    "source_models": [
      {"pkg": "javax.servlet.http", "type": "HttpServletRequest", "subtypes": true, "method": "getParameter", "sig": "(String)", "ext": "", "output": "ReturnValue", "kind": "remote"}
    ],
    "sink_models": [
      {"pkg": "java.io", "type": "FileOutputStream", "subtypes": true, "method": "FileOutputStream", "sig": "(File)", "ext": "", "input": "Argument[0]", "kind": "path-injection"}
    ],
    "summary_packages": ["java.lang", "java.util", "java.io", "java.nio.file"]
  }
  ```
- 提供 2 个确定性检索函数（既供 `StrategyPlanner` 预查询，也可作为只读工具挂给 `VariantAgent`）：
  1. `lookup_mad_kind(calls: list[tuple[str, str, str]]) -> dict`:
     - 根据 `seed_buggy` 中出现的 `(package, type, method)`（或简短类名+方法名）反查命中的 `sourceModel` / `sinkModel` 条目及对应的 `kind`。
     - **Source 语义二分准则（防越界 + 保泛化）**：
       1. **通用不可信输入代理（Untrusted User-Input Proxy）**：当原 Source 表达的是“外部攻击者可控用户输入”（如 Web/CLI/RPC 入口或 Jenkins `@DataBoundConstructor` 等框架配置绑定入口），且 Sink 命中通用注入类 `sinkModel`（`command-injection`、`sql-injection`、`request-forgery` 等）时，**允许并鼓励** `V-S1` 替换为标准通用入口（如 `main(String[] args)`、`HttpServletRequest.getParameter`、`Socket`），驱动 Query 覆盖 `原框架 Source ∪ 通用外部 Source`；
       2. **专项语义载体源（Domain-Specific Artifact Source）**：当原 Source 本身即构成漏洞定义（如 `ZipEntry.getName()` 归档条目、`password` 敏感凭据、`Throwable.getMessage()` 异常信息、`java.io.tmpdir` 临时目录）时，**严格禁止**替换成普通 `HttpServletRequest`，`V-S1` 只允许在同载体族内替换（如 `ZipEntry` → `JarEntry`/`ArchiveEntry`、`password` → `authToken`/`secret`）。
  2. `find_compatible_mad_candidates(extensible, kind, *, target_jdk_major, jar_index, jar_majors, mode, orig_pkg="", orig_type="", limit=12)`:
     - `mode="sibling_overload"`（服务 **`V-K1a`**）：筛选同 `(orig_pkg, orig_type)`、同 `kind`、但不同 `sig` 或不同 `input` 槽位的条目；
     - `mode="subtype_capable"`（服务 **`V-K1b`**）：筛选 `subtypes == True` 的条目；
     - `mode="cross_library"`（服务 **`V-K2`** / **`V-S1`**）：筛选不同 `pkg`（或不同 `type`）、同 `kind`、且满足 `pkg.startswith(("java.", "javax.")) or exists_compatible_jar(pkg, type, target_jdk_major)` 的条目；排序时 **JDK 标准库置顶**，其次按干净 API Jar（避开 fat/shaded/test jar）排序。

---

### 4.2 前置策略规划器（`StrategyPlanner`，新增 `src/autoql/variant_gen/strategy_planner.py`）

为什么需要一个独立的轻量规划器（单次 structured-output LLM 调用，无多轮工具循环，费用 < ¥0.03）？
- 避免每个 CVE 盲目跑满 13 条策略导致超时和低质量强凑变体；
- 在生成代码之前，把 `MaD 预查结果` + `原修复类型（普通修复 vs 纯删除修复）` + `目标 JDK 版本` 统筹成一份精确的 **`VariantPlan`**：

```python
class PlannedVariantItem(BaseModel):
    strategy_id: StrategyId               # 'V-S1' .. 'V-B3'
    applicable: bool
    skip_reason: str | None = None
    base_side: Literal['buggy', 'fixed']  # 纯删除修复的 V-B1 设为 'buggy'
    expected_alert: bool                  # 强校验与 STRATEGY_REGISTRY 固定极性一致！
    variant_class_name: str               # 中性类名，如 'VarVK2_NioArchiveWriter'
    mutation_plan: str                    # 1-2 句具体改写指令（含选定的 MaD 签名）
    selected_mad_api: str | None = None   # 若使用 MaD 推荐 API，记录精确签名

class VariantPlan(BaseModel):
    cve_id: str
    detected_source_kind: str | None
    detected_sink_kind: str | None
    fixed_is_pure_deletion: bool
    items: list[PlannedVariantItem]       # 固定覆盖全部 13 条，其中 applicable=True 控制在 5–8 条
```

- **8 槽位确定性筛选决策树与二选一规则**：
  面对 13 条策略，规划器遵循固定三梯队决策树收束到 **≤ 8 条**，并在配额紧张时执行 **2 组显式优先级二选一**（① `V-K2` 优先于 `V-K1a`；② `V-B3` 优先于 `V-P3b`）：

```mermaid
flowchart TD
    Start["输入: vuln_spec + 锁定 (seed_buggy, seed_fixed) + MaD 反查结果"]

    subgraph T1["第 1 梯队: 4 条通用底盘槽 (2 TN + 2 TP, 几乎必选)"]
        S2["槽 1: V-S2 (TN) 安全常量/无害源对照"]
        B1["槽 2: V-B1 (TN) 等价安全修复/跨方法 validate<br/>(普通修复改 fixed; 纯删除修复改 buggy)"]
        P1["槽 3: V-P1 (TP) 跨方法/字段/回调传递"]
        KMain{"槽 4 (二选一): MaD 存在跨库兼容 Sink?"}
        KMain -->|是| K2["V-K2 (TP) 跨库/JDK 等价 Sink"]
        KMain -->|否| K1a["V-K1a (TP) 同族重载/危险槽位"]
    end

    subgraph T2["第 2 梯队: 2–3 条高判别特征槽 (按 CVE 特征触发)"]
        FixType{"原补丁是否包含 if 条件守卫?"}
        FixType -->|"是 (非纯删除)"| B3["槽 5: V-B3 (TP) 破坏控制流/错误变量绑定<br/>(二选一优先替代 V-P3b)"]
        FixType -->|"否 (纯删除/删行)"| SkipB["V-B3 / V-B2 / V-P3b 均标 N/A"]

        SrcType{"是否存在合理替代源?"}
        SrcType -->|"是 (按 Source 二分准则)"| S1["槽 6: V-S1 (TP) 更换输入入口/写法"]
        SrcType -->|否| SkipS1["V-S1 标 N/A"]

        SafeSlot{"Sink 是否有安全参数位/非 Shell 用法?"}
        SafeSlot -->|是| K3["槽 7: V-K3 (TN) 同 API 安全参数位/重载"]
        SafeSlot -->|否| SkipK3["V-K3 标 N/A (槽位让给第 3 梯队)"]
    end

    subgraph T3["第 3 梯队: 剩余 1–2 个弹性槽按优先级依次递补 (凑满 8 条即止)"]
        Fill["递补顺序:<br/>1. V-P2 (TP) 容器/StringBuilder/流包装<br/>2. V-B2 (TP) 假净化/脆弱白名单 (仅命中受控模板时)<br/>3. V-K1b (TP) 子类/接口多态 (核心类非 final 时)<br/>4. V-K1a (TP) 同族重载 (若槽 4 已选 V-K2)<br/>5. V-P3b (TP) 先触发后检查 (仅非纯删除)<br/>6. V-P3a (TP) 链式拆行/事后篡改"]
    end

    Start --> T1 --> T2 --> T3
```

- **典型 CVE 决策树分配示例**：
  - `CVE-2022-25842`（ZipSlip 纯删除修复）→ **7 条**（5 TP + 2 TN）：`V-S2, V-B1[buggy], V-P1, V-K2, V-S1(JarEntry), V-P2, V-K1b`；
  - `CVE-2022-32287`（ZipSlip 守卫修复）→ **8 条**（6 TP + 2 TN）：`V-S2, V-B1, V-P1, V-K2, V-B3, V-S1, V-P2, V-B2(漏斜杠)`；
  - `CVE-2020-2261`（Jenkins CMDi 纯删除修复）→ **7 条**（4 TP + 3 TN）：`V-S2, V-B1[buggy], V-P1, V-K2, V-S1(args[]/HTTP), V-K3(非Shell), V-P2`；
  - `CVE-2025-26795`（SensitiveLog 删行修复）→ **6 条**（4 TP + 2 TN）：`V-S2, V-B1[buggy], V-P1, V-K2, V-S1(authToken), V-P2`。

- **规划器硬性校验（Pydantic Validator）**：
  1. `expected_alert` **不允许 LLM 自由发挥**，必须严格等于 `STRATEGY_REGISTRY[strategy_id].expected_alert`（彻底消除标签极性写反）；
  2. 当 `fixed_is_pure_deletion == True` 时，自动强制 `V-P3b`/`V-B2`/`V-B3` 为 `applicable=False`，并强制 `V-B1` 的 `base_side='buggy'`；
  3. 强制 `applicable=True` 的条目总数 ≤ `limits.variant_max_active_strategies`（默认 **8 条**），且至少包含 2 条 `TN` 变体（优先保 `V-S2`、`V-B1`）与 3 条 `TP` 变体（优先保 `V-P1`、`V-K2`/`V-K1a`、`V-B3`），防止正负严重失衡；
  4. 所有 `variant_class_name` 去重且通过中性命名正则检查（禁止含 `Buggy`/`Fixed`/`Vuln`/`Safe`/`Good`/`Bad` 或原目标类名）。

---

### 4.3 按基准侧分批生成 + 单文件 `javac` 预编门控

为避免跑 8 次独立 DeepAgent 带来的高昂调用与耗时开销，将 `VariantPlan` 中 `applicable=True` 的条目按 `base_side` 分为至多 **2 组**（`buggy` 组与 `fixed` 组），并行或顺序启动至多 **2 个 `BatchVariantAgent`**（复用现有 [variant_agent.py](file:///root/code_check/src/autoql/variant_gen/variant_agent.py) 的 `DeepAgent` + `VariantWorkspaceBackend` + `VariantPolicy`）：

1. **隔离写入目录**：
   - `buggy` 组仅可写 `/work/variants/from_buggy_src/<orig_pkg_dirs>/<VariantClassName>.java`；
   - `fixed` 组仅可写 `/work/variants/from_fixed_src/<orig_pkg_dirs>/<VariantClassName>.java`；
   - 只读挂载 `/seed_buggy` 和 `/seed_fixed`。
2. **新增核心工具：`verify_single_variant(unit_spec)`**（替代原先一次性建双库的重型工具）：
   - Agent 每写完 **1 个策略的 `.java` 文件**（如 `VarVK2_NioArchiveWriter.java`），立即调用 `verify_single_variant`：
     1. **Schema 校验**：核对 `strategy_id`、`expected_alert`、`base_side`、`targets`（非空，且文件名与 `public class` 名匹配）；
     2. **中性命名与差异检查**：禁止复用原目标类名，源码不得与原 seed 相同，保留原 `package`；
     3. **单文件增量 `javac` 编译（~0.5 秒）**：只编译这 1 个 `.java` 文件，使用 `resolve_classpath_for_sources`（带 `target_jdk_major` 过滤 + 最多 3 轮缺类自动补 Jar）；
     4. **策略级轻量确定性静态自检（0 LLM）**：
        - `V-P1`：源码中必须新增至少 1 个原 Seed 不存在的辅助方法/Lambda/内部类；
        - `V-S2`：相对原 Seed 确实替换/移除了原始污点调用；
        - `V-K1b`：源码中必须出现 `extends ` 或 `implements ` 声明新子类型；
        - `V-B3`：相对 `seed_fixed` 确实修改了条件守卫/移除 `return`/`throw` 或引入了额外变量。
     5. **通过即登记**到 `verified_units[strategy_id]`（记录其验证通过的源码路径与独立 `cp_entries`）；若单个变体经过 2 次修正仍编译失败，Agent 可调用 `skip_variant(strategy_id, reason)` 优雅跳过该条，**绝不拖垮同侧其他策略！**
3. **内置受控安全/假净化知识卡片（专防 `V-B1` / `V-B2` 幻觉标错标签）**：
   - 在 `fixed` 组（及纯删除修复 `V-B1`）的 System Prompt 中嵌入一份精简的 **Verified Safe vs Flawed Pattern Cheat-Sheet**（覆盖路径/归档、命令执行、SQL、日志/敏感数据、XSS、SSRF、整型溢出 7 大高频类），明确标红易错雷区，例如：
     - 路径穿越：`Path.normalize().startsWith(basePath)`（`Path` 重载）是 **`TN`（真安全）**，严禁作为 `V-B2` 假修复；`String.startsWith(baseStr)` 漏加 `File.separator` 或跳过了 `normalize()`/`getCanonicalPath()` 才是 **`TP`（假修复）**。
     - 命令注入：无 Shell 的参数化 `new ProcessBuilder("/usr/bin/tool", arg)` 是 **`TN`（真安全）**；带 Shell 的 `new ProcessBuilder("bash", "-c", "echo " + arg)` 仍是 **`TP`**。

---

### 4.4 独立 `VariantCritic` 语义复核（防标签噪声最后一道闸门）

在所有单文件 `javac` 通过的变体打包建库**之前**，执行 **1 次独立、无工具循环的 `VariantCritic` LLM 审核**（将原 `vuln_spec`、`seed_buggy`/`seed_fixed` 与本轮生成的 5–8 个小变体源码一次性打包审阅，费用 ~¥0.04）：
- 逐条核对 3 个问题：
  1. `expected_alert == True` 的变体是否**真正保持了漏洞可利用性**（有没有不小心修好了）？
  2. `expected_alert == False` 的变体是否**真正彻底安全**（有没有留下明显绕过，如 `String.startsWith` 漏斜杠）？
  3. 声明的 `targets` 方法是否确实是漏洞/校验发生的核心方法？
- **宁缺毋滥原则**：返回 `KEEP` 或 `DROP(reason)`；任何被判 `DROP` 的存疑变体直接移出打包列表，不进入后续建库与打分（绝不让 1 个假标签把 `QueryAgent` 往错的方向带偏）。

---

### 4.5 双基座打包建库与类路径冲突隔离（`PackedVariantBuilder`）

通过 `javac` 预编与 `VariantCritic` 复核的变体单元，按 `base_side` 合并打包成 CodeQL 数据库：

1. **常规合库路径（95% 情形，总共仅建 2 个小 DB）**：
   - 将 `base_side == 'buggy'` 的全部保留变体 `.java` 拷贝到 `variants/packed_buggy_src/`，合并各自验证过的 `cp_entries` 去重，先做一次整体 `javac @argfile` 核验；
   - 若整体 `javac` 通过 → 一次 `codeql database create --language=java --command="javac @argfile"` 生成 **`variants/packed_buggy_db`**；
   - 同理并行生成 **`variants/packed_fixed_db`**（2 线程并行，实测总耗时仅 **10–15 秒**）。
2. **类路径冲突自动隔离兜底（防不同版本三方 Jar 打架）**：
   - 若某侧合并 `cp_entries` 后整体 `javac` 失败（典型原因：某个 `V-K2` 变体引入的三方库版本与原仓库自身 Jar 发生同包类冲突），自动按“二分/逐个剥离新增外部 Jar 的变体”定位冲突变体：
     - 将该冲突变体单独剥离到一个独立小 DB `variants/isolated_<strategy>_db`（用其单文件验证时已通过的独立 `cp_entries` 建库）；
     - 其余无冲突变体仍打包进 `packed_<side>_db`。
3. **一次性解析并永久冻结 `variant_suite_lock.json`**：
   - 在每个建好的 DB 上跑一次轻量 `verify_seed.ql`，为每条变体解析出精确的 `resolved_targets`（`file`, `class_name`, `method`, `signature`, `start_line`, `end_line`）并核实非空方法体；
   - 落盘至 `variants/variant_suite_lock.json` 并永久锁死（后续所有候选 Query 复用同一套冻结变体 DB，绝不重建）。

---

### 4.6 评估判分、原库误报门控与脱敏反馈协议

#### 1. 并行评估与单元级判分（改造 `variant_evaluator.py`）
- 每次评估新候选 Query 时，并行对 `packed_buggy_db`、`packed_fixed_db`（以及极少数冲突隔离 DB）执行 `codeql database analyze`（**通常仅 2 次 analyze，总计 ~8–15 秒**）。
- 复用现有 [seed_alignment.py](file:///root/code_check/src/autoql/variant_gen/seed_alignment.py#L65-L160) 的 `evaluate_seed_side_sarif` 解析 SARIF 告警落点，再按每个变体单元的 `file` / `class_name` / `signature` 切分归属：
  - **`expected_alert == True`（`TP` 变体）**：该单元声明的目标方法集合中有任一方法命中告警 → **`PASS`**；否则 → **`FAIL (FN)`**。
  - **`expected_alert == False`（`TN` 变体）**：该单元对应的**整个变体文件/类内均无任何告警** → **`PASS`**（严格判定，防止告警漂移到该变体类里的辅助方法被漏判为通过！）；否则 → **`FAIL (FP)`**。

#### 2. 单调择优排序与原库误报膨胀熔断（微调 `graph.py`）
- **原库误报膨胀熔断门控（Anti-Overgeneralization Circuit Breaker）**：
  - **为什么需要**：候选 Query 在 50 行变体集上刷高分时，可能靠“把规则放太宽”作弊——此时在原仓库（尤其是纯删除修复）上依然可能 `verified=True`，但在原仓库其他无关文件里狂报上百条误报。
  - **温和熔断线**：记录 `target_only_verified.ql`（初始过原库的 `Q0`）在原仓库 `buggy_db` / `fixed_db` 上的非目标告警基线 `base_nt`。仅当后续候选的非目标告警数出现离谱暴涨——超过 **`max(base_nt * 5 + 20, 50)`**（例如 `IoTDB` 允许从 5 条正常涨到 45 条而不误杀顺带检出的同源隐患，但暴涨到 100+ 立即熔断）——才拒绝刷新 `best_query`，并反馈给 `QueryAgent` 要求在不引发原库误报雪崩的前提下完成泛化。
- **Precision 优先的 `_query_rank` 排序键**（未超熔断线时，噪声多少仅作为平局软偏好）：
  ```python
  rank = (
      1 if anchor_aligned else 0,
      passed_variants,          # 总通过变体数（TP + TN）
      passed_tn_variants,       # 同总分时优先选 TN 通过更多（精度更高）的 Query
      -orig_non_target_alerts,  # 再平局则选原库噪声更少的 Query
  )
  ```

#### 3. 脱敏抽象反馈协议与标准库边界（严防背变体 / 抄官方 Query）
- **标准库使用边界（对照组与实验组 100% 公平）**：
  - **硬红线（防抄整条官方 Query）**：在 `extract_query` / 编译前阶段用确定性正则禁止 `import semmle.code.java.security.<Xxx>Query`（不允许直接引用整条官方现成查询配置）；
  - **允许使用基础组件**：允许 `QueryAgent` 自主选用 `codeql/java-all` 的标准基础原语（`ExternalFlow::sinkNode`、`FlowSources`、`Sanitizers`/`PathSanitizer`、`Guards`、`TaintTracking::Global`），对照组 Baseline 与 V2 权限完全一致。
- **抽象语义反馈（不喂答案代码）**：回传给 `QueryAgent` 的 `variant_feedback.txt` **严禁包含变体 `.java` 源码全文、变体类名/方法名，也不在反馈中硬塞 `sinkNode(sink, "path-injection")` 之类的具体答案代码**，仅传递行为与抽象安全语义诊断（由 `QueryAgent` 自主决定手写扩展或检索标准库）：
```text
GENERALIZATION VARIANT EVALUATION (5/7 applicable strategies passed: TP 3/4, TN 2/3).
Your query passed the original repository and locked minimal seed anchor, but failed on the following generalization checks:

1. [V-K2 | FAIL (FN) | Sink 跨库等价覆盖不足]
   - 变体意图：保持漏洞根因不变，将文件写入汇聚点替换为等价 JDK 标准库 API（java.nio.file.Files.newOutputStream）。
   - 诊断建议：当前 Sink 谓词只覆盖了原仓库使用的单一文件写入 API，请扩展 Sink 逻辑以覆盖标准库中同类文件写入操作。

2. [V-B1 | FAIL (FP) | 等价安全防御未识别]
   - 变体意图：采用跨方法抛异常校验 helper（先路径规范化再做前缀包含检查）替代原补丁写法。
   - 诊断建议：当前 Barrier 仅匹配同函数内的单一校验形式，无法识别跨过程校验或其他等价标准路径防御；请泛化 Barrier 使其支持跨过程与多种等价安全校验。
```

---

## 五、代码改动清单（保持向下兼容）

通过 CLI 开关 `--variant-mode {v1,v2}`（默认先保留 `v1` 兼容旧单测，验证稳定后切默认 `v2`）平滑演进，**不破坏现有 138 项单元测试**：

| 文件路径 | 改动类型 | 具体职责 |
| :--- | :---: | :--- |
| `src/autoql/variant_gen/mad_index.py` | **新增** | 离线解析 `reference/codeql/java/ql/lib/ext/**/*.model.yml`，缓存 `codeql_mad_index.json`，提供 `lookup_mad_kind` 与 `find_compatible_mad_candidates` |
| `src/autoql/variant_gen/strategy_registry.py` | **新增** | 注册 13 条单标签策略（`V-S1`..`V-B3`）+ 2 条暂缓 $\mathcal{C}$ 占位，维护每条策略的固定极性、默认基准侧、诊断模板与 `V-B1/B2` 受控安全/假净化知识卡 |
| `src/autoql/variant_gen/strategy_planner.py` | **新增** | `StrategyPlanner`（1 次结构化调用生成 `VariantPlan`）+ `VariantCritic`（1 次独立语义标签复核） |
| `src/autoql/variant_gen/packed_builder.py` | **新增** | `SingleVariantVerifier`（单文件 `javac` 预编 + 策略静态自检）、`BatchVariantAgent`（按 `buggy`/`fixed` 分批生成）、`PackedVariantDBBuilder`（双基座合库 + 冲突自动隔离 + `verify_seed.ql` 锚定） |
| `src/autoql/variant_gen/seed_extractor.py` | **修改** | 升级 `load_or_build_jar_index` 记录 `jar_max_major`；升级 `_pick_best_jar` 与 `resolve_classpath_for_sources` 按 `target_jdk_major` 过滤不兼容高版本 Jar |
| `src/autoql/variant_gen/variant_evaluator.py` | **修改** | 新增 `evaluate_query_on_packed_suite(...)`，按变体单元 `(file, class, method, expected_alert)` 逐条判 `PASS`/`FAIL`，生成脱敏策略诊断反馈 |
| `src/autoql/variant_gen/orchestrator.py` | **修改** | 新增 `variant_mode='v2'` 分支，挂载 `StrategyPlanner → BatchVariantAgent → VariantCritic → PackedVariantDBBuilder` 与 `evaluate_query_on_packed_suite` |
| `src/autoql/variant_gen/schemas.py` | **修改** | 扩展 `variant_evaluation` 结构支持动态策略字典（同时兼容旧 `four_dim_evaluation` 字段供已有测试读取） |
| `src/autoql/query_agent/graph.py` & `nodes.py` | **修改** | `nodes.py` 增加禁止 `import semmle.code.java.security.*Query` 确定性防抄袭拦截；`graph.py` 升级 `_query_rank` 加入 `passed_tn_variants` 与 `-orig_non_target_alerts` 平局择优，并增加温和的原仓库非目标告警膨胀熔断门控 |
| `src/autoql/query_agent/prompt_renderer.py` | **修改** | 将 `GENERALIZATION_REQUIREMENTS_BLOCK` 升级为 $\langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B} \rangle$ 四要素泛化指引，并补齐拼入 `SEMANTIC_REPAIR_WITH_QUICK_EVAL_SYSTEM_PROMPT` |
| `src/autoql/runtime.py` & `run_patch.py` | **修改** | `Limits` 新增 `variant_mode`, `variant_max_active_strategies=8`, `orig_alert_explosion_factor=5`, `orig_alert_explosion_floor=50` 等可配参数；CLI 透传 `--variant-mode` |

---

## 六、分阶段实施与盲测验证计划

### Phase 1：基础设施与 MaD 索引层（零 LLM 风险，全确定性单测）
1. 实现 `seed_extractor.py` 的 Jar 字节码主版本索引与过滤（验证 JDK 8 项目绝不挂载 `major > 52` 的 Jar）；
2. 实现 `mad_index.py`（验证对 548 个 `.model.yml` 的解析覆盖率，以及对 7 个 RQ1 CVE 核心 API 的 `kind` 反查与兼容候选召回）；
3. 补齐对应单元测试，确保现有 138 项测试 100% 绿灯。

### Phase 2：V2 变体引擎与闭环接通
1. 实现 `strategy_registry.py`、`strategy_planner.py`、`packed_builder.py`、`variant_evaluator.py`（V2 模式）；
2. 接通 `orchestrator.py`、`graph.py`（含原库告警膨胀门控与 `TN` 优先择优）和 `prompt_renderer.py`；
3. 补齐 mock 级端到端单元测试（覆盖单文件失败跳过、Jar 冲突隔离、纯删除修复 `V-B1` 切 `buggy` 侧、Critic 剔除存疑变体、原库告警膨胀拒绝刷新 `best_query`）。

### Phase 3：小规模真机试点（3 个代表性 CVE）
在投入全量批次前，先选 **3 个覆盖不同机制的真实 CVE** 跑真机试点，逐条人工抽检生成出来的变体质量、Critic 拦截率、建库耗时与费用：
1. **`CVE-2022-25842`**（`alibaba/one-java-agent`, ZipSlip，**纯删除修复**）：验证 `V-S1` 不越界换成 HTTP、验证纯删除修复自动基于 `buggy` 构造 `V-B1 (TN)`、验证 `V-K2` 换 `Files.newOutputStream`；
2. **`CVE-2022-32287`**（`apache/uima-uimaj`, ZipSlip，**自定义包装守卫修复**）：验证 `V-B1`（跨方法 `validate()` + `File.getName()`）、`V-B2`（漏 `/` 假修复）、`V-B3`（删 `throw` 穿透）能否精准暴露原先 [002-CVE-2022-32287/final.ql](file:///root/code_check/autoql_runs/batch-20261203-134052/runs/002-CVE-2022-32287/final.ql) 的同函数 Barrier 过拟合与 `getName()` 污点误判；
3. **`CVE-2020-2261`**（`jenkinsci/perfecto-plugin`, CWE-078，**框架特有 Source + 数组字面量 Sink 过拟合**）：验证 `V-K1a`/`V-K2`（`ProcessBuilder(List)`、`Runtime.exec(String)`）、`V-K3`（非 Shell 参数分离 `TN`）、`V-B3`（校验无关变量 `otherObj`）能否把原先 [003-CVE-2020-2261/final.ql](file:///root/code_check/autoql_runs/batch-20261203-134052/runs/003-CVE-2020-2261/final.ql) 的严重过拟合拉向真正高泛化的命令注入规则。

### Phase 4：RQ1 盲测消融评估（7 个 CVE 全量对比）
在**全程不可见的外部盲测集**上做三组严格公平对比（共享相同的 CodeQL 标准库使用权限）：
- **对照组 1（Baseline `Q0`）**：`target_only_verified.ql`（仅通过原仓库，无变体反馈）；
- **对照组 2（V1 `Dim1+2`）**：仅启 `dim1_context_syntax` + `dim2_interproc_dependency`；
- **实验组（V2 `MaD + 13-Strategy`）**：本方案完整闭环。

同时报告 **两项零争议盲测指标**：
1. **官方测试套件盲测表现**：在 [experiment/rq1_benchmark](file:///root/code_check/experiment/rq1_benchmark/README.md) 对应的 4 个官方测试套件上的 Precision / Recall / F1；
2. **Cross-CVE 真实仓库交叉迁移**：用同 CWE 一个 CVE 优化出的 `final.ql` 直接去扫另一个真实 CVE 的 `(vul, fix)` 仓库（如 `CVE-2022-25842` ↔ `CVE-2022-32287`、`CVE-2020-2261` ↔ `CVE-2017-1000487`、`CVE-2025-26795` ↔ `CVE-2025-26864`）。

---

## 七、已定稿关键边界与前期实机验证记录

以下 4 项核心边界已确认冻结，并附带关键实机实验佐证：

1. **8 条上限与确定性筛选**：采用第 4.2 节三梯队决策树分配（4 底盘槽 + 2–3 特征槽 + 1–2 弹性槽），明确 `V-K2 > V-K1a` 与 `V-B3 > V-P3b` 两组优先级二选一，保证每个 CVE 稳定落在 6–8 条且正负均衡。
2. **`V-S1` Source 语义二分准则**：通用不可信输入代理（如 Jenkins `@DataBoundConstructor` 配 `command-injection`）允许替换为标准通用输入源（`args[]`/`HttpServletRequest`），避免跨仓库与官方盲测 0 召回；专项语义载体源（如 `ZipEntry`/`password`/`Throwable`）严格限制在同载体族内替换，防止越界污染。
3. **默认 `qlpack.yml` 实机验证结论与反馈边界**：
   - **实机验证（2026-12-13）**：在仅含 AutoQL 默认 4 行 `qlpack.yml`（`dependencies: codeql/java-all: "7.7.2"`，0 个额外 `.qll` 与 `.model.yml`）的独立目录中实测：
     - 拷贝单文件 `ZipSlip.ql` → 正常运行，精准命中 `CVE-2022-25842`（1 结果 / 2 路径）；
     - 自定义 Query 调用 `ExternalFlow::sinkNode(k, "path-injection")` + `PathInjectionSanitizer` → 正常运行，命中 `IOUtils.java:129` 与 `L141`；
     - 探针统计默认 pack 下按 `kind` 自动匹配的 MaD 节点 → 在 `one-java-agent` 命中 `path-injection` 17 个、`log-injection` 79 个；在 `iotdb` 命中 `log-injection` 1,024 个。
   - **定稿原则**：确定性禁止 `import semmle.code.java.security.*Query`（禁抄现成整条官方查询）；允许对照组与实验组同等使用 `codeql/java-all` 基础组件；变体失败反馈只给**抽象行为与安全语义诊断**，不硬塞具体 `sinkNode(..., "<kind>")` 答案代码。
4. **温和原库告警膨胀熔断线**：设定 `non_target > max(base_nt * 5 + 20, 50)` 作为防过泛化雪崩的熔断线；未超线时仅通过 `_query_rank` 的 `-orig_non_target_alerts` 做平局软偏好，不误杀顺带检出的真实同仓漏洞。
