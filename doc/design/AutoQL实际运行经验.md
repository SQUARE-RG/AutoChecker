CVE-2017-14735 这个漏洞的真实修复主要在 6 个 XML 策略文件,剔除
CVE-2025-27508 这个漏洞主要修改类的可见性，没有什么泛化性，剔除
CVE-2022-24891 真正修复改的是 AntiSamy XML 配置，剔除
CVE-2025-48059 修改了导入库，剔除
CVE-2025-27818 Kafka 补丁为默认黑名单常量更新,剔除
CVE-2025-53621 DSpace XXE 补丁中 6 个 GT 文件（RegistryImporter/RegistryLoader/StructBuilder/DCInputsReader/InitializeEntities/SubmissionConfigReader）刻意不禁用 XXE（调用 XMLUtils.getTrustedDocumentBuilder，且该方法内部丢弃了配置好 EntityResolver 的 builder 直接返回未加固的新 DocumentBuilder），另有 2 个 GT 文件（Converter/OrcidClientImpl）在修复前已设置 SUPPORT_DTD=false 仅做重构，导致合理 XXE 规则无法在 fixed 侧清零，剔除
CVE-2025-48881（Valtimo）从 batch_03 剔除。修复涉及的生产源码为 Kotlin，标注方法是 ObjectenApiClient.kt 中的 getObject，不符合本批次 Java 源码的筛选条件。授权判断还依赖项目自身的权限模型和配置，跨项目泛化需单独验证。
CVE-2022-42889（Apache Commons Text / Text4Shell）从 batch_02 剔除。补丁本质为库内部默认注册策略变更（将 addDefaultStringLookups 中遍历 DefaultStringLookup.values() 全部注册改为静态白名单子集），不属于锚定公共安全 API 的单流数据流漏洞，不适用 S/K/P/B 变体泛化体系，剔除

CVE-2019-10076（JSPWiki）从 batch_04 剔除。原标注的三个 Java 方法所在文件忽略空白后无差异，实际修复包含 JSP 和 JavaScript 改动。原始标注保留供追溯。
