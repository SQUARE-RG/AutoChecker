# CodeQL 数据库构建分析

核对日期：2026-12-03（UTC）。范围为当前 `cves/` 下的 34 个 CVE 仓库。

## 构建结果

| 状态 | CVE 数 | 数据库数 |
| --- | ---: | ---: |
| 实际编译建库成功（默认名单 14 个，本次补建 15 个） | 29 | 58 |
| 本次排除，保留原有 `buildMode: none` 库 | 3 | 6 |
| 编译建库失败，旧 `none` 库仅保留在备份目录 | 2 | 4（备份） |

正式路径下有 64 个数据库。成功编译的 58 个库均有 finalize 标记和源码归档，数据库 SHA 与各自报告记录的提交一致。构建成功确认了指定范围内的代码完成抽取，部分项目只编译生产模块或目标模块及其上游依赖。

### 默认名单中的 14 个成功项目

| CVE | 项目 | vul / fix 构建范围 |
| --- | --- | --- |
| CVE-2022-25842 | one-java-agent | vul 默认 Maven 编译，fix 用 `bytekit.version=0.0.5`。最新报告复用了两侧现有库 |
| CVE-2022-32287 | UIMA | 两侧生产模块编译 |
| CVE-2025-1391 | Keycloak | 两侧目标模块及其上游依赖 |
| CVE-2025-2240 | SmallRye Fault Tolerance | 两侧完整 Maven reactor 编译 |
| CVE-2025-23015 | Cassandra | 两侧用 JDK 8、Ant 1.10.12 执行 `clean build` |
| CVE-2025-24399 | Jenkins OIC Auth 插件 | 两侧完整 Maven reactor 编译 |
| CVE-2025-26795 | IoTDB | 两侧定向编译 JDBC 模块及上游，指定 `tsfile.version=1.1.0` |
| CVE-2025-26864 | IoTDB | 两侧定向编译 `node-commons` 及上游，使用 CSV 中的 TsFile 和 Ratis 版本覆盖 |
| CVE-2025-27522 | InLong | 两侧生产模块编译 |
| CVE-2025-27531 | InLong | 两侧定向编译 `manager-pojo` 及上游 |
| CVE-2025-30177 | Camel | 两侧定向打包 `camel-undertow` 及上游 |
| CVE-2025-48734 | Commons BeanUtils | 两侧完整 Maven reactor 编译 |
| CVE-2025-52520 | Tomcat | 两侧用 JDK 17、Ant 1.10.12 执行 `clean compile`。最新报告复用了两侧现有库 |
| CVE-2025-53003 | Jans | 两侧定向抽取 Config API。使用 1.7.0 发布依赖并容忍部分编译错误，目标类型已验证，覆盖有局限 |

### 默认名单之外的 15 个成功项目

| CVE | 项目 | vul / fix 构建范围 |
| --- | --- | --- |
| CVE-2022-1274 | Keycloak | 两侧编译 `services` 及上游 |
| CVE-2023-51441 | Apache Axis | 两侧打包 `axis-rt-core` 及上游 |
| CVE-2023-51982 | CrateDB | vul 生产模块编译，fix 完整 Maven reactor 编译。两侧用 JDK 21 |
| CVE-2025-22227 | Reactor Netty | 两侧用 JDK 17 和 Gradle Wrapper 8.14.2 构建 `classes` |
| CVE-2025-24789 | Snowflake JDBC | 两侧完整 Maven reactor 编译 |
| CVE-2025-24790 | Snowflake JDBC | 两侧完整 Maven reactor 编译 |
| CVE-2025-27508 | Emissary | 两侧完整 Maven reactor 编译 |
| CVE-2025-31720 | Jenkins | 两侧用 Maven 3.9.11 编译 `core` 及上游 |
| CVE-2025-31721 | Jenkins | 两侧用 Maven 3.9.11 编译 `core` 及上游 |
| CVE-2025-3910 | Keycloak | 两侧编译 `services` 及上游 |
| CVE-2025-48058 | Powsybl | 两侧完整 Maven reactor 编译 |
| CVE-2025-48059 | Powsybl | 两侧完整 Maven reactor 编译 |
| CVE-2025-53103 | JUnit | 两侧用 JDK 24 和 Gradle Wrapper 8.14 构建 `classes`。原报告的 Gradle 9.0.0 是旧配置标签 |
| CVE-2025-54380 | Opencast | vul 生产模块编译，fix 完整 Maven reactor 打包 |
| CVE-2025-7365 | Keycloak | 两侧目标模块及其上游依赖 |

