import { _electron as electron, expect, test, type ElectronApplication, type Page } from '@playwright/test'
import { spawn, spawnSync, type ChildProcess } from 'node:child_process'
import http from 'node:http'
import https from 'node:https'
import os from 'node:os'
import path from 'node:path'
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { once } from 'node:events'
import { setTimeout as delay } from 'node:timers/promises'
import { httpsProxy } from './httpsProxy'
import { pythonHostCommand } from '../electron/main/host'

const applicationDir = process.cwd()
const marker = 'NOVERIN-ORBIT-731'
const prompt = 'Read verification.txt with the read tool. Reply with the exact content and nothing else.'
const live = process.env.NOVERIN_LIVE_TEST === '1'
const encrypted = process.env.NOVERIN_HTTPS_TEST === '1'
const dockerImage = process.env.NOVERIN_DOCKER_TEST_IMAGE
const remote = encrypted || !!dockerImage || process.env.NOVERIN_REMOTE_TEST === '1'
const packagedExecutable = process.env.NOVERIN_E2E_EXECUTABLE
const checkComputer = process.env.NOVERIN_E2E_COMPUTER === '1'

async function fixtureProvider() {
  const server = http.createServer(async (request, response) => {
    try {
      if (request.method !== 'POST' || request.url !== '/v1/chat/completions') {
        response.writeHead(404).end()
        return
      }
      const buffers: Buffer[] = []
      for await (const chunk of request) buffers.push(chunk)
      const payload = JSON.parse(Buffer.concat(buffers).toString())
      const turn = payload.messages.findLast((message: { role: string }) => message.role === 'user')
      response.writeHead(200, { 'Content-Type': 'text/event-stream' })
      const write = (delta: object, finish_reason: string | null = null) =>
        response.write(`data: ${JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] })}\n\n`)
      if (turn.content.includes('basic default')) {
        write({ content: 'Default project is ready.' }, 'stop')
      } else if (turn.content.includes('plan fixture')) {
        write({ content: 'Inspect the workspace and report the findings.' }, 'stop')
      } else if (turn.content.includes('slow response')) {
        write({ content: 'Streaming from provider' })
        await new Promise(resolve => setTimeout(resolve, 3600))
        write({ content: ' after reconnect.' }, 'stop')
      } else if (payload.messages.at(-1).role !== 'tool') {
        const name = turn.content.includes('edit fixture') ? 'edit' : turn.content.includes('write fixture') ? 'write' : 'read'
        const args = {
          path: 'verification.txt',
          ...(name === 'write' ? { content: 'NOVERIN-EDIT-732' } : {}),
          ...(name === 'edit' ? { edits: [{ oldText: 'EDIT', newText: 'PATCH' }] } : {}),
        }
        if (!payload.tools?.some((tool: { function: { name: string } }) => tool.function.name === name)) {
          throw new Error(`Coding tool ${name} was missing from the model request`)
        }
        write({ tool_calls: [{ id: 'fixture-1', index: 0, function: { name, arguments: JSON.stringify(args) } }] }, 'tool_calls')
      } else {
        write({ content: payload.messages.at(-1).content }, 'stop')
      }
      response.end('data: {"choices":[],"usage":{"prompt_tokens":40,"completion_tokens":14,"total_tokens":54}}\n\ndata: [DONE]\n\n')
    } catch {
      response.destroy()
    }
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('Missing fixture address')
  return { server, url: `http://127.0.0.1:${address.port}/v1` }
}

async function availablePort(): Promise<string> {
  const reservation = http.createServer()
  reservation.listen(0, '127.0.0.1')
  await once(reservation, 'listening')
  const address = reservation.address()
  await new Promise<void>(resolve => reservation.close(() => resolve()))
  if (!address || typeof address === 'string') throw new Error('Missing local Host port')
  return String(address.port)
}

async function verifyProjectFeatures(page: Page) {
  const skill = page.locator('.extension-row').filter({ hasText: 'orbit-guide' })
  await page.locator('summary').getByText('新增 Skill', { exact: true }).click()
  await page.getByPlaceholder('Skill 名称').fill('orbit-guide')
  await page.getByPlaceholder('说明', { exact: true }).fill('Orbit workspace guide')
  await page.getByPlaceholder('Skill 指令').fill('Read the project guide first.')
  await page.getByRole('button', { name: '安装 Skill' }).click()
  await skill.getByRole('button', { name: '停用', exact: true }).click()
  await expect(skill.getByRole('button', { name: '启用', exact: true })).toBeVisible()

  const server = page.locator('.extension-row').filter({ hasText: 'orbit_fixture' })
  await page.getByRole('tab', { name: 'MCP Servers' }).click()
  await page.locator('summary').getByText('新增 MCP Server', { exact: true }).click()
  await page.getByPlaceholder('Server 名称').fill('orbit_fixture')
  await page.getByPlaceholder('命令', { exact: true }).fill('python')
  await page.getByRole('button', { name: '添加 MCP' }).click()
  await server.getByRole('button', { name: '停用', exact: true }).click()
  await expect(server.getByRole('button', { name: '启用', exact: true })).toBeVisible()

  await page.getByRole('button', { name: '项目知识', exact: true }).click()
  await page.getByText('提交 Wiki 候选', { exact: true }).click()
  await page.getByPlaceholder('标题', { exact: true }).fill('Orbit documentation')
  await page.getByPlaceholder('摘要', { exact: true }).first().fill('Orbit release notes')
  await page.getByPlaceholder('项目事实或经验').fill('The Orbit workspace publishes release notes.')
  await page.getByPlaceholder('来源路径或 Run ID').fill('Release notes author')
  await page.getByPlaceholder('适用范围，例如 backend API').fill('Orbit workspace')
  await page.getByRole('button', { name: '提交候选', exact: true }).click()

  await reviewKnowledge(page, 'Orbit documentation')
  await page.getByRole('button', { name: '长期记忆', exact: true }).click()
  await page.locator('summary').getByText('提交记忆候选', { exact: true }).click()
  await page.getByPlaceholder('标题', { exact: true }).fill('Orbit preference')
  await page.getByPlaceholder('摘要', { exact: true }).last().fill('Keep release notes concise')
  await page.getByPlaceholder('长期事实或偏好').fill('The project uses short release notes.')
  await page.getByPlaceholder('来源，例如用户明确说明').fill('Orbit maintainers')
  await page.getByRole('button', { name: '提交记忆候选', exact: true }).click()

  await reviewKnowledge(page, 'Orbit preference')
  await page.getByRole('searchbox', { name: '搜索知识' }).fill('Orbit preference')
  await expect(page.getByText('Orbit preference · active · v1', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '自动化', exact: true }).click()
  await page.getByRole('button', { name: '新建', exact: true }).click()
  const form = page.getByRole('dialog', { name: '新建自动化' })
  await form.getByLabel('标题').fill('Orbit schedule')
  await form.getByLabel('任务').fill('Read the Orbit release guide')
  await form.getByLabel('类型').selectOption('interval')
  await form.getByLabel('间隔秒数').fill('1')
  await form.getByRole('button', { name: '创建', exact: true }).click()
  const automation = page.locator('article').filter({ has: page.getByRole('heading', { name: 'Orbit schedule' }) })
  await expect(automation.locator('.automation-run').first()).toBeVisible()
  await automation.getByRole('button', { name: '暂停', exact: true }).click()
  await expect(automation.getByRole('button', { name: '恢复', exact: true })).toBeVisible()
  await expect(automation.getByRole('heading', { name: '执行历史' })).toBeVisible()
}

async function reviewKnowledge(page: Page, title: string) {
  const review = page.locator('details.knowledge-review').filter({ hasText: `${title} · candidate` })
  await review.locator('summary').click()
  for (const check of await review.getByRole('checkbox').all()) await check.check()
  await review.getByRole('button', { name: '确认审核并启用' }).click()
  await expect(page.getByText(`${title} · active · v1`, { exact: true })).toBeVisible()
}

test('agent execution, project features, and reconnect in Electron', async () => {
  const root = mkdtempSync(path.join(os.tmpdir(), 'noverin-electron-'))
  const workspace = path.join(root, 'work')
  const project = path.join(root, 'project')
  const alternate = path.join(root, 'alternate')
  mkdirSync(workspace)
  mkdirSync(project)
  mkdirSync(alternate)
  writeFileSync(path.join(project, 'verification.txt'), marker)
  const fixture = live ? undefined : await fixtureProvider()
  let desktop: ElectronApplication | undefined
  let host: ChildProcess | undefined
  let hostExit: Promise<unknown> | undefined
  let proxy: Awaited<ReturnType<typeof httpsProxy>> | undefined
  let container: string | undefined
  try {
    const pythonOverride = process.env.NOVERIN_E2E_PYTHON || process.env.NOVERIN_PYTHON
    const port = remote ? await availablePort() : ''
    const env = {
        ...process.env,
        NOVERIN_HOST_TOKEN: 'e2e-only-host-token-at-least-32-bytes',
        NOVERIN_PYTHON: pythonOverride, NOVERIN_LOCAL_PORT: port,
        NOVERIN_DATA_DIR: path.join(root, 'data'), NOVERIN_WORKSPACE_DIR: workspace,
        NOVERIN_USER_SKILLS_DIR: path.join(root, 'skills'), NOVERIN_COMPUTER_ENABLED: String(checkComputer),
        ...(fixture ? {
          NOVERIN_PROVIDER: 'openai', NOVERIN_API_KEY: 'fixture-only', NOVERIN_MODEL: 'fixture',
          NOVERIN_BASE_URL: fixture.url,
          NO_PROXY: [process.env.NO_PROXY, '127.0.0.1,localhost'].filter(Boolean).join(','),
          no_proxy: [process.env.no_proxy, '127.0.0.1,localhost'].filter(Boolean).join(','),
        } : {}),
    }
    let remoteUrl = ''
    if (remote) {
      const upstream = `http://127.0.0.1:${port}`
      proxy = encrypted ? await httpsProxy(root, Number(port)) : undefined
      remoteUrl = proxy?.loginUrl || upstream
      const origin = proxy?.origin || upstream
      if (dockerImage) {
        if (!fixture) throw new Error('Docker E2E uses the isolated provider fixture')
        chmodSync(root, 0o755)
        for (const directory of [workspace, project, alternate]) chmodSync(directory, 0o777)
        chmodSync(path.join(project, 'verification.txt'), 0o666)
        container = path.basename(root).toLowerCase()
        host = spawn('docker', [
          'run', '--rm', '-i', '--name', container, '-p', `127.0.0.1:${port}:8765`,
          '--mount', `type=bind,src=${root},dst=/verify`, '-e', 'NOVERIN_WORKSPACE_DIR=/verify/work',
          '-e', 'NOVERIN_PARENT_PIPE=1', '-e', `NOVERIN_ALLOWED_ORIGINS=${origin}`,
          '-e', `NOVERIN_HOST_TOKEN=${env.NOVERIN_HOST_TOKEN}`,
          '-e', 'NOVERIN_PROVIDER=openai', '-e', 'NOVERIN_MODEL=fixture', '-e', 'NOVERIN_API_KEY=fixture-only',
          '-e', `NOVERIN_BASE_URL=${fixture.url.replace('127.0.0.1', 'host.docker.internal')}`,
          '-e', 'NO_PROXY=host.docker.internal,localhost,127.0.0.1', dockerImage,
        ], { stdio: ['pipe', 'inherit', 'inherit'] })
      } else {
        const backend = path.resolve(applicationDir, '../backend')
        const python = pythonHostCommand(pythonOverride)
        host = spawn(python.command, [...python.args, '-m', 'noverin.server', '--port', port], {
          cwd: backend, stdio: ['pipe', 'inherit', 'inherit'],
          env: {
            ...env, ...python.env, PYTHONPATH: path.join(backend, 'src'), NOVERIN_PARENT_PIPE: '1',
            NOVERIN_WEB_DIR: path.join(applicationDir, '.build', 'dist'), NOVERIN_ALLOWED_ORIGINS: origin,
          },
        })
      }
      hostExit = new Promise(resolve => {
        host!.once('exit', resolve)
        host!.once('error', resolve)
      })
      const running = host
      await expect.poll(async () => {
        if (running.exitCode !== null) return `exited (${running.exitCode})`
        try { return (await fetch(`${upstream}/health`, { signal: AbortSignal.timeout(500) })).status }
        catch { return 'starting' }
      }).toBe(200)
      if (proxy) {
        const denied = await new Promise<number | undefined>((resolve, reject) => {
          https.get(`${proxy!.origin}/`, { ca: proxy!.cert }, response => {
            response.resume()
            resolve(response.statusCode)
          }).on('error', reject)
        })
        expect(denied).toBe(401)
      }
    }
    desktop = await electron.launch({
      executablePath: packagedExecutable,
      args: [...(packagedExecutable ? [] : [applicationDir]), `--user-data-dir=${path.join(root, 'profile')}`,
        ...(proxy ? [`--ignore-certificate-errors-spki-list=${proxy.pin}`] : [])],
      cwd: applicationDir,
      env: { ...env, NOVERIN_REMOTE_URL: remoteUrl },
    })
    desktop.process().stderr?.on('data', data => process.stderr.write(data))
    const page = await desktop.firstWindow()
    // Hidden Electron windows are not interactable on the Windows CI desktop.
    if (process.platform !== 'win32')
      await desktop.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().forEach(window => window.hide()))
    page.on('pageerror', error => process.stderr.write(error.stack || String(error)))
    await expect(page.getByText('Host 在线', { exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: '默认项目', exact: true }).first()).toBeVisible()
    await expect(page.getByRole('heading', { name: '开始一项任务' })).toBeVisible()
    if (process.platform !== 'win32') await page.screenshot({ path: test.info().outputPath('welcome.png') })
    if (!live) {
      await page.getByRole('textbox', { name: '消息内容' }).fill('basic default')
      await page.getByRole('button', { name: '发送消息' }).click()
      await expect(page.locator('.thread-message.assistant:not(.live-message)').getByText('Default project is ready.')).toBeVisible()
    }
    await page.getByRole('button', { name: '新建项目' }).click()
    await page.getByLabel('名称', { exact: true }).fill('Orbit Test')
    const hostProject = dockerImage ? '/verify/project' : project
    if (remote) {
      // The workspace belongs to the remote Host, not the local Electron machine.
      await page.getByLabel('工作区', { exact: true }).fill(hostProject)
    } else {
      // Mock only the native picker. The renderer-to-main IPC path remains real.
      await desktop.evaluate(({ dialog }, selectedPath) => {
        dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [selectedPath] })
      }, hostProject)
      await page.getByRole('button', { name: '选择文件夹' }).click()
    }
    await expect(page.getByLabel('工作区', { exact: true })).toHaveValue(hostProject)
    await page.getByRole('dialog').getByRole('button', { name: '保存' }).click()
    await expect(page.getByRole('heading', { name: 'Orbit Test' })).toBeVisible()

    const input = page.getByRole('textbox', { name: '消息内容' })
    const savedReply = page.locator('.thread-message.assistant:not(.live-message) .message-body > p')
      .filter({ hasText: new RegExp(`^${marker}$`) })
    await input.fill(prompt)
    await page.getByRole('button', { name: '发送消息' }).click()
    await expect(savedReply).toBeVisible({ timeout: 50_000 })
    const projects = page.getByRole('region', { name: '项目', exact: true })
    await projects.getByRole('button', { name: '新建项目', exact: true }).click()
    await page.getByLabel('名称', { exact: true }).fill('Second workspace')
    if (remote) await page.getByLabel('工作区', { exact: true }).fill(dockerImage ? '/verify/alternate' : alternate)
    else {
      await desktop.evaluate(({ dialog }, selectedPath) => {
        dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [selectedPath] })
      }, alternate)
      await page.getByRole('button', { name: '选择文件夹' }).click()
    }
    await page.getByRole('dialog').getByRole('button', { name: '保存' }).click()
    await expect(page.getByRole('heading', { name: 'Second workspace', exact: true })).toBeVisible()
    await projects.getByRole('button', { name: '编辑 Second workspace', exact: true }).click()
    await page.getByRole('dialog').getByLabel('名称', { exact: true }).fill('Orbit Other')
    await page.getByRole('dialog').getByRole('button', { name: '保存' }).click()
    await expect(page.getByRole('heading', { name: 'Orbit Other', exact: true })).toBeVisible()
    await expect(page.locator('.thread-message.assistant')).toHaveCount(0)
    await projects.getByRole('button', { name: 'Orbit Test', exact: true }).click()
    await projects.getByRole('button', { name: /^Read verification\.txt with the read tool/ }).click()
    await expect(savedReply).toBeVisible()
    if (await page.getByRole('button', { name: '运行与交付物' }).getAttribute('aria-expanded') === 'false')
      await page.getByRole('button', { name: '运行与交付物' }).click()
    await page.getByRole('tab', { name: 'Trace' }).click()
    await expect(page.getByRole('tabpanel').getByText(/^tool_result · #/)).toBeVisible()
    await page.getByRole('button', { name: '打开完整 Trace' }).click()
    await expect(page.getByRole('heading', { name: '运行记录' })).toBeVisible()
    await page.getByRole('tab', { name: '证据', exact: true }).click()
    await expect(page.locator('.run-detail').getByText('read', { exact: false }).first()).toBeVisible()

    await page.getByRole('button', { name: '设置', exact: true }).click()
    await page.getByLabel('最大步数').fill('8')
    await page.getByRole('button', { name: '保存运行配置' }).click()
    await expect(page.getByText('已保存', { exact: true })).toBeVisible()
    await page.getByLabel('主题', { exact: true }).selectOption('dark')
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
    if (!live) {
      await page.getByRole('button', { name: 'Skills 与 MCP', exact: true }).click()
      await verifyProjectFeatures(page)
    }
    if (checkComputer) {
      await page.getByRole('button', { name: '设置', exact: true }).click()
      await page.getByRole('button', { name: '电脑与系统权限' }).click()
      await expect(page.getByText('agent-desktop', { exact: true })).toBeVisible()
    }
    await page.getByRole('button', { name: '返回对话' }).click()

    if (!live) {
      await input.fill('write fixture to the workspace')
      await page.getByRole('button', { name: '发送消息' }).click()
      await page.locator('.inline-approval').getByRole('button', { name: '允许', exact: true }).click()
      await expect(page.getByRole('button', { name: '发送消息' })).toBeVisible()
      if (await page.getByRole('button', { name: '运行与交付物' }).getAttribute('aria-expanded') === 'false')
        await page.getByRole('button', { name: '运行与交付物' }).click()
      await page.getByRole('tab', { name: '变更', exact: true }).click()
      await page.getByRole('tabpanel').getByText('verification.txt', { exact: true }).click()
      await expect(page.getByLabel('verification.txt 的变更')).toContainText('+NOVERIN-EDIT-732')
      if (process.platform !== 'win32') await page.screenshot({ path: process.env.NOVERIN_SCREENSHOT || test.info().outputPath('workbench-dark.png') })

      await input.fill('write fixture and decline approval')
      await page.getByRole('button', { name: '发送消息' }).click()
      await page.locator('.approval-tray').getByRole('button', { name: '拒绝', exact: true }).click()
      await expect(page.locator('.approval-tray')).toHaveCount(0)
      await expect(page.getByRole('button', { name: '中断运行' })).toHaveCount(0)

      await input.fill('edit fixture in the workspace')
      await page.getByRole('button', { name: '发送消息' }).click()
      const editApproval = page.locator('.approval-tray').getByRole('article')
      await expect(editApproval.getByText('局部修改文件：verification.txt')).toBeVisible()
      await expect(editApproval.getByText('精确替换', { exact: true })).toBeVisible()
      await editApproval.getByRole('button', { name: '允许', exact: true }).click()
      // A new Run may collapse the side panel while the edit approval resolves.
      const runPanel = page.getByRole('button', { name: '运行与交付物' })
      await expect(runPanel).toBeVisible()
      if (await runPanel.getAttribute('aria-expanded') === 'false') await runPanel.click()
      // Wait for run.list to contain this edit Run; index 0 may still be the
      // previous Run while React Query's periodic refresh is pending.
      const runPicker = page.locator('.run-picker select')
      await expect(runPicker).toBeVisible()
      const editOption = runPicker.locator('option').filter({ hasText: 'edit fixture in the workspace' })
      await expect(editOption).toHaveCount(1, { timeout: 45_000 })
      const editRunId = await editOption.getAttribute('value')
      if (!editRunId) throw new Error('Could not identify the edit Run')
      await runPicker.selectOption(editRunId)
      const changesTab = page.getByRole('tab', { name: '变更', exact: true })
      await expect(changesTab).toBeVisible({ timeout: 45_000 })
      await changesTab.click()
      await page.getByRole('tabpanel').getByText('verification.txt', { exact: true }).click()
      await expect(page.getByLabel('verification.txt 的变更')).toContainText('+NOVERIN-PATCH-732')
      await expect(projects.getByRole('button', { name: /^Read verification\.txt with the read tool/ })).toHaveCount(1)

      // Capture the renderer's real WebSocket so the test can close it without reloading.
      await page.addInitScript(() => {
        const NativeSocket = window.WebSocket
        window.WebSocket = class extends NativeSocket {
          constructor(url: string | URL, protocols?: string | string[]) {
            super(url, protocols)
            Object.assign(window, { e2eSocket: this })
          }
        }
      })
      await page.reload()
      await expect(page.getByText('Host 在线', { exact: true })).toBeVisible()
      await expect(savedReply).toBeVisible()
      await input.fill('slow response for reconnect')
      await page.getByRole('button', { name: '发送消息' }).click()
      await expect(page.locator('.live-message').getByText('Streaming from provider')).toBeVisible()
      await projects.getByRole('button', { name: 'Orbit Other', exact: true }).click()
      await expect(page.getByRole('heading', { name: 'Orbit Other', exact: true })).toBeVisible()
      await page.evaluate(() => (window as unknown as { e2eSocket: WebSocket }).e2eSocket.close())
      await expect(page.getByText('Host 在线', { exact: true })).toBeVisible()
      await projects.getByRole('button', { name: 'Orbit Test', exact: true }).click()
      await projects.getByRole('button', { name: /^Read verification\.txt with the read tool/ }).click()
      await expect(page.locator('.thread-message.assistant').getByText('Streaming from provider after reconnect.')).toHaveCount(1)
      await page.reload()
      await expect(savedReply).toBeVisible()
      await expect(page.locator('.thread-message.assistant').getByText('Streaming from provider after reconnect.')).toHaveCount(1)

      await input.fill('slow response for cancellation')
      await page.getByRole('button', { name: '发送消息' }).click()
      await expect(page.locator('.live-message').getByText('Streaming from provider')).toBeVisible()
      await page.getByRole('button', { name: '中断运行' }).click()
      await page.getByRole('alertdialog').getByRole('button', { name: '中断并保存' }).click()
      await expect(page.getByRole('button', { name: '中断运行' })).not.toBeVisible()
      await expect(page.getByRole('button', { name: '发送消息' })).toBeVisible()
      // Reopen the inspector after navigation/reconnect, then select the Run tab.
      const inspectorButton = page.getByRole('button', { name: '运行与交付物' })
      if (await inspectorButton.getAttribute('aria-expanded') === 'false') await inspectorButton.click()
      await page.getByRole('tab', { name: '概览', exact: true }).click()
      await expect(page.getByRole('tabpanel').getByText('已中断', { exact: true })).toBeVisible()
      await page.getByRole('tabpanel').getByRole('button', { name: '从检查点恢复' }).click()
      await expect(page.locator('.thread-message.assistant').getByText('Streaming from provider after reconnect.')).toHaveCount(2)
      await expect(page.locator('.thread-message.user').getByText('slow response for cancellation')).toHaveCount(1)

      await page.getByRole('combobox', { name: '运行模式' }).selectOption('plan')
      await input.fill('plan fixture for Task Spec')
      await page.getByRole('button', { name: '发送消息' }).click()
      await page.getByRole('button', { name: '接受计划', exact: true }).click()
      await expect(page.getByRole('button', { name: '接受计划', exact: true })).toHaveCount(0)
      await page.getByRole('tab', { name: 'Task Spec', exact: true }).click()
      const spec = page.getByRole('tabpanel')
      await expect(spec.getByText('绑定版本 v1', { exact: false })).toBeVisible()
      await spec.locator('summary').getByText(/Spec v1/).click()
      await expect(spec.locator('details.knowledge-review')).toHaveAttribute('open', '')
      await spec.getByRole('textbox', { name: '目标', exact: true }).fill('Use the revised goal on the next run.')
      await spec.getByRole('button', { name: '保存新 Spec 版本' }).click()
      await expect(spec.getByText('绑定版本 v1 · 当前版本 v2', { exact: true })).toBeVisible()
      await page.getByRole('button', { name: '折叠侧栏' }).click()
      await expect(page.getByRole('button', { name: '展开侧栏' })).toBeVisible()
      await page.getByRole('button', { name: '展开侧栏' }).click()
      await expect(projects).toBeVisible()
    }
    if (proxy) expect(proxy.upgrades()).toBeGreaterThan(0)
  } finally {
    await desktop?.close()
    proxy?.close()
    host?.stdin?.end()
    if (host && hostExit) {
      await Promise.race([hostExit, delay(7000)])
      if (host.exitCode === null && host.signalCode === null) host.kill()
    }
    if (container) spawnSync('docker', ['stop', '--time', '5', container], { stdio: 'ignore' })
    fixture?.server.closeAllConnections()
    fixture?.server.close()
    rmSync(root, { recursive: true, force: true })
  }
})
