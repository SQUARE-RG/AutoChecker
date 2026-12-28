# RQ2 Latest-Repo Scan & Audit Report (`official_codeql`)

- Generated (UTC): `2026-12-28T10:58:54Z`
- Total scan tasks: `12`
- Total raw alerts: `20`
- Total deduplicated locations: `14`
- Sampled for audit: `14`
- Audited sampled alerts: `14 / 14`
- Confirmed Vulns (unique groups): `1`
- New Vulns (unique groups): `1`

## Summary Table

| Repo | CVE(s) | CWE | Status | Time (s) | Raw Alerts | Dedup Locs | Sampled | Confirmed | New |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `apache__axis-axis1-java` | `CVE-2023-51441` | `CWE-918` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `perwendel__spark` | `CVE-2018-9159` | `CWE-022` | `ok` | 0.0 | 5 | 4 | 4 | 1 | 1 |
| `jmrozanec__cron-utils` | `CVE-2021-41269` | `CWE-094` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `lysine-dev__retrofit` | `CVE-2018-1000850` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `x-stream__xstream` | `CVE-2013-7285` | `CWE-078` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `chinabugotech__hutool` | `CVE-2018-17297` | `CWE-022` | `ok` | 0.0 | 3 | 3 | 3 | 0 | 0 |
| `spring-projects__spring-framework` | `CVE-2022-22965` | `CWE-094` | `ok` | 0.0 | 5 | 3 | 3 | 0 | 0 |
| `OWASP__json-sanitizer` | `CVE-2020-13973` | `CWE-079` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `vert-x3__vertx-web` | `CVE-2018-12542` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `apache__jspwiki` | `CVE-2019-0225` | `CWE-022` | `ok` | 0.0 | 7 | 4 | 4 | 0 | 0 |
| `wildfly__wildfly` | `CVE-2018-1047` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `nahsra__antisamy` | `CVE-2022-29577` | `CWE-079` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |

## Sampled Alerts for Security Audit

### `perwendel__spark` — `CVE-2018-9159` (`CWE-022`) [5 raw / 4 dedup / 4 shown]

#### 1. `official_codeql__CVE-2018-9159__perwendel__spark__0001` — `src/main/java/spark/resource/AbstractFileResolvingResource.java:112` in `isReadable()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`TP`** | group=`V_SPARK_EXTERNAL_PARTIAL_TRAVERSAL` | new=`true` | R1=`TP` / R2=`pending`
- **Audit Notes**: Confirmed unpatched partial path traversal in ExternalResourceHandler/DirectoryTraversal (spark 2.9.4, unmaintained since 2022-07-10): UriPath.canonical() ignores backslashes, StringUtils.cleanPath() converts '\' to '/' and folds '..', and DirectoryTraversal.isPathWithinFolder() checks rlatsPath.startsWith(rlatsFolder) without a trailing slash separator. PoC verified GET /..%5cstatic-secret%5cflag.txt reads files in sibling prefix directories (plus 400 vs 404 arbitrary file existence oracle via exists()/isDirectory() before protectAgainstForExternal(), and known symlink following CVE-2026-17459).
- **Message**: This path depends on a user-provided value.
- **Flow**: `AbstractResourceHandler.java:50 (getServletPath(...) : String) -> AbstractResourceHandler.java:58 (servletPath : String) -> AbstractResourceHandler.java:80 (segment1 : String) -> ...(48 steps)... -> AbstractFileResolvingResource.java:111 (getFile(...) : File) -> AbstractFileResolvingResource.java:112 (file)`
```java
     107 |         try {
     108 |             URL url = getURL();
     109 |             if (ResourceUtils.isFileURL(url)) {
     110 |                 // Proceed with file system resolution...
     111 |                 File file = getFile();
>>   112 |                 return (file.canRead() && !file.isDirectory());
     113 |             } else {
     114 |                 return true;
     115 |             }
     116 |         } catch (IOException ex) {
     117 |             return false;
```

