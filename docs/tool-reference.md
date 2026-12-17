# 工具清单

默认工具直接提供给模型，其他工具通过 `tool_search` 激活，减少每次请求的工具声明（Schema，即工具说明和参数格式）所占空间。这里是接口速查表；完整流程见 [工具调度](07-tools.md)。计划模式和审批规则由代码中的工具定义决定。[内置注册表](../backend/src/noverin/harness/tools/registry.py)

## 默认工具

| 工具 | 用途与限制 |
| --- | --- |
| `read`、`ls` | Pi Tools 分页读取 UTF-8 文本（文件最多 32 MiB，输出最多 50 KiB/2000 行），或列出一层目录 |
| `write`、`edit` | 创建、覆盖或精确替换文本。需要审批，`edit` 要求每段旧文本唯一匹配，整批校验后原子写入（一次完成替换） |
| `grep`、`find` | 搜索字面文本或 glob（通配符）路径。统一调用 ripgrep；macOS 受 sandbox-runtime 生成的只读 Seatbelt（macOS 系统沙箱）约束，Windows/Linux 校验工作区路径与结果但不提供同等 OS 沙箱，SWE-bench 使用离线任务容器。缺少 rg 时直接报错。遵循工作区忽略规则，跳过符号链接，达到预算返回 `truncated` |
| `exec_command` | 审批后执行完整 Shell 命令。macOS 使用 Seatbelt 隔离，平台无法提供所需隔离时拒绝执行 |
| `time_now`、`web_search` | 使用标准库 zoneinfo 查询时区时间，或通过 DDGS/Tavily SDK（服务调用工具包） 搜索公开网页 |
| `task_create`、`task_update`、`task_get`、`task_list` | 保存任务、更新步骤并读取进度 |
| `tool_search` | BM25 + Embedding + RRF；精确名称优先，普通检索每次最多激活 8 个，下一步模型请求可用 |

Conda 环境已声明 ripgrep，macOS 也可运行 `brew install ripgrep`。本地和 SWE-bench 共享固定版本 Pi Tools 文件适配器；读写目标校验与原子提交由 Harness 控制。搜索接口保持 `matches` / `truncated` 的 JSON 结构；外部工具不能绕开工作区权限或增加执行能力。参考 [ripgrep 适配器](../backend/src/noverin/harness/tools/ripgrep.py)。

## 按需工具

| 类别 | 工具 |
| --- | --- |
| Code Mode | `execute_code`：输入 `{"code":"Python 代码"}`，Monty 沙箱通过 `call_tool(name, arguments)` 调用本轮可见的 `read`、`ls`、`grep`、`find` 和声明只读且通过原授权的非桌面 MCP 工具，子调用仍经原 Dispatcher / Executor；普通模式按需激活，最多 20 次子调用。见 [Code Mode](07-tools.md#31-code-mode代码式工具编排) |
| 历史与会话 | `history_search`、`history_read`、`session_search` |
| Memory | `memory_list`、`memory_search`、`memory_read`、`memory_propose`、`memory_update`、`memory_archive`、`core_memory_update`、`core_memory_remove` |
| Wiki 与 Skill | `wiki_search`、`wiki_read`、`wiki_propose`、`skill_read`、`skill_resource_read` |
| 网络与记录 | `http_request`、`evidence_search`、`evidence_read`、`publish_artifact` |
| 自动化 | `automation_create`、`automation_list`、`automation_get`、`automation_pause`、`automation_resume`、`automation_cancel` |

`http_request` 的 GET（获取内容）和 HEAD（获取响应头）直接执行，其余方法需审批。Memory 持久化和自动化变更也需审批。直接知识提案走人工审核；后台轨迹学习按分级审核策略生效。默认记忆与 Wiki 搜索返回摘要和 ID，正文通过对应 read 工具按需读取。

## MCP 与桌面

MCP 工具名为 `mcp__{server}__{tool}`，参数以该 Server 的 `tools/list` 为准。桌面工具使用 `mcp__agent_desktop__desktop_*`。应用和窗口清单可直接调用，内容读取和修改需要单次审批或适用的本 Run 应用授权。`desktop_press` 要求已观察的 `window_id` 和单次审批。默认 `headed: true`（前台操作），由 agent-desktop 聚焦并确认目标窗口后输入。显式传入 `headed: false` 可要求严格 Headless（不切换到前台）。收到 `STALE_REF`（控件引用已过期）时重新观察窗口并取得新 Ref（控件标识），收到待核实结果时先验证原动作的效果。[MCP Client](07-tools.md#12-mcp-client外部工具接入) · [Computer Use](07-tools.md#4-桌面操作机制computer-use) · [桌面允许列表](../backend/src/noverin/harness/tools/desktop.py)

旧会话与 Checkpoint 中的 `read_file`、`shell` 等名称会映射为当前名称，历史 Trace 保留原名。旧拒绝规则仅在审批语义相同的工具之间沿用。旧允许规则需要按当前执行目标重新审批。 [兼容映射](../backend/src/noverin/harness/tools/names.py)
