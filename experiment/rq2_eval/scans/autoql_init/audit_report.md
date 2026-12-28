# RQ2 Latest-Repo Scan & Audit Report (`autoql_init`)

- Generated (UTC): `2026-12-28T10:58:54Z`
- Total scan tasks: `12`
- Total raw alerts: `17`
- Total deduplicated locations: `12`
- Sampled for audit: `12`
- Audited sampled alerts: `12 / 12`
- Confirmed Vulns (unique groups): `1`
- New Vulns (unique groups): `0`

## Summary Table

| Repo | CVE(s) | CWE | Status | Time (s) | Raw Alerts | Dedup Locs | Sampled | Confirmed | New |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `apache__axis-axis1-java` | `CVE-2023-51441` | `CWE-918` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `perwendel__spark` | `CVE-2018-9159` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `jmrozanec__cron-utils` | `CVE-2021-41269` | `CWE-094` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `lysine-dev__retrofit` | `CVE-2018-1000850` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `x-stream__xstream` | `CVE-2013-7285` | `CWE-078` | `ok` | 0.0 | 3 | 3 | 3 | 1 | 0 |
| `chinabugotech__hutool` | `CVE-2018-17297` | `CWE-022` | `ok` | 0.0 | 13 | 8 | 8 | 0 | 0 |
| `spring-projects__spring-framework` | `CVE-2022-22965` | `CWE-094` | `ok` | 0.0 | 1 | 1 | 1 | 0 | 0 |
| `OWASP__json-sanitizer` | `CVE-2020-13973` | `CWE-079` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `vert-x3__vertx-web` | `CVE-2018-12542` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `apache__jspwiki` | `CVE-2019-0225` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `wildfly__wildfly` | `CVE-2018-1047` | `CWE-022` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |
| `nahsra__antisamy` | `CVE-2022-29577` | `CWE-079` | `ok` | 0.0 | 0 | 0 | 0 | 0 | 0 |

## Sampled Alerts for Security Audit

### `x-stream__xstream` — `CVE-2013-7285` (`CWE-078`) [3 raw / 3 dedup / 3 shown]

#### 1. `autoql_init__CVE-2013-7285__x-stream__xstream__0001` — `xstream/src/java/com/thoughtworks/xstream/converters/extended/RecordConverter.java:167` in `unmarshal()`
- **Rule**: `autoql/java/unrestricted-deserialization-type-resolution` (`error`)
- **Audit Verdict**: **`TP`** | group=`V_XSTREAM_RECORD_BYPASS` | new=`false` | R1=`TP` / R2=`pending`
- **Audit Notes**: Confirmed true variant of CVE-2013-7285 matching published CVE-2026-154293 (CVSS 9.2, unpatched on master a0f1637e). RecordConverter.unmarshal() resolves child attribute 'class' via Class.forName() and calls context.convertAnother(null, c), completely bypassing SecurityMapper/TypePermission. PoC dynamically verified under NoTypePermission.NONE.
- **Message**: A type name taken from the untrusted serialized stream is resolved to a runtime class without any type permission check; an attacker can force the instantiation of arbitrary classes while unmarshalling.
- **Flow**: `ReaderWrapper.java:64 (getAttribute(...) : String) -> RecordConverter.java:167 (getAttribute(...))`
```java
     162 |         while (reader.hasMoreChildren()) {
     163 |             Class<?> c;
     164 |             reader.moveDown();
     165 |             String name = reader.getNodeName();
     166 |             if (reader.getAttribute("class") != null) {
>>   167 |                 c = classForName(reader.getAttribute("class"));
     168 |             } else {
     169 |                 c = Arrays.stream(recordComponents).filter(rc -> rc.name().equals(name)).map(RecordComponent::type)
     170 |                     .findFirst().orElseThrow(() -> new ConversionException("Type not found for " + name));
     171 |             }
     172 |             valueMap.put(name, context.convertAnother(null, c));
```

