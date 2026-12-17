# Motivation Example Artifacts (`CVE-2022-25842`)

This directory archives the complete source files referenced in Section 2 (*Motivating Example*):

| File | Provenance & Role |
| :--- | :--- |
| `Q0_target_only_verified.ql` | Initial candidate rule $Q_0$ (`autoql_runs/pilot_v2_CVE-2022-25842/target_only_verified.ql`) that passes single-commit validation on `alibaba/one-java-agent` (`vul=1, fix=0`, 0 unrelated alerts), yet erroneously marks `Path.resolve`/`Path.resolveSibling` as `FilePathSink` (L83) and limits `guardValidatesSinkValue` to intraprocedural basic blocks (L162–186). |
| `Q_star_final.ql` | Refined rule $Q^*$ (`autoql_runs/pilot_v2_CVE-2022-25842/final.ql`) after `V-B1` diagnostic feedback: removes `resolve`/`resolveSibling` from `FilePathSink` (moving them to `pathStep`) and adds interprocedural `validatingHelperCall` (L270–298) to `isBarrier`. |
| `CVE-2025-0851_djl_ZipUtils_fixed.java` | Real patched `api/src/main/java/ai/djl/util/ZipUtils.java` from Amazon Deep Java Library (`deepjavalibrary/djl`, commit `7415cc5f72aae69ea9716a5e4f709af03a77a619`, fixing `CVE-2025-0851`). Demonstrates the real-world Java NIO `Path.resolve().toAbsolutePath().normalize()` + cross-method `validateArchiveEntry` pattern mirrored by `V-B1`. |
| `variants/VarVS1_Variant.java` | Active `V-S1` ($\mathcal{S}$, TP): swaps `ZipEntry` to `JarEntry`. |
| `variants/VarVS2_Variant.java` | Active `V-S2` ($\mathcal{S}$, TN): replaces entry name with compile-time constant `LOCAL_NAME`. |
| `variants/VarVK2_Variant_DROPPED.java` | Dropped `V-K2` ($\mathcal{K}$, TP): replaced file write with `FileSystems.getFileSystem(loc)`, filtered out by independent label review (`VariantCritic`). |
| `variants/VarVP1_Variant.java` | Active `V-P1` ($\mathcal{P}$, TP): propagates entry name through `MemberHint` POJO across `describe`/`locate`/`transfer`. |
| `variants/VarVP2_Variant.java` | Active `V-P2` ($\mathcal{P}$, TP): routes entry name through `ArrayList` and `StringBuilder`. |
| `variants/VarVB1_Variant.java` | Active `V-B1` ($\mathcal{B}$, TN): safe NIO defense (`basePath.resolve(memberName).normalize()` + `startsWith` inside cross-method helper `resolveWithin`). Triggered $Q_0$'s FP at L56; cleared by $Q^*$. |

## Verified CodeQL Observations

- **On `variants/VarVB1_Variant.java`**:
  - $Q_0$: False positive at **L56** (`Path resolved = basePath.resolve(memberName).normalize();`).
  - $Q^*$: **0 alerts** (`5/5` active variants pass).
- **On `CVE-2025-0851_djl_ZipUtils_fixed.java`** (compiled with CodeQL 2.23.3):
  - $Q_0$: False positives on **L58** (`dest.resolve(entryName)`) and **L126** (`destination.resolve(name)` inside `validateArchiveEntry`), plus L60/66/67.
  - $Q^*$: **Eliminates both `Path.resolve` false positives (L58 and L126)** (L60/66/67 remain due to DJL invoking `entry.getName()` twice separately from the `void` helper, where even official `ZipSlip.ql` alerts on L55).