#### 2. `official_codeql__CVE-2018-9159__perwendel__spark__0003` — `src/main/java/spark/resource/ExternalResource.java:52` in `isDirectory()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`TP`** | group=`V_SPARK_EXTERNAL_PARTIAL_TRAVERSAL` | new=`true` | R1=`TP` / R2=`pending`
- **Audit Notes**: Confirmed unpatched partial path traversal in ExternalResourceHandler/DirectoryTraversal (spark 2.9.4, unmaintained since 2022-07-10): UriPath.canonical() ignores backslashes, StringUtils.cleanPath() converts '\' to '/' and folds '..', and DirectoryTraversal.isPathWithinFolder() checks rlatsPath.startsWith(rlatsFolder) without a trailing slash separator. PoC verified GET /..%5cstatic-secret%5cflag.txt reads files in sibling prefix directories (plus 400 vs 404 arbitrary file existence oracle via exists()/isDirectory() before protectAgainstForExternal(), and known symlink following CVE-2026-17459).
- **Message**: This path depends on a user-provided value.
- **Flow**: `AbstractResourceHandler.java:50 (getServletPath(...) : String) -> AbstractResourceHandler.java:58 (servletPath : String) -> AbstractResourceHandler.java:80 (segment1 : String) -> ...(30 steps)... -> ExternalResource.java:52 (this <.field> : ExternalResource [file] : Fil) -> ExternalResource.java:52 (file)`
```java
      47 |      * @return true if and only if the file denoted by this
      48 |      * abstract pathname exists and is a directory;
      49 |      * false otherwise
      50 |      */
      51 |     public boolean isDirectory() {
>>    52 |         return file.isDirectory();
      53 |     }
      54 | 
      55 |     @Override
      56 |     public boolean exists() {
      57 |         return file.exists();
```

#### 3. `official_codeql__CVE-2018-9159__perwendel__spark__0004` — `src/main/java/spark/resource/ExternalResource.java:57` in `exists()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`TP`** | group=`V_SPARK_EXTERNAL_PARTIAL_TRAVERSAL` | new=`true` | R1=`TP` / R2=`pending`
- **Audit Notes**: Confirmed unpatched partial path traversal in ExternalResourceHandler/DirectoryTraversal (spark 2.9.4, unmaintained since 2022-07-10): UriPath.canonical() ignores backslashes, StringUtils.cleanPath() converts '\' to '/' and folds '..', and DirectoryTraversal.isPathWithinFolder() checks rlatsPath.startsWith(rlatsFolder) without a trailing slash separator. PoC verified GET /..%5cstatic-secret%5cflag.txt reads files in sibling prefix directories (plus 400 vs 404 arbitrary file existence oracle via exists()/isDirectory() before protectAgainstForExternal(), and known symlink following CVE-2026-17459).
- **Message**: This path depends on a user-provided value.
- **Flow**: `AbstractResourceHandler.java:50 (getServletPath(...) : String) -> AbstractResourceHandler.java:58 (servletPath : String) -> AbstractResourceHandler.java:80 (segment1 : String) -> ...(30 steps)... -> ExternalResource.java:57 (this <.field> : ExternalResource [file] : Fil) -> ExternalResource.java:57 (file)`
```java
      52 |         return file.isDirectory();
      53 |     }
      54 | 
      55 |     @Override
      56 |     public boolean exists() {
>>    57 |         return file.exists();
      58 |     }
      59 | 
      60 |     @Override
      61 |     public String getDescription() {
      62 |         return "external resource [" + file.getAbsolutePath() + "]";
```

#### 4. `official_codeql__CVE-2018-9159__perwendel__spark__0005` — `src/main/java/spark/resource/ExternalResource.java:67` in `getInputStream()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`TP`** | group=`V_SPARK_EXTERNAL_PARTIAL_TRAVERSAL` | new=`true` | R1=`TP` / R2=`pending`
- **Audit Notes**: Confirmed unpatched partial path traversal in ExternalResourceHandler/DirectoryTraversal (spark 2.9.4, unmaintained since 2022-07-10): UriPath.canonical() ignores backslashes, StringUtils.cleanPath() converts '\' to '/' and folds '..', and DirectoryTraversal.isPathWithinFolder() checks rlatsPath.startsWith(rlatsFolder) without a trailing slash separator. PoC verified GET /..%5cstatic-secret%5cflag.txt reads files in sibling prefix directories (plus 400 vs 404 arbitrary file existence oracle via exists()/isDirectory() before protectAgainstForExternal(), and known symlink following CVE-2026-17459).
- **Message**: This path depends on a user-provided value.
- **Flow**: `AbstractResourceHandler.java:50 (getServletPath(...) : String) -> AbstractResourceHandler.java:58 (servletPath : String) -> AbstractResourceHandler.java:80 (segment1 : String) -> ...(33 steps)... -> ExternalResource.java:67 (this <.field> : ExternalResource [file] : Fil) -> ExternalResource.java:67 (file)`
```java
      62 |         return "external resource [" + file.getAbsolutePath() + "]";
      63 |     }
      64 | 
      65 |     @Override
      66 |     public InputStream getInputStream() throws IOException {
>>    67 |         return new FileInputStream(file);
      68 |     }
      69 | 
      70 |     /**
      71 |      * This implementation returns a URL for the underlying class path resource.
      72 |      *
```

