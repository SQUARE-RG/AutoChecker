CVE-2017-14735 这个漏洞的真实修复主要在 6 个 XML 策略文件,剔除
CVE-2025-27508 这个漏洞主要修改类的可见性，没有什么泛化性，剔除
CVE-2022-24891 真正修复改的是 AntiSamy XML 配置，剔除
CVE-2025-48059 修改了导入库，剔除
CVE-2025-27818 Kafka 补丁为默认黑名单常量更新,剔除
CVE-2025-53621 DSpace XXE 补丁中 6 个 GT 文件（RegistryImporter/RegistryLoader/StructBuilder/DCInputsReader/InitializeEntities/SubmissionConfigReader）刻意不禁用 XXE（调用 XMLUtils.getTrustedDocumentBuilder，且该方法内部丢弃了配置好 EntityResolver 的 builder 直接返回未加固的新 DocumentBuilder），另有 2 个 GT 文件（Converter/OrcidClientImpl）在修复前已设置 SUPPORT_DTD=false 仅做重构，导致合理 XXE 规则无法在 fixed 侧清零，剔除
CVE-2025-48881（Valtimo）从 batch_03 剔除。修复涉及的生产源码为 Kotlin，标注方法是 ObjectenApiClient.kt 中的 getObject，不符合本批次 Java 源码的筛选条件。授权判断还依赖项目自身的权限模型和配置，跨项目泛化需单独验证。
CVE-2022-42889（Apache Commons Text / Text4Shell）从 batch_02 剔除。补丁本质为库内部默认注册策略变更（将 addDefaultStringLookups 中遍历 DefaultStringLookup.values() 全部注册改为静态白名单子集），不属于锚定公共安全 API 的单流数据流漏洞，不适用 S/K/P/B 变体泛化体系，剔除

CVE-2019-10076（JSPWiki）从 batch_04 剔除。原标注的三个 Java 方法所在文件忽略空白后无差异，实际修复包含 JSP 和 JavaScript 改动。原始标注保留供追溯。

以下 5 个案例从 batch_04 的数据流泛化实验名单移出。它们需要项目特定的配置、隔离或状态模型。

- CVE-2023-33246、CVE-2023-37582（RocketMQ）。两例属于同一配置更新保护缺陷，后者源于前一次修复的遗漏。检测依赖各组件对可更新配置项的约束。
- CVE-2022-25174（Jenkins Shared Groovy Libraries）。不同 SCM 共用检出目录，检测依赖 SCM 身份、目录分配和工作区信任边界。
- CVE-2025-22227（Reactor Netty）。凭据隔离缺陷依赖连续重定向及 HTTP 协议升级中的状态传递，需要同时判断请求目标和请求头状态。
- CVE-2025-3910（Keycloak）。认证绕过源于必需操作在特定取消分支被移除，检测依赖认证工作流的操作排序和完成状态。

CVE-2021-21345（XStream）从 batch_03 剔除。补丁仅在 XStream.setupSecurity() 已有反序列化黑名单常量/正则数组中追加 9 个特定 gadget 类名与正则（如 ServerTableEntry、SwingLazyValue、GETTER_SETTER_REFLECTION、BCEL_CL 等），未改变数据流或校验机制，属于纯黑名单词表更新，不具备泛化检测价值，剔除。
CVE-2022-45206（JeecgBoot）从 batch_03 剔除。补丁本质为 SqlInjectionUtil.java 中自定义 SQL 注入黑名单常量字符串扩充（XSS_STR/specialXssStr 新增 extractvalue|updatexml）及注释正则拦截（checkSqlAnnotation），且真实 SQL 拼接 Sink 位于 MyBatis XML（${...}）中，Java 侧缺少完整单流 Source-Sink 路径，属于特定黑名单词表更新与跨 XML 问题，剔除。
[GT 修正记录] CVE-2020-29204（xxl-job）：原 fix_info.csv 错标为仅做了密码脱敏的 UserController.java（且 method 为空），实际 XSS 防御校验（拦截 appname/title/addressList 中的 `<`/`>`）添加在 JobGroupController.save(XxlJobGroup)（L62-88），已修正 fix_info.csv。
[GT 修正记录] CVE-2011-2732（Spring Security）：原 fix_info.csv 仅标了 2 行 Filter 响应包装工厂 DefaultHttpFirewall.getFirewalledResponse，与实际 CRLF 重定向数据流脱节；已在保留原行的基础上补充数据流路径上的核心漏洞方法 LogoutFilter.doFilterHttp、LogoutFilter.sendRedirect 与 AbstractProcessingFilter.sendRedirect。