#### 2. `autoql_init__CVE-2013-7285__x-stream__xstream__0002` — `xstream/src/java/com/thoughtworks/xstream/converters/extended/RecordConverter.java:222` in `classForName()`
- **Rule**: `autoql/java/unrestricted-deserialization-type-resolution` (`error`)
- **Audit Verdict**: **`TP`** | group=`V_XSTREAM_RECORD_BYPASS` | new=`false` | R1=`TP` / R2=`pending`
- **Audit Notes**: Same root cause as RecordConverter.java:167 (CVE-2026-154293): RecordConverter.classForName() calls Class.forName(className) directly without SecurityMapper permission check, triggering <clinit> and arbitrary type resolution.
- **Message**: A type name taken from the untrusted serialized stream is resolved to a runtime class without any type permission check; an attacker can force the instantiation of arbitrary classes while unmarshalling.
- **Flow**: `RecordConverter.java:167 (getAttribute(...) : String) -> RecordConverter.java:220 (className : String) -> RecordConverter.java:222 (className)`
```java
     217 |             .toArray(Object[]::new);
     218 |     }
     219 | 
     220 |     private static Class<?> classForName(String className) {
     221 |         try {
>>   222 |             return Class.forName(className);
     223 |         } catch (ClassNotFoundException e) {
     224 |             throw new ConversionException("Class not found.", e);
     225 |         }
     226 |     }
     227 | 
```

#### 3. `autoql_init__CVE-2013-7285__x-stream__xstream__0003` — `xstream/src/java/com/thoughtworks/xstream/converters/extended/RecordConverter.java:231` in `findClass()`
- **Rule**: `autoql/java/unrestricted-deserialization-type-resolution` (`error`)
- **Audit Verdict**: **`TP`** | group=`V_XSTREAM_RECORD_BYPASS` | new=`false` | R1=`TP` / R2=`pending`
- **Audit Notes**: Same root cause as RecordConverter.java:167 (CVE-2026-154293): RecordConverter.findClass() passes reader 'class' attribute/node name directly to Class.forName() without SecurityMapper permission check.
- **Message**: A type name taken from the untrusted serialized stream is resolved to a runtime class without any type permission check; an attacker can force the instantiation of arbitrary classes while unmarshalling.
- **Flow**: `RecordConverter.java:229 (getAttribute(...) : String) -> RecordConverter.java:231 (className)`
```java
     226 |     }
     227 | 
     228 |     private static Class<?> findClass(HierarchicalStreamReader reader) {
     229 |         String c = reader.getAttribute("class");
     230 |         String className = c != null ? c : reader.getNodeName();
>>   231 |         return classForName(className);
     232 |     }
     233 | 
     234 |     /**
     235 |      * Invokes the canonical constructor of a record class with the given argument values.
     236 |      */
```

### `chinabugotech__hutool` — `CVE-2018-17297` (`CWE-022`) [13 raw / 8 dedup / 8 shown]

#### 1. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0001` — `hutool-core/src/main/java/cn/hutool/core/compress/ZipReader.java:176` in `readTo()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `ZipReader.java:166 (getName(...) : String) -> ZipReader.java:172 (path : String) -> FileUtil.java:316 (path : String) -> ...(10 steps)... -> ZipReader.java:172 (file(...) : File) -> ZipReader.java:176 (outItemFile)`
```java
     171 | 				// FileUtil.file会检查slip漏洞，漏洞说明见http://blog.nsfocus.net/zip-slip-2/
     172 | 				final File outItemFile = FileUtil.file(outFile, path);
     173 | 				if (zipEntry.isDirectory()) {
     174 | 					// 目录
     175 | 					//noinspection ResultOfMethodCallIgnored
>>   176 | 					outItemFile.mkdirs();
     177 | 				} else {
     178 | 					InputStream in;
     179 | 					if (null != this.zipFile) {
     180 | 						in = ZipUtil.getStream(this.zipFile, zipEntry);
     181 | 					} else {
```

#### 2. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0002` — `hutool-core/src/main/java/cn/hutool/core/io/FileUtil.java:704` in `touch()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `ZipReader.java:166 (getName(...) : String) -> ZipReader.java:172 (path : String) -> FileUtil.java:316 (path : String) -> ...(33 steps)... -> FileUtil.java:700 (file : File) -> FileUtil.java:704 (file)`
```java
     699 | 	 */
     700 | 	public static File touch(File file) throws IORuntimeException {
     701 | 		if (null == file) {
     702 | 			return null;
     703 | 		}
>>   704 | 		if (false == file.exists()) {
     705 | 			mkParentDirs(file);
     706 | 			try {
     707 | 				//noinspection ResultOfMethodCallIgnored
     708 | 				file.createNewFile();
     709 | 			} catch (Exception e) {
```

