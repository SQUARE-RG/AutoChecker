# Query 泛化能力评估维度与变体生成策略方案

本文档从“什么样的静态分析 Query 才真正具备漏洞变体发现能力”出发，先用直白清晰的语言定义 **4 个评估维度**，再顺着每个维度一一推导出对应的**代码变体生成策略**与**失败诊断规则**。

---

## 一、用哪 4 个维度评估一条 Query 是否具备高质量泛化能力？

从单个 CVE 合成静态分析规则的最终目的，不是为了在已知的这一个历史提交上“复现补丁前报警、补丁后消失”，而是为了用这条规则去扫描同一项目的其他模块或其他同类项目，**找出根因相同但代码写法不同的未知漏洞变体，同时不在正常安全代码上产生大量误报**。

参考 CodeQL 官方安全规则库的设计标准，一条真正具备泛化能力的高质量 Query，可以从以下 **4 个维度**来衡量：

### 维度 1：不依赖原代码的具体命名与局部语句写法
* **具体含义**：
  同类漏洞出现在其他文件或其他项目时，包名、类名、外层函数名、参数名和局部变量名必然不同，局部语句的组织形式也会变化（例如：原代码把输入调用直接嵌在危险操作的参数里 `new File(dir, entry.getName())`，而另一处代码先赋给局部变量 `String name = entry.getName();` 再传入 `new File(dir, name)`，或者外层多包了一段条件/循环块）。
* **高质量 Query 的标准**：
  只匹配底层的危险操作、API 语义和数据/控制关系，不写死原漏洞所在的包名、业务类名、外层调用方法名或变量名，也不死板要求某两个表达式必须在语法树上紧挨着。
* **低质量 Query 的典型问题**：
  为了快速通过当前单个 CVE 验证，直接把原项目的包名、业务类名或方法名写进过滤条件，或者把局部语法嵌套层级写死，换个名字或拆一行临时变量就漏报。

---

### 维度 2：支持跨函数传递，且要求输入与危险操作之间存在真实连接
* **具体含义**：
  这个维度从一正一反两面考察 Query 对“数据传递或对象状态传递”的建模质量：
  1. **正面（跨函数不丢）**：实际工程代码经常把逻辑拆成多个函数（例如在入口函数获取外部输入，传参给辅助函数执行文件/命令/数据库操作；或在工厂函数里创建未安全初始化的对象，返回给调用方使用）。当漏洞链路跨越函数调用边界时，Query 仍应准确检出。
  2. **反面（无连接不乱报、常量不误报）**：只有当不可信输入（或未安全配置的对象）**真正传递到了**危险操作中，才构成漏洞。如果传给危险操作的只是写死的安全常量（如 `"readme.txt"`），或者同一个函数里虽然先后调用了输入函数和危险操作、但两者的变量压根没有连上，Query 应当保持安静。
* **高质量 Query 的标准**：
  使用跨过程（全局）数据流或跨函数状态关联，同时严格验证源与汇之间的真实传递路径。
* **低质量 Query 的典型问题**：
  要么只检查同一个函数内部的局部关系（拆出子函数就漏报）；要么在自定义传播步（如 `isAdditionalFlowStep`）里把源和汇无条件硬连在一起，甚至不区分外部输入与固定常量（导致大量误报）。

---

### 维度 3：覆盖父类、接口与子类继承关系
* **具体含义**：
  在面向对象程序中，同一个 API 或业务概念通常存在父类、接口和多个具体子类实现（例如：`JarEntry` 继承自 `ZipEntry`；XML 解析器或反序列化器有多种具体实现类；项目内部的权限语句有多个继承自同一基类的子类，如 `AlterRoleStatement` 与 `CreateRoleStatement`）。
* **高质量 Query 的标准**：
  像官方 CodeQL 规则一样，将类型和方法约束建立在父类或接口层级上（例如匹配父类/接口继承链 `getASourceSupertype*()` 或方法重写关系），当代码使用的是子类对象或接口实现类时依然能够检出。
* **低质量 Query 的典型问题**：
  只精确匹配原漏洞代码里出现的那一个具体类名，一旦其他代码使用的是其子类或接口实现类就会漏报。

---

