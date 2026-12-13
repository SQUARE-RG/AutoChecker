# CodeQL Java 官方安全测试用例实证分析与变体策略总览（范式 A / B1 / B2 / B3）
我们对 CodeQL 官方 Java 安全规则库全部 118 条 Query 做了全量审计，其中 86 条（72.9%） 属于数据流与配置流驱动的漏洞（即五元组的直接适用域），覆盖绝大多数主流安全漏洞类别；其余 32 条属于局部模式匹配或特定历史缺陷，明确划在研究范围之外。
本文档合并整理了对 CodeQL 官方仓库 `/root/code_check/reference/codeql/java/ql/test/query-tests/security/` 下 **A、B1、B2、B3 四大数据流范式共 72 个官方测试套件**（源码与 `.expected` 预期结果）的逐条实证剖析。

- **实证范围**：覆盖全部 86 条数据流官方 Query 中的 **72 个已定位测试套件**（范式 A 25/25、范式 B1 16/16、范式 B2 11/20、范式 B3 20/25；另有 14 个非标准目录命名的 B2/B3 套件在对应章节透明标注）。
- **核心产出**：从 72 个官方测试套件中归纳出 **39 条原始分范式测试策略**（A: 14、B1: 10、B2: 6、B3: 9），并在第五章给出其向 **13 条去重核心变体策略（按五元组 $\Psi_V = \langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B}, \mathcal{C} \rangle$ 组织）** 的完整双向溯源映射。
- **配套设计文档**：面向论文写作与 Agent 变体生成的通俗版 13 条核心策略规范，请直接参阅 [variant_generation_strategies.md](file:///root/code_check/doc/design/variant_generation_strategies.md)。

---

## 零、全范式宏观实证发现

横向对比 72 个官方测试套件后，可以总结出 4 条支撑“从 CVE 自动生成高泛化 Query”研究设计的核心规律：

1. **头部套件严密对抗，长尾套件覆盖稀疏**：核心高频 CWE（如 `CWE-502`、`CWE-611`、`CWE-918`、`CWE-117`、`CWE-079`、`CWE-089`、`CWE-090`、`CWE-552`、`CWE-940`、`CWE-023`）往往包含数十至上千条正/负/对抗用例；而部分小众套件（如 `CWE-094/InsecureBeanValidation`、`CWE-501/TrustBoundaryViolation`、`CWE-094/MvelInjection`、`CWE-134`、`CWE-681`）仅有极简冒烟样例。
2. **对抗性假修复与配置缺陷是拉开 Query 质量差距的关键**：官方测试最核心的判别手段是构造大量 **“外观像修复、实际可绕过”** 的边界变体——包括可被污染的白名单、单次 URL 解码、`replaceFirst` 代替 `replaceAll`、合取安全开关漏配一项、安全注解被覆盖、控制流分支写反或未早退合流穿透等。
3. **无害对照（Benign Control）是防止规则过宽误报的标配**：官方普遍采用两类对照——在**源端**用 100% 相同的下游代码搭配常量/本地可信源；在**汇聚端**保留同一危险 API，但把污点移到无害参数位（如模板上下文、`?` 后 Query 参数、非 Shell 参数数组、LDAP 属性名）或安全重载/子类。
4. **控制变量单轴翻转与理论边界标注**：在 B1/B2/B3 套件中，官方频繁保持 Java 主干代码 100% 不变，仅翻转外部配置文件（`AndroidManifest.xml` / `.properties` / 布局 XML）、匹配模式或单条控制流语句；同时在源码中显式标注 `MISSING`（漏报）与 `SPURIOUS`（误报），直接揭示了静态数据流分析的真实难点边界。

---

## 一、范式 A（25 个官方测试套件）逐条拆解与 14 条原始策略

> **范式 A 特征**：经典全局远程/外部污点流（`ActiveThreatModelSource` → `MaD sinkModel` / 标准危险原语），侧重测试 API 生态广度、跨过程/容器传播穿透力、无害参数角色区分、等价防御与对抗性假修复。

### 1.1 范式 A 全部 25 个官方测试套件逐条拆解

#### 1. CWE-022 `TaintedPath`
- **测试文件**：[TaintedPath.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/TaintedPath.java)、[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/Test.java)（77 条告警）
- **D1 (Source)**：`Socket.getInputStream()` + `HttpServletRequest.getParameter()`。
- **D2 (Sink)**：覆盖 JDK `File` 18+ 个 receiver (`Argument[this]`) 方法与 `renameTo`/`createTempFile` 参数位、`FileReader`/`FileInputStream` 多种构造重载、`Class`/`ClassLoader`/`Module` 资源加载、`java.nio.file.Files` 全族重载（含 `copy` arg 0/1 双位）、以及 `StreamResult`、Commons `FileUtils`、Spring `FileCopyUtils`、Ant (`AntClassLoader`/`Copy`/`Expand`/`DirectoryScanner`)、Stapler `LargeText`、JMH 等 70+ 方法。
- **D3 (Propagation)**：`InputStream → InputStreamReader → BufferedReader.readLine()` 流链包装；返回 `Object` 的辅助函数 `source()` 经强转适配 `String`/`File`/`Path`/`FileDescriptor`/`FileSet`；`Path.resolve().normalize().toAbsolutePath()` 链式转换。
- **D4a (Safe)**：4 种等价防御——`!contains("..") && startsWith(prefix + "/")`、`normalize().toAbsolutePath()` 配 `startsWith(dir + File.separator)`、拒绝 `..`/`/`/`\`、`new File(filename).getName()` 仅取文件名。
- **D4b (Adversarial)**：本套件未单列假修复（由 CWE-023 专门测试）。

#### 2. CWE-074 `JndiInjection`
- **测试文件**：[JndiInjectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-074/JndiInjection/JndiInjectionTest.java)（77 条告警）
- **D1 (Source)**：Spring `@Controller` `@RequestParam`。
- **D2 (Sink)**：JDK `InitialContext`/`DirContext`/`InitialLdapContext`（`lookup`/`lookupLink`/`doLookup`/`rename`/`list`/`listBindings`/`search`）、Spring `JndiTemplate` 与 `LdapTemplate`、Shiro `JndiTemplate`、JMX `JMXConnector(Factory).connect`、以及通过 `Hashtable.put`/`Properties.setProperty` 注入 `Context.PROVIDER_URL`。
- **D3 (Propagation)**：`CompositeName`/`CompoundName` 及链式 `new CompositeName().add(s)` 包装；多步 JMX 链路 `String → JMXServiceURL → newJMXConnector → connect()`；`Properties` 经构造器与 `setEnvironment` 传递。
- **D4a (Safe)**：默认/关闭的 `SearchControls(returningObjFlag=false)`、未开 flag 时的 `AttributesMapper`/`NameClassPairCallbackHandler`、非递归 `unbind(name, false)`、无害属性键 `Context.SECURITY_PRINCIPAL`。
- **D4b (Adversarial)**：`setReturningObjFlag(true)` 或构造器第 5 参传 `true` 使原本安全的 `AttributesMapper` 也变危险；递归 `unbind(name, true)`；用原始字符串 `"java.naming.provider.url"` 替代常量 `Context.PROVIDER_URL`。

#### 3. CWE-074 `XsltInjection`
- **测试文件**：[XsltInjectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-074/XsltInjection/XsltInjectionTest.java)（24 条告警）
- **D1 (Source)**：`Socket.getInputStream()` + Spring `@RequestParam`。
- **D2 (Sink)**：JAXP `Transformer.transform`（经 `newTransformer` 和 `newTemplates().newTransformer()`）；Saxon `XsltTransformer.transform` 及 `Xslt30Transformer` 的 `transform`/`applyTemplates`/`callFunction`/`callTemplate` 全部重载。
- **D3 (Propagation)**：四大 JAXP `Source` 包装全覆盖（`StreamSource`、`SAXSource`、`StAXSource`、`DOMSource`）及嵌套解析器；多阶段编译链接链 `XsltCompiler.compile/compilePackage → link → load/load30`。
- **D4a (Safe)**：开启 `XMLConstants.FEATURE_SECURE_PROCESSING = true`；仅编译加载但调用 `.close()` 未执行转换；转换无污点 `Source`。
- **D4b (Adversarial)**：只配了防 XXE 属性（`ACCESS_EXTERNAL_DTD=""`/`ACCESS_EXTERNAL_STYLESHEET=""`）但没开 `FEATURE_SECURE_PROCESSING`（仍报）；显式设 `FEATURE_SECURE_PROCESSING = false`（仍报）；在 `<xsl:stylesheet>` 模板字符串中局部拼接污点。

#### 4. CWE-078 `ExecTainted`
- **测试文件**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-078/Test.java)（5 条告警）
- **D1 (Source)**：`main(String[] args)` 经三元运算符提取。
- **D2 (Sink)**：`ProcessBuilder(String...)` 与 `ProcessBuilder(List<String>)`。
- **D3 (Propagation)**：跨方法传参；对照 4 种等价命令构造——单字符串 `+` 拼接、`new String[]{...}` 数组初始化、`ArrayList.add(...)` 集合、先创建数组再下标赋值 `cmd1[1] = ...`。
- **D4a (Safe)**：非 Shell 程序 `"./customTool"` 通过数组/List/下标赋值传参（3 种全放行）；硬编码命令 `"ls"`/`"/bin/ls"`。
- **D4b (Adversarial)**：Shell 解释器 `"/bin/bash", "-c"` 即使用数组/List 传参依然报警；非 Shell 程序用单字符串拼接 `"./customTool " + arg` 依然报警。

#### 5. CWE-078 `ExecTaintedEnvironment`
- **测试文件**：[TaintedEnvironment.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-078/TaintedEnvironment.java)、[ExecTaintedEnvironment.ql](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-078/ExecTaintedEnvironment.ql)
- **D1 (Source)**：自定义 `RemoteFlowSource` stub `source()`。
- **D2 (Sink)**：`ProcessBuilder.environment()` 上的全族 Map 修改方法（`put`/`putAll`/`putIfAbsent`/`replace` 2 参和 3 参重载），以及 `Runtime.exec(cmd, envp)` 第 2 参。
- **D3 (Propagation)**：Fluent 链式 `pb.environment().put(...)` vs 局部变量别名 `Map env = pb.environment(); env.put(...)`；`Map.of("USER", s)` → `putAll`；**Map key 与 value 位置对称测试**；数组包装 `new String[]{kv}`。
- **D4a / D4b**：本套件以正向覆盖为主，重点验证非显而易见的 Map key 污染、条件/批量修改器与别名追踪。

#### 6. CWE-079 `XSS`
- **测试文件**：[XSS.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/XSS.java)、[JaxXSS.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/JaxXSS.java)、[JsfXSS.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/JsfXSS.java)、[SpringXSS.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-079/semmle/tests/SpringXSS.java)
- **D1 (Source)**：4 大 Web 框架全覆盖——Servlet (`getParameter`/`getPathInfo`)、JAX-RS (`@GET`/`@POST`)、Spring MVC (`@RestController`/`@GetMapping`)、JSF (`ExternalContext` Map/Cookie/Header)。
- **D2 (Sink)**：Servlet `Writer.print`/`OutputStream.write`、JAX-RS `Response.ok`/`ResponseBuilder.entity`/直接返回 `String`、Spring `ResponseEntity` (`ok`/`of`/`body`/构造器)/直接返回 `String`、JSF `ResponseWriter.write`。
- **D3 (Propagation)**：字符串拼接、`getBytes()`、`Map.get`/`keySet`/`Iterator.next`、`Optional.of(...)`；Fluent 链式 vs 中间 Builder 变量、以及**调换 `type()` 与 `entity()` 调用顺序**；类级 vs 方法级 `@Produces` 继承。
- **D4a (Safe)**：转义函数（`hudson.Util.escape`、`HtmlUtils.htmlEscape`）、安全 API（`ResponseWriter.writeText`、`sendError`）；安全 `Content-Type`（`text/plain`/`application/json`，通过 `setContentType`/`setHeader`/`addHeader`/`@Produces`/`MediaType`/`Variant`/`.contentType()` 设置）。
- **D4b (Adversarial)**：**混合 `produces` 数组** `{TEXT_HTML, APPLICATION_JSON}` 仍报；类级安全 `@Produces` 被方法级或运行时 `.type(TEXT_HTML)`/`.contentType(TEXT_HTML)` **覆盖**后仍报；未指定默认 media type 按不安全处理。

#### 7. CWE-089 `SqlTainted`
- **测试文件**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-089/semmle/examples/Test.java)、[Mongo.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-089/semmle/examples/Mongo.java)、[AllowListSanitizerWithJavaUtilList.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-089/semmle/examples/AllowListSanitizerWithJavaUtilList.java)、[AllowListSanitizerWithJavaUtilSet.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-089/semmle/examples/AllowListSanitizerWithJavaUtilSet.java)
- **D1 (Source)**：`main(String[] args)` 跨方法索引传入。
- **D2 (Sink)**：JDBC (`executeQuery`/`executeUpdate`/`executeLargeUpdate`/`prepareCall`/`prepareStatement`) + MongoDB (`JSON.parse`/`BasicDBObject.parse`)。
- **D3 (Propagation)**：SQL 条件位与表名位拼接、`StringBuilder.append().toString()`、Java 21 带守卫的模式匹配 `switch`。
- **D4a (Safe)**：`PreparedStatement` 占位符 `?`；字符循环校验器；无害类型（`int`/枚举/`Class.getName`/`Double.toString`）；**常量 `List`/`Set` 白名单**（`List.of`/`Set.of`/`Collections.unmodifiable*`/`Arrays.asList`/纯字面量 `ArrayList`/`HashSet`，含 `toLowerCase()`/`toUpperCase()` 配 `.contains()`）。
- **D4b (Adversarial)**：将污点直接拼进 `prepareStatement`/`prepareCall`；**“被污染的白名单”系统压力测试**——白名单混入非常量/污点元素、非 `final` 静态白名单事后被覆盖、辅助方法偷偷追加非常量元素、条件/三元合并安全与不安全列表、Lambda 内部修改白名单。

#### 8. CWE-090 `LdapInjection`
- **测试文件**：[LdapInjection.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-090/LdapInjection.java)
- **D1 (Source)**：Spring `@Controller` `@RequestParam`。
- **D2 (Sink)**：4 大 LDAP 库平权覆盖——JNDI (`DirContext`/`LdapContext.search`)、UnboundID (`LDAPConnection.search`/`searchForEntry`/`asyncSearch`)、Spring LDAP (`LdapTemplate` 全族查询/认证)、Apache Directory API (`LdapConnection.search`)，且**分别独立测试 Base DN 与 Filter 两个注入槽位**。
- **D3 (Propagation)**：大量中间对象/Builder 穿透（`LdapName`、`Filter.create`/`createNOTFilter`/`toNormalizedString(StringBuilder)`、`SearchRequest.duplicate`/`setBaseDN`/`setFilter`、`LdapNameBuilder`、`HardcodedFilter`、`LdapQueryBuilder`、`Dn`、`SearchRequestImpl`）。
- **D4a (Safe)**：参数化过滤 `(uid={0})`、结构化安全构造（`Rdn`、`Filter.createEqualityFilter`、`LdapNameBuilder.add(k, v)`、`EqualsFilter`、`EqualityNode`）、编码器（ESAPI `encodeForLDAP`、Spring `LdapEncoder`、UnboundID `Filter.encodeValue`）、**无害参数位**（属性 varargs、密码参数）。
- **D4b (Adversarial)**：误将拼接字符串喂给原始包装器（`Filter.create`、`HardcodedFilter`、`new LdapName`、单参 `LdapNameBuilder.add(str)`、`new Dn`）。

#### 9. CWE-094 `GroovyInjection`
- **测试文件**：[GroovyClassLoaderTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/GroovyInjection/GroovyClassLoaderTest.java)、[GroovyCompilationUnitTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/GroovyInjection/GroovyCompilationUnitTest.java)、[GroovyEvalTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/GroovyInjection/GroovyEvalTest.java)、[GroovyShellTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/GroovyInjection/GroovyShellTest.java)、[TemplateEngineTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/GroovyInjection/TemplateEngineTest.java)
- **D1 (Source)**：Servlet `getParameter(...)` 及 `Object` 强转辅助函数。
- **D2 (Sink)**：`GroovyClassLoader.parseClass`、`CompilationUnit`/`JavaAwareCompilationUnit.compile`、`Eval.me/x/xy/xyz`（脚本位于参数 0..3）、`GroovyShell.evaluate/parse/run` 全重载、`TemplateEngine.createTemplate`。
- **D3 (Propagation)**：`GroovyCodeSource`、`ByteArrayInputStream(s.getBytes())`、`StringReader`、`URI`/`URL`、`StringReaderSource`、`SourceUnit` 包装；**状态化对象污点**（`cu.addSource(...)` → `cu.compile()`）。
- **D4a (Safe)**：**参数位对照**（`addSource`/`SourceUnit` 仅污染 arg 0 源码名、arg 1 为常量 `"safe"` 时安全）；**安全子类对照**（`JavaStubCompilationUnit.compile()` 仅生成桩代码，不报）。
- **D4b (Adversarial)**：聚焦多态子类区分与多参数位精确定位。

#### 10. CWE-094 `InsecureBeanValidation`
- **测试文件**：[InsecureBeanValidation.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/InsecureBeanValidation.java)
- **D1 (Source)**：`ConstraintValidator.isValid(String object, ...)` 参数 0。
- **D2 (Sink)**：`ConstraintValidatorContext.buildConstraintViolationWithTemplate(value)`。
- **D3 (Propagation)**：局部拼接 `object + " is invalid"` → Fluent 链式调用。
- **D4a (Safe)**：静态模板加消息参数占位 `"literal {message_parameter}"`。
- **D4b (Adversarial)**：*极简套件，尚未包含对抗用例。*

#### 11. CWE-094 `JexlInjection`
- **测试文件**：[Jexl2Injection.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/JexlInjection/Jexl2Injection.java)、[Jexl3Injection.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/JexlInjection/Jexl3Injection.java)（23 条告警）
- **D1 (Source)**：`Socket.getInputStream()` + Spring `@PostMapping` 的 `@PathVariable`、平铺 `@RequestBody Data`、以及**嵌套 POJO** `@RequestBody CustomRequest` (`getData().getExpr()`)。
- **D2 (Sink)**：**JEXL2 与 JEXL3 跨主版本全覆盖**（`Expression`/`JexlExpression`、`Script`/`JexlScript`、`JexlEngine.getProperty/setProperty`、`UnifiedJEXL`/`JxltEngine` 的 `Expression`/`Template`）。
- **D3 (Propagation)**：高阶函数式回调 `Consumer<String>` + 方法引用；两阶段“编译 → 执行”链（`createExpression/Script/Template` → receiver `this` 上的 `evaluate/execute/prepare/callable`）；嵌套 POJO getter 传播。
- **D4a / D4b**：本套件未包含安全沙箱负样本（但 Query 本身支持 `SandboxedJexlFlow`）。

#### 12. CWE-094 `MvelInjection`
- **测试文件**：[MvelInjectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/MvelInjection/MvelInjectionTest.java)（13 条告警）
- **D1 (Source)**：跨方法辅助函数 `read(Socket)`。
- **D2 (Sink)**：4 层执行 API 全覆盖——静态 `MVEL`/`MVELRuntime`、底层编译对象 `ExecutableStatement`/`CompiledExpression`/`CompiledAccExpression`、JSR-223 `MvelScriptEngine`/`MvelCompiledScript`、模板引擎 `TemplateRuntime`。
- **D3 (Propagation)**：`String.toCharArray()` 转字符数组；多级编译包装链（`ExpressionCompiler → compile → CompiledExpression → MvelCompiledScript`）；receiver (`this`) vs 位置参数 (`arg 0` / `arg 1`) 对照。
- **D4a / D4b**：本套件仅包含正向覆盖。

#### 13. CWE-094 `TemplateInjection`
- **测试文件**：[FreemarkerSSTI.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/TemplateInjection/FreemarkerSSTI.java)、[JinJavaSSTI.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/TemplateInjection/JinJavaSSTI.java)、[PebbleSSTI.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/TemplateInjection/PebbleSSTI.java)、[ThymeleafSSTI.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/TemplateInjection/ThymeleafSSTI.java)、[VelocitySSTI.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/TemplateInjection/VelocitySSTI.java)（29 条告警）
- **D1 (Source)**：Spring `@Controller` 中的 `HttpServletRequest.getParameter()`。
- **D2 (Sink)**：5 大主流 Java 模板引擎——FreeMarker（7 个 `Template` 构造器重载 + `StringTemplateLoader.putTemplate`）、Jinjava (`render`/`renderForResult`)、Pebble (`getTemplate`/`getLiteralTemplate`)、Thymeleaf (`process`/`processThrottled` 的 `String` 与 `TemplateSpec` 重载)、Velocity (`evaluate`/`parse`/`putStringResource`)。
- **D3 (Propagation)**：`StringReader`、`TemplateSpec` 包装；区分“直接渲染模板字符串”与“向模板仓库注册模板”。
- **D4a (Safe)**：**经典参数角色对照**——把污点放进模板数据上下文（FreeMarker `root.put("code", code)`、Velocity `context.put("code", code)`）渲染静态模板（全放行）。
- **D4b (Adversarial)**：无单独对抗项。

#### 14. CWE-113 `ResponseSplitting`
- **测试文件**：[ResponseSplitting.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-113/semmle/tests/ResponseSplitting.java)
- **D1 (Source)**：`getParameter()`（危险）vs 天然无 CRLF 的元数据 `getHeader("Origin")`、`cookie.getName()`（安全）。
- **D2 (Sink)**：`HttpServletResponse.addCookie`、`addHeader`、`setHeader`。
- **D3 (Propagation)**：`new Cookie("name", tainted)` 构造器传播；跨方法净化函数 `removeSpecial()`。
- **D4a (Safe)**：白名单 `replaceAll("[^a-zA-Z ]", "")`；链式清除 `\n` 和 `\r`；字符类 `replaceAll("[\n\r]", "")`；含换行的复杂正则分支替换；无 CRLF 源。
- **D4b (Adversarial)**：**`replaceFirst("[^a-zA-Z]", "")` 仅删首个非法字符（仍报）**；套件同时记录了仅删 `\n` 或仅删 `\r` 的单换行替换漏报边界（`FALSE NEGATIVE`）。

#### 15. CWE-117 `LogInjection`
- **测试文件**：[LogInjectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-117/LogInjectionTest.java)（约 1,897 条告警）
- **D1 (Source)**：通用 `Object source()` 强转为 `String`/`CharSequence`/`Message`/`Supplier`/`MessageSupplier`/`EntryMessage`/`LogRecord` 及 `Object[]`。
- **D2 (Sink)**：**11 个日志框架穷举重载矩阵**（Log4j 1/2 + `LogBuilder`、Commons Logging、JBoss `BasicLogger`/`Logger`、SLF4J + `LoggingEventBuilder`、SciJava、Google Flogger 0–11 参、JUL、Android `Log`、CXF `LogUtils`）。
- **D3 (Propagation)**：`Object[]` 数组元素、可变参数/格式化参数位（不止第 0 参）、`if/else` 控制流分支敏感守卫。
- **D4a (Safe)**：`replace`/`replaceAll` 清除 `\n`/`\r`/`\R`/`[^a-zA-Z]` 为 `""` 或 `'_'`；黑名单正则 `else` 分支放行、白名单正则 `if` 分支放行（`String.matches` 与 `Pattern.matches` 双版本）。
- **D4b (Adversarial)**：**教科书级的 Sanitizer & Guard 对抗矩阵**——(1) 把 `\n` 替换成 `\r`/`\n`（再引入换行）；(2) 替换了无关字符；(3) 否定字符类误包含换行 `[^a-zA-Z\n]`；(4) 黑/白名单正则的 **`if`/`else` 分支写反**；(5) `[^a-zA-Z]*` 在两个分支都放行换行；(6) 过窄黑名单 `[\n]*` 漏拦 `"a\nb"`。

#### 16. CWE-470 `FragmentInjection`
- **测试文件**：[MainActivity.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-470/MainActivity.java)、[AndroidManifest.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-470/AndroidManifest.xml)
- **D1 (Source)**：Android `getIntent().getStringExtra("fname")` + Manifest 导出状态。
- **D2 (Sink)**：`FragmentTransaction.add`/`attach`/`replace` 全部 9 个重载（含传 `Class` 和传 `Fragment` 实例）。
- **D3 (Propagation)**：`Class.forName(fname)` → 强转 → 直接传 `Class` 或 `.newInstance()`；`Fragment.instantiate(this, fname)`。
- **D4a (Safe)**：硬编码 `Fragment.class.newInstance()`；`isValidFragment` 白名单校验；`android:exported="false"` 未导出组件。
- **D4b (Adversarial)**：导出组件中 `isValidFragment` 无条件 `return true`。

#### 17. CWE-501 `TrustBoundaryViolation`
- **测试文件**：[TrustBoundaryViolations.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-501/TrustBoundaryViolations.java)
- **D1 (Source)**：`HttpServletRequest.getParameter(...)`。
- **D2 (Sink)**：`HttpSession.setAttribute(String, Object)`。
- **D3 (Propagation)**：直接变量流 vs 净化返回值流 vs 条件守卫流。
- **D4a (Safe)**：同时对照**转换型净化**（ESAPI `getValidInput`）与**布尔守卫型净化**（`if (validator.isValidInput(...))`）。
- **D4b (Adversarial)**：*极简套件，无对抗用例。*

#### 18. CWE-502 `UnsafeDeserialization`
- **测试文件**：[A.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/A.java)、[B.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/B.java)、[C.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/C.java)、[JacksonTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/JacksonTest.java)、[FlexjsonServlet.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/FlexjsonServlet.java)、[GsonServlet.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/GsonServlet.java)、[JabsorbServlet.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/JabsorbServlet.java)、[JoddJsonServlet.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/JoddJsonServlet.java)、[ObjectMessageTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/ObjectMessageTest.java)、[TestMessageBodyReader.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/TestMessageBodyReader.java)、[GsonActivity.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-502/GsonActivity.java)
- **D1 (Source)**：**6 种入口协议**——Socket、Servlet (`getParameter`/`getReader`)、JMS `Message`、JAX-RS `MessageBodyReader`、Android `Intent` + `Parcelable`、自定义 `ObjectInput`/`MyObjectInput`。
- **D2 (Sink)**：**15+ 种二进制/XML/YAML/JSON 反序列化引擎**全覆盖。
- **D3 (Propagation)**：流/字节数组/Reader/Tree/Parser 多层包装；Lambda 回调 `withSocket`；跨类 `Parcelable.Creator`；**双污点（数据 + 动态 `Class.forName` 类型）**；`@JsonTypeInfo` 经**类继承（`Employee extends Person`）和字段组合（`Task.assignee`）传播**；Fluent 链式 vs 拆行配置 + 干扰指令穿插；构造器初始化 vs `.init(is)` 事后初始化。
- **D4a (Safe)**：`SerialKiller`、`Kryo.setRegistrationRequired(true)`（跨方法工厂）、`SafeConstructor`、`json-io USE_MAPS=true`、Jackson `PolymorphicTypeValidator`（setter & Builder 两种）、具体类锁定（Flexjson/Gson/Jabsorb/Jodd `allowClass`/`withClassMetadata(false)`/`setClassMetadataName(null)`）。
- **D4b (Adversarial)**：SnakeYAML `new Constructor(A.class)` 仍不安全；Flexjson `Object.class` 与非 `null` 路径 `use("abc", Person.class)` 仍不安全；Gson 配了 `RuntimeTypeAdapterFactory` 但目标类仍由 `Class.forName` 控制；Jackson `enableDefaultTyping()` 无校验器；Jodd `parse(json, null)` + `.lazy(true)`。

#### 19. CWE-552 `UrlForward`
- **测试文件**：[UrlForwardTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-552/UrlForwardTest.java)
- **D1 (Source)**：Spring `@GetMapping`、Servlet (`getParameter`/`getServletPath`/`getQueryString`)、Stapler `StaplerRequest`。
- **D2 (Sink)**：Spring `ModelAndView`（构造器/`setViewName`）与返回 `"forward:" + url`；Servlet `RequestDispatcher.forward`/`include`（来自 `request` 与 `ServletContext`）；Stapler `StaplerResponse.forward`。
- **D3 (Propagation)**：前后缀拼接；`Paths.get().resolve().normalize().toString()`；单次 vs `while` 循环 `URLDecoder.decode`。
- **D4a (Safe)**：`"redirect:" + url`（非 Forward）；**`?` 后的 Query 参数位拼接**（`"/index.jsp?token=" + url` 及 `StringBuilder.append('?')`）；精确白名单 `.equals()`；完整防御组合（`while (path.contains("%"))` 循环解码 或 `!contains("%")` 拒绝编码 + `!startsWith("/WEB-INF") && !contains("..")`，且测试嵌套顺序互换）。
- **D4b (Adversarial)**：**解码 × 路径校验的笛卡尔积对抗**——无解码仅 `startsWith`/`!contains("..")`/`Path.normalize()`（可编码绕过）；**单次 `URLDecoder.decode`**（可双重编码绕过）；反转条件 `if (path.contains("%"))`。

#### 20. CWE-601 `UrlRedirect`
- **测试文件**：[UrlRedirect.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-601/semmle/tests/UrlRedirect.java)、[UrlRedirect2.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-601/semmle/tests/UrlRedirect2.java)、[mad/Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-601/semmle/tests/mad/Test.java)
- **D1 (Source)**：Servlet `getParameter` 直接调用与 `Object` 强转辅助方法。
- **D2 (Sink)**：`sendRedirect`、`setHeader("Location", ...)`、`addHeader(LOCATION_HEADER_KEY, ...)`（常量头名）、Stapler `HttpResponses.redirectTo`。
- **D3 (Propagation)**：跨方法 helper `weakCleanup`；常量字段头名；`new URI(s)` 解析后再 `.toString()`。
- **D4a (Safe)**：单值/列表白名单（`.equals`/`.contains`）；固定域名 `?` 后参数拼接；`URI` 结构化校验（`!url.isAbsolute()` 或 `"example.org".equals(url.getHost())`）。
- **D4b (Adversarial)**：非递归黑名单替换 `input.replaceAll("http://", "")`（可嵌套绕过，仍报）。

#### 21. CWE-643 `XPathInjection`
- **测试文件**：[XPathInjectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-643/XPathInjectionTest.java)（61 条告警）
- **D1 (Source)**：双参数 `getParameter("user")` 与 `getParameter("pass")`。
- **D2 (Sink)**：JDK `XPath` 及自定义子类 `XPathImplStub`（`evaluate`/`evaluateExpression`/`compile`）；dom4j `Document`/`Node`/`DocumentFactory`/`ProxyDocumentFactoryStub`/`DocumentHelper`/`Namespace` 及 `DefaultXPath`/`XPathPattern` 构造器。
- **D3 (Propagation)**：`+` 拼接 vs `StringBuffer.append().toString()`；接口与抽象父类多态继承。
- **D4a (Safe)**：参数化 XPath——JDK `XPathVariableResolver` 与 dom4j/Jaxen `SimpleVariableContext`。
- **D4b (Adversarial)**：**次要参数位注入**——`document.selectNodes(safeExpr, taintedSortExpr)` 与 `DocumentHelper.sort(list, taintedExpr)` 的 arg 1 排序表达式注入。

#### 22. CWE-730 `RegexInjection`
- **测试文件**：[RegexInjectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-730/RegexInjection/RegexInjectionTest.java)（18 条告警）
- **D1 (Source)**：`getParameter("pattern")` 与同方法内无害对照组 `getParameter("input")`（验证仅追踪正则参数位）。
- **D2 (Sink)**：`String`（`matches`/`split`/`replaceFirst`/`replaceAll`）、`Pattern`（`compile` 1/2 参、`matches`）、Commons `RegExUtils`（arg 1 的 6 个 `String` 重载）、Guava `Splitter.onPattern`。
- **D3 (Propagation)**：锚定拼接 `"^" + pattern + "=.*$"`；跨方法恒等包装 `foo(String)`；链式 `Pattern.compile(...).matcher(...).matches()` vs 局部变量拆分。
- **D4a (Safe)**：`Pattern.quote(pattern)`、`Pattern.compile(pattern, Pattern.LITERAL)`、以及 `Pattern` 类型重载区分（不重复在 `RegExUtils(Pattern)` 上报警）。
- **D4b (Adversarial)**：传非 `LITERAL` 标志位 `Pattern.compile(pattern, 0)` 仍报；前后加 `^`/`$` 锚点不能消除注入。

#### 23. CWE-917 `OgnlInjection`
- **测试文件**：[OgnlInjection.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-917/OgnlInjection.java)（21 条告警）
- **D1 (Source)**：Spring `@Controller` `@RequestParam`。
- **D2 (Sink)**：`Ognl.getValue`/`setValue`、`Node.getValue`/`setValue`、`ExpressionAccessor.get`/`set`、Struts `OgnlUtil.getValue`/`setValue`/`callMethod`。
- **D3 (Propagation)**：直接字符串求值 vs `parseExpression`/`compileExpression` → `Object`/强转 `Node` → `tree.getAccessor()` 两阶段/三阶段流；**安全对象事后覆盖（Post-Update Mutation）**。
- **D4a (Safe)**：硬编码安全表达式在被覆盖前不报。
- **D4b (Adversarial)**：**安全对象事后篡改**——先用安全字面量编译出 `ExpressionAccessor`，再调用 `accessor.setExpression(taintedTree)` 替换其内部表达式后求值（必须报警）。

#### 24. CWE-918 `RequestForgery`
- **测试文件**：[ApacheHttpSSRF.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/ApacheHttpSSRF.java)、[ApacheHttpSSRFVersion5.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/ApacheHttpSSRFVersion5.java)、[SpringSSRF.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/SpringSSRF.java)、[SanitizationTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/SanitizationTests.java)、[JdbcUrlSSRF.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/JdbcUrlSSRF.java)、[JavaNetHttpSSRF.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/JavaNetHttpSSRF.java)、[URLClassLoaderSSRF.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-918/URLClassLoaderSSRF.java) 等 11 个文件（319 条告警）
- **D1 (Source)**：`HttpServletRequest.getParameter(...)` + 静态 helper `source()`。
- **D2 (Sink)**：JDK (`URL`/`HttpRequest`/`DatagramSocket`/`URLClassLoader`)、Apache HttpClient **v4 与 v5 跨主版本全族**、Spring (`RestTemplate`/`RequestEntity`/`WebClient`)、JDBC/数据源（`DriverManager`/`HikariConfig`/`DataSourceBuilder`/`Jdbi`）、JAX-RS/Jakarta RS、Play WSClient、CXF 等。
- **D3 (Propagation)**：`URI`/`URL`/`HttpHost`/`BasicRequestLine` 互相转换；`URL[]` 数组、`Properties.setProperty("jdbcUrl", ...)`、`Map.of`；`+`、`StringBuilder`、`String.format` 全方式构造 URL。
- **D4a (Safe)**：主机锁定前缀 `"https://example.com/" + param`（覆盖 `+`/`StringBuilder`/`String.format`）；`RestTemplate` 固定主机路径模板 `"http://safe.com/{foo}"`、未使用的尾部 vararg、污染 Map key 而非 value。
- **D4b (Adversarial)**：**URL 边界精密对抗**——(1) 安全域名放错位置（`param + "https://example.com/"`）；(2) 仅锁定协议头（`"https" + param + "://example.com/dir/"`）；(3) **主机端口后漏写 `/`**（`String.format("%s://%s:%s%s", "http", "myserver.com", "80", param)`，仍可注入 authority/port/userinfo）。

#### 25. CWE-940 `AndroidIntentRedirection`
- **测试文件**：[AndroidIntentRedirectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-940/AndroidIntentRedirectionTest.java)、[AndroidManifest.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-940/AndroidManifest.xml)（45 条告警）
- **D1 (Source)**：导出 `Activity` 中的嵌套 `getParcelableExtra`、字符串 `getStringExtra`、以及 URI 解析 `Intent.parseUri`/`getIntent`/`getIntentOld`。
- **D2 (Sink)**：Activity 启动族（含 `startActivities(Intent[])`）、Service 启动族、Broadcast 发送族（共 20+ 重载）。
- **D3 (Propagation)**：`Intent[]` 数组、`Object` 延迟强转；新 `Intent` 经 `setClassName`/`setPackage`/`setComponent(ComponentName)` 装配；`ComponentName` 构造器与 `createRelative`；**原地篡改原始 Intent**（`originalIntent.setClassName(tainted)`）。
- **D4a (Safe)**：同时校验 `getPackageName().equals(...) && getClassName().equals(...)` 的 `true` 分支；重发未修改的原始 `getIntent()` 或拷贝 `new Intent(originalIntent)`；用硬编码覆盖 `originalIntent` 的目标组件；`bindService` 与未导出 Activity。
- **D4b (Adversarial)**：**不完整联合校验**——只校验 `getPackageName()`（仍可拉起内部未导出组件）或只校验 `getClassName()`（仍可跨包劫持）；完整双校验的 **`else` 分支**。

### 1.2 范式 A 提炼的 14 条原始变体策略

| 编号 | 原始策略名称 | 具体改写操作 | 预期标签 | 官方实证代表 |
|---|---|---|---|---|
| **S1** | 跨框架/跨协议入口替换 | `Servlet getParameter` ↔ Spring `@RequestParam/@RequestBody(嵌套POJO)` ↔ `Socket.getInputStream()` ↔ JAX-RS ↔ JMS ↔ Android `Intent` | **TP** | `022`, `079`, `094`, `502`, `552` |
| **S2** | 无害元数据/原生安全源对照 | 替换为协议上天然无载荷源（如 `getHeader("Origin")` 防 CRLF、未修改的 `getIntent()`） | **TN** | `113`, `940` |
| **K1** | 重载、Receiver 与次要参数位轮换 | 改用构造器/静态工厂其他重载；切换 `Argument[this]`、arg 1/2 排序/目标位、Map **key vs value**、varargs 尾部参数 | **TP** | `022`, `078`, `094`, `117`, `643` |
| **K2** | 接口多态子类与安全子类对照 | 定义/替换为接口自定义子类（`MyObjectInput`、`XPathImplStub`）作 TP；替换为安全子类（`SerialKiller`、`JavaStubCompilationUnit`）作 TN | **TP / TN** | `094`, `502`, `643` |
| **K3** | 跨库与跨主版本生态替换 | 同 CWE 切换库或主版本（Apache Http v4↔v5、JEXL2↔3、FreeMarker↔Velocity↔Thymeleaf、15+ 反序列化库） | **TP** | `074`, `090`, `094`, `502`, `918` |
| **K4** | 危险槽位 vs 无害角色位对照 | 保持同一 Sink API，将污点移至数据上下文（模板 `context.put`）、源码名（`addSource` arg 0）、`?` 后 Query 参数、LDAP 属性名/密码位 | **TN** | `090`, `094`, `552`, `601`, `918` |
| **P1** | 跨过程、高阶回调与嵌套 POJO | 抽成跨方法 helper（含 `Object` 强转）、包装进 `Consumer`/Lambda 回调、嵌套 POJO (`a.getB().getVal()`)、注解经继承/组合字段传播 | **TP** | `022`, `078`, `094`, `502`, `730` |
| **P2** | 容器、数组与字符串构建器改写 | `+` ↔ `StringBuilder`/`StringBuffer` ↔ `String.format` ↔ `getBytes()`/`toCharArray()` ↔ `new T[]{x}`/`arr[i]=x`/`List.add`/`Map.of`/`Optional.of` | **TP** | `078`, `079`, `089`, `094`, `643`, `918` |
| **P3** | 两阶段编译/包装与事后篡改 | 拆分为 `InputStream→Reader→Source`/`parseExpression→Node→evaluate`；或**先建安全对象再事后覆写**（`setExpression`/`setClassName`/`init`） | **TP** | `074`, `094`, `502`, `917`, `940` |
| **P4** | Fluent 链式 vs 别名拆行与干扰 | `a.b().c()` ↔ 拆成局部变量多行调用；穿插无关配置调用；调换配置方法与数据方法顺序（如 `type()` vs `entity()`） | **TP / TN** | `078`, `079`, `502` |
| **B1** | 多机制等价安全防御替换 | 将原补丁替换为等价防御：转义原语 / 参数化 API / 常量不可变白名单 / 安全类型收窄 / 跨方法 `validate()` / 非 Shell 命令数组 | **TN** | `022`, `078`, `079`, `089`, `090`, `501`, `601`, `643`, `730`, `918` |
| **B2** | 破损净化、单次解码与分支反转 | `replaceFirst` 替 `replaceAll`、仅删 `\n` 或替换值含 `\n`、单次 `URLDecoder`、非递归去前缀、URL 漏 `/`、仅检一半联合条件、**`if/else` 分支写反** | **TP** | `113`, `117`, `552`, `601`, `918`, `940` |
| **B3** | 被污染/可变的白名单容器对抗 | 给 `allowlist.contains(x)` 注入缺陷：去掉 `final` 并事后覆盖、混入非常量/污点元素、辅助方法或 Lambda 偷偷 `add`、三元合并安全与不安全集合 | **TP** | `089` |
| **C1** | 安全开关错配、覆盖优先级与混合策略 | 设安全开关为 `false` 或用错属性（如 XXE 属性替 XSLT 开关）；类级安全注解被方法级/运行时覆盖；混合 `{SAFE, UNSAFE}` 策略数组；`Object.class`/非 `null` 根路径 | **TP** | `074`, `079`, `502` |

---

## 二、范式 B1（16 个官方测试套件）逐条拆解与 10 条增量策略

> **范式 B1 特征**：仍是外部不可信输入，但 Sink 升级为**语义原语、配置化引擎或控制流守卫**，漏洞成立通常依赖多个正交前提的合取：
> $$\text{Vuln}_{\text{B1}} = \text{TaintFlow}(s, k) \ \land \ \text{Config/Manifest/CFG/Mode/Bounds Precondition}(k)$$

### 2.1 范式 B1 全部 16 个官方测试套件逐条拆解

#### 1. CWE-020 `ExternalAPIsUsedWithUntrustedData`
- **测试文件**：[ExternalAPISinkExample.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-020/ExternalAPISinkExample.java)、[ExternalAPIsUsedWithUntrustedData.expected](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-020/ExternalAPIsUsedWithUntrustedData.expected)
- **D1 / D2 / D3**：极简冒烟测试（1 个 `request.getParameter("page")` 经 `+` 拼接流入 `HttpServletResponse.sendError(int, String)` `[param 1]`），验证按签名与参数位做计数聚合（`1 | 1`）。
- **D4a / D4b**：无负样本与对抗样本。

#### 2. CWE-020 `UntrustedDataToExternalAPI`
- **测试文件**：[ExternalAPISinkExample.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-020/ExternalAPISinkExample.java)、[UntrustedDataToExternalAPI.expected](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-020/UntrustedDataToExternalAPI.expected)
- **D1 / D2 / D3**：与上条共用极简夹具，验证 `path-problem` 路径归因到未建模外部 API 参数。
- **D4a / D4b**：无负样本与对抗样本。

#### 3. CWE-023 `PartialPathTraversalFromRemote`
- **测试文件**：[PartialPathTraversalTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-023/semmle/tests/PartialPathTraversalTest.java)（263 行，15 条告警）
- **D1 (Source)**：辅助方法 `dir()` 包装 `Socket.getInputStream() → BufferedReader.readLine() → new File(filename)`，以及派生的 `path()` 分割数组。
- **D2 (Sink)**：**“破损守卫”型 Sink**——在规范化污点路径 `File.getCanonicalPath()` 上调用 `String.startsWith(prefix)`，涵盖 `if` 条件内和独立表达式语句。
- **D3 (Propagation)**：括号表达式、局部变量提取（前缀或 receiver）、循环 + `StringBuilder` 重构路径后再 `new File`、三元表达式混合污染与非污染路径（`foo22`）。
- **D4a (Safe)**：同构无污点双胞胎（常量 receiver、返回 `null` 的非远程源 `foo8`、无污点 UNC 检查）；全形式尾部斜杠等价矩阵（`File.separator`、`File.separatorChar`、静态导入 `separatorChar`、`"/"`、`'/'`，以及双分支均补斜杠 `foo17`）；NIO 安全替代 `dir().toPath().normalize().startsWith(parent.toPath())`。
- **D4b (Adversarial)**：**非尾部斜杠字面量**（`"/usr" + "/dir"`、`parent.getCanonicalPath() + "/potato"` 依然报警）；三元单分支污染仍报警；**单分支条件修复**（`foo18` 仅在 `if` 分支补斜杠、`else` 漏补，暴露漏报边界）。

#### 4. CWE-094 `SpelInjection`
- **测试文件**：[SpelInjectionTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-094/SpelInjection/SpelInjectionTest.java)（7 条告警）
- **D1 (Source)**：`Socket.getInputStream().read(bytes)` → `new String(bytes, 0, n)`。
- **D2 (Sink)**：`Expression`/`SpelExpression` 上的求值方法——不仅测 `getValue()`，还测非显而易见的求值触发器 **`setValue(root, value)`** 和 **`getValueType()`**。
- **D3 (Propagation)**：两阶段“解析 → 求值”（`parseExpression` 与 `SpelExpressionParser.parseRaw`）；解析器引用形态覆盖局部变量、具体子类、匿名链式和 `static final` 静态字段 `PARSER`。
- **D4a (Safe)**：传入 `SimpleEvaluationContext.forReadWriteDataBinding().build()` 限制求值能力。
- **D4b (Adversarial)**：显式传入 **`StandardEvaluationContext`**（“传了 Context”本身并不安全，必须是受限的 `SimpleEvaluationContext`）。

#### 5. CWE-129 `ImproperValidationOfArrayConstruction`
- **测试文件**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-129/semmle/tests/Test.java)（2 条告警）
- **D1 (Source)**：`System.getProperty("userProperty")`（同文件中常量 `size = 0` 被隔离，不报）。
- **D2 (Sink)**：**两阶段“分配 → 访问”耦合 Sink**——`new int[size]` 配对后续无长度守卫的 `array[0]` 访问。
- **D3 (Propagation)**：`trim()` → `Integer.parseInt(...)` 位于 `try/catch (NumberFormatException)` 块内。
- **D4a (Safe)**：严格下界守卫 `if (size > 0)`；以及共享文件中的 `index < array.length` 守卫与正常量大小 `new int[2]`。
- **D4b (Adversarial)**：**Off-by-one 守卫绕过**——`if (size >= 0)` 允许分配长度为 0 的空数组，后续 `array2[0]` 依然报警。

#### 6. CWE-129 `ImproperValidationOfArrayIndex`
- **测试文件**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-129/semmle/tests/Test.java)（1 条告警）
- **D1 (Source)**：`System.getProperty("userProperty")`（同文件中 `SecureRandom.nextInt(10)` 与 `RandomUtils.nextInt(0, 10)` 作为非外部源被隔离）。
- **D2 (Sink)**：数组下标访问 `array[index]`。
- **D3 (Propagation)**：`trim()` → `Integer.parseInt(...)` 直连数组下标。
- **D4a (Safe)**：双侧边界守卫 `if (index >= 0 && index < array.length)`；短路 `&&` 守卫；以及**目标异常捕获屏障 `catch (ArrayIndexOutOfBoundsException)`**。
- **D4b (Adversarial)**：外层无关异常捕获 `catch (NumberFormatException)` 不构成边界屏障，依然报警。

#### 7. CWE-134 `ExternallyControlledFormatString`
- **测试文件**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-134/semmle/tests/Test.java)（6 条告警）
- **D1 (Source)**：本地 `System.getProperty("userProperty")` + 远程 `HttpServletRequest.getParameter(...)`。
- **D2 (Sink)**：`String.format`、`PrintStream.format`/`printf`、`Formatter.format(String, ...)`（arg 0）与 **`Formatter.format(Locale, String, ...)`（arg 1 重载位）**。
- **D3 (Propagation)**：过程内直传 + 跨方法辅助调用 `doGet → formatString(String)`。
- **D4a / D4b**：*极简套件，未包含安全/对抗用例。*

#### 8. CWE-190 `ArithmeticTainted`
- **测试文件**：[ArithmeticTainted.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-190/semmle/tests/ArithmeticTainted.java)、[Holder.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-190/semmle/tests/Holder.java)（9 条告警）
- **D1 (Source)**：`System.in` → `InputStreamReader` → `BufferedReader.readLine()` → `trim()` → `Integer.parseInt(...)`。
- **D2 (Sink)**：二元算术（`+`/`-`/`*`）与一元前置/后置自增自减（`data++`/`++data`/`data--`/`--data`），严格区分溢出与下溢诊断。
- **D3 (Propagation)**：跨方法传参；经对象字段存取 `Holder.setData`/`getData`。
- **D4a (Safe)**：乘法双侧边界守卫；**同类型兄弟实例隔离**（`Holder safe` vs `Holder tainted`）；位宽提升至 `long`（`data + 10L`）；带早退 `return` 的支配守卫；浮点运算 `double`。
- **D4b (Adversarial)**：守卫不支配 Sink（在 `if` 块外使用或未早退导致**合流穿透**，仍报）；**先提升再窄化强转** `(int)(data + 10L)`（仍报）；单向守卫后先 `- 1` 再 `+ 100`（记录为漏报边界）。

#### 9. CWE-266 `IntentUriPermissionManipulation`
- **测试文件**：[MainActivity.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-266/MainActivity.java)、[AndroidManifest.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-266/AndroidManifest.xml)（8 条告警）
- **D1 (Source)**：隐式导出 Activity 中的 `getIntent()` 与嵌套 `(Intent) getIntent().getParcelableExtra(...)`。
- **D2 (Sink)**：`Activity.setResult(RESULT_OK, intent)`。
- **D3 (Propagation)**：MaD 合成字段提取 + 强转；**原地对象状态修改**（`setData`/`setFlags`/`removeFlags`）；`if/else` 分支守卫。
- **D4a (Safe)**：覆盖安全 URI；清空全部标志 `setFlags(0)`；单次调用同时移除读写双标志 `removeFlags(READ | WRITE)`；守卫 `true` 分支（URI 相等或**合取位掩码校验 `(flags & READ) == 0 && (flags & WRITE) == 0`**）。
- **D4b (Adversarial)**：`setFlags` 仍保留写权限位、`removeFlags` 只清一个权限位、合法守卫的 **`else` 分支**放行 Sink（均报）；分两次顺序调 `removeFlags(READ); removeFlags(WRITE);` 标为 `SPURIOUS`，只校验单标志的 `true` 分支标为 `MISSING`。

#### 10. CWE-441 `UnsafeContentUriResolution`
- **测试文件**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-441/Test.java)、[AndroidManifest.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-441/AndroidManifest.xml)（11 条告警）
- **D1 (Source)**：显式导出 Activity 中的 `(Uri) getIntent().getParcelableExtra("URI_EXTRA")`。
- **D2 (Sink)**：`ContentResolver` 全族 8 个 `open*` 解析 API（`openInputStream`/`openOutputStream`/`openAssetFile*`/`openFile*`/`openTypedAssetFile*`）。
- **D3 (Propagation)**：`Intent → Parcelable → Uri`；**内联 `throw` 守卫** vs **跨方法 `private void validateXxx(uri)` 抛异常辅助守卫**。
- **D4a (Safe)**：精确 URI 相等校验；**“先 `normalize()` 再 `startsWith`”的有序两步白名单/黑名单守卫**（内联与跨方法各测一遍）。
- **D4b (Adversarial)**：**跳过规范化的裸前缀校验**（直接 `uri.getPath().startsWith("/data")` 或 `!path.startsWith("/safe/path")`，可被 `..` 绕过，均报警）。

#### 11. CWE-611 `XXE`
- **测试文件**：[DocumentBuilderTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/DocumentBuilderTests.java)、[TransformerTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/TransformerTests.java)、[SAXParserTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/SAXParserTests.java)、[SAXReaderTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/SAXReaderTests.java)、[XmlInputFactoryTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/XmlInputFactoryTests.java)、[XMLReaderTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/XMLReaderTests.java)、[SchemaTests.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-611/SchemaTests.java) 等 **17 个测试文件**（113 条告警）
- **D1 (Source)**：`Socket.getInputStream()`（13 文件）+ Spring `@PostMapping` `HttpServletRequest.getInputStream()`/`getReader()`（4 文件）。
- **D2 (Sink)**：JDK/JAXP 全族 11 种解析/转换/校验/反序列化器 + 7 种第三方 XML 库（dom4j、JDOM、Commons Digester、SimpleXML、OpenHealthTools CDAUtil、Rundeck ParserHelper）。
- **D3 (Propagation)**：数据流含 `InputStream → InputStreamReader → InputSource → SAXSource/StreamSource`、`byte[] → String`、`XMLDecoder`；**正交配置流**含工厂辅助方法 → **`ThreadLocal<DocumentBuilder>` 匿名内部类**、`SAXParserFactory → getXMLReader() → SAXSource/Unmarshaller`、事后 `SAXSource.setXMLReader(reader)`、重赋值 feature 变量。
- **D4a (Safe)**：完整的 `disallow-doctype-decl=true`；完整的 2-flag / 3-flag 外部实体禁用集合；成对空串属性（同时测常量与原始 URI 字符串）；StAX 双属性禁用；委托给已加固 `XMLReader`；默认安全 API（`DocumentHelper.parseText`）。
- **D4b (Adversarial)**：伪等价单一开关（`DocumentBuilder` 只设 `FEATURE_SECURE_PROCESSING=true` 仍报）；**穷举留一法（Leave-One-Out）** 在 2/3 个必需属性中逐一漏配 1 个（全报）；单开关布尔取反与非空错误串 `"ab"`/`"cd"`（全报）。

#### 12. CWE-681 `NumericCastTainted`
- **测试文件**：[Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-681/semmle/tests/Test.java)（1 条告警）
- **D1 (Source)**：`System.in` 经流读取器链与 `Long.parseLong(...)` 转换。
- **D2 (Sink)**：语言级窄化强转表达式 `(int) data`。
- **D3 (Propagation)**：流链 + 判空兜底分支。
- **D4a (Safe)**：双侧范围支配守卫 `if (data > Integer.MIN_VALUE && data < Integer.MAX_VALUE)` + `else throw`。
- **D4b (Adversarial)**：*极简套件，未测单侧缺界或错界对抗。*

#### 13. CWE-730 `PolynomialReDoS`
- **测试文件**：[PolyRedosTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-730/PolyRedos/PolyRedosTest.java)（25 条告警）
- **D1 (Source)**：`getParameter("inp")`（报）vs 排除的元数据 `getHeader("If-None-Match")`、`getRequestURI()`、`getCookies()[0].getName()`（不报）。
- **D2 (Sink)**：`String` (`matches`/`split`/`replaceAll`/`replaceFirst`)、`Pattern`/`Matcher` (`matches`/`find`/`split`/`splitAsStream`/`asPredicate`/`asMatchPredicate`)、Guava `Splitter` (`on(Pattern)`/`onPattern` 及链式修饰器与嵌套 `withKeyValueSeparator`)。
- **D3 (Propagation)**：正则来自局部变量或 `static` 字段 `Pattern`；**高阶 `Predicate` 组合子嵌套**（`.negate().and(...).or(...).test(tainted)` 与 `Predicate.not(...)`）。
- **D4a (Safe)**：**同名重载消歧**（`Splitter.on(String)` 纯字面量分割不报）；**匹配模式安全配对**（`.*a` 配全匹配 `matches`/`asMatchPredicate` 安全，`cd*d*` 配部分匹配 `find` 安全）。
- **D4b (Adversarial)**：**全匹配 vs 部分匹配模式翻转**（把 `asMatchPredicate()` 换成 `asPredicate()` 使 `.*b` 变漏洞）；包进 `Predicate` 组合子、加 `split(..., 7)`/`limit(7)` 上限、加 `Pattern.DOTALL` 或 `^...$` 锚点均无法消除回溯。

#### 14. CWE-749 `UnsafeAndroidAccess`
- **测试文件**：[UnsafeAndroidAccess.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/UnsafeAndroidAccess.java)、[UnsafeActivity1.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/UnsafeActivity1.java)–[UnsafeActivity4.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/UnsafeActivity4.java)、[SafeActivity1.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/SafeActivity1.java)–[SafeActivity3.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/SafeActivity3.java)、[UnsafeAndroidBroadcastReceiver.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/UnsafeAndroidBroadcastReceiver.java)、[UnsafeActivityKt.kt](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/UnsafeActivityKt.kt)、[IntentUtils.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/IntentUtils.java)、[AndroidManifest.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-749/AndroidManifest.xml)
- **D1 (Source)**：`Activity` 的 `getIntent().getExtras().getString` / `getStringExtra`、`BroadcastReceiver.onReceive`、以及 **Kotlin 属性语法** `intent.extras.getString`。
- **D2 (Sink)**：`WebView.loadUrl(url)` 耦合 `WebSettings` 能力开关。
- **D3 (Propagation)**：**跨文件配置关联**（`AndroidManifest.xml` × 组件类）；多组件（`Activity` + `BroadcastReceiver`）；**Kotlin `apply {}` 接收器作用域配置**；跨类传 `this` 的辅助工具 `IntentUtils.getIntentUrl(this)`（标为 `MISSING` 漏报）。
- **D4a (Safe)**：默认未开 JS 的 `WebSettings`；硬编码 URL；可信域名前缀 `"https://www.mycorp.com/" + url`；**3 种非导出 Manifest 配置**（`exported="false"` 有/无 filter、以及既无 `exported` 又无 filter，对应 Java 代码 100% 相同）。
- **D4b (Adversarial)**：只关 `setAllowFileAccessFromFileURLs` 但保留 `setJavaScriptEnabled(true)` 仍危险；省略 `exported` 但写了 `<intent-filter>` 导致隐式导出（`UnsafeActivity2`）。

#### 15. CWE-807 `ConditionalBypass`
- **测试文件**：[ConditionalBypassTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-807/semmle/tests/ConditionalBypassTest.java)（6 条告警）
- **D1 (Source)**：`getParameter("isAdmin")`、`Cookie.getValue()`（报）vs 可信本地/回环反向 DNS `getLocalHost()`/`getLoopbackAddress()`（不报）。
- **D2 (Sink)**：**污点流入控制流条件表达式**（`==`/`.equals`），并控制敏感方法 `login`/`authorize`。
- **D3 (Propagation)**：全面排列组合 **CFG 分支支配拓扑**——单分支 `if`、非对称 `if/else`、带早退 `return`/`throw` 的前置守卫、以及合流后继续调用 `login()`。
- **D4a (Safe)**：双分支均执行安全动作；早退后无条件后支配（`if (...) { login(); return; } login();`）；前置 `throw`/`return` 失败关闭守卫；**形似敏感词的无害方法 `obtainAuthor()`**。
- **D4b (Adversarial)**：非对称 `if/else` 之后再无条件调 `login()`；`then` 分支 `login(); return;` 而 `else` 穿透绕过；非启发式命名的敏感方法 `doReallyImportantSecurityWork()`（标为 `MISSING` 漏报）。

#### 16. CWE-807 `TaintedPermissionsCheck`
- **测试文件**：[TaintedPermissionsCheckTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-807/semmle/tests/TaintedPermissionsCheckTest.java)（1 条告警）
- **D1 (Source)**：`HttpServletRequest.getParameter("action")`。
- **D2 (Sink)**：Apache Shiro `Subject.isPermitted(String)`。
- **D3 / D4a / D4b**：对照硬编码全权限串 `"domain:sublevel:whatTheMethodDoes"`（安全）vs **仅硬编码命名空间前缀 `"domain:sublevel:" + action`**（仍不安全）。

### 2.2 范式 B1 提炼的 10 条增量变体策略

| 编号 | 原始策略名称 | 具体变异操作 | 预期标签 | 官方 B1 实证来源 |
|---|---|---|---|---|
| **B1-V1** | 合取多开关“留一法”与单值反转 | 从 2–3 个必需安全开关/位掩码/双侧界中每次漏掉 1 个；把其中 1 个布尔取反或空串改非空串 `"ab"`；换用不足的“伪安全开关”（`FEATURE_SECURE_PROCESSING`、`StandardEvaluationContext`） | **TP** | `CWE-611`, `CWE-266`, `CWE-094 (Spel)`, `CWE-681` |
| **B1-V2** | 跨文件配置单轴翻转 | 保持 Java 源码 100% 逐字不变，仅系统翻转外部 XML/配置文件属性矩阵（如 Manifest `exported="true" / "false" / 省略` × 有无 `<intent-filter>`） | **TP / TN** | `CWE-749`, `CWE-266`, `CWE-441` |
| **B1-V3** | 正交配置对象深层容器与委托流 | 将安全/危险配置对象抽到辅助工厂、塞进 `ThreadLocal.initialValue()`、经事后 setter 委托（`setXMLReader`）、静态常量字段、或 Kotlin `apply {}` 作用域配置 | **TN / TP** | `CWE-611`, `CWE-749`, `CWE-094 (Spel)` |
| **B1-V4** | 原地元数据修改与拆分调用边界 | 对比单次覆写/合取清标志（`setFlags(0)`、`removeFlags(A \| B)`）vs **拆成两次顺序 mutator 调用**（`removeFlags(A); removeFlags(B)`）vs 保留某危险位 | **TN / TP** | `CWE-266` |
| **B1-V5** | 双输入交互与语义模式翻转 | 固定污点流，翻转第二输入/API 语义：全匹配 vs 部分匹配（`matches`/`asMatchPredicate` ↔ `find`/`asPredicate`）、正则 vs 纯字面量同名重载（`Splitter.on`）、尾部斜杠 vs **非尾部斜杠 `"/potato"`** | **TP / TN** | `CWE-730 (PolyReDoS)`, `CWE-023` |
| **B1-V6** | 两阶段分配/解析到延迟触发耦合 | 测试非显而易见的延迟触发器（`SpEL setValue`/`getValueType`）；对照“仅分配/解析未触发”与“捕获目标异常 `AIOOBE` [TN] vs 捕获无关异常 `NFE` [TP]” | **TP / TN** | `CWE-129`, `CWE-094 (Spel)` |
| **B1-V7** | CFG 支配拓扑与合流穿透置换 | 置换 5 种 CFG 结构：早退支配 [TN]、双分支对称安全 [TN]、**未早退合流后穿透 [TP]**、**单分支部分修复 [TP]**、三元半污染合并 [TP] | **TP / TN** | `CWE-807`, `CWE-190`, `CWE-023` |
| **B1-V8** | 有序两步守卫与跨过程抛异常守卫 | 省略“先 `normalize()` 后校验”中的第一步 [TP]；把合法守卫抽成返回 `void`、不合法则 `throw` 的辅助方法 `validate(x)` [TN] | **TP / TN** | `CWE-441` |
| **B1-V9** | 数值 Off-by-One、方向性与再窄化 | 严格/非严格不等号互换（`> 0` ↔ `>= 0`）；切换 `+`/`-`/`*`/`++`/`--` 溢出与下溢方向；`data + 10L` [TN] ↔ `(int)(data + 10L)` [TP]；兄弟实例 `Holder safe` vs `tainted` 隔离 | **TP / TN** | `CWE-129`, `CWE-190`, `CWE-681` |
| **B1-V10** | 同构无污点双胞胎与名称陷阱 | 构造与漏洞 100% 同构的代码但替换成可信/本地/常量源（验证不误报为局部模式）；用形似敏感词的方法名（`obtainAuthor` vs `authorize`）探测启发式误报 | **TN / TP** | `CWE-023`, `CWE-129`, `CWE-730`, `CWE-807` |

---

## 三、范式 B2（11 个官方测试套件）逐条拆解与 6 条增量策略

> **范式 B2 特征**：Source 不再是通用远程输入，而是**特定协议/运行时对象源、编译期常量（反转极性）、HTTP 注解或敏感变量名启发式**。
> *覆盖范围备注：B2 共 20 条 Query，此处已逐行剖析 11 个精确定位套件；另有 9 个使用非标准目录命名的套件（`CWE-094/ArbitraryApkInstallation`、3 个 Android `CWE-200`、5 个 `CWE-312` 明文存储类）未纳入逐行统计。*

### 3.1 范式 B2 11 个官方测试套件逐条拆解

1. **CWE-022 `ZipSlip`** — [ZipTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-022/semmle/tests/ZipTest.java)（3 条告警）
   - Source 为 `ZipEntry.getName()`，Sink 为 `FileOutputStream`/`RandomAccessFile`/`FileWriter`/`Files.newOutputStream`；覆盖 5 种等价路径边界防御（含跨过程抛异常校验 `validate(dir, file)`、`Path.startsWith(Path)` 与 `String.startsWith(dest + File.separator)`）。
2. **CWE-089 `SqlConcatenated`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-089/semmle/examples/Test.java)、[AllowListSanitizerWithJavaUtilList.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-089/semmle/examples/AllowListSanitizerWithJavaUtilList.java)、[AllowListSanitizerWithJavaUtilSet.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-089/semmle/examples/AllowListSanitizerWithJavaUtilSet.java)
   - 任何非常量表达式（含可变静态字段 `categoryName`）经 `+`/`StringBuilder`/Java 21 `switch` 模式变量进入 JDBC Sink；52 个 `List`/`Set` 白名单在 `SqlConcatenated` 中全报（暴露与 `SqlTainted` 屏障差异），且用户输入拼进 `FROM ` 表名位漏报。
3. **CWE-200 `TempDirLocalInformationDisclosure`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-200/semmle/tests/TempDirLocalInformationDisclosure/Test.java)、[Files.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-200/semmle/tests/TempDirLocalInformationDisclosure/Files.java)
   - `System.getProperty("java.io.tmpdir")` + 零跳危险 API（`File.createTempFile`、Guava `Files.createTempDir`）；对照 `user.dir`、直接对 `tmpdir` 根目录调 `mkdir/mkdirs`、属主 POSIX 权限、`setReadable`、Windows OS 守卫 [安全] vs 正向查 POSIX、**仅排除 `!IS_OS_LINUX`（遗漏 macOS/Unix）**、反转 `separatorChar != '\\'`、正确守卫 `else` 分支 [均报]。
4 & 5. **CWE-209 `SensitiveDataExposureThroughErrorMessage` & `StackTraceExposure`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-209/semmle/tests/Test.java)
   - `Throwable.getMessage()` → `sendError`；`ex.printStackTrace(response.getWriter())` 反向流 + **底流副作用捕获**（`new PrintWriter(content)` 内联/局部包装 `StringWriter`，通过 `printStackTrace` 写入底层 `content` 后 `toString()` 流出）。
6. **CWE-352 `CsrfUnprotectedRequestType`** — [CsrfUnprotectedRequestTypeTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-352/CsrfUnprotectedRequestTypeTest.java)、[MyBatisMapper.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-352/MyBatisMapper.xml)、[MyBatisMapper.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-352/MyBatisMapper.java)、[MyBatisService.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-352/MyBatisService.java)
   - 纯调用图可达：Spring `@RequestMapping`（缺省 `method`/`GET`/混合 `{GET, POST}`）与 Stapler → 经 2 跳 DI 到达 JDBC/`JdbcTemplate`/MyBatis XML `<insert>`/`@UpdateProvider`/`@Delete` 或命名 `transfer*`；纯写动词与 `execute("SELECT ...")` 及驼峰边界词（`transfered`/`getTransfer`）不误报。
7. **CWE-532 `SensitiveInfoLog`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-532/Test.java)
   - `password`/`authToken` 流入 Log4j2 报警；非敏感 `username` 及形似词 `nullToken`/`stringTokenizer` 抑制。
8 & 9. **CWE-798 `HardcodedCredentialsApiCall` & `HardcodedCredentialsSourceCall`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-798/semmle/tests/Test.java)
   - **反转污点极性**：编译期字面量经 `toCharArray()`/`getBytes()` 和跨过程调用流向标准凭据 API（`DriverManager.getConnection`/`PasswordAuthentication`/`SecretKeySpec`）或敏感名调用（`passwordCheck`）。
10. **CWE-927 `SensitiveCommunication`** — [SensitiveCommunication.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-927/SensitiveCommunication/SensitiveCommunication.java)（9 条告警）
    - 敏感参数经多层 IPC 容器（`ArrayList → Bundle → putExtras`、附加后原地修改 `getExtras().putString`）流入 `sendBroadcast*`；带非空权限或 `setClassName` 安全；传 `null`/`new String[]{}`/`new String[0]`（含别名变量）绕过全报。
11. **CWE-927 `SensitiveResultReceiver`** — [SensitiveResultReceiver.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-927/SensitiveResultReceiver.java)
    - **单 Sink 双源合取交汇**：`ResultReceiver.send(0, bundle)` 中 receiver 来自远程不可信 `Intent` **且** payload 来自内部敏感变量 `password`。

### 3.2 范式 B2 提炼的 6 条增量变体策略

| 编号 | 原始策略名称 | 具体变异操作 | 预期标签 | 官方实证来源 |
|---|---|---|---|---|
| **B2-V1** | 环境/协议源 + 零跳 API 与根/子路径语义 | 对比环境属性流（`java.io.tmpdir`）与零跳危险 API；测试**根目录本身操作 [TN] vs 子路径操作 [TP]**、以及非敏感属性 `user.dir` [TN] | **TP / TN** | `CWE-200 (TempDir)`, `CWE-022 (ZipSlip)` |
| **B2-V2** | OS/平台守卫极性与不完全平台排除 | Windows 守卫 [TN] vs **仅排除 `!IS_OS_LINUX`（遗漏 macOS/Unix）[TP]** vs 反转 `separatorChar != '\\'` [TP] vs 正确守卫的 `else` 分支 [TP] | **TP / TN** | `CWE-200 (TempDir)` |
| **B2-V3** | 底流副作用捕获与多层 IPC 容器嵌套 | 经外层流写入底层缓冲（`PrintWriter(StringWriter)` 内联/局部别名）；多层容器 `ArrayList → Bundle → Intent.extras` 及附加后原地修改 `getExtras().putString` | **TP** | `CWE-209`, `CWE-927` |
| **B2-V4** | 反转污点极性与单 Sink 双源合取交汇 | 以编译期常量（`String`/`byte[]`/`char[]` 经编码转换）为源；或在单一 Sink 要求**外部不可信 receiver ∧ 内部敏感 payload** 同时成立 | **TP** | `CWE-798`, `CWE-927` |
| **B2-V5** | 协议动词数组与泛型调用内 SQL 动词区分 | 缺省 `method` / 混合 `{GET, POST}` [TP] vs 纯写动词 [TN]；跨 DI/XML/Provider 调用图；同一 `execute()` 区分 `UPDATE` [TP] vs `SELECT` [TN] | **TP / TN** | `CWE-352` |
| **B2-V6** | 空权限/空数组绕过与命名边界词陷阱 | 传 `null`/`new String[]{}`/`new String[0]` 别名作权限参数 [TP]；形似词对照（`authToken` vs `nullToken`/`stringTokenizer`；`transfer*` vs `transfered`/`getTransfer`） | **TP / TN** | `CWE-532`, `CWE-927`, `CWE-352` |

---

## 四、范式 B3（20 个官方测试套件）逐条拆解与 9 条增量策略

> **范式 B3 特征**：不追踪外部攻击者输入，而是追踪**内部配置常量、回调对象行为、安全状态机迁移（Typestate）与负向缺失加固（`not SafeFlow`）**。
> *覆盖范围备注：B3 共 25 条 Query，此处已逐行剖析 20 个精确定位套件；另有 5 个非标准目录命名套件（`CWE-295/AndroidMissingCertificatePinning`、`CWE-312/CleartextStorageCookie`、`CWE-319/HttpsUrls`、`CWE-489/WebviewDebuggingEnabled`、`CWE-614/InsecureCookie`）未纳入逐行统计。*

### 4.1 范式 B3 20 个官方测试套件逐条拆解

#### A. TLS / 证书 / 密码学 / 随机数子簇（10 个套件）

1. **CWE-273 `UnsafeCertTrust`** — [UnsafeCertTrustTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-273/UnsafeCertTrustTest.java)（13 条告警）
   - 追踪 `SSLEngine`/`SSLSocket`/RabbitMQ `ConnectionFactory` 缺失非空 `setEndpointIdentificationAlgorithm("HTTPS")` 或 `enableHostnameVerification()`；显式传 `null`/`""` 或在 `getOutputStream()` **之后**才设 `"HTTPS"` 仍报；跨过程按引用修改 `onSetSSLParameters` 与服务端模式 `setUseClientMode(false)` 安全；记录 downcast 别名 `(SSLSocket)` 导致的 `SPURIOUS` 误报边界。
2. **CWE-295 `InsecureTrustManager`** — [InsecureTrustManagerTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-295/InsecureTrustManager/InsecureTrustManagerTest.java)（15 条告警）
   - 空方法体 `X509TrustManager` 装入 `TrustManager[]` 流向 `SSLContext.init`；合法特性开关名（`TRUST_ALL`/`isDisableTrust()`）支配 Sink 放行；非开关名、**只打日志不包住 `context.init` 的假 `if` 块**、以及无守卫调用点触发共享 helper 均报。
3. **CWE-297 `UnsafeHostnameVerification`** — [UnsafeHostnameVerification.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-297/UnsafeHostnameVerification.java)（6 条告警）
   - 4 种回调实例化形态：匿名内部类、Lambda `(name, s) -> true`、具名类 `AlwaysTrueVerifier`、静态常量字段 `ALLOW_ALL_HOSTNAME_VERIFIER`；过程内特性开关放行，并记录跨过程开关与 `verify` 内调抛异常 helper 的 FP 边界。
4. **CWE-326 `InsufficientKeySize`** — [InsufficientKeySizeTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-326/InsufficientKeySizeTest.java)（37 条告警）
   - 单实例双属性协同：算法名（`"AES"`/`"RSA"`/`"DSA"`/`"dh"`/`"EC"`）× 密钥长度或椭圆曲线名（含 `"X9.62 "` 前缀）配对；标出非 `final` 算法变量与跨方法传递生成器对象的 `MISSING` 边界。
5 & 6. **CWE-327 `BrokenCryptoAlgorithm` & `MaybeBrokenCryptoAlgorithm`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-327/semmle/tests/Test.java)、[WeakHashing.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-327/semmle/tests/WeakHashing.java)
   - 分级区分破损算法与弱哈希；**跨文件 `.properties` + 默认值并集**：验证弱配置+强默认 [报]、强配置+弱默认 [报]、缺键+强默认 [安全]。
7. **CWE-330 `InsecureRandomness`** — [InsecureRandomCookies.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-330/InsecureRandomCookies.java)（14 条告警）
   - `Random`/`ThreadLocalRandom`/`RandomStringUtils`/`Math.random()` → Cookie（对比 `SecureRandom` 安全）；测试出参数组 `r.nextBytes(bytes)` 与不增熵伪净化（`encodeForHTML`、`* 5`、`++` 仍报）。
8. **CWE-335 `PredictableSeed`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-335/semmle/tests/Test.java)（4 条告警）
   - `currentTimeMillis`/`nanoTime`/`12345L` 经 `BigInteger.toByteArray()` 流入 `SecureRandom(byte[])`/`setSeed` 后被 `nextInt()` 消费；先 `nextInt()` OS 自播种再 `setSeed`、或补充随机 `setSeed(random)`、或 `0L + r1.nextLong()` 组合熵均安全。
9. **CWE-780 `RsaWithoutOaep`** — [RsaWithoutOaepTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-780/RsaWithoutOaepTest.java)（2 条告警）
   - 直传与跨方法参数传递 `"RSA/ECB/NoPadding"` [报] vs `"RSA/ECB/OAEPWithSHA-1AndMGF1Padding"` [安全]。
10. **CWE-1204 `StaticInitializationVector`** — [StaticInitializationVector.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-1204/StaticInitializationVector.java)（7 条告警）
    - 零数组 `new byte[16]`、字面量数组、常量循环填充 `iv[i] = 1`、2D `byte[][]` 流入 `Cipher.init` [均报]；`SecureRandom.nextBytes(iv)`、随机循环、`System.arraycopy`、`Arrays.copyOf` 及跨方法 `generate(16)` [全放行]。

#### B. JWT / 明文认证 / Android 配置 / 代码指定数值子簇（10 个套件）

11. **CWE-347 `MissingJWTSignatureCheck`** — [MissingJWTSignatureCheckTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-347/MissingJWTSignatureCheckTest.java)
    - 4 种构造形态的已设密钥 `JwtParser` 流向未验签 `parse()`；对比未设密钥、`parseClaimsJws`、匿名 `JwtHandlerAdapter` 重写 `onPlaintextJwt` [报] vs `onPlaintextJws` [安全]、以及先 `parse()` 后 `setSigningKey()` [安全]。
12. **CWE-522 `InsecureBasicAuth`** — [InsecureBasicAuthTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-522/InsecureBasicAuth/InsecureBasicAuthTest.java)
    - `"http://"` 字面量/拼接/拆分构造 `new URI("http", ...)` 经 `BasicRequestLine` 流入 Apache HttpClient 与 `HttpURLConnection` receiver 后设 `Authorization: Basic`；`https://` 与大小写混合 `"LOCALHOST"` 放行。
13. **CWE-522 `InsecureLdapAuth`** — [InsecureLdapAuth.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-522/InsecureLdapAuth/InsecureLdapAuth.java)
    - 三流协同 Map 聚合：`ldap://` + `"simple"` + 负向缺失 `SECURITY_PROTOCOL="ssl"` → `InitialDirContext`/`InitialLdapContext`；测常量键 vs 原始 `"java.naming.*"` 键、跨方法 `setBasicAuth`/`setSSL` helper；`ldaps://`/SASL/`localhost` 安全。
14. **CWE-524 `SensitiveKeyboardCache`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-524/Test.java)、[Test.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-524/res/layout/Test.xml)、[R.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-524/R.java)
    - 跨语言 XML + Java 负向流：`<EditText>` 敏感 `android:id`（含缺失 `inputType`）经 `R.id.*` → `findViewById`/`requireViewById` → 若 XML 与 Java `setInputType` 均未关闭缓存则报警。