正式数据库位于 `cves/<CVE>/<CVE>-vul/` 和 `cves/<CVE>/<CVE>-fix/`。实际选择的构建命令及验证结果见 `cves/<CVE>/build-report.json`。如果最新报告记录的是复用，构建命令应查看历史尝试日志或下次构建所用配置。

### 失败及排除项

| CVE | 结果和原因 |
| --- | --- |
| CVE-2024-48944 | Kylin。自动构建和手动定向构建都在 `kylin-core-common` 的依赖解析阶段失败。首个报错制品是 `org.apache.kylin:kylin-external-guava30:5.0.0`，其余制品尚未完整解析。[手动构建日志](../cves/database-backup-lUiEWi/CVE-2024-48944/manual-vul.log#L145) |
| CVE-2025-30067 | Kylin。同样缺少 shaded Guava，日志还列出 `org.apache.kylin:kylin-external-jackson-datatype-guava:5.0.0`、`io.kyligence:kyligence-config-external:1.1.3` 和 `org.apache.curator` 下的 `curator-client`、`curator-framework`、`curator-recipes`，Curator 三项均要求 `2.12.0-kylin-r5`。[手动构建日志](../cves/database-backup-lUiEWi/CVE-2025-30067/manual-vul.log#L151) |

两个 Kylin 项目的配置仓库 Kyligence Nexus 在当前环境中 TLS 握手失败。已查的 Maven Central、Apache Releases、阿里云和华为云对上述精确版本 POM 返回 404。继续实际编译需要可访问的制品镜像，或带有对应 POM、JAR 及传递依赖的 Maven 缓存。两对旧 `none` 库仍在 [备份目录](../cves/database-backup-lUiEWi/)，可用作源码抽取的备用库，跨模块数据流覆盖可能受限。

按用户要求排除的 CVE-2014-3576、CVE-2021-30181 和 CVE-2023-34468 仍保留原有 `none` 库，本次未验证它们能否通过实际编译建库。

## 删除数据库后如何重建

上述 29 个项目都已有成功记录。在源码 checkout、工具链和依赖仍可用的条件下，删除正式数据库目录后可以用 [build_cve_pair_dbs.py](../autoql_scripts/build_cve_pair_dbs.py) 自动重建。脚本按提交准备 vul/fix 源码副本，读取 [build_info.csv](../autoql_data/build_info.csv) 和 [build_cmds.csv](../autoql_data/build_cmds.csv) 中的对应配置，优先执行定制命令，然后尝试可用的构建降级方案。远程制品、缓存或工具链变化可能导致重建失败。

在项目根目录用 Bash 执行：

```bash
# 重建单个项目
python3 autoql_scripts/build_cve_pair_dbs.py --cve CVE-2025-2240

# 重建默认名单里的 14 个项目
python3 autoql_scripts/build_cve_pair_dbs.py --cve-file autoql_data/cve_pro.txt

# 重建默认名单之外的 15 个已成功项目
python3 autoql_scripts/build_cve_pair_dbs.py --cve-file <(printf '%s\n' \
  CVE-2022-1274 CVE-2023-51441 CVE-2023-51982 CVE-2025-22227 \
  CVE-2025-24789 CVE-2025-24790 CVE-2025-27508 CVE-2025-31720 \
  CVE-2025-31721 CVE-2025-3910 CVE-2025-48058 CVE-2025-48059 \
  CVE-2025-53103 CVE-2025-54380 CVE-2025-7365)
```

- 只删除正式数据库目录时，已有原项目仓库和 vul/fix checkout 可以复用。如果原项目仓库缺失，先用 `python autoql_scripts/get_cve_repos.py --cve <CVE>` 克隆。
- 省略 `--resume` 会重建并覆盖对应的现有数据库。添加它会复用提交匹配且已 finalize 的库，包括路径下符合条件的 `none` 库，并构建缺失的库。
- 运行环境需要 [dep_configs.json](../dep_configs.json) 指定的构建工具以及 CodeQL。默认 CodeQL 路径是 `/opt/codeql-bundle-2.23.3/codeql`，可通过 `CODEQL_BIN` 指定其他路径。
- 默认命令只读取 `cve_pro.txt`，所以要重建全部 29 对，需要运行上面的两个批量命令。当前脚本不会自动降级到 `--build-mode=none`，两个 Kylin 项目仍需补齐依赖后再走实际编译。