### 维度 4：准确判断安全修复是否真正生效
* **具体含义**：
  面对代码中的安全检查、数据过滤或安全配置，高质量 Query 需要同时守住两条边界：
  1. **不被“无效检查”骗过（防漏报）**：安全检查必须作用在**真正流入危险操作的那个变量或对象**上，并且在控制流上必须在危险操作**执行之前**生效。如果代码里虽然调用了安全检查函数，但检查的是另一个无关变量、写在不会阻断执行的旁路分支里、或者在危险操作执行完之后才做检查，漏洞其实根本没修好，Query **必须继续报警**。
  2. **兼容不同写法的“有效修复”（防误报）**：不同开发者修同一个漏洞的写法往往不同——有人单独封装一个私有辅助函数（如 `checkSafeKey(x)`），有人直接把判断逻辑写在原函数里；有人写“不合法就提前返回/抛异常”（`if (!valid(x)) return; sink(x);`），有人写“合法才进入分支执行”（`if (valid(x)) { sink(x); }`）。只要安全措施确实在危险操作前保护了目标对象，Query **都不应再报警**。
* **高质量 Query 的标准**：
  验证安全检查与受保护变量的数据绑定关系以及先于危险操作的控制流顺序，且不依赖原补丁发明的私有函数名或某一种固定的 `if` 写法。
* **低质量 Query 的典型问题**：
  ① 写成粗糙的“方法级免检”（只要整个函数内出现过某检查调用就全部免检，遇到旁路无效检查直接漏报）；② 反向检查“代码里有没有声明补丁新起名的私有函数”（遇到内联修复就误报），或只认某一种固定的 `if + throw` 语法形式。

---

## 二、从 4 个评估维度推导出的变体生成策略

变体生成模块作为**与前置 `SeedAgent` 解耦的独立可调用部分**（底层基于 `DeepAgent` 实现 `VariantAgent`）：前置流程锁定 `seed_buggy` 和 `seed_fixed` 后，仅将 **`vuln_spec["vulnerability_summary"]` + 锁定的 `seed_buggy` / `seed_fixed`（及原目标锚点）** 输入 `VariantAgent`，生成各维度变体源码及对应的结构化变体 **`ground_truth`**，供验证器独立扫描与精准归因。

> 当前推进状态：**策略 1（维度 1）与策略 2（维度 2）均已定型并完成 4 例真实 CVE 实测验证**；策略 3 / 4 保留初稿，待逐项讨论定型。

---

### 策略 1（对应维度 1，【已定型并完成实测】）：成对重命名外层壳并改写局部语句结构