15. **CWE-925 `ImproperIntentVerification`** — [BootReceiverXml.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-925/BootReceiverXml.java)、[EmptyReceiverXml.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-925/EmptyReceiverXml.java)、[AndroidManifest.xml](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-925/AndroidManifest.xml)
    - Manifest 系统广播 `<receiver>` + 非空 `onReceive` 漏验 `getAction()` [报] vs 空方法体 `onReceive` [安全]。
16. **CWE-927 `ImplicitPendingIntents`** — [ImplicitPendingIntentsTest.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-927/ImplicitPendingIntents/ImplicitPendingIntentsTest.java)
    - 两阶段状态机：隐式 `new Intent()` → `PendingIntent.get*` → 15+ 种发送/通知/闹钟/`SliceProvider`（含成员字段 `mPendingIntent`）；跳过 `PendingIntent`、内层显式 Intent、`FLAG_IMMUTABLE`、外层不可变安全；`setComponent(null)` 伪净化仍报。
17 & 18. **CWE-129 `ImproperValidationOfArray*CodeSpecified`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-129/semmle/tests/Test.java)
    - 代码指定 `size = 0` 或有界 RNG `nextInt(10)` 流入 5 元数组 [报]，隔离外部源；测 `index < array.length`、短路 `&&`、变量重赋安全大小 [安全]。