## batch_05 数据流泛化实验剔除记录

从运行名单中移出以下 17 个 CVE，批次剩余 13 个。主实验关注可在多个 Java 项目中复用的来源、传播、敏感操作和保护条件，并要求候选查询能区分漏洞版与修复版。以下案例的判定需要依赖或资源检查、协议或生命周期模型、项目授权语义，或者专门的 API 与控制条件规则。

| CVE | 项目 | 剔除理由 |
|---|---|---|
| CVE-2025-49574 | Quarkus | 修复主要通过 BOM 升级 Vert.x。上下文隔离缺陷位于依赖实现，Quarkus 的 BOM 标注适合依赖版本检查。 |
| CVE-2025-6384 | Crafter Studio | 修复扩充 Groovy 沙箱黑名单。检测取决于沙箱配置对类和方法的限制。 |
| CVE-2025-30197 | Jenkins Zoho QEngine | 修复将 Jelly 模板中的 API Key 文本控件改为密码控件。适合模板规则检查。 |
| CVE-2025-53506 | Tomcat | HTTP/2 并发流上限的生效依赖连接初始设置及其确认状态。需要协议状态与限额模型。 |
| CVE-2025-29908 | Netty QUIC | 连接 ID 映射面临哈希碰撞风险。需要判断哈希策略和映射操作复杂度。 |
| CVE-2025-2240 | SmallRye Fault Tolerance | 指标对象的注册和累积导致内存增长。需要跟踪对象生命周期，实际指标 provider 也超出本批数据库的提取范围。 |
| CVE-2025-27497 | OpenDJ | LDAP 别名解引用缺少循环检测。需要分析递归访问关系和已访问集合。 |
| CVE-2022-25175 | Jenkins Pipeline Multibranch | 不同 SCM 共用受信文件的检出目录。需要建模 SCM 身份、目录分配和工作区隔离。 |
| CVE-2025-7365 | Keycloak | 资料编辑、邮件验证与账号关联之间的身份绑定不足。检测需要理解首次登录流程及身份状态。 |
| CVE-2025-53106 | Graylog | 创建令牌时检查了错误的用户对象。检测需要识别请求者、令牌归属者及对应权限。 |
| CVE-2025-22223 | Spring Security | 方法覆盖解析遗漏安全注解。检测依赖方法解析、泛型和注解继承语义。 |
| CVE-2025-23015 | Cassandra | 本批选定的修复约束角色的数据中心访问权限变更。检测需要理解角色管理与超管权限。 |
| CVE-2020-11998 | ActiveMQ | JMX 连接器使用空环境映射，遗漏认证配置。适合按 JMX API 的认证参数约束检查。 |
| CVE-2014-3576 | ActiveMQ | 远程请求通过分支控制 Broker 关闭操作。检测需要核对控制流和关闭权限。 |
| CVE-2025-3501 | Keycloak | 放宽主机名校验时同时跳过证书信任检查。适合检查 TLS 信任管理器的配置和校验行为。 |
| CVE-2025-31723 | Jenkins Simple Queue | 队列修改端点缺少 POST 约束。适合检查 Jenkins 的请求处理约束。 |
| CVE-2025-24789 | Snowflake JDBC | Windows 上的浏览器启动依赖不受信的可执行文件搜索路径。检测需要建模操作系统分支和进程启动语义。 |

已删除上述案例在 `cves/` 下的本地仓库和数据库目录。Ground Truth、提交记录和构建配置保留供追溯。