* **生成变体对：`v1_buggy`（正例，预期：目标命中报警）+ `v1_fixed`（负例，预期：目标位置静默）**
  * **为什么必须成对生成**：仅改写 `seed_buggy` 只能抓“漏洞识别侧过拟合”；成对对 `seed_fixed` 施加完全一致的改名与局部改写，才能同时抓出“修复识别侧过拟合”（例如写死原变量名或紧邻修复表达式导致改名后误报），并确认改名后的报警确实源于漏洞与修复的真实差异。
  * **具体改法（方案 A：保 `package`/`import`、改外层壳、不动底层 API）**：
    1. **保持不变（红线）**：
       * 原样保留所有 `package` 声明与 `import` 语句（100% 兼容 `-cp` 中的同包 `package-private` 类，零可见性编译报错）；
       * 不修改底层 JDK / 第三方 / 框架 API 调用、`extends`/`implements` 超类型声明、`@Override` 契约方法名以及漏洞固有的领域语义常量（如 `"multipart/form-data"`、`"class"`、`"declaringClass"`、`CAMEL_FILTER_STARTS_WITH`）；
       * 不跨函数拆分（留给维度 2）、不造新子类（留给维度 3）、不替换修复机制或翻转 `if` 极性（留给维度 4）。
    2. **双侧成对改写（共享同一套命名映射与语法改写）**：
       * 重命名外层业务类名（并同步改 `.java` 文件名以符合 Java `public class` 规则，且避免复用原组件/项目关键词）、非 `@Override` 方法名、形参名、局部变量名和私有字段名；
       * 在同一方法内实施 **2–3 处语义严格等价的局部 AST 扰动**（例如拆出显式中间变量 `String rawName = entry.getName(); File out = new File(outputRoot, rawName);`、`long partLen = formPart.getSize(); accumulatedBytes += partLen;`、`while` / 增强 `for` / lambda `forEach` 改等价循环、普通块 `{ ... }` 包裹或无依赖初始化语句重排）；
       * `v1_buggy` 与 `v1_fixed` 保持完全对称，唯一差异仍是原补丁的真实修复（纯删除修复则在 `v1_fixed` 中对称删除该改名方法并标记 `target_deleted = true`）。
  * **分库隔离构建与变体 `ground_truth`**：
    * `v1_buggy_src` 与 `v1_fixed_src` **分别建立独立 CodeQL 数据库**（`v1_buggy_db` 链接 `<repo>-vul` 隔离类路径，`v1_fixed_db` 链接 `<repo>-fix` 隔离类路径），既保证双侧依赖严格隔离，又让方案 A 下同名类零冲突且避免 CodeQL 全局/多态分析串扰。
    * `VariantAgent` 在生成源码的同时输出规范化的 `v1_ground_truth.json`（含 `file`、`class_name`、`method`、`signature`、`expected_alert`、`target_deleted`），由构建校验器在双库中确定性核验存在性与非空方法体。
  * **四象限诊断规则**：
    * `v1_buggy` 命中 且 `v1_fixed` 静默 $\rightarrow$ **`PASS`**；
    * `v1_buggy` 漏报 且 `v1_fixed` 静默 $\rightarrow$ **`FAIL (dim1_buggy_overfit)`**：漏洞匹配侧对原类名/方法名/变量名或紧邻局部 AST 嵌套过拟合；
    * `v1_buggy` 命中 且 `v1_fixed` 仍报警 $\rightarrow$ **`FAIL (dim1_fixed_overfit_or_too_broad)`**：修复识别侧对原命名/局部写法过拟合，或规则在脱敏代码上过宽误报；
    * `v1_buggy` 漏报 且 `v1_fixed` 报警 $\rightarrow$ **`FAIL (dim1_inverted_logic)`**：检测逻辑反转或严重失配。
  * **4 例真实 CVE 实测验证**（[variant_pilot_report.md](file:///root/code_check/doc/reports/variant_dim1_4cves_run1/variant_pilot_report.md)）：
    * 基于 V3 锁死 Seed 实测 `4/4` 首次构建即 `PASS`（0 编译错、0 `ground_truth` 错位、总费用 ¥0.48）；
    * 历史查询表现：`001`/`005`/`003` 三条语义化查询全部 `PASS`（`0/0` 非目标告警），`011-CVE-2025-48734` 被精准拦下（`dim1_buggy_overfit`），核查确认抓出了历史查询中两处真实命名硬编码（`.*introspector.*` 具体类名正则与 `(get|set)...Property` 方法名正则）。

---

### 策略 2（对应维度 2，【已定型并完成实测】）：基于锁死 Seed 的正面跨函数拆分（规则 A）

* **定位与取舍**：
  * **直接基于锁死的 `seed_buggy` / `seed_fixed` 构造**（不叠加维度 1 改名），做到维度 1 与维度 2 严格单一变量、彻底正交、无级联遮蔽；
  * **仅保留正面跨函数成对变体 `(v2_buggy, v2_fixed)`**（不做脆弱的反面常量/断流负例，避免配置缺失型等非污点 CVE 上高工程复杂度和假负例误杀）。
* **生成变体对：`v2_buggy`（正例，预期：目标命中报警）+ `v2_fixed`（负例，预期：目标静默）**
  * **保持不变**：原 `package`、`import`、原外层业务类名、原外部入口方法名、超类型与底层 API 语义原样不动。
  * **按漏洞类型分治的跨方法拆分（规则 A）**：
    1. **数据流/污点传递型（如 `001` Zip Slip）**：在源与汇之间拆出真实跨方法调用——**Source 留在调用方**（如 `unzip` 里调用 `String currentEntry = entry.getName()`），将动态污点值显式传参给新辅助方法（如 `writeArchiveEntry(newPath, currentEntry, ...)`）执行路径拼接与写入 Sink，严禁把源和汇一起搬进同一个辅助方法；纯删除修复则在 `v2_fixed` 中对称删除入口与辅助方法（`target_deleted = true`）。
    2. **配置/注册/过滤初始化型（如 `003`、`011`）**：将初始化/注册逻辑拆分为同类私有辅助方法（`v2_buggy` 拆出默认配置/出站过滤辅助方法，`v2_fixed` 同步把修复新增的安全注册/入站过滤拆进独立辅助方法，同时检验漏洞侧和修复侧的跨过程追踪能力）。
    3. **局部循环/算术/锁边界型（如 `005` 整数溢出）**：**严禁撕裂循环内的局部变量累加器与循环内边界比较**，仅在自然数据提供/上游调度边界拆分辅助方法（如 `readPartByteLength(part)` 返回 `part.getSize()` 并在循环内 `postSize += readPartByteLength(part)`，外加 `parseParameters -> dispatchMultipartParsing -> parseParts` 调度中转）；若某漏洞为不可拆分的极小局部惯用法，允许返回 `applicable = false` 与 `skip_reason` 跳过。
  * **分库构建、变体 `ground_truth` 与确定性自检**：
    * `v2_buggy_src` 与 `v2_fixed_src` 分别建立 `v2_buggy_db` / `v2_fixed_db`；
    * 沿用同一套 `VariantGroundTruth` Schema，由 `VariantAgent` 直接列出 `v2_buggy` / `v2_fixed` 内部承载拆分链路的目标方法（如入口方法 + 新拆出的辅助方法；`v2_buggy` 命中任一目标即算命中，`v2_fixed` 全部静默才算过）；
    * 确定性自检（0 LLM）：除隔离编译、双库建库、方案 A 原包保留、原外层类名保持不变、`ground_truth` 目标存在且非空壳外，还通过轻量 `ql/verify_call_edges.ql` 核验 `v2_buggy_db` 中确实存在**至少一条涉及新引入辅助方法的真实源内跨方法调用边**。
  * **四象限诊断规则**：
    * `v2_buggy` 命中 且 `v2_fixed` 静默 $\rightarrow$ **`PASS`**；
    * `v2_buggy` 漏报 且 `v2_fixed` 静默 $\rightarrow$ **`FAIL (dim2_buggy_intraproc_only)`**：漏洞匹配仅限单函数/固定调用层级；
    * `v2_buggy` 命中 且 `v2_fixed` 仍报警 $\rightarrow$ **`FAIL (dim2_fixed_intraproc_only_or_too_broad)`**：修复/安全配置识别仅限单函数内（拆到辅助方法后无法消警）；
    * `v2_buggy` 漏报 且 `v2_fixed` 报警 $\rightarrow$ **`FAIL (dim2_inverted_logic)`**。
  * **4 例真实 CVE 实测验证**（[variant_dim2_4cves_run1/variant_pilot_report.md](file:///root/code_check/doc/reports/variant_dim2_4cves_run1/variant_pilot_report.md)、`001` 源→汇拆分复测：[variant_dim2_001_recheck/variant_pilot_report.md](file:///root/code_check/doc/reports/variant_dim2_001_recheck/variant_pilot_report.md)）：
    * 基于 V3 锁死 Seed 实测 `4/4` 首次构建即 `PASS`（0 编译错、0 缺依赖、均检出真实新跨方法调用边、总费用 ¥0.52）；
    * 历史查询表现：`001`（`TaintTracking::Global` 跨方法追踪）、`005`（循环内算术保真 + `readPartByteLength`/`dispatchMultipartParsing`）、`003`（按类聚合配置检查）全部 `PASS`（`0/0` 非目标告警）；`011-CVE-2025-48734` 被精准拦下为 **`FAIL (dim2_fixed_intraproc_only_or_too_broad)`**（`v2_buggy=True`、`v2_fixed=True`），独立抓出了历史 `final.ql` 第 51 行 `registersSuppressor` 漏做跨方法传递性检查的真实缺陷，印证维度 1 与维度 2 彻底正交、可分别定位不同病因。

---

### 策略 3（对应维度 3，【待讨论定型】）：用子类或接口实现类替换原类型

* **生成变体 5：`v3_subclass`（正例，预期：应该报警）**
  * **改造基准**：基于 `v1_rename_and_reformat`。
  * **具体改法**：
    1. 从漏洞核心调用涉及的对象类型中，选取一个非 `final` 的类或接口（例如 `ZipEntry`、`DocumentBuilder`、`HttpServletRequest` 或项目内部基类；若涉及的所有核心类均为不可继承的 `final` 类或纯静态工具类，则自动跳过此变体）；
    2. 定义一个继承该父类或实现该接口的子类（对接口可声明为 `abstract class CustomSub implements TargetInterface {}` 免去实现无关方法），在测试方法中改为通过该子类类型的参数或对象触发完全相同的漏洞路径。
  * **未通过说明什么**：若 `v1` 能报警但 `v3_subclass` 漏报 $\rightarrow$ 说明候选 Query **只精确匹配了单一具体类名，漏掉了父类/接口继承层次（如未加 `getASourceSupertype*()`）**。

---

### 策略 4（对应维度 4，【待讨论定型】）：构造两类无效检查与一类等价有效修复

根据 `seed_fixed` 的修复类型自动适配：当补丁是通过新增/加强检查、过滤、同步或安全配置来修复时，完整生成以下 **2 个正例 + 1 个负例**（若补丁未添加任何检查、仅单纯删除或替换了危险 API，则跳过下面前两个无效检查变体，仅生成第 3 个有效修复变体）：

* **生成变体 6：`v4_check_wrong_target`（正例，预期：应该报警）**
  * **具体改法**：在保留真实未受保护漏洞路径的同时，引入另一个无关的同类型变量 `otherObj`（或不会中断后续执行的旁路 `if` 分支），对 `otherObj` 完整执行 `seed_fixed` 中的安全检查或安全配置，而真正传入危险操作的变量依然不做检查：
    ```java
    // 对无关对象 otherFile 做了完整的安全检查，但真正写入的 targetFile 根本没检查
    if (!otherFile.getCanonicalPath().startsWith(baseDir.getCanonicalPath())) {
        throw new IOException("Invalid path");
    }
    File targetFile = new File(baseDir, entry.getName());
    new FileOutputStream(targetFile).close();
    ```
  * **未通过说明什么**：若漏报 $\rightarrow$ 说明候选 Query **写成了粗糙的方法级免检（只要函数里出现过安全检查调用就放过），没有验证检查是否绑定在真正进入危险操作的那个变量/对象上**。

* **生成变体 7：`v4_check_after_sink`（正例，预期：应该报警）**
  * **具体改法**：针对同一个受影响变量，**先执行危险操作**，在危险操作执行完的下一行才去执行 `seed_fixed` 中的安全检查与异常抛出逻辑：
    ```java
    File targetFile = new File(baseDir, entry.getName());
    new FileOutputStream(targetFile).close(); // 危险操作已经先发生了！
    if (!targetFile.getCanonicalPath().startsWith(baseDir.getCanonicalPath())) {
        throw new IOException("Too late");
    }
    ```
  * **未通过说明什么**：若 `v4_check_wrong_target` 能报警，但 `v4_check_after_sink` 漏报 $\rightarrow$ 说明候选 Query **虽然检查了同一个变量，但没有检查“安全检查必须在控制流上先于危险操作生效”的先后顺序**。

* **生成变体 8：`v4_equivalent_fix`（负例，预期：不该报警）**
  * **具体改法**：基于 `seed_fixed`（同样移入独立新包并重命名类名/方法名/变量名），在危险操作之前对正确变量执行有效的安全修复，但同时做两处等价改写：
    1. **去掉补丁新起的私有辅助函数名/常量名**：如果原补丁新增了项目私有的辅助判断函数（如 `containSensitiveKey(k)`），将其内部判断条件直接展开写在调用处（或改用普通中性函数名），仅保留底层公共/领域 API；
    2. **翻转 `if` 条件分支的写法**（当修复包含 `if` 守卫时）：
       ```java
       // 若原补丁写法是“不安全则提前退出”：
       // if (!isSafe(targetFile)) { throw new IOException(); }
       // write(targetFile);

       // 则变体改写为完全等价的“安全才在分支内执行”（反之亦然）：
       if (isSafe(targetFile)) {
           write(targetFile);
       }
       ```
  * **未通过说明什么**：若 `seed_fixed` 不报警，但 `v4_equivalent_fix` 误报了 $\rightarrow$ 说明候选 Query **依赖了原补丁私有的辅助函数名，或者死板地只匹配了某一种固定的 `if + throw/return` 语法形式**。

---

## 三、全套变体总览与诊断对照表

汇总起来，各维度变体与 4 个评估维度形成严格的一一对应关系，验证器直接根据哪个变体未达预期给出精确修改指令：

| 所属评估维度 | 变体编号与名称 | 状态 | 预期行为 | 未达预期时的直接原因与给 `QueryAgent` 的修改提示 |
| :--- | :--- | :---: | :---: | :--- |
| **维度 1：命名与语法无关性** | `v1_buggy` / `v1_fixed`（成对分库） | **已定型** | **B 报警 / F 静默** | B 漏报 $\rightarrow$ 漏洞侧写死原类名/方法名/变量名或紧邻 AST 嵌套；F 误报 $\rightarrow$ 修复侧依赖原命名/写法或规则过宽 |
| **维度 2：跨函数传递能力** | `v2_buggy` / `v2_fixed`（成对分库，规则 A 按需跳过） | **已定型** | **B 报警 / F 静默** | B 漏报 $\rightarrow$ 漏洞匹配仅限单函数/固定调用层级；F 误报 $\rightarrow$ 修复/配置识别未跨辅助方法传递追踪 |
| **维度 3：类型继承覆盖** | `v3_subclass` *(按需)* | 待定型 | **报警** | 仅精确匹配了单一具体类型；请在类型或方法匹配上纳入父类/接口继承关系（如 `getASourceSupertype*()`） |
| **维度 4：安全检查有效性** | `v4_check_wrong_target` *(按需)* | 待定型 | **报警** | 安全检查未绑定到实际进入危险操作的变量/对象（方法级粗放免检）；请将守卫条件绑定到受保护的值或对象上 |
| **维度 4：安全检查有效性** | `v4_check_after_sink` *(按需)* | 待定型 | **报警** | 未限制安全检查先于危险操作的执行顺序；请使用控制流支配关系或 `BarrierGuard` 确保检查在危险操作之前生效 |
| **维度 4：安全检查有效性** | `v4_equivalent_fix` *(按需)* | 待定型 | **不报警** | 修复识别依赖了补丁私有函数名或单一 `if-throw` 写法；请建模通用的条件守卫/安全状态，兼容正向条件块与提前退出写法 |

---

## 四、独立可调用模块架构与变体质量保障

变体生成部分与前置 `SeedAgent` 解耦，封装为**统一的多维度可调用模块**（已落地通用底座 + 维度 1 / 维度 2 实现：`variant_agent.py`、`variant_prompts.py`、`variant_verifier.py`、`variant_evaluator.py`、`variant_pilot.py`、`ql/verify_call_edges.ql`），每个维度独立调用一次 `VariantAgent`（共用底座、按维度切换提示词与少量专属自检）：

1. **清晰解耦的输入输出契约**：
   * **输入**：`dimension` + `vuln_spec["vulnerability_summary"]` + 锁定的 `(seed_buggy_src, seed_fixed_src)` + 原 Seed 目标锚点 + 轻量隔离编译环境（`prepare_seed_environment`）；
   * **输出**：该维度变体源码、分库隔离的 CodeQL 数据库（如 `v1_{buggy,fixed}_db`、`v2_{buggy,fixed}_db`）以及经校验的规范化变体 `ground_truth` JSON（如 `v1_ground_truth.json`、`v2_ground_truth.json`，支持 `applicable = false` 显式跳过）；
   * **独立评估接口**：验证器可反复调用 `evaluate_query_on_variant_pair(...)` 对候选 `.ql` 做双库并行扫描与四象限归因，无需重新生成变体。
2. **双侧按需隔离类路径编译（0 前置 CodeQL 提取）**：
   * 不依赖静态 `classpath_*.txt` 或旧版 `seed_info.json`，直接复用 `SeedEnvironment` + `resolve_classpath_for_sources`：按每个变体源码的实际 `import` 语句挂载对应侧隔离工作树字节码（`<repo>-vul` vs `<repo>-fix`）并按需解析第三方 `.jar`（含 `javac` 缺类自动最多 3 轮补齐），100% 通过 `javac` 编译后并行建库。
3. **确定性自检与 `ground_truth` 核验（0 LLM）**：
   * 校验 `ground_truth` 符合严格 Pydantic Schema（含维度匹配与 `applicable=false` 必填 `skip_reason`）；
   * 校验双侧变体源码去空白后确实不同、且相对 `seed_buggy` 已发生实际改造，原 `package` 保持不变；
   * **维度专属校验**：维度 1 校验外层目标类名已完成重命名；维度 2 校验外层目标类名保持不变且通过 `verify_call_edges.ql` 核验 `v2_buggy_db` 中存在涉及新引入辅助方法的真实源内跨方法调用边；
   * 在编译生成的变体 CodeQL 数据库上运行轻量 `verify_seed.ql`，核实 `ground_truth` 中声明的每个目标方法在库中真实存在（匹配顺序：`exact_signature` $\rightarrow$ `normalized_signature` $\rightarrow$ `class_name + method`），且 `buggy` 侧目标方法体非空壳（纯删除修复则核实目标方法在 `fixed` 侧库中确实已消失）。核对全部通过后落盘冻结，供后续所有候选 Query 统一评估。
