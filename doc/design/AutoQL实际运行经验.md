CVE-2017-14735 这个漏洞的真实修复主要在 6 个 XML 策略文件,剔除
CVE-2025-27508 这个漏洞主要修改类的可见性，没有什么泛化性，剔除
CVE-2022-24891 真正修复改的是 AntiSamy XML 配置，剔除
CVE-2025-48059 修改了导入库，剔除
CVE-2025-27818 Kafka 补丁为默认黑名单常量更新,剔除
CVE-2025-53621 DSpace XXE 补丁中 6 个 GT 文件（RegistryImporter/RegistryLoader/StructBuilder/DCInputsReader/InitializeEntities/SubmissionConfigReader）刻意不禁用 XXE（调用 XMLUtils.getTrustedDocumentBuilder，且该方法内部丢弃了配置好 EntityResolver 的 builder 直接返回未加固的新 DocumentBuilder），另有 2 个 GT 文件（Converter/OrcidClientImpl）在修复前已设置 SUPPORT_DTD=false 仅做重构，导致合理 XXE 规则无法在 fixed 侧清零，剔除