### `chinabugotech__hutool` — `CVE-2018-17297` (`CWE-022`) [3 raw / 3 dedup / 3 shown]

#### 1. `official_codeql__CVE-2018-17297__chinabugotech__hutool__0001` — `hutool-core/src/main/java/cn/hutool/core/compress/ZipReader.java:166` in `readTo()`
- **Rule**: `java/zipslip` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip flow: FileUtil.file(parent, path) validates containment via checkSlip() -> isSub() -> PathUtil.isSub() (component-wise Path.startsWith) and throws IllegalArgumentException before any file write. [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() before checkSlip() on Linux, allowing arbitrary directory creation outside targetDir, though not directly reported as the sink.]
- **Message**: Unsanitized archive entry, which may contain '..', is used in a file system operation.
- **Flow**: `ZipReader.java:166 (getName(...) : String) -> ZipReader.java:172 (path : String) -> FileUtil.java:316 (path : String) -> ...(9 steps)... -> ZipReader.java:172 (file(...) : File) -> ZipReader.java:176 (outItemFile)`
```java
     161 | 	 */
     162 | 	public File readTo(File outFile, Filter<ZipEntry> entryFilter) throws IORuntimeException {
     163 | 		read((zipEntry) -> {
     164 | 			if (null == entryFilter || entryFilter.accept(zipEntry)) {
     165 | 				//gitee issue #I4ZDQI
>>   166 | 				String path = zipEntry.getName();
     167 | 				if (FileUtil.isWindows()) {
     168 | 					// Win系统下
     169 | 					path = StrUtil.replace(path, "*", "_");
     170 | 				}
     171 | 				// FileUtil.file会检查slip漏洞，漏洞说明见http://blog.nsfocus.net/zip-slip-2/
```

#### 2. `official_codeql__CVE-2018-17297__chinabugotech__hutool__0002` — `hutool-extra/src/main/java/cn/hutool/extra/compress/extractor/SevenZExtractor.java:167` in `extractInternal()`
- **Rule**: `java/zipslip` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip flow: FileUtil.file(parent, path) validates containment via checkSlip() -> isSub() -> PathUtil.isSub() (component-wise Path.startsWith) and throws IllegalArgumentException before any file write. [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() before checkSlip() on Linux, allowing arbitrary directory creation outside targetDir, though not directly reported as the sink.]
- **Message**: Unsanitized archive entry, which may contain '..', is used in a file system operation.
- **Flow**: `SevenZExtractor.java:167 (getName(...) : String) -> Extractor.java:65 (name : String) -> Extractor.java:67 (name : String) -> ...(14 steps)... -> FileUtil.java:700 (file : File) -> FileUtil.java:704 (file)`
```java
     162 | 		File outItemFile;
     163 | 		while (null != (entry = this.sevenZFile.getNextEntry())) {
     164 | 			if (null != filter && false == filter.accept(entry)) {
     165 | 				continue;
     166 | 			}
>>   167 | 			String entryName = this.stripName(entry.getName(), stripComponents);
     168 | 			if (entryName == null) {
     169 | 				// 剥离文件夹层级
     170 | 				continue;
     171 | 			}
     172 | 			outItemFile = FileUtil.file(targetDir, entryName);
```

