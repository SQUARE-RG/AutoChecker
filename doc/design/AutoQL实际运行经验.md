CVE-2017-14735 这个漏洞的真实修复主要在 6 个 XML 策略文件,剔除
CVE-2025-27508 这个漏洞主要修改类的可见性，没有什么泛化性，剔除
CVE-2022-24891 真正修复改的是 AntiSamy XML 配置，剔除
CVE-2025-48059 修改了导入库，剔除
CVE-2025-27818 Kafka 补丁为默认黑名单常量更新,剔除
CVE-2025-53621 DSpace XXE 补丁中 6 个 GT 文件（RegistryImporter/RegistryLoader/StructBuilder/DCInputsReader/InitializeEntities/SubmissionConfigReader）刻意不禁用 XXE（调用 XMLUtils.getTrustedDocumentBuilder，且该方法内部丢弃了配置好 EntityResolver 的 builder 直接返回未加固的新 DocumentBuilder），另有 2 个 GT 文件（Converter/OrcidClientImpl）在修复前已设置 SUPPORT_DTD=false 仅做重构，导致合理 XXE 规则无法在 fixed 侧清零，剔除
CVE-2025-48881（Valtimo）从 batch_03 剔除。修复涉及的生产源码为 Kotlin，标注方法是 ObjectenApiClient.kt 中的 getObject，不符合本批次 Java 源码的筛选条件。授权判断还依赖项目自身的权限模型和配置，跨项目泛化需单独验证。
CVE-2022-42889（Apache Commons Text / Text4Shell）从 batch_02 剔除。补丁本质为库内部默认注册策略变更（将 addDefaultStringLookups 中遍历 DefaultStringLookup.values() 全部注册改为静态白名单子集），不属于锚定公共安全 API 的单流数据流漏洞，不适用 S/K/P/B 变体泛化体系，剔除

CVE-2019-10076（JSPWiki）从 batch_04 剔除。原标注的三个 Java 方法所在文件忽略空白后无差异，实际修复包含 JSP 和 JavaScript 改动。原始标注保留供追溯。
CVE-2021-21345（XStream）从 batch_03 剔除。补丁仅在 XStream.setupSecurity() 已有反序列化黑名单常量/正则数组中追加 9 个特定 gadget 类名与正则（如 ServerTableEntry、SwingLazyValue、GETTER_SETTER_REFLECTION、BCEL_CL 等），未改变数据流或校验机制，属于纯黑名单词表更新，不具备泛化检测价值，剔除。
CVE-2022-45206（JeecgBoot）从 batch_03 剔除。补丁本质为 SqlInjectionUtil.java 中自定义 SQL 注入黑名单常量字符串扩充（XSS_STR/specialXssStr 新增 extractvalue|updatexml）及注释正则拦截（checkSqlAnnotation），且真实 SQL 拼接 Sink 位于 MyBatis XML（${...}）中，Java 侧缺少完整单流 Source-Sink 路径，属于特定黑名单词表更新与跨 XML 问题，剔除。
[GT 修正记录] CVE-2020-29204（xxl-job）：原 fix_info.csv 错标为仅做了密码脱敏的 UserController.java（且 method 为空），实际 XSS 防御校验（拦截 appname/title/addressList 中的 `<`/`>`）添加在 JobGroupController.save(XxlJobGroup)（L62-88），已修正 fix_info.csv。
[GT 修正记录] CVE-2011-2732（Spring Security）：原 fix_info.csv 仅标了 2 行 Filter 响应包装工厂 DefaultHttpFirewall.getFirewalledResponse，与实际 CRLF 重定向数据流脱节；已在保留原行的基础上补充数据流路径上的核心漏洞方法 LogoutFilter.doFilterHttp、LogoutFilter.sendRedirect 与 AbstractProcessingFilter.sendRedirect。
