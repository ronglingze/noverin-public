# 整体架构

**Noverin = LLM + Harness。** LLM 负责根据当前上下文决定下一步行动；Harness 负责把决策变成受控、可恢复、可追踪的实际执行。

Noverin 是一个推理期 Agent 执行系统，面向 Coding 与 Computer Use 等长程任务。它不通过 SFT、RL 或梯度更新来改变模型参数，而是在推理过程中管理上下文、工具、权限、状态和跨 Run 经验。

![Noverin 系统架构](assets/architecture.svg)

**图解：** 用户请求从 Frontend 经 Host 进入 Application。Application 创建 Run 并装配 AgentRuntime。Runtime 驱动 Context → LLM → Tools → Observation 的循环；Checkpoint、Memory、Policy 和 Trace 为循环提供支撑。Database 持久化执行状态、权限和知识，Evaluation 独立验证任务结果。

## 1. 项目解决什么问题？

普通 ReAct Agent 已经能够调用工具，但长程任务还存在五类工程问题：

| 问题 | 直接后果 | Noverin 的处理 |
| --- | --- | --- |
| 执行循环缺少约束 | 重复调用、资源耗尽、任务无法安全续跑 | 分阶段预算、重复调用保护、Checkpoint 与幂等日志 |
| 上下文持续增长 | 输入超出窗口，关键任务信息被裁掉 | 动态 Token 预算、混合式文本压缩、视觉历史管理 |
| 经验只留在旧对话 | 新 Run 需要重复探索 | Run 后异步学习，下一次 Run 检索 Memory 和 Skill |
| 工具数量和返回内容过大 | Schema 与中间结果占用输入，工具调用等待时间增加 | 渐进式披露、MCP 懒加载、Code Mode、并行只读调用 |
| 桌面操作目标不稳定 | 窗口切换或控件变化后可能误操作 | AX Tree + Screenshot、目标校验、审批、桌面租约和人工接管 |

## 2. 系统由哪些部分组成？

| 层次 | 主要职责 | 关键组件 |
| --- | --- | --- |
| Frontend | 接收任务、展示执行过程、审批和人工接管 | Electron + React |
| Host / Application | 接收请求、创建 Run、准备配置和依赖、保存最终状态 | FastAPI、Application |
| Agent Harness | 控制模型循环和实际工具执行 | AgentRuntime、Context、Policy、Tool Dispatcher |
| 执行支撑 | 保障长程任务可靠性与知识复用 | Checkpoint、Memory、Trace、Evidence |
| Persistence | 保存会话、执行状态、权限、知识和事件 | SQLite、SQLAlchemy |
| Evaluation | 使用基准任务和官方评分器验证效果 | SWE-bench、OSWorld |

Noverin 自研的重点是 Harness 执行控制、统一工具调度和 MCP Client；模型调用复用 LiteLLM，文件操作复用 Pi Tools，搜索复用 ripgrep，桌面底层操作复用 agent-desktop。

## 3. 一次任务如何执行？

以“定位并修复项目中的 Bug”为例：

1. **创建 Run：** 用户提交任务，Application 保存消息并创建本次执行记录，固定模型和运行配置。
2. **装配 Agent：** 准备 Model Client、Context 管理器、工具调度器、预算控制、Trace 回调和初始 RunState。
3. **进入 Agent Loop：** Runtime 组织本轮上下文并调用 LLM；模型返回文本或工具调用。
4. **执行工具：** Dispatcher 解析调用，Executor 检查权限、目标和执行边界，再运行文件、MCP 或桌面工具。
5. **更新状态：** 工具结果写入 RunState，Checkpoint 保存关键进度，Trace 记录事件与证据，随后进入下一轮。
6. **结束与学习：** Runtime 返回最终结果，Application 保存 Run 状态；满足条件时异步提取可复用经验，为后续 Run 提供知识。

![Runtime 与 Agent Loop](assets/agent-loop.svg)

## 4. 简历中的五项工作对应什么？

| 简历模块 | 关键实现 | 核心价值 |
| --- | --- | --- |
| Agent Runtime 可靠性设计 | ReAct Runtime、预算控制、重复调用检测、Checkpoint、工具幂等 | 控制执行边界，并在不确定副作用时拒绝自动重放 |
| Context Engineering | 渐进式摘要、滚动摘要、异步混合压缩、视觉按需加载 | 在保留任务信息的同时控制每轮模型输入 |
| Memory 与经验自进化 | 两阶段异步学习、Skill 蒸馏、BM25 + Embedding + RRF | 把历史 Run 中的经验转成下一次可检索、可执行的知识 |
| Tools Engineering | 自研 MCP Client、统一调度、渐进式披露、Lazy Loading、Monty Code Mode | 降低工具发现、启动和中间结果传递开销 |
| Computer Use 与桌面安全 | AX Tree + Screenshot、桌面租约、Run 级会话隔离、目标校验、审批与人工接管 | 在真实桌面上控制操作目标和副作用 |

## 5. 几个关键设计取舍

- **Application 与 Runtime 分离：** Application 管业务对象和生命周期，Runtime 专注执行循环；普通请求和自动化触发可以共用同一套 Agent Loop。
- **Harness 控制执行，而不是替模型做决策：** 模型仍然选择下一步工具和参数；Harness 负责验证、授权、执行、持久化和反馈。
- **复用底层能力，自研控制层：** 复用模型网关、文件工具和桌面操作接口，把工程投入放在调度、安全和长程执行机制上。
- **Memory 与模型训练分离：** 记忆学习只更新数据库中的知识记录、索引和 Skill，不执行反向传播、不更新模型权重或 LoRA Adapter。

技术选型：

| 模块 | 技术 |
| --- | --- |
| 前端 | Electron + React |
| 后端 | Python + FastAPI |
| 前后端通信 | WebSocket + JSON-RPC |
| 数据库 | SQLite + SQLAlchemy |
| 模型调用 | LiteLLM |
| 文件与搜索 | Pi Tools + ripgrep |
| 桌面操作 | agent-desktop |
| Code Mode | Monty 沙箱 |

---

[目录](README.md) · [下一章：业务对象与 Agent 启动](02-agent-setup.md)
