# 工具系统（Tools）

LLM 决定调用什么工具，Harness 负责发现、调度和执行。Noverin 自研工具调度与 MCP Client，复用 Pi Tools、ripgrep、agent-desktop 和 Monty 实现具体能力。

![Tools 整体流程](assets/tool-dispatch.svg)

**图解：** 每轮先告诉模型有哪些工具（Tool Schema）。模型通过 Function Calling（函数调用）提出调用，例如读取 `a.py`。Runtime 负责调度，Dispatcher 检查参数并记录调用，Executor 检查权限并执行。结果交给下一轮模型。

工具发现由渐进式披露和 MCP 延迟启动优化，工具执行由 Code Mode 和并行调用优化，四项机制均按需使用。

## 1. 工具系统概览

### 1.1 Builtin（内置工具）

直接注册在 Harness 中的工具，包括文件读写、搜索、Shell、知识检索及 Code Mode。文件操作复用 Pi Tools，搜索复用 ripgrep。

完整列表见 [工具清单](tool-reference.md)。

### 1.2 MCP Client（外部工具接入）

MCP（Model Context Protocol，模型上下文协议）统一外部工具接入。例如，GitHub Server 提供 GitHub 操作，Noverin Client 负责连接、发现与调用。

![MCP 客户端与调用流程](assets/mcp-client.svg)

**图解：** McpManager 负责启动、管理和关闭 Server，McpProcess 负责通信。Client 通过 stdio（标准输入输出）收发 JSON-RPC 消息：先握手（`initialize` / `initialized`），再获取工具列表（`tools/list`，支持分页），最后检查权限并调用工具（`tools/call`）。

| 情况 | 处理方式 |
| --- | --- |
| 目录变化 | 使旧目录失效，重新发现 |
| 工具或协议错误 | 返回错误，不自动重启 |
| 超时或断线 | 尝试重启 Server，原调用标记为 uncertain（结果未知），不自动重放 |

工具内部命名为 `mcp__server__tool`。启动 Server 和使用工具是两回事，需要分别检查权限。如果调用超时，不能确定外部操作是否已经完成，因此同一 Run 内未核实的相同非桌面调用不能再次执行。工具声明、工作区或进程变化时重新校验；计划模式不启动 MCP。

源码：[MCP Client](../backend/src/noverin/harness/tools/mcp.py) · [名称映射](../backend/src/noverin/harness/tools/names.py)。

### 1.3 Computer Use（桌面操作）

