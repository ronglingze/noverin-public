# Runtime（运行控制器）

Runtime 负责控制 Agent Loop（执行循环）：组织模型输入、调用模型、执行工具、更新状态，直到本次执行结束。

![Runtime 与 Agent Loop](assets/agent-loop.svg)

**图解：** 一次 Run 开始后，Application 完成 Agent 装配、知识检索和初始状态构建，随后交由 Runtime 执行。Runtime 以 Agent Loop 为核心，每轮准备上下文、调用模型、执行工具，并将工具结果追加到 RunState，作为下一轮模型决策的依据。

执行过程中，Policy 控制资源消耗并防止重复调用，Checkpoint 保存关键执行状态，Trace 记录执行轨迹与工具证据。当满足结束条件时，Runtime 退出循环，由 Application 保存最终状态并返回结果。

## 1. Agent Loop

| 步骤 | 职责 |
| --- | --- |
| [Context](04-context.md) | 检查预算、固定本轮工具声明、准备模型输入 |
| [LLM](06-llm.md) | 调用模型，获取回复或工具调用 |
| [Tools](07-tools.md) | 校验并执行内置工具、MCP 工具与桌面操作 |
| Observation（观察结果） | 将工具结果追加到 RunState.messages，进入下一轮 |

例如，用户要求修复一个 Bug：Runtime 准备上下文，模型决定读取文件，工具执行读取，Runtime 将文件内容追加到消息历史。下一轮模型根据读取结果决定修改代码还是继续检查，直到输出最终回复。

## 2. 其他模块

| 模块 | 职责 |
| --- | --- |
| [Agent Setup](02-agent-setup.md) | 执行前装配 Agent，准备初始 RunState |
| [Memory](05-memory.md) | 执行前检索相关知识，执行后按条件沉淀经验 |
| [Policy](#3-policy执行控制) | 控制累计执行预算，防止重复调用 |
| [Checkpoint](08-checkpoint.md) | 在关键执行边界保存状态，支持中断恢复 |
| [Trace](09-trace.md) | 记录执行轨迹、工具证据与 Token 用量 |

## 3. Policy（执行控制）

Policy 负责两个机制：

- **RunBudget（Run 预算）：** 根据累计输入、输出 Token 数和模型调用次数进行预警、收尾和停止。例如，代码中的默认模型调用次数阈值为 16、20、24 次，分别对应预警、收尾和强制停止；实际阈值由本次 Run 配置决定。收尾阶段关闭工具，让模型生成最终回复。
- **RepeatedToolCallGuard（重复调用保护）：** 默认连续三轮相同工具调用，或同一工具连续三轮出现相同错误时停止，防止 Agent 原地打转。

如果已启用[通过回归的纠错规则](12-prompt-rsi.md)，连续两轮命令执行失败后，模型会在下一轮收到先查状态或配置的提醒。工作区读取失败时则提示检查路径或文件生成状态。一次并发调用只算一轮，有成功结果就重置纠错计数。提醒不放宽第三次重复调用的拦截条件，也不增加预算。

Run 预算限制累计资源消耗，不同于 Context 对单次模型输入的预算限制。工具权限与隔离属于 [Tools](07-tools.md) 的执行机制。

## 4. Run 结束

模型不再调用工具且满足结束条件时，Runtime 返回最终回复。预算超限、步数限制、重复调用、异常或用户取消也可能使执行停止。Application 负责更新 Run 状态，并按条件触发记忆学习。正常结束不代表任务一定成功。

源码：[AgentRuntime](../backend/src/noverin/harness/runtime.py) · [Policy](../backend/src/noverin/harness/policy.py)。

---

[目录](README.md) · [上一章：业务对象与 Agent 启动](02-agent-setup.md) · [下一章：Context](04-context.md)
