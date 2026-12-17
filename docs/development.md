# 开发与测试

持续集成（CI）是在提交代码或发起合并请求时自动运行的检查，验证代码质量和关键行为。真实 Agent 任务则使用独立评测流程。

## Docker 镜像构建

如需使用本地代码构建并启动镜像，在仓库根目录执行（先按 [启动说明](../README.md) 准备依赖与配置）：

```bash
npm --prefix frontend run build:web
docker build --build-context desktop_assets=frontend/.build/dist -t noverin:local .
NOVERIN_DOCKER_IMAGE=noverin:local ./start.sh docker
```

## 依赖管理

`backend/pyproject.toml` 声明依赖范围和用途，`backend/constraints.txt` 固定直接依赖版本（不等同于完整传递依赖锁）。开发、CI 和 Docker 安装统一使用约束文件。Python 3.12 为开发与评测基线；测试使用 pytest 8.4.2 和 pytest-asyncio 0.26.0。新环境由 `backend/environment.yml` 创建，已有专用环境可运行 `bash scripts/setup.sh test` 或 Windows 的 `./scripts/setup.ps1 -Profile test`。安装脚本禁止用户级 Python 依赖，避免两个 Conda 环境共享包。更新依赖后先运行 `python -s -m pip check` 和测试；安装脚本自动保存完整环境快照到 `backend/.build/dependencies-<profile>.txt`（本地文件，不提交 Git）；它记录传递依赖的实际安装版本，但不是安装锁。前端继续使用 `npm ci`。

## 本地检查

在仓库根目录激活 Noverin 的 Python 环境。先按 [启动说明](../README.md) 安装依赖，完整测试需要 Pi、ripgrep，macOS 还需 sandbox-runtime。真实评测另见 [评测说明](11-evaluation.md)。

| 阶段 | 命令 | 内容 |
| --- | --- | --- |
| 提交前 | `git commit`（启用 Hook 后） | 暂存区空白错误、修改的 Python 文件 Ruff 检查 |
| 快速检查 | `python -s scripts/check.py quick` | Python 依赖、Ruff、核心测试、RPC 契约 |
| 完整后端 | `python -s scripts/check.py full` | 全部后端测试、类型检查、CLI 与 RPC 契约 |
| 前端 | `python -s scripts/check.py frontend` | 前端单测、类型检查与构建 |

首次使用完整后端检查前安装 `backend[test,check,evaluation]`（setup 的 evaluation 模式）。快速检查只需 `backend[test,check]`，不需要 Docker、VM、Pi、ripgrep 或模型 API 密钥。前端先执行 `npm --prefix frontend ci`。检查脚本不安装依赖、不修改 RPC 生成文件、不运行真实评测。

### 启用本地 Git Hook

每个 clone 手动启用一次（先检查是否已有自定义 Hook，避免覆盖）：

```bash
git config --local --get core.hooksPath
git config --local core.hooksPath .githooks
```

之后提交会检查暂存的 Python 文件，而不是未暂存的修改。Hook 使用当前 PATH 的 Python；如从 GUI 提交，可设置 `NOVERIN_CHECK_PYTHON` 为已安装 Ruff 的 Python 完整路径。不自动执行完整测试，推送前按改动范围选择 quick、full 或 frontend。关闭本仓库 Hook 可运行 `git config --local --unset core.hooksPath`。本地 Hook 可绕过，不能代替远程 CI。

Electron E2E（从界面到后端的完整流程）仍可在有桌面会话的 macOS 运行，先构建前端：

```bash
cd frontend
npm run build
NOVERIN_E2E_PYTHON=python npm run test:e2e
NOVERIN_E2E_PYTHON=python NOVERIN_HTTPS_TEST=1 npm run test:e2e
```

## 真实桌面测试

在 Python Host 所在机器安装并授权 agent-desktop：

```bash
npm install -g agent-desktop@1.3.1
agent-desktop status
agent-desktop permissions --guide
```

macOS 需辅助功能权限，截图另需屏幕录制权限。独立 Host 设置 `NOVERIN_COMPUTER_ENABLED=true`，必要时设置 `NOVERIN_AGENT_DESKTOP_BIN`。

真实 TextEdit 测试独立于普通 CI。使用有辅助功能权限的 macOS 图形会话，从仓库根目录运行 `python scripts/check-computer-use-macos.py --drive`。测试通过实际桌面工具新建纯文本文稿、输入 `test`、保存到桌面并核对文件。 [测试脚本](../scripts/check-computer-use-macos.py)

## 持续集成

日常只运行 [快速 CI](../.github/workflows/checks.yml)：推送 main 或向 main 发起 PR 时，在 Ubuntu 执行与本地相同的 quick 检查。覆盖 Context、Memory、Code Mode、MCP、工具调度、模型适配、权限与 RPC 等核心行为，不安装评测依赖或运行前端构建。

[完整回归 CI](../.github/workflows/regression.yml) 改为手动触发：在 GitHub Actions 中选择 Noverin full regression，点击 Run workflow。Ubuntu 跑全部后端、类型和 CLI 检查，Windows 跑全部后端（包括系统凭据、文件工具、评测适配器），macOS 跑平台相关工具测试、前端构建、单测和两组 Electron E2E。修改平台、评测或发布代码时，应执行对应本地测试或完整回归。两项依赖 POSIX Shell 的测试仍只在非 Windows 平台执行。

所有既有测试保留；快速 CI 通过不代表完整回归或真实评测通过。真实 SWE-bench 和 OSWorld 使用独立环境与官方评分，不在 CI 内执行。

## 桌面与 Host 通信

Electron 启动本地 Python Host，通过 Preload（预加载脚本）提供有限的 IPC（进程间通信）能力；React 通过 WebSocket 与 Host 通信。

![桌面与 Host 通信](assets/desktop-rpc.svg)

**图解：** 上方为桌面客户端与后端的通信关系，下方为断线重连后的记录恢复流程。

WebSocket 断线时，后端通过 `asyncio.shield` 保护 Run 继续执行。完整事件先保存到数据库；前端重连后，通过 `run.events` 按序号补齐遗漏的记录并去重，用完整回复替换临时显示的文字。发送队列满或发送超时导致断线时也一样。这与 [Checkpoint 恢复](08-checkpoint.md) 不同。

[事件回放源码](../frontend/src/services/rpc/replay.ts)

远程 Host 的工作区路径属于远程机器。审批、暂停接管与状态以 Host 返回为准，见 [Computer Use](07-tools.md#4-桌面操作机制computer-use)。

## Host 访问控制

RPC、文件下载和截图均需认证。独立 Host / Docker 设置至少 32 字节的 `NOVERIN_HOST_TOKEN`；Electron 本地启动时自动生成。浏览器通过 `/auth` 登录，Cookie 启用 HttpOnly、SameSite=Strict，HTTPS 下启用 Secure。重启后需重新登录。

远程部署使用专用主机名、HTTPS（Hypertext Transfer Protocol Secure，安全超文本传输协议）及 WebSocket 反向代理，配置 `NOVERIN_ALLOWED_HOSTS` 和 `NOVERIN_ALLOWED_ORIGINS`，保留 Host、Origin 和认证头。自动化客户端可使用 `X-Noverin-Token`；该密钥拥有整个 Host 权限。`/health` 无需认证。

[RPC 契约源码](../backend/src/noverin/api/)
