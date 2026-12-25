# 评测产物（Evaluation artifacts）

此目录收录固定任务清单与调度脚本；Python Runner 位于 [evals](../src/noverin/evals/)。完整实验设计、命令与指标解释见 [评测文档](../../docs/11-evaluation.md)。

| 任务清单 | 用途 |
| --- | --- |
| suites/verified50.json | SWE-bench 整体评测（50 题） |
| suites/offline50.json | OSWorld 整体评测（50 题） |
| suites/verified10.json | Context 消融（10 题，固定 32K 窗口） |
| suites/memory10.json | Memory 消融（10 组跨 Run 任务） |
| suites/tools10.json | Tools 消融（10 个专项任务） |
| [suites/memory_recall.json](suites/memory_recall.json) | SQLite 词法检索（24 条知识、20 条标注查询） |
| [suites/prompt_recovery.json](suites/prompt_recovery.json) | 纠错提示的下一步决策（8 道发现题、12 道留出题、6 道正常对照题） |
| [suites/evolution.json](suites/evolution.json) | [离线自优化](../../docs/13-offline-evolution.md)的全量资料对照（15 题） |
| [suites/evolution_transfer.json](suites/evolution_transfer.json) | 跨任务迁移（6 道进化题、4 道验证题、4 道回归题、6 道最终测试题） |

另有 6 道无选项任务由 [Runtime 回归程序](../src/noverin/evals/recovery_rollout.py) 构造。见 [运行方法与验收条件](../../docs/12-prompt-rsi.md)。只将固定输入纳入版本控制，运行产物和生效策略保存在本地。

任务清单用于固定评测输入。每次运行的配置、轨迹、日志和评分仅在本地保存，发布源码时应排除这些文件。