#### 3. `official_codeql__CVE-2018-17297__chinabugotech__hutool__0003` — `hutool-extra/src/main/java/cn/hutool/extra/compress/extractor/StreamExtractor.java:138` in `extractInternal()`
- **Rule**: `java/zipslip` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip flow: FileUtil.file(parent, path) validates containment via checkSlip() -> isSub() -> PathUtil.isSub() (component-wise Path.startsWith) and throws IllegalArgumentException before any file write. [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() before checkSlip() on Linux, allowing arbitrary directory creation outside targetDir, though not directly reported as the sink.]
- **Message**: Unsanitized archive entry, which may contain '..', is used in a file system operation.
- **Flow**: `StreamExtractor.java:138 (getName(...) : String) -> Extractor.java:65 (name : String) -> Extractor.java:67 (name : String) -> ...(35 steps)... -> FileUtil.java:700 (file : File) -> FileUtil.java:704 (file)`
```java
     133 | 			}
     134 | 			if (false == in.canReadEntryData(entry)) {
     135 | 				// 无法读取的文件直接跳过
     136 | 				continue;
     137 | 			}
>>   138 | 			String entryName = this.stripName(entry.getName(), stripComponents);
     139 | 			if (entryName == null) {
     140 | 				// 剥离文件夹层级
     141 | 				continue;
     142 | 			}
     143 | 			outItemFile = FileUtil.file(targetDir, entryName);
```

### `spring-projects__spring-framework` — `CVE-2022-22965` (`CWE-094`) [5 raw / 3 dedup / 3 shown]

#### 1. `official_codeql__CVE-2022-22965__spring-projects__spring-framework__0001` — `spring-beans/src/main/java/org/springframework/beans/factory/groovy/GroovyBeanDefinitionReader.java:261` in `setVariable()`
- **Rule**: `java/groovy-injection` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP (framework taint over-approximation): CodeQL treats UrlResource.getInputStream() (URLConnection.getInputStream) as an untrusted remote source, but GroovyBeanDefinitionReader / GroovyScriptEvaluator / GroovyScriptFactory are intended Spring APIs for loading developer-configured Groovy script Resources, not a vulnerability in Spring Framework itself.
- **Message**: Groovy script depends on a user-provided value.
- **Flow**: `UrlResource.java:237 (getInputStream(...) : InputStream) -> EncodedResource.java:139 (getInputStream(...) : InputStream) -> EncodedResource.java:142 (inputStream : InputStream) -> ...(2 steps)... -> EncodedResource.java:139 (getReader(...) : InputStreamReader) -> GroovyBeanDefinitionReader.java:261 (getReader(...))`
```java
     256 | 		binding.setVariable("beans", beans);
     257 | 
     258 | 		int countBefore = getRegistry().getBeanDefinitionCount();
     259 | 		try {
     260 | 			GroovyShell shell = new GroovyShell(getBeanClassLoader(), binding);
>>   261 | 			shell.evaluate(encodedResource.getReader(), "beans");
     262 | 		}
     263 | 		catch (Throwable ex) {
     264 | 			throw new BeanDefinitionParsingException(new Problem("Error evaluating Groovy script: " + ex.getMessage(),
     265 | 					new Location(encodedResource.getResource()), null, ex));
     266 | 		}
```

#### 2. `official_codeql__CVE-2022-22965__spring-projects__spring-framework__0002` — `spring-context/src/main/java/org/springframework/scripting/groovy/GroovyScriptEvaluator.java:101` in `setBeanClassLoader()`
- **Rule**: `java/groovy-injection` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP (framework taint over-approximation): CodeQL treats UrlResource.getInputStream() (URLConnection.getInputStream) as an untrusted remote source, but GroovyBeanDefinitionReader / GroovyScriptEvaluator / GroovyScriptFactory are intended Spring APIs for loading developer-configured Groovy script Resources, not a vulnerability in Spring Framework itself.
- **Message**: Groovy script depends on a user-provided value.
- **Flow**: `UrlResource.java:237 (getInputStream(...) : InputStream) -> EncodedResource.java:139 (getInputStream(...) : InputStream) -> EncodedResource.java:142 (inputStream : InputStream) -> ...(5 steps)... -> ResourceScriptSource.java:93 (copyToString(...) : String) -> GroovyScriptEvaluator.java:101 (getScriptAsString(...))`
```java
      96 | 				this.classLoader, new Binding(arguments), this.compilerConfiguration);
      97 | 		try {
      98 | 			String filename = (script instanceof ResourceScriptSource resourceScriptSource ?
      99 | 					resourceScriptSource.getResource().getFilename() : null);
     100 | 			if (filename != null) {
>>   101 | 				return groovyShell.evaluate(script.getScriptAsString(), filename);
     102 | 			}
     103 | 			else {
     104 | 				return groovyShell.evaluate(script.getScriptAsString());
     105 | 			}
     106 | 		}
```

