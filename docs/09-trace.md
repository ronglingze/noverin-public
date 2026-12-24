# 执行轨迹（Trace）与证据（Evidence）

Agent 回复「任务已完成」不代表任务真的成功。我们还需要知道它做了什么、实际结果是什么，以及消耗了多少 Token。

![Trace、Event、Evidence 与 Usage 的关系](assets/trace-evidence.svg)

**图解：** Runtime 执行过程中不断产生 Event（事件）。多个 Event 按顺序组成 Trace；模型相关的 Event 用于统计 Usage；工具执行结束后，单独保存 Tool Result（工具结果）及相关信息，形成 Evidence。

## 1. Event、Trace、Evidence 与 Usage

以 Agent 修改 `main.py` 为例：

| 模块 | 含义 | 示例 |
| --- | --- | --- |
| Event（事件） | 一条执行记录 | 模型发起一次工具调用 |
| Trace（执行轨迹） | 按顺序组织多个 Event | 读取文件 → 修改文件 → 运行测试 |
| Evidence（证据） | 单独保存工具结果及相关信息 | 修改参数、文件变更、测试输出 |
| Usage（用量） | 根据模型相关 Event 统计用量 | 输入 Token、输出 Token、模型调用次数 |

Evidence 保存的是工具实际返回给 Harness 的结果，包括输出、错误、是否成功、耗时、调用参数及文件变更（如果存在）。它不是模型对工具结果的总结，但仍受工具自身输出限制。

Trace 用于查看执行过程，Evidence 用于核对实际结果，Usage 用于分析模型消耗。Checkpoint 则用于中断恢复。

## 2. 如何保存与查看

完整 Event 保存到数据库，再通过 WebSocket 发送给前端。模型逐步生成的文字直接发送，最终保存完整回复；断线后可以找回遗漏的记录。

工具结果保存后，Harness 单独保存 Evidence。如果 Evidence 保存失败，之前保存的工具结果仍然保留。

Usage 分别统计主模型、摘要、记忆和 Skill 学习等辅助模型的用量。`provider_total` 是当前 Run 已记录的总用量，不重复计算旧 Run 的消耗。后台学习尚未结束或请求被取消时，统计可能不完整。

例如，评估 Context 压缩时，可以通过执行记录查看压缩前后的 Token 数、摘要模型的消耗和等待时间，判断压缩是否节省资源。具体指标见 [Evaluation](11-evaluation.md)。

排查重复失败时，用 `tool_failure_guidance` 定位提示触发的步骤与工具类别。`tool_failure_guidance_count` 只统计触发次数。判断提示是否有效，还要核对后续工具证据和最终答案，或[按任务比较两次官方评分](12-prompt-rsi.md)。

源码：[Event](../backend/src/noverin/harness/observability/events.py) · [Trace](../backend/src/noverin/harness/observability/trace.py) · [Evidence](../backend/src/noverin/harness/observability/evidence.py) · [Usage](../backend/src/noverin/harness/observability/usage.py)。

---

[目录](README.md) · [上一章：Checkpoint 与恢复](08-checkpoint.md) · [下一章：Task 与 Automation](10-automation.md)