Computer Use 是工具能力，不是独立的接入协议。Noverin 复用 agent-desktop，通常通过 MCP 接入，前台快捷键通过 CLI（命令行接口）执行；Harness 自行管理桌面授权、目标校验、执行状态和人工接管。具体机制见 [第 4 节](#4-桌面操作机制computer-use)。

## 2. 工具发现优化

### 2.1 Progressive Disclosure（渐进式披露）

**问题：** 全量工具声明占用大量输入 Token，多数工具与当前任务无关。

**解决方法：** 默认只提供基础工具和 `tool_search`，其余工具按需激活。

![渐进式披露与混合工具检索](assets/tool-disclosure.svg)

**图解：** 例如模型需要查询执行记录时，调用 `tool_search` 激活 `evidence_search`，下一轮才获得其完整 Schema。

先按工具名称或别名精确查找；找不到时用 BM25 匹配关键词、Embedding 匹配语义，再用 RRF（倒数排名融合）合并两路排名。例如搜索「读取文件」，即使没有写出 `read`，也有机会通过语义匹配找到它。

普通搜索最多激活 8 个工具，向量候选最多 256 个；Embedding 不可用时只用 BM25。已激活工具在当前 Run 内保留，每轮请求前通过 `freeze()` 固定工具列表。按需加载节省输入 Token，但可能增加一次模型调用；找到工具不代表获得使用权限。

源码：[Tool Search](../backend/src/noverin/harness/tools/search.py) · [Ranking](../backend/src/noverin/harness/ranking.py)。

### 2.2 Lazy Loading（MCP 延迟启动）

**问题：** 提前启动所有 MCP Server 会增加进程启动与握手开销。

**解决方法：** Run 创建时登记配置，按需启动 Server。

![延迟启动 MCP Server](assets/mcp-lazy.svg)

**图解：** 有目录缓存时，搜索 GitHub 工具只启动命中的 GitHub Server，再通过 `tools/list` 获取并校验真实目录。其他 Server 不启动。

如果没有缓存，就需要启动候选 Server 才能知道它提供哪些工具。普通 MCP 的工具列表在同一工作区缓存 5 分钟，桌面工具列表不跨 Run 缓存；实际使用前仍要检查最新列表和权限。

渐进式披露解决「给模型看多少工具」，延迟启动解决「实际启动多少 Server」。

## 3. 工具执行优化

### 3.1 Code Mode（代码式工具编排）

**问题：** 多步工具操作可能增加模型调用次数，中间结果也会占用 Context。

**解决方法：** 通过内置工具 `execute_code` 将多步操作交给 Python 脚本处理。

![Code Mode 子调用流程](assets/code-mode.svg)

**图解：** 模型写一段 Python 代码，由 Monty（受限制的 Python 执行环境）运行。遇到 `call_tool()` 时，脚本暂停，Harness 检查权限并执行工具，再把结果交回脚本。脚本运行结束后才将最终结果交给模型，中途无需再次请求 LLM。

例如，统计两个文件返回文本的长度：脚本直接读取并计算，只返回 `{"a.py":120,"b.py":86}`，无需将两份文本交给模型。

**执行限制：** 脚本不能直接访问工作区，只能通过 Harness 调用本轮可见的 `read`、`ls`、`grep`、`find` 和已授权、声明为只读的非桌面 MCP 工具。禁止文件写入、Shell、桌面及递归调用；MCP 的只读声明本身不保证安全。

最多执行 20 次子调用、45 秒，解释器内存上限 32 MB，工具结果累计上限 512 KB，最终 JSON 上限 32 KB。每次子调用保留执行记录和证据，整个脚本结束后保存 Checkpoint；中断后不自动重跑脚本。

源码：[Code Mode](../backend/src/noverin/harness/tools/code_mode.py) · [Runtime](../backend/src/noverin/harness/runtime.py)。参考：[Monty](https://github.com/pydantic/monty/releases/tag/v1.6.0) · [Pydantic AI Code Mode](https://pydantic.dev/docs/ai/harness/code-mode/) · [Cloudflare Code Mode](https://developers.cloudflare.com/agents/model-context-protocol/guides/build-codemode-mcp-server/)。

### 3.2 Parallel Tool Calling（并行工具调用）

**问题：** 独立工具调用串行执行会增加等待时间。

**解决方法：** 使用 `asyncio` 并发执行，Semaphore（信号量）限制最大并发数为 4。

![并发调度与顺序提交](assets/parallel-scheduler.svg)

**图解：** Runtime 同时执行多个只读工具。即使 B、C 比 A 先完成，也按 A、B、C 的顺序保存结果，方便模型读取和中断恢复。

例如，三个独立读取分别耗时 3、1、2 秒，串行需 6 秒，并发理想耗时为 3 秒（示意，非实测）。

只有同一轮调用全部是工作区只读工具（`read`、`ls`、`grep`、`find`）时才并发，其他情况逐个执行。中断时取消未完成的任务，只保留已保存的结果。Code Mode 内部调用目前仍是串行的。

源码：[Runtime — `_parallel_reads()`](../backend/src/noverin/harness/runtime.py)。

## 4. 桌面操作机制（Computer Use）

与文件工具不同，桌面工具会直接操作用户的真实应用。Noverin 不重新实现操作系统接口，而是自研桌面执行的控制与安全机制。

### 4.1 观察与操作

**问题：** 模型无法直接感知电脑状态，也不能仅凭应用名称确定应该操作哪个窗口或控件。

**解决方法：** 使用 agent-desktop 提供结构化桌面观察和操作能力，Harness 管理每个 Run 的桌面会话。

![桌面观察、操作与验证](assets/computer-use.svg)

**图解：** 模型通过 `tool_search("computer")` 获取桌面工具，先观察窗口，再决定点击或输入什么。Harness 检查目标和权限，由 agent-desktop 实际操作，模型根据返回的结果继续决策。

| 概念 | 含义 |
| --- | --- |
| AX（Accessibility，系统辅助功能） | 告诉模型窗口中有哪些按钮、文本框等；截图补充视觉信息 |
| Ref（控件引用） | 控件的编号，模型可通过它指定要操作哪个控件 |
| Headless（后台操作） | 不主动切换到目标窗口的前台 |
| Headed（前台操作） | 先聚焦并确认目标窗口，再输入快捷键；`desktop_press` 默认如此，可用 `headed: false` 请求后台操作 |

例如，在 TextEdit 输入文字：先用 `desktop_list_windows` 确定窗口，再用 `desktop_snapshot` 获取文本框 Ref，调用 `desktop_type` 输入，最后重新观察确认文字。

### 4.2 桌面授权

**问题：** 每次点击或输入都审批会打断任务，但允许任意桌面操作又可能影响其他应用或敏感数据。

**解决方法：** 将单次操作授权与 Run App（本次 Run 的指定应用授权）分开，限制可复用授权的操作范围。

![桌面授权与目标校验](assets/desktop-approval.svg)

**图解：** 查询有哪些应用和窗口不需要审批。操作窗口时，先根据窗口 ID、控件 Ref 和进程身份确认目标。如果已有适用的应用授权，就直接复用，否则询问用户。真正操作前再检查一次窗口，防止授权后窗口发生变化。

| 方式 | 含义 |
| --- | --- |
| Once | 仅允许当前操作 |
| Run App | 本次任务内，允许指定应用的部分普通操作，无需反复审批 |
| Deny | 拒绝当前操作 |

例如，用户允许本次任务操作 TextEdit。首次授权操作成功后，后续普通窗口观察、符合条件的文本输入、滚动和窗口聚焦可以复用授权；快捷键、敏感控件等其他操作仍需单次审批。

Harness 根据应用的真实标识（Bundle ID）或已核实的进程实例判断是否为同一个应用，而不是只比较应用名称。应用授权下的观察结果会隐藏受保护控件；修改类操作不能用强制参数或屏幕坐标绕过目标检查。

### 4.3 结果验证与人工接管

- **桌面租约（Desktop Lease）：** 同一数据目录下，一次只允许一个 Run 操作桌面，避免多个任务互相干扰。
- **结果验证：** 例如按下保存快捷键后，还需要确认文件是否真的保存。如果结果不确定，先重新观察，再决定是否重试。
- **人工接管：** 用户可以暂停 Agent，自己操作电脑。Agent 结束当前操作、取消待审批请求、保存执行进度；继续任务时重新观察桌面。

安装与真实桌面测试见 [开发与测试](development.md#真实桌面测试)。OSWorld 使用官方虚拟机及 PyAutoGUI，不直接评测 agent-desktop。

源码：[DesktopRuntime](../backend/src/noverin/harness/tools/desktop.py) · [Executor](../backend/src/noverin/harness/tools/executor.py) · [ApprovalService](../backend/src/noverin/application/approvals.py)。

## 5. 权限与隔离

Permission 决定工具是否允许执行，Sandbox 决定获准执行的进程能够访问哪些资源。两者不能相互替代。

### 5.1 Permission（权限控制）

**问题：** 模型生成工具调用不等于用户授权；已保存的授权也不能应用于任意参数或目标。

**解决方法：** Harness 根据默认策略、当前作用域及授权规则作出 allow、ask 或 deny 决策。

![工具权限决策](assets/tool-permission.svg)

**图解：** Harness 先检查已有授权规则，拒绝优先；找不到匹配规则时使用默认策略。Allow 允许进入后续安全检查，Ask 通过 WebSocket 通知前端等待用户审批，Deny 直接拒绝。

用户可以选择仅允许本次调用，或在当前 Run、会话、项目内复用符合条件的授权。文件写入还可按本次 Run 的工作区授权；桌面使用独立的 Once / Run App 规则，见 [4.2](#42-桌面授权)。

保存的授权规则使用 HMAC（基于哈希的消息认证码）签名，防止规则、授权范围或匹配参数被篡改。例如，授权操作某个 MCP 目标，不代表更换参数或目标后还能使用原授权。签名密钥由系统保护，相关工作区和 MCP 目标也参与匹配。

源码：[PermissionRuleStore](../backend/src/noverin/harness/security/permissions.py) · [ApprovalService](../backend/src/noverin/application/approvals.py)。

### 5.2 Sandbox（沙箱隔离）

**问题：** 即使用户允许执行 Shell 命令或启动 MCP Server，也不意味着该进程可以任意访问宿主机。

**解决方法：** Shell 与 MCP 共用 SandboxSupervisor，在启动进程前检查隔离策略。macOS 复用 Anthropic 的 sandbox-runtime 实施系统级隔离。

![Sandbox 进程隔离](assets/tool-sandbox.svg)

**图解：** 启动 Shell 或 MCP Server 前，先检查它可以读写哪些文件、能否联网。如果系统无法提供所要求的隔离，就拒绝启动，而不是直接运行；只有策略允许访问宿主机文件系统和网络时才使用普通进程。

| 资源 | 限制方式 |
| --- | --- |
| 文件系统 | host：按宿主机权限访问；workspace：仅在工作区写入，读取受限；readonly：禁止写入 |
| 网络 | allowed（允许）或 denied（禁止） |
| 进程 | 校验工作目录、清理环境变量，并管理超时及子进程 |

例如，允许执行 `exec_command` 不代表允许写入工作区外的文件。使用 workspace 策略时，进程仅能在工作区写入，并可读取受限的系统及受信任路径。

目前上述进程沙箱仅支持 macOS。其他平台如果要求隔离，就拒绝启动。桌面工具必须访问真实桌面，因此使用第 4 节的权限和目标检查，而不是工作区沙箱。

文件和 HTTP 工具还各自检查访问范围：文件工具检查工作区和路径，写入采用原子替换（POSIX 拒绝符号链接，Windows 仍有路径竞态风险）；HTTP 默认只访问公网，检查跳转地址、跨源请求头并限制响应大小。

源码：[SandboxSupervisor](../backend/src/noverin/harness/security/sandbox.py) · [Executor](../backend/src/noverin/harness/tools/executor.py) · [工具清单](tool-reference.md)。
## 6. 设计取舍与简历指标

### 四项工具优化分别解决什么问题？

| 机制 | 优化对象 | 设计取舍 |
| --- | --- | --- |
| Progressive Disclosure | 模型每轮看到的工具 Schema 数量 | 减少无关声明，但模型可能需要额外一次搜索调用 |
| Lazy Loading MCP | MCP Server 的启动和握手 | 只启动命中的 Server；没有目录缓存时仍需启动候选 Server 才能发现工具 |
| Code Mode | 多步工具编排和中间结果传递 | 减少模型往返和上下文膨胀，但只开放受限的只读工具，不能替代写入或桌面操作 |
| 并行只读调用 | 独立读取任务的等待时间 | 并发执行后按原调用顺序提交结果；不并行执行写入和其他副作用操作 |

### Code Mode 的 42% 如何计算？

Code Mode 将多步只读工具调用放进 Monty 沙箱执行。每次子调用仍由 Harness 原有 Dispatcher / Executor 校验权限并执行；子调用结果先返回沙箱，由脚本完成过滤、统计或聚合，最后只把聚合结果交给模型。

对同一类任务，分别统计直接调用模式和 Code Mode 模式中**实际进入模型上下文的工具结果 Token 估算量**，再比较：

**降低比例 =（直接调用模式平均工具结果 Token − Code Mode 平均工具结果 Token）÷ 直接调用模式平均工具结果 Token。**

该指标约降低 **42.0%**。它统计模型可见的工具结果，不把沙箱内部每个子调用的中间结果重复计入模型输入；子调用本身仍会留下执行记录和证据。

源码：[工具搜索](../backend/src/noverin/harness/tools/search.py) · [MCP Client](../backend/src/noverin/harness/tools/mcp.py) · [Code Mode](../backend/src/noverin/harness/tools/code_mode.py) · [Runtime 并行读取](../backend/src/noverin/harness/runtime.py)。
---

[目录](README.md) · [上一章：LLM 调用](06-llm.md) · [下一章：Checkpoint 与恢复](08-checkpoint.md)
