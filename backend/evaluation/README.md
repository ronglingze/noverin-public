# 评测产物（Evaluation artifacts）

此目录收录固定任务清单与调度脚本；Python Runner 位于 [evals](../src/noverin/evals/)。完整实验设计、命令与指标解释见 [评测文档](../../docs/11-evaluation.md)。

| 任务清单 | 用途 |
| --- | --- |
| suites/verified50.json | SWE-bench 整体评测（50 题） |
| suites/offline50.json | OSWorld 整体评测（50 题） |
| suites/verified10.json | Context 消融（10 题，固定 32K 窗口） |
| suites/memory10.json | Memory 消融（10 组跨 Run 任务） |
| suites/tools10.json | Tools 消融（10 个专项任务） |

任务清单用于固定评测输入。每次运行的配置、轨迹、日志和评分仅在本地保存，发布源码时应排除这些文件。
