# AutoQL · ISSTA 2027

## 本地编译

在仓库根目录运行以下命令。

```sh
latexmk -pdf main.tex
```

PDF 输出到 `build/main.pdf`。使用 `latexmk -pvc` 持续编译，使用 `latexmk -C` 清理产物。项目使用 pdfLaTeX、BibTeX 和下载模板中的 ACM `acmart` v2.22。写作初期的空文献库会产生空参考文献提示，添加首条引用后会消失。

## 文件结构

| 路径                                                             | 用途                                                                                     |
| ---------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `main.tex`                                                     | 标题、匿名审稿设置与章节顺序                                                             |
| `sections/`                                                    | 摘要、引言、背景与动机、方法、实验设计、结果、有效性威胁、相关工作、结论和数据可用性声明 |
| `sections/appendix.tex`                                        | 可选附录，在 `main.tex` 中启用                                                         |
| `figures/`                                                     | 图文件，可用 `\includegraphics{filename}` 引用                                         |
| `tables/`                                                      | 可拆分到独立文件的表格，可用 `\input{tables/filename}` 引用                            |
| `references.bib`                                               | BibTeX 文献库                                                                            |
| `acmart.cls`、`ACM-Reference-Format.bst`、`LICENSE-acmart` | ACM 类文件、参考文献样式和许可证                                                         |

目前的标题、摘要和章节内容是写作起点。章节内的 LaTeX 注释可作为写作提纲。

## 投稿格式

- 使用 `\documentclass[acmsmall,screen,review,anonymous]{acmart}`，单栏、双匿名审稿。
- 正文、图表和附录合计最多 18 页。`Data Availability` 和参考文献不计入页数，参考文献页数不限。
- 将 `Data Availability` 放在参考文献前，说明支撑结论的数据和生成证据的工具如何获取，并提供匿名材料或解释无法提供的原因。
- 摘要截止为 2027 年 1 月 8 日，全文截止为 2027 年 1 月 11 日，均为 AoE（UTC−12）。

[ISSTA 2027 Research Papers 官方征稿页](https://conf.researchr.org/track/issta-2027/issta-2027-research-papers)
