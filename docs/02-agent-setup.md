# 业务对象与 Agent 启动

用户发送一条消息，系统创建一次 Run，交给 Agent 执行。

## 1. 请求流程

![Agent 的创建与启动](assets/request-flow.svg)

**图解：** 前端通过 WebSocket 传输 JSON-RPC（远程过程调用）请求。Host 校验身份，根据方法名 `conversation.send` 分发到后端处理函数。Application（业务层）在同一数据库事务中保存用户消息、创建 Run、固定本次配置，随后装配 AgentRuntime。运行事件与最终结果经 Application 和 Host 返回前端。

## 2. 业务对象

![Project、Conversation、Run、Task 与 Automation 的业务关系](assets/business-objects.svg)

**图解：** 外框表示 Project 的归属范围，Conversation 内包含多次 Run。黄色虚线表示多个 Run 可以关联同一个 Task；绿色箭头表示 Automation 按时间规则在绑定的会话中逐次创建 Run。

| 对象 | 职责 | 例子 |
| --- | --- | --- |
| Project | 绑定一个 Workspace（工作目录），管理多个 Conversation 和 Automation | Noverin 代码仓库 |
| Conversation | 保存会话历史，包含多个 Run | 一个修复 Bug 的聊天会话 |
| Run | Agent 的一次完整执行，保存配置、状态与结果 | 发送一条消息后执行任务 |
| Task | 跨 Run 维护 Spec（任务规格）和任务进度 | 分多轮完成登录模块重构 |
| Automation | 保存 Prompt（执行内容）和 Schedule（时间规则），自动触发 Run | 每天检查项目代码 |

Task 的 Spec 包含目标、约束和验收条件。活动 Task 可以进入同一会话后续 Run 的上下文，不同 Run 可以绑定不同的 Spec 版本。

Automation 与 Conversation 同属 Project。手动创建时绑定当前选中的 Project；Agent 通过工具创建时绑定当前 Run 所属的 Project。若未指定已有 Conversation，首次触发时创建独立会话，后续复用它。每次成功触发创建一个新 Run，而不是新 Project。[Task 与 Automation 的实现](10-automation.md)

## 3. Agent 装配

Agent 装配是在执行前根据 Run 的配置，准备运行组件和初始执行状态。

![Agent 装配流程](assets/agent-setup.svg)

**图解：** Run 创建后，Application 获取本次配置、工作区和会话历史，准备模型、上下文管理、工具调度、预算和执行记录组件，并构建初始状态（RunState）。随后将组件传入 AgentRuntime，调用 `runtime.run(...)` 启动 Agent Loop。

| 组件 | 装配时准备什么 |
| --- | --- |
| LLM | 根据本次模型配置准备 ModelClient |
| Context | 接入上下文管理器，设置压缩策略 |
| Tools | 准备工具调度器和工作区相关工具 |
| Budget | 根据配置确定执行预算 |
| Trace | 接入事件记录、推送和证据回调 |
| RunState | 准备初始消息、任务状态及执行进度 |

**为什么这样设计？** Application 负责准备资源，AgentRuntime 负责执行循环。通过依赖注入（Dependency Injection），Runtime 使用外部传入的组件，无需自行管理业务对象或构建所有依赖。普通请求与自动化触发共用同一套 Agent Loop。

图中按职责归纳组件；RunState 在调用 `runtime.run(...)` 时传入，而非 Runtime 构造函数参数。

源码：[RPC 客户端](../frontend/src/services/rpc/client.ts) · [Host](../backend/src/noverin/server.py) · [Run 创建与装配](../backend/src/noverin/application/runs.py) · [Task](../backend/src/noverin/application/tasks.py) · [Automation](../backend/src/noverin/application/automations.py)。

---

[目录](README.md) · [上一章：整体架构](01-architecture.md) · [下一章：Runtime](03-runtime.md)