19 & 20. **CWE-190 `ArithmeticUncontrolled` & `ArithmeticWithExtremeValues`** — [Test.java](file:///root/code_check/reference/codeql/java/ql/test/query-tests/security/CWE-190/semmle/tests/Test.java)
    - 无界 RNG 与 `MAX_VALUE`/`MIN_VALUE` 流向算术运算；测 SSA 重赋 `i = 0` Kill、反向安全操作 `MAX_VALUE - 1`、跨方法布尔守卫 `properlyBounded(i)` [安全] vs 守卫后重赋极端值、错向守卫 `i > MIN_VALUE` 挡 `i + 1`、再窄化 `(byte)(b + 1)` [均报]。

### 4.2 范式 B3 提炼的 9 条增量变体策略

| 编号 | 原始策略名称 | 具体变异操作 | 预期标签 | 官方实证来源 |
|---|---|---|---|---|
| **B3-V1** | 生命周期时序反转与状态覆盖/自播种语义 | 颠倒“配置/守卫”与“消费”顺序（`getOutputStream()` 后才设 `"HTTPS"` [TP]、`parse()` 后才 `setSigningKey` [TN]、先 `nextInt()` 自播种再 `setSeed` [TN]、守卫后重赋极端值 [TP]、SSA 赋安全值 Kill [TN]） | **TP / TN** | `CWE-273`, `CWE-335`, `CWE-347`, `CWE-190` |
| **B3-V2** | 行为型回调对象源与多形态实例化 | 将空体/恒 `true`/不安全分支回调遍历 **4 种 Java 实例化形态**：匿名内部类、Lambda、具名类、静态常量字段；区分匿名回调重写安全 vs 不安全分支（`onPlaintextJwt` vs `onPlaintextJws`） | **TP / TN** | `CWE-295`, `CWE-297`, `CWE-347` |
| **B3-V3** | 特性开关守卫命名与“只打日志不支配”假守卫 | 对比合法开关名（`TRUST_ALL`/`isDisableTrust()`）[TN] vs 非开关名 [TP] vs **只打日志不包住 Sink 的假 `if` 块 [TP]** vs 跨过程 helper 共享调用 [TP] | **TP / TN** | `CWE-295`, `CWE-297` |
| **B3-V4** | 跨文件配置负向流与默认值双侧并集 | `.properties` 测试弱配置+强默认 [TP]、强配置+弱默认 [TP]、缺键+强默认 [TN]；Android XML 布局 + Java `setInputType` 双侧负向缺失检查 | **TP / TN** | `CWE-327`, `CWE-524`, `CWE-925` |
| **B3-V5** | 显式状态机多阶段迁移与伪净化对抗 | 验证必经中间状态（跳过 `PendingIntent` [TN]）、跨生命周期字段存储、多层净化（内层显式/`FLAG_IMMUTABLE`/外层不可变）[TN] vs **伪净化 `setComponent(null)` [TP]** | **TP / TN** | `CWE-927 (PendingIntent)` |
| **B3-V6** | 单实例双属性协同与变量可变性边界 | 在同一对象上协同改变算法名（大小写/前缀/`final` vs 非 `final`）× 密钥长度/曲线阈值，并测试跨方法传递配置器对象 | **TP / TN** | `CWE-326` |
| **B3-V7** | 多属性 Map 聚合 + 原始键绕过 + 回环豁免 | 拆分 URI 构造（`new URI("http", ...)`）、用原始字符串键 `"java.naming.*"` 替常量、helper 漏调 `setSSL` [TP]；大小写混合 `LOCALHOST` 回环豁免 [TN] | **TP / TN** | `CWE-522 (Basic/Ldap)` |
| **B3-V8** | 数组分配源 + 常量/随机覆盖与数组拷贝屏障 | 对比零数组/常量循环 `iv[i] = 1`/2D `byte[][]` [TP] vs `SecureRandom.nextBytes`/随机循环/`System.arraycopy`/`Arrays.copyOf`/跨方法 `generate()` [TN] | **TP / TN** | `CWE-1204` |
| **B3-V9** | 非增熵伪净化、反向安全操作与自定义守卫谓词 | 对弱随机数做 `encodeForHTML`/算术变换仍报 [TP]；测试反向安全操作（`MAX_VALUE - 1` [TN]）、错向守卫（`i > MIN_VALUE` 挡 `i + 1` [TP]）与跨方法布尔守卫 `properlyBounded(i)` [TN] | **TP / TN** | `CWE-330`, `CWE-190`, `CWE-129` |

---

## 五、从 39 条原始观察到 13 条核心策略的去重溯源映射

由于真实世界的 CVE 往往难以机械归类到单一的 A/B1/B2/B3 范式，我们将上述 **39 条原始分范式测试模式** 按照语义去重、合并同构手法，收束为 **13 条与五元组 $\Psi_V = \langle \mathcal{S}, \mathcal{K}, \mathcal{P}, \mathcal{B}, \mathcal{C} \rangle$ 严格对齐的核心变体构造策略**。下表记录了完整的实证溯源关系：

```mermaid
flowchart TD
    Root["72 个官方测试套件 / 39 条原始模式"]
    Root --> S["输入源变体 S (2 条)"]
    Root --> K["危险触发点变体 K (3 条)"]
    Root --> P["传播路径与顺序变体 P (3 条)"]
    Root --> B["防护与校验变体 B (3 条)"]
    Root --> C["配置与环境变体 C (2 条)"]

    S --> VS1["V-S1 更换输入入口与写法"]
    S --> VS2["V-S2 替换为安全输入对照"]
    K --> VK1["V-K1 换用同族重载、危险参数位或子类"]
    K --> VK2["V-K2 换用等价第三方库或版本"]
    K --> VK3["V-K3 同一 API 改用安全参数或安全重载"]
    P --> VP1["V-P1 跨方法、对象封装与回调传递"]
    P --> VP2["V-P2 经由集合、数组、字符串或流包装传递"]
    P --> VP3["V-P3 拆行写法、事后篡改与顺序颠倒"]
    B --> VB1["V-B1 替换为另一种等价的安全修复"]
    B --> VB2["V-B2 构造有缺陷的假净化或脆弱白名单"]
    B --> VB3["V-B3 破坏校验控制流或遗漏一半检查条件"]
    C --> VC1["V-C1 漏配安全开关、配错值或误用伪安全项"]
    C --> VC2["V-C2 安全配置被覆盖、混合配置或外部文件切换"]
```

| 核心策略编号 | 策略名称（通俗审查版） | 策略类别（对应符号） | 合并吸收的原始分范式策略（共 39 条） | 典型官方 CWE 测试套件出处 |
|---|---|---|---|---|
| **V-S1** | 更换输入入口与写法 | 输入源变体（$\mathcal{S}$） | `S1`, `B2-V1`(正向), `B2-V4`, `B3-V2`(正向), `B3-V8`(正向) | `022`, `079`, `094`, `200`, `295`, `297`, `347`, `502`, `798`, `1204` |
| **V-S2** | 替换为安全输入（无害对照） | 输入源变体（$\mathcal{S}$） | `S2`, `B1-V10`, `B2-V1`(负向), `B2-V6`(命名陷阱) | `023`, `113`, `129`, `200`, `532`, `730`, `807`, `940` |
| **V-K1** | 换用同族重载、危险参数位或子类 | 危险触发点变体（$\mathcal{K}$） | `K1`, `K2`(正向子类), `B1-V6`(延迟触发), `B2-V5`(SQL 写动词) | `022`, `078`, `094`, `117`, `129`, `134`, `352`, `502`, `643` |
| **V-K2** | 换用等价的第三方库或版本 | 危险触发点变体（$\mathcal{K}$） | `K3` | `022`, `074`, `090`, `094`, `502`, `611`, `918` |
| **V-K3** | 同一 API 改用安全参数位或安全重载 | 危险触发点变体（$\mathcal{K}$） | `K2`(安全子类), `K4`, `B1-V5`(安全模式), `B2-V5`(SELECT), `B3-V2`(安全分支) | `078`, `090`, `094`, `347`, `352`, `502`, `552`, `601`, `730`, `918` |
| **V-P1** | 跨方法、对象封装与回调传递 | 传播路径与顺序变体（$\mathcal{P}$） | `P1`, `B1-V3`(配置对象封装), `B1-V9`(兄弟实例隔离), `B3-V5`(跨生命周期字段) | `022`, `078`, `094`, `190`, `502`, `611`, `730`, `927` |
| **V-P2** | 经由集合、数组、字符串或流包装传递 | 传播路径与顺序变体（$\mathcal{P}$） | `P2`, `P3`(流/编译多阶段包装), `B2-V3`(底流副作用/IPC 嵌套) | `022`, `074`, `078`, `089`, `094`, `209`, `502`, `611`, `918`, `927` |
| **V-P3** | 拆行写法、事后篡改与执行顺序颠倒 | 传播路径与顺序变体（$\mathcal{P}$） | `P3`(事后覆写), `P4`, `B1-V4`(原地拆分调用), `B3-V1`(时序反转/SSA) | `078`, `079`, `190`, `266`, `273`, `335`, `347`, `502`, `917`, `940` |
| **V-B1** | 替换为另一种等价的安全修复 | 防护与校验变体（$\mathcal{B}$） | `B1`, `B1-V6`(目标异常捕获), `B1-V8`(跨方法抛异常守卫), `B2-V2`(正向 OS 守卫), `B3-V3`(合法特性开关), `B3-V5`(安全迁移), `B3-V8`(随机填充/拷贝), `B3-V9`(反向安全/自定义守卫) | `022`, `089`, `090`, `129`, `190`, `200`, `295`, `441`, `501`, `601`, `643`, `730`, `918`, `927`, `1204` |
| **V-B2** | 构造有缺陷的“假净化”或脆弱白名单 | 防护与校验变体（$\mathcal{B}$） | `B2`(破损净化/单次解码), `B3`(污染白名单), `B1-V5`(非尾部斜杠), `B1-V8`(跳过规范化), `B1-V9`(Off-by-one/再窄化), `B2-V2`(不完全平台排除), `B2-V6`(空权限数组), `B3-V9`(非增熵/错向守卫) | `023`, `089`, `113`, `117`, `129`, `190`, `200`, `330`, `441`, `552`, `601`, `918`, `927` |
| **V-B3** | 破坏校验控制流或遗漏一半检查条件 | 防护与校验变体（$\mathcal{B}$） | `B2`(分支反转/删半条件), `B1-V7`(CFG 支配与合流穿透), `B2-V2`(else 分支), `B3-V3`(只打日志假守卫) | `023`, `117`, `190`, `200`, `266`, `295`, `552`, `807`, `940` |
| **V-C1** | 漏配安全开关、配错值或误用伪安全项 | 配置与环境变体（$\mathcal{C}$） | `C1`(开关错配/伪开关), `B1-V1`(合取留一/单值反转), `B1-V4`(保留危险位), `B3-V5`(伪净化 `setComponent(null)`), `B3-V6`(双属性协同), `B3-V7`(Map 聚合/原始键/回环豁免) | `074`, `094`, `266`, `273`, `326`, `502`, `522`, `611`, `927` |
| **V-C2** | 安全配置被覆盖、混合配置或外部文件切换 | 配置与环境变体（$\mathcal{C}$） | `C1`(覆盖优先级/混合策略), `B1-V2`(Manifest 单轴翻转), `B2-V5`(混合动词数组), `B3-V4`(properties 双侧并集 / XML 负向流) | `079`, `327`, `352`, `524`, `749`, `925` |

> 每一条核心策略的通俗定义、前后对比 Java 示例、适用边界与 Agent 执行/反馈协议，请继续审阅 [variant_generation_strategies.md](file:///root/code_check/doc/design/variant_generation_strategies.md)。