#### 3. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0004` — `hutool-core/src/main/java/cn/hutool/core/io/FileUtil.java:924` in `mkdir()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `ZipReader.java:166 (getName(...) : String) -> ZipReader.java:172 (path : String) -> FileUtil.java:316 (path : String) -> ...(41 steps)... -> FileUtil.java:920 (dir : File) -> FileUtil.java:924 (dir)`
```java
     919 | 	 */
     920 | 	public static File mkdir(File dir) {
     921 | 		if (dir == null) {
     922 | 			return null;
     923 | 		}
>>   924 | 		if (false == dir.exists()) {
     925 | 			mkdirsSafely(dir, 5, 1);
     926 | 		}
     927 | 		return dir;
     928 | 	}
     929 | 
```

#### 4. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0005` — `hutool-core/src/main/java/cn/hutool/core/io/FileUtil.java:952` in `mkdirsSafely()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `ZipReader.java:166 (getName(...) : String) -> ZipReader.java:172 (path : String) -> FileUtil.java:316 (path : String) -> ...(44 steps)... -> FileUtil.java:948 (dir : File) -> FileUtil.java:952 (dir)`
```java
     947 | 	 */
     948 | 	public static boolean mkdirsSafely(File dir, int tryCount, long sleepMillis) {
     949 | 		if (dir == null) {
     950 | 			return false;
     951 | 		}
>>   952 | 		if (dir.isDirectory()) {
     953 | 			return true;
     954 | 		}
     955 | 		for (int i = 1; i <= tryCount; i++) { // 高并发场景下，可以看到 i 处于 1 ~ 3 之间
     956 | 			// 如果文件已存在，也会返回 false，所以该值不能作为是否能创建的依据，因此不对其进行处理
     957 | 			//noinspection ResultOfMethodCallIgnored
```

#### 5. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0009` — `hutool-core/src/main/java/cn/hutool/core/io/file/FileWriter.java:361` in `writeFromStream()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `ZipReader.java:166 (getName(...) : String) -> ZipReader.java:172 (path : String) -> FileUtil.java:316 (path : String) -> ...(36 steps)... -> FileWriter.java:361 (touch(...) : File) -> FileWriter.java:361 (toPath(...))`
```java
     356 | 	 * @since 5.5.2
     357 | 	 */
     358 | 	public File writeFromStream(InputStream in, boolean isCloseIn) throws IORuntimeException {
     359 | 		OutputStream out = null;
     360 | 		try {
>>   361 | 			out = Files.newOutputStream(FileUtil.touch(file).toPath());
     362 | 			IoUtil.copy(in, out);
     363 | 		} catch (final IOException e) {
     364 | 			throw new IORuntimeException(e);
     365 | 		} finally {
     366 | 			IoUtil.close(out);
```

#### 6. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0010` — `hutool-core/src/main/java/cn/hutool/core/io/file/FileWriter.java:421` in `checkFile()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `ZipReader.java:166 (getName(...) : String) -> ZipReader.java:172 (path : String) -> FileUtil.java:316 (path : String) -> ...(27 steps)... -> FileWriter.java:421 (this : FileWriter [file] : File) -> FileWriter.java:421 (this.file)`
```java
     416 | 	 *
     417 | 	 * @throws IORuntimeException IO异常
     418 | 	 */
     419 | 	private void checkFile() throws IORuntimeException {
     420 | 		Assert.notNull(file, "File to write content is null !");
>>   421 | 		if (this.file.exists() && false == file.isFile()) {
     422 | 			throw new IORuntimeException("File [{}] is not a file !", this.file.getAbsoluteFile());
     423 | 		}
     424 | 	}
     425 | 
     426 | 	/**
```