#### 3. `official_codeql__CVE-2022-22965__spring-projects__spring-framework__0004` — `spring-context/src/main/java/org/springframework/scripting/groovy/GroovyScriptFactory.java:224` in `requiresConfigInterface()`
- **Rule**: `java/groovy-injection` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP (framework taint over-approximation): CodeQL treats UrlResource.getInputStream() (URLConnection.getInputStream) as an untrusted remote source, but GroovyBeanDefinitionReader / GroovyScriptEvaluator / GroovyScriptFactory are intended Spring APIs for loading developer-configured Groovy script Resources, not a vulnerability in Spring Framework itself.
- **Message**: Groovy script depends on a user-provided value.
- **Flow**: `UrlResource.java:237 (getInputStream(...) : InputStream) -> EncodedResource.java:139 (getInputStream(...) : InputStream) -> EncodedResource.java:142 (inputStream : InputStream) -> ...(5 steps)... -> ResourceScriptSource.java:93 (copyToString(...) : String) -> GroovyScriptFactory.java:224 (getScriptAsString(...))`
```java
     219 | 				}
     220 | 
     221 | 				if (this.scriptClass == null || scriptSource.isModified()) {
     222 | 					// New script content...
     223 | 					this.scriptClass = getGroovyClassLoader().parseClass(
>>   224 | 							scriptSource.getScriptAsString(), scriptSource.suggestedClassName());
     225 | 
     226 | 					if (Script.class.isAssignableFrom(this.scriptClass)) {
     227 | 						// A Groovy script, probably creating an instance: let's execute it.
     228 | 						Object result = executeScript(scriptSource, this.scriptClass);
     229 | 						this.scriptResultClass = (result != null ? result.getClass() : null);
```

### `apache__jspwiki` — `CVE-2019-0225` (`CWE-022`) [7 raw / 4 dedup / 4 shown]

#### 1. `official_codeql__CVE-2019-0225__apache__jspwiki__0001` — `jspwiki-main/src/main/java/org/apache/wiki/providers/BasicAttachmentProvider.java:180` in `findAttachmentDir()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP: BasicAttachmentProvider.findAttachmentDir() enforces a strict canonical parent-directory check at line 188 (pageDir.getCanonicalFile().equals(f.getCanonicalFile().getParentFile())), throwing ProviderException on any traversal, and DefaultAttachmentManager.java:153 already strips everything up to the last '/' before passing attachmentname.
- **Message**: This path depends on a user-provided value.
- **Flow**: `WikiContext.java:506 (getParameter(...) : String) -> WikiContext.java:509 (result : String) -> DefaultVariableManager.java:209 (getHttpParameter(...) : String) -> ...(37 steps)... -> BasicAttachmentProvider.java:179 (getFileName(...) : String) -> BasicAttachmentProvider.java:180 (oldf)`
```java
     175 |             File oldf = new File( pageDir, mangleName( att.getFileName() ) );
     176 |             if( oldf.exists() ) {
     177 |                 f = oldf;
     178 |             } else {
     179 |                 oldf = new File( pageDir, att.getFileName() );
>>   180 |                 if( oldf.exists() ) {
     181 |                     f = oldf;
     182 |                 }
     183 |             }
     184 |         }
     185 | 
```

