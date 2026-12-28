# Motivation Example Artifacts (`CVE-2022-25842`)

This directory archives the complete source files referenced in Section 2 (*Motivating Example*):

| File | Provenance & Role |
| :--- | :--- |
| `Q0_target_only_verified.ql` | Initial candidate rule $Q_0$ (`autoql_runs/pilot_v2_CVE-2022-25842/target_only_verified.ql`) that passes single-commit validation on `alibaba/one-java-agent` (`vul=1, fix=0`, 0 unrelated alerts), yet erroneously marks `Path.resolve`/`Path.resolveSibling` as `FilePathSink` (L83) and limits `guardValidatesSinkValue` to intraprocedural basic blocks (L162–186). |
| `Q_star_final.ql` | Refined rule $Q^*$ (`autoql_runs/pilot_v2_CVE-2022-25842/final.ql`) after `B3` diagnostic feedback: removes `resolve`/`resolveSibling` from `FilePathSink` (moving them to `pathStep`) and adds interprocedural `validatingHelperCall` (L270–298) to `isBarrier`. |
| `CVE-2025-0851_djl_ZipUtils_fixed.java` | Real patched `api/src/main/java/ai/djl/util/ZipUtils.java` from Amazon Deep Java Library (`deepjavalibrary/djl`, commit `7415cc5f72aae69ea9716a5e4f709af03a77a619`, fixing `CVE-2025-0851`). Demonstrates the real-world Java NIO `Path.resolve().toAbsolutePath().normalize()` + cross-method `validateArchiveEntry` pattern mirrored by `B3`. |
| `variants/VarS1_Variant.java` | Active `S1` ($\mathcal{S}$, Pos): swaps `ZipEntry` to `JarEntry`. |
| `variants/VarS2_Variant.java` | Active `S2` ($\mathcal{S}$, Neg): replaces entry name with compile-time constant `LOCAL_NAME`. |
| `variants/VarK3_Variant_DROPPED.java` | Dropped `K3` ($\mathcal{K}$, Pos): replaced file write with `FileSystems.getFileSystem(loc)`, filtered out by independent label review (`VariantCritic`). |
| `variants/VarP1_Variant.java` | Active `P1` ($\mathcal{P}$, Pos): propagates entry name through `MemberHint` POJO across `describe`/`locate`/`transfer`. |
| `variants/VarP2_Variant.java` | Active `P2` ($\mathcal{P}$, Pos): routes entry name through `ArrayList` and `StringBuilder`. |
| `variants/VarB3_Variant.java` | Active `B3` ($\mathcal{B}$, Neg): safe NIO defense (`basePath.resolve(memberName).normalize()` + `startsWith` inside cross-method helper `resolveWithin`). Triggered $Q_0$'s FP at L56; cleared by $Q^*$. |

## Verified CodeQL Observations

- **On `variants/VarB3_Variant.java`**:
  - $Q_0$: False positive at **L56** (`Path resolved = basePath.resolve(memberName).normalize();`).
  - $Q^*$: **0 alerts** (`5/5` active variants pass).
- **On `CVE-2025-0851_djl_ZipUtils_fixed.java`** (compiled with CodeQL 2.23.3):
  - $Q_0$: False positives on **L58** (`dest.resolve(entryName)`) and **L126** (`destination.resolve(name)` inside `validateArchiveEntry`), plus L60/66/67.
  - $Q^*$: **Eliminates both `Path.resolve` false positives (L58 and L126)** (L60/66/67 remain due to DJL invoking `entry.getName()` twice separately from the `void` helper, where even official `ZipSlip.ql` alerts on L55).