#### 7. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0012` — `hutool-extra/src/main/java/cn/hutool/extra/compress/extractor/SevenZExtractor.java:176` in `extractInternal()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `SevenZExtractor.java:167 (getName(...) : String) -> Extractor.java:65 (name : String) -> Extractor.java:67 (name : String) -> ...(13 steps)... -> SevenZExtractor.java:172 (file(...) : File) -> SevenZExtractor.java:176 (outItemFile)`
```java
     171 | 			}
     172 | 			outItemFile = FileUtil.file(targetDir, entryName);
     173 | 			if (entry.isDirectory()) {
     174 | 				// 创建对应目录
     175 | 				//noinspection ResultOfMethodCallIgnored
>>   176 | 				outItemFile.mkdirs();
     177 | 			} else if (entry.hasStream()) {
     178 | 				// 读取entry对应数据流
     179 | 				FileUtil.writeFromStream(new Seven7EntryInputStream(sevenZFile, entry), outItemFile);
     180 | 			} else {
     181 | 				// 无数据流的文件创建为空文件
```

#### 8. `autoql_init__CVE-2018-17297__chinabugotech__hutool__0013` — `hutool-extra/src/main/java/cn/hutool/extra/compress/extractor/StreamExtractor.java:147` in `extractInternal()`
- **Rule**: `autoql/zip-slip-archive-entry-path-traversal` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP at reported post-checkSlip sink: ZipReader/SevenZExtractor/StreamExtractor call FileUtil.file(parent, path) -> FileUtil.checkSlip() -> FileUtil.isSub() -> PathUtil.isSub() (Path.toAbsolutePath().normalize().startsWith), which throws IllegalArgumentException before returning; arbitrary file write is blocked (3-hop custom sanitizer not recognized). [Incidental upstream finding: FileUtil.java:3723 inside buildFile() calls outFile.mkdirs() BEFORE checkSlip() on Linux, PoC-verified to allow arbitrary directory creation outside targetDir, though this sink line was not directly reported.]
- **Message**: Archive entry name, which may contain '..' path traversal, is used in a file system operation without validating that the destination stays inside the output directory.
- **Flow**: `StreamExtractor.java:138 (getName(...) : String) -> Extractor.java:65 (name : String) -> Extractor.java:67 (name : String) -> ...(13 steps)... -> StreamExtractor.java:143 (file(...) : File) -> StreamExtractor.java:147 (outItemFile)`
```java
     142 | 			}
     143 | 			outItemFile = FileUtil.file(targetDir, entryName);
     144 | 			if (entry.isDirectory()) {
     145 | 				// 创建对应目录
     146 | 				//noinspection ResultOfMethodCallIgnored
>>   147 | 				outItemFile.mkdirs();
     148 | 			} else {
     149 | 				FileUtil.writeFromStream(in, outItemFile, false);
     150 | 			}
     151 | 		}
     152 | 	}
```

### `spring-projects__spring-framework` — `CVE-2022-22965` (`CWE-094`) [1 raw / 1 dedup / 1 shown]

#### 1. `autoql_init__CVE-2022-22965__spring-projects__spring-framework__0001` — `spring-jdbc/src/main/java/org/springframework/jdbc/core/BeanPropertyRowMapper.java:241` in `initialize()`
- **Rule**: `autoql/unfiltered-property-descriptor-registration` (`error`)
- **Audit Verdict**: **`FP`** | new=`false` | R1=`FP` / R2=`pending`
- **Audit Notes**: FP: (1) BeanUtils.getPropertyDescriptors() delegates to CachedIntrospectionResults which already excludes read-only ClassLoader/ProtectionDomain properties (CVE-2022-22965 fix); (2) line 238 requires pd.getWriteMethod() != null, so Object.getClass() is excluded; (3) BeanPropertyRowMapper maps flat JDBC ResultSet columns, not nested HTTP parameters.
- **Message**: Introspected property descriptor is registered for data binding without excluding ClassLoader/ProtectionDomain typed properties.
```java
     236 | 
     237 | 		for (PropertyDescriptor pd : BeanUtils.getPropertyDescriptors(mappedClass)) {
     238 | 			if (pd.getWriteMethod() != null) {
     239 | 				Set<String> mappedNames = mappedNames(pd);
     240 | 				for (String mappedName : mappedNames) {
>>   241 | 					this.mappedProperties.put(mappedName, pd);
     242 | 				}
     243 | 				this.mappedPropertyNames.add(pd.getName());
     244 | 			}
     245 | 		}
     246 | 	}
```