#### 2. `official_codeql__CVE-2019-0225__apache__jspwiki__0002` — `jspwiki-main/src/main/java/org/apache/wiki/providers/BasicAttachmentProvider.java:266` in `getPageProperties()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP: BasicAttachmentProvider.findAttachmentDir() enforces a strict canonical parent-directory check at line 188 (pageDir.getCanonicalFile().equals(f.getCanonicalFile().getParentFile())), throwing ProviderException on any traversal, and DefaultAttachmentManager.java:153 already strips everything up to the last '/' before passing attachmentname.
- **Message**: This path depends on a user-provided value.
- **Flow**: `WikiContext.java:506 (getParameter(...) : String) -> WikiContext.java:509 (result : String) -> DefaultVariableManager.java:209 (getHttpParameter(...) : String) -> ...(42 steps)... -> BasicAttachmentProvider.java:265 (new File(...) : File) -> BasicAttachmentProvider.java:266 (propertyFile)`
```java
     261 |      *  Reads page properties from the file system.
     262 |      */
     263 |     private Properties getPageProperties( final Attachment att ) throws IOException, ProviderException {
     264 |         final Properties props = new Properties();
     265 |         final File propertyFile = new File( findAttachmentDir(att), PROPERTY_FILE );
>>   266 |         if( propertyFile.exists() ) {
     267 |             try( final InputStream in = Files.newInputStream( propertyFile.toPath() ) ) {
     268 |                 props.load( in );
     269 |             } catch( final IOException ioe ) {
     270 |                 LOG.error( ioe.getMessage() );
     271 |             }
```

#### 3. `official_codeql__CVE-2019-0225__apache__jspwiki__0004` — `jspwiki-main/src/main/java/org/apache/wiki/providers/BasicAttachmentProvider.java:333` in `findFile()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP: BasicAttachmentProvider.findAttachmentDir() enforces a strict canonical parent-directory check at line 188 (pageDir.getCanonicalFile().equals(f.getCanonicalFile().getParentFile())), throwing ProviderException on any traversal, and DefaultAttachmentManager.java:153 already strips everything up to the last '/' before passing attachmentname.
- **Message**: This path depends on a user-provided value.
- **Flow**: `WikiContext.java:506 (getParameter(...) : String) -> WikiContext.java:509 (result : String) -> DefaultVariableManager.java:209 (getHttpParameter(...) : String) -> ...(43 steps)... -> BasicAttachmentProvider.java:331 (new File(...) : File) -> BasicAttachmentProvider.java:333 (f)`
```java
     328 |         }
     329 | 
     330 |         final String ext = getFileExtension( att.getFileName() );
     331 |         File f = new File( dir, version + "." + ext );
     332 | 
>>   333 |         if( !f.exists() ) {
     334 |             if( "bin".equals( ext ) ) {
     335 |                 final File fOld = new File( dir, version + "." );
     336 |                 if( fOld.exists() ) {
     337 |                     f = fOld;
     338 |                 }
```

#### 4. `official_codeql__CVE-2019-0225__apache__jspwiki__0007` — `jspwiki-main/src/main/java/org/apache/wiki/providers/BasicAttachmentProvider.java:457` in `getAttachmentInfo()`
- **Rule**: `java/path-injection` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP: BasicAttachmentProvider.findAttachmentDir() enforces a strict canonical parent-directory check at line 188 (pageDir.getCanonicalFile().equals(f.getCanonicalFile().getParentFile())), throwing ProviderException on any traversal, and DefaultAttachmentManager.java:153 already strips everything up to the last '/' before passing attachmentname.
- **Message**: This path depends on a user-provided value.
- **Flow**: `WikiContext.java:506 (getParameter(...) : String) -> WikiContext.java:509 (result : String) -> DefaultVariableManager.java:209 (getHttpParameter(...) : String) -> ...(39 steps)... -> BasicAttachmentProvider.java:456 (findAttachmentDir(...) : File) -> BasicAttachmentProvider.java:457 (dir)`
```java
     452 |      */
     453 |     @Override
     454 |     public Attachment getAttachmentInfo( final Page page, final String name, int version ) throws ProviderException {
     455 |         final Attachment att = new org.apache.wiki.attachment.Attachment( m_engine, page.getName(), name );
     456 |         final File dir = findAttachmentDir( att );
>>   457 |         if( !dir.exists() ) {
     458 |             // LOG.debug("Attachment dir not found - thus no attachment can exist.");
     459 |             return null;
     460 |         }
     461 |         
     462 |         if( version == WikiProvider.LATEST_VERSION ) {
```

