# batch_04 Ground Truth 修订记录

对照本地 Git 提交和 Java 语法树，把保留标注的类和方法范围统一为修复版声明的起止行，包括注解和结束花括号。签名以修复版为准。保留 CVE-2022-46907 的六个子提交作为来源，六个源码文件均与最终修复提交逐个比对一致。

| CVE | 调整和依据 |
|---|---|
| CVE-2019-10076 | 从批次移出。标注的三个 Java 方法所在文件忽略空白后无差异，修复另涉及 JSP 和 JavaScript。原始标注留作历史记录。 |
| CVE-2018-1260 | 将旧提交的 `authenticate` 换为实际修复提交中双侧均存在的 `getAccessConfirmation` 和 `handleError`。 |
| CVE-2023-33962 | 对齐项目 slug，补全枚举类、范围和两个实际修改的 `append` 重载签名。 |
| CVE-2023-37582、CVE-2014-7816 | 标注 SHA 和范围同步到已选定的同维护分支修复。 |
| CVE-2022-31192 | 删除属于 DS-4133 的 `doDSGet`，同步 `getLinkTokenEmail` 的修复版参数。 |
| CVE-2019-10219 | 删除另一维护分支的重复行，保留 6.0.x 修复记录。 |
| CVE-2025-22227 | 移除仅在修复版新增的 `copyState`，保留双侧方法并同步 `addStreamHandlers` 的签名。 |
| CVE-2023-33246 | 清理 4.x 重复记录及未变的 `getConfig`。控制器的两个方法跨版本改名，当前评估器按方法名映射，暂从方法级评分中移除。控制器更新逻辑仍属于修复的一部分，当前评分仅覆盖保留的 Broker 和 NameServer 方法。 |
| CVE-2019-17572 | 移除四个没有实质变化的方法，以及两条纯大小写重命名记录。 |
| CVE-2019-10078 | 移除来自前序修复的 `handleLinks`，保留 `ReferredPagesPlugin.execute`。 |
| CVE-2022-25174 | 移除两个仅修改注解的方法和未变的构造器，更新 `retrieve` 签名。 |
| CVE-2025-47771、CVE-2025-3910、CVE-2018-12036、CVE-2024-23673 | 分别移除未发生实质变化的 `write`、`createRequiredAction`、`extractGzip`、`isPathAllowed`。 |
| CVE-2025-52888 | 合并重复的 `parseRootElement` 并保留已有完成标记。 |
| CVE-2023-37460 | 将 `extractFile` 最后一项参数类型改为 `FileMapper[]`。 |

当前 Evaluator 仍按文件、类和方法名匹配。CSV 中完整的重载签名用于标注审计，评分时同名重载仍可能被一起计入。以上核对使用本地源码结构。真实 CodeQL 提取覆盖需在建库后验证。

## 按漏洞版传播链复核

方法级目标应在 buggy 侧存在，并承担与本次缺陷有关的状态传递、安全判断或敏感操作。补丁行用来定位证据。只在修复版新增的辅助方法和通用调用者均无需计入。方法横跨两侧时，CSV 的提交和行号仍指向修复版的源码位置。

| CVE | 证据及处理 |
|---|---|
| CVE-2025-22227 | 保留 `H2Codec.initChannel` 和 `HttpClientConfig.addStreamHandlers`。补上漏洞版已存在的 `HttpClientOperations.onOutboundComplete` 和 `beforeMarkSentHeaders`，它们分别承担发送完成时的状态判断和重定向请求的请求头处理。普通连接池流的 `DisposableAcquire.operationComplete` 在补丁中只因签名新增参数而传入 false，移出评分。修复版新增的 `copyState` 作为补丁证据。 |
| CVE-2025-3910 | 在 `executionActions` 之外补上 `executeAction` 和 `getApplicableRequiredActionsSorted`。补丁分别调整忽略分支的必需操作处理，以及必需操作与应用发起操作的排序。 |
| CVE-2018-1260 | 漏洞版的 `SpelView.render` 属于核心链条。修复删除该类。采用当前结构模拟时，直接加入评分会产生未解析映射，暂在文档保留该位置。 |
| CVE-2023-33246 | 5.x 补丁覆盖的控制器更新路径仍有证据，但两侧方法名不同。当前 CSV 的同名匹配只能评分其余两个组件的保留方法。 |
| CVE-2024-23673 | `isPathAllowed` 是路径检查的上下文。补丁修改的是调用侧的验证顺序和条件，保留已有的调用侧目标。 |
| CVE-2023-33962 | 保留两个实际涉及转义的重载。Evaluator 仍按方法名展开，评分覆盖范围会宽于这两个签名。 |

批次的 29 个 CVE 共 72 条评分标注。用双侧 Java 语法树提取的方法结构运行当前 Evaluator，29 个 CVE 均能映射。该结果验证的是绑定和定位。真实 CodeQL 覆盖及运行时数据流仍需单独验证。
