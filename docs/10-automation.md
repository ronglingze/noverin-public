# 持续任务（Task）、计划与自动化（Automation）

Run 是一次 Agent 执行；Task 保存需要多次执行才能完成的目标；Automation 按时间触发新的 Run。Task 和 Automation 属于 Application 业务层，共用 Agent Runtime。

![Task 与自动化](assets/task-automation.svg)

**图解：** 左侧是用户确认计划后执行 Task；右侧是到达指定时间后执行 Automation。两者都创建 Run，再交给同一套 Agent Runtime 执行。

## 1. Task 与计划模式

**问题：** 如果一个项目重构需要分多次完成，每次 Run 结束后都需要保留原目标和当前进度。

**解决方法：** 使用 Task 保存目标和进度，Plan Mode（计划模式）先生成计划并保存为待确认 Task，用户接受后才进入执行阶段。

Task Spec（任务规格）是保存在系统中的结构化信息，不是必须写成 Markdown 文件。

| Task Spec | 示例 |
| --- | --- |
| 目标 | 重构项目工具模块 |
| 约束 | 保留原有 API |
| 验收条件 | 原有测试全部通过 |

用户接受计划后，通过一个或多个 Run 执行任务并更新进度。当前会话中的活动 Task 进入 Context，后续 Run 可以继续推进；拒绝计划则取消 Task。

使用 `task.spec_revise` 修改任务要求时，会保存新版本。之前的 Run 仍对应当时的任务要求，不受修改影响。

## 2. Automation 与定时执行

**问题：** 用户希望每天检查项目测试结果，不应该每天手动发送同一条请求。

**解决方法：** Automation 保存 Prompt（任务指令）和 Schedule（触发时间），到时间自动创建新的 Run。

支持执行一次、每隔固定时间执行，或使用 Cron 指定周期（例如每天上午 9 点）。每次到时间时，用 `automation_id`（自动化任务编号）和 `scheduled_for`（计划执行时间）判断是否已经创建过 Run。保存触发记录、用户消息和新 Run 在同一次数据库操作中完成，避免重启后重复创建同一次定时任务。

这只能防止同一次定时触发重复创建 Run，不能保证外部工具只执行一次。如果工具结果不确定，仍按 Checkpoint 和权限机制处理。

源码：[Task](../backend/src/noverin/application/tasks.py) · [Automation](../backend/src/noverin/application/automations.py)。

---

[目录](README.md) · [上一章：Trace 与 Evidence](09-trace.md) · [下一章：Evaluation](11-evaluation.md)
