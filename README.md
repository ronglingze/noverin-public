# Noverin

Noverin 是本地优先的通用桌面智能体（Agent），能在指定工作区内调用模型和工具完成任务。核心自研部分是 **Harness（任务执行框架）与 MCP Client（连接外部工具服务的客户端）**，支持权限审批、执行记录、知识复用和中断恢复。

**Agent = LLM + Harness**：大语言模型（LLM）决定做什么，Harness 负责实际执行和控制任务。

![Noverin 执行架构概览](docs/assets/project-overview.svg)

**图解：** 用户提出任务后，业务层（Application）创建一次执行记录（Run），固定本次模型配置，再调用 Agent。Agent 的运行控制器（AgentRuntime）反复调用模型和工具；结束后由业务层保存执行状态并返回结果。例如修复代码时，模型决定读哪个文件，Harness 负责真正读取、修改和验证。

[整体架构](docs/01-architecture.md) · [面试学习指南](docs/README.md) · [Computer Use](docs/07-tools.md#4-桌面操作机制computer-use) · [评测方法](docs/11-evaluation.md)

## 核心设计

ReAct 是一种让模型交替决策、调用工具、观察结果的执行方式。Noverin 在这个基础循环上解决长任务中的工程问题。

| 问题 | 实现 |
| --- | --- |
| 上下文膨胀 | [动态预算、异步混合式压缩与裁剪](docs/04-context.md) |
| 任务中断与工具副作用 | [检查点（Checkpoint）与工具日志](docs/08-checkpoint.md) |
| 同类工具连续失败 | [从失败样例选择纠错提示，配对回归通过后才允许启用](docs/12-prompt-rsi.md) |
| 过时经验导致同类任务反复出错 | [离线比较成败轨迹，修订 Memory、Skill 或 Prompt，并独立验收](docs/13-offline-evolution.md) |
| 工具声明过多、中间结果膨胀、Server 启动与串行等待 | [Tools 四项机制：渐进式披露、Code Mode、Lazy Loading MCP、并行工具调用](docs/07-tools.md) |
| 工具权限与连接故障 | [工具调度](docs/07-tools.md) · [自研 MCP Client](docs/07-tools.md#12-mcp-client外部工具接入) |
| 跨会话知识复用与污染 | [长期记忆（Memory）、项目知识（Wiki）与操作指南（Skill）](docs/05-memory.md) |
| 执行过程与结果难以核实 | [执行轨迹（Trace）与证据（Evidence）](docs/09-trace.md) |

在 6 道受控工具任务上，DeepSeek Flash 取得工具证据并按要求作答的任务数从 1 道增至 6 道。另用 20 条人工标注查询评测记忆检索，词法检索的宏平均 Recall@3 为 82.5%。[实验方法与局限](docs/12-prompt-rsi.md)说明了样本构成和复现步骤。

Electron + React 构建桌面前端，Python 后端（Host）负责执行任务，SQLite 数据库负责数据持久化。模型调用复用 LiteLLM，文件工具复用 Pi Tools、搜索复用 ripgrep、桌面操作复用 agent-desktop。[Runtime 源码](backend/src/noverin/harness/runtime.py) · [工具清单](docs/tool-reference.md)

## 快速启动

### macOS 本地启动

需要 Conda、Node.js 22.x（至少 22.19）和 npm。安装脚本使用 Python 3.12、固定 Pi 1.6.0、ripgrep 15.1.0，并检查依赖冲突。在仓库根目录执行，复制配置后可在 `.env` 填写模型 API 密钥（API Key）。

```bash
conda env create -f backend/environment.yml
conda activate noverin
bash scripts/setup.sh runtime
cp .env.example .env
./start.sh
```

首次打开时选择 Host 上已存在的工作区，再发送任务。会话内可以审批操作、查看文件变更（Diff）和执行轨迹（Trace）、取消或中断 Run，并恢复符合条件的 Run。执行桌面任务时可暂停接管，处理完窗口后继续同一个 Run。用 `./stop.sh` 停止。

### Windows 本地启动

Windows 同样使用 Python 3.12 和 Node.js 22.x（至少 22.19）。已有专用环境无需重新创建，激活后执行安装脚本。

```powershell
conda env create -f backend/environment.yml
conda activate noverin
& ./scripts/setup.ps1 -Profile runtime
cd frontend
npm ci
$env:NOVERIN_PYTHON = (Get-Command python).Source
npm run electron:dev
```

桌面操作需在 Python Host 上安装并授权 agent-desktop。[安装及权限](docs/development.md#真实桌面测试) · [Context 和预算设置](docs/04-context.md)

### Docker 启动（浏览器版）

启动 Docker。复制 `.env.example` 为 `.env`，填好模型配置，用 `openssl rand -hex 32` 生成访问密钥并填入 `NOVERIN_HOST_TOKEN`。执行 `./start.sh docker` 后打开 <http://127.0.0.1:8765>，在浏览器输入访问密钥。用 `./stop.sh docker` 停止。Windows 可用 `docker compose up -d --build` 和 `docker compose stop`。容器使用独立数据卷与工作区，桌面操作需要有图形会话的 Host。

Electron 本地模式自动配置访问密钥。连接远程 Host 时，在 Electron 上设置 `NOVERIN_REMOTE_URL` 和同一个 `NOVERIN_HOST_TOKEN`。远程连接使用 HTTPS 或回环隧道，Host 需要显式允许对应主机名和页面来源（Origin）。[Host 访问控制](docs/development.md#host-访问控制)

## 测试与持续集成（CI）

[开发、测试命令与 CI](docs/development.md) · [评测方法](docs/11-evaluation.md)
