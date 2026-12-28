# batch_05 Ground Truth 修订

30 个 CVE 保留 58 条标注。方法级目标以漏洞版中可定位、且参与本次缺陷的处理逻辑为准。两侧共有方法使用修复版位置，随补丁删除的方法使用漏洞版位置。

| CVE | 调整依据 |
|---|---|
| CVE-2011-4367 | 去除仅修复版存在的校验工具和重复项，保留资源请求、构造和查找方法。 |
| CVE-2014-3656 | 用实际的 `RealmsResource.getLoginStatusIframe` 替换旧路径和辅助方法标注。 |
| CVE-2020-5405 | 对齐选定的 2.1.x 修复，只评分服务器的 `retrieve`、`binary` 和 `findOne`。 |
| CVE-2023-32070 | 修正项目 slug，保留格式处理及承接属性的打印重载，去掉通用初始化和结束标签方法。 |
| CVE-2025-53506 | 保留应用初始 HTTP/2 设置的 `Http2UpgradeHandler` 构造器和实际处理本地设置的 `ConnectionSettingsLocal.set`。移除通用分派方法 `ConnectionSettingsBase.set`。本地设置方法的参数在修复中变化，继续按方法名绑定。 |
| CVE-2025-48976 | 将旧 2.x 的 `MultipartInput` 标注换成当前 1.x 的 `MultipartStream.readHeaders` 和 `FileItemIteratorImpl.findNextItem`。 |
| CVE-2025-31723 | 补上同一补丁涉及的 `ResetAction.doReset`，移除路由名称 getter。 |
| CVE-2025-2240 | 对齐 6.4.x 的实际源码路径，保留 `BuilderImpl` 中参与描述传递及同步、异步策略构建的方法。 |
| CVE-2025-1584 | 修正 `StaticMappings.find` 缺少模块前缀的路径。 |
| CVE-2025-24790 | 保留凭据缓存文件选择、初始化及读写，清理重复项和通用配置、日志工具。 |

## 真实 CodeQL 结构表复核

| CVE | 调整和依据 |
|---|---|
| CVE-2011-4367、CVE-2020-5405、CVE-2023-32070 | 使用带 `codeql:` 前缀的签名限定资源构造、资源读取和属性打印重载。 |
| CVE-2025-30177 | 保留入站过滤策略初始化位置，补上服务端的 `populateCamelHeaders` 和 `toCamelMessage` 重载，覆盖请求头和表单字段进入消息的操作。 |
| CVE-2025-41234 | 方法级评分覆盖 `BuilderImpl.filename(String, Charset)`、`ContentDisposition.toString` 和 `encodeQuotedPrintableFilename`。静态编码规则仍是补丁证据。 |
| CVE-2025-27531 | 在过滤器之外补上将请求 URL 交给过滤器的 `MySQLSinkDTO.getFromRequest`。当前数据库覆盖参数进入校验的部分，后续连接与反序列化链仍待核实。 |
| CVE-2025-3501 | 补上漏洞版匿名信任管理器的 `checkServerTrusted`。Evaluator 根据 Git 补丁确认删除，并检查同一文件或同一外层类型中是否仍存在对应方法。 |

四个案例保留文件级标注。Netty QUIC CVE-2025-29908 标记连接映射的字段声明所在文件。Quarkus CVE-2025-49574 标记依赖 BOM，Crafter CVE-2025-6384 标记沙箱配置，Jenkins Zoho CVE-2025-30197 标记 Jelly 表单。后三个案例按依赖或资源级评估。

用 60 个现有数据库的 CodeQL 结构表复验。26 个方法级案例共解析到漏洞版 54 个、修复版 53 个目标，另确认一个漏洞版方法已删除。检查覆盖方法绑定和候选评分行为。SmallRye 的实际指标 provider 仍超出当前建库范围。Solon 保留路径检查方法作为评分锚点。
