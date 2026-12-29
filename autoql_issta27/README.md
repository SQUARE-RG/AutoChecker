### 论文进度（目标：ISSTA 2027，严格 $\le 18$ 页正文，参考文献不限）

| 章节 | 文件 | 简称 | 建议篇幅 | 实验结果无关部分 | 实验结果相关部分 |
| --- | --- | --- | :---: | --- | --- |
| 0 | `main.tex` + `abstract.tex` | Title + Abstract + CCS/Keywords | ~0.5 页 | ✅Ready（格式已对齐 `acmart` v2.22，前两段 215 词已人工定稿） | 🗂️Queued（待补第 3 段实验结果，预算 45–60 词） |
| 1 | `introduction.tex` | Introduction | ~1.6 页 | ✅Ready（已完成 2 轮 ISSTA 审稿迭代，与 §4/§5 术语及评估范围完全对齐） | 🗂️Queued（待补实验结论段） |
| 2 | `background.tex` | Motivating Example | ~1.5 页 | ✅Ready（已完成 2 轮 ISSTA 审稿迭代，修正语义口误并消除第 3 页排版空白） | / |
| 3 | `strategies.tex` | Problem Formulation & Principled Variant Strategies | ~2.2 页 | ✅Ready（已完成 2 轮 ISSTA 审稿迭代，补全 118→86→72 筛选口径并与 §4 完全对齐） | / |
| 4 | `approach.tex` | The AutoQL Framework | ~3.0 页 | ✅Ready（已完成 2 轮 ISSTA 审稿迭代：3 阶段 × 3 Agent、Algorithm 1、矢量图 `autoql_overview-v2.pdf` 与 `security API knowledge base` 口径已对齐定稿） | / |
| 5 | `experimental_design.tex` | Experimental Design | ~1.5 页 | ✅Ready（已完成 2 轮 ISSTA 审稿迭代：补全 `\cite{chainVul}`、基线排除正当性、Table 3 严格可加漏斗、评测口径防偏见与 `128 vs. 550` 预算公平性） | 🗂️Queued（待填最终筛选计数与模型 ID） |
| 6 | `results.tex` | Results | ~3.5 页 | 📝In Progress（RQ1–RQ4 完整结构与 6 张核心结果表 Table 4–9 已设计定型，待人工审校） | 🧪Blocked（等待全量实验、消融、最新版仓库审计与变体人工抽检结果填入 `\tbd{}`） |
| 7 | `threats_to_validity.tex` | Discussion & Threats to Validity | ~0.8 页 | 🕛Scheduled（含适用边界与失效归因讨论） | 🧪Blocked（结合实验失败案例补充） |
| 8 | `related_work.tex` | Related Work | ~0.8 页 | 🕛Scheduled（规则合成 / LLM 漏洞分析 / 变体与蜕变测试） | / |
| 9 | `conclusion.tex` + `data_availability.tex` | Conclusion & Data Availability | ~0.4 页 | 🕛Scheduled（保守计入 18 页内） | 🧪Blocked（待补核心结论数字与匿名 Artifact 链接） |

*(注：第 5、6 章后续也可视内容紧凑度考虑合并为 `Section 5: Evaluation`。当前前四章已占约 14.5 页，后续需整体瘦身至 11 页以内，以严格满足 ISSTA 2027 18 页上限。)*

### Pipeline 开发进度
- RQ 以及实验细节设计：📝In Progress
- 全量批量实验运行：📝In Progress

### 图例
- **✅Ready**：人工核查完成，可审阅
- **📝In Progress**：正在修改中...
- **🗂️Queued**：已计划修改，完成当前任务后进行
- **🧪Blocked**：等待实验结果出来再写
- **🕛Scheduled**：等之后再写
- **/**：无需此部分

### 提交前检查（Submit Blockers）
- **18 页硬上限**：正文、所有图表、附录及 `Data Availability` 合计严格 $\le 18$ 页（仅参考文献不计页数），避免 Desk Reject
- **匿名与格式合规**：保持 `\documentclass[acmsmall,screen,review,anonymous]{acmart}`，检查正文、图、代码及 Artifact 链接无身份泄露；核实 CCS Concepts（以 `dl.acm.org/ccs/ccs.cfm` 为准）与 Keywords
- **参考文献**：务必由用户人工整理核对（消除空引用与格式错误）
- **术语与缩写一致**：全篇统一术语（如 `Seed Extraction`、`Variant Verification`、`security API knowledge base`），所有缩写首次出现时展开全称
- **数据与精度一致**：Abstract、Introduction、Results 多处出现的数字保持完全一致，小数位数统一
