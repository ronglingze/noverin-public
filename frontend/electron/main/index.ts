import { app, BrowserWindow, dialog, Notification, ipcMain, session, shell, type IpcMainInvokeEvent } from 'electron'
import { writeFile } from 'node:fs/promises'
import path from 'node:path'
import { LocalHost } from './host'

app.setName('Noverin')
app.setAppUserModelId('com.noverin.desktop')
const appIcon = app.isPackaged
  ? path.join(process.resourcesPath, 'dist', 'noverin.png')
  : path.join(app.getAppPath(), 'public', 'noverin.png')
let mainWindow: BrowserWindow | null = null
let host: LocalHost | undefined
let surface: URL
let remote = false

function externalUrl(value: unknown): URL | null {
  if (typeof value !== 'string') return null
  try {
    const url = new URL(value)
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url : null
  } catch {
    return null
  }
}

function trusted(event: IpcMainInvokeEvent): boolean {
  return event.senderFrame === event.sender.mainFrame
    && event.sender === mainWindow?.webContents
    && externalUrl(event.senderFrame?.url)?.origin === surface.origin
}

function createSurface(): BrowserWindow {
  const win = new BrowserWindow({
    width: 1440, height: 900, minWidth: 680, minHeight: 520,
    title: 'Noverin',
    icon: appIcon,
    backgroundColor: '#f8f8f6',
    webPreferences: {
      preload: path.join(__dirname, '../preload/index.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true,
      additionalArguments: remote ? ['--noverin-remote-host'] : [],
    },
  })
  const url = new URL(surface)
  win.webContents.on('will-navigate', (event, target) => {
    if (externalUrl(target)?.origin !== surface.origin) event.preventDefault()
  })
  win.webContents.on('will-redirect', (event, target) => {
    if (externalUrl(target)?.origin !== surface.origin) event.preventDefault()
  })
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  void win.loadURL(url.href).catch(error => {
    if (!win.isDestroyed()) dialog.showErrorBox('Noverin', String(error))
  })
  return win
}

function createMain() {
  mainWindow = createSurface()
  mainWindow.on('closed', () => { mainWindow = null })
}

if (!app.requestSingleInstanceLock()) app.quit()
else {
  app.on('second-instance', () => { mainWindow?.show(); mainWindow?.focus() })
  void app.whenReady().then(async () => {
    app.dock?.setIcon(appIcon)
    const backend = process.env.NOVERIN_BACKEND_DIR || path.resolve(app.getAppPath(), '../backend')
    const remoteUrl = process.env.NOVERIN_REMOTE_URL
    const devArg = process.argv.find(arg => arg.startsWith('--noverin-dev-server='))
    const devUrl = !app.isPackaged ? process.env.VITE_DEV_SERVER_URL || devArg?.split('=', 2)[1] : undefined
    if (remoteUrl) {
      const url = externalUrl(remoteUrl)
      if (!url || (url.protocol !== 'https:' && !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)))
        throw new Error('NOVERIN_REMOTE_URL requires HTTPS or a loopback tunnel')
      surface = url
      remote = true
    } else {
      const web = app.isPackaged
        ? path.join(process.resourcesPath, 'dist')
        : path.join(app.getAppPath(), '.build', 'dist')
      host = new LocalHost(backend, web, path.join(app.getPath('userData'), 'host'), devUrl)
      await host.start()
      if (process.env.NOVERIN_READY_FILE) await writeFile(process.env.NOVERIN_READY_FILE, `${host.url}\n`, 'utf8')
      surface = new URL(devUrl || host.url)
      if (devUrl) {
        const rpc = new URL("/rpc", host.url)
        rpc.protocol = "ws:"
        surface.searchParams.set("rpc", rpc.href)
      }
    }
    session.defaultSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false))
    const remoteToken = remote ? process.env.NOVERIN_HOST_TOKEN : undefined
    const hostOrigin = host ? new URL(host.url).origin : surface.origin
    if (host || remoteToken) session.defaultSession.webRequest.onBeforeSendHeaders((details, callback) => {
      const token = host?.token || remoteToken
      const url = new URL(details.url)
      const origin = url.origin.replace(/^ws/, 'http')
      if (token && details.webContentsId === mainWindow?.webContents.id && origin === hostOrigin
          && /^(\/|\/rpc|\/artifacts\/[^/]+\/content|\/computer\/screenshots\/[^/]+\.png)$/.test(url.pathname)) {
        details.requestHeaders['X-Noverin-Token'] = token
      }
      callback({ requestHeaders: details.requestHeaders })
    })
    ipcMain.handle('open-external', (event, value: unknown) => {
      const url = externalUrl(value)
      if (trusted(event) && url) return shell.openExternal(url.href)
    })
    ipcMain.handle('select-workspace-folder', async event => {
      if (!trusted(event) || event.sender !== mainWindow?.webContents || !mainWindow) return null
      if (remote) throw new Error('当前连接远程 Host，请输入远程服务器上的工作区绝对路径')
      const selection = await dialog.showOpenDialog(mainWindow, {
        title: '选择项目工作区',
        buttonLabel: '选择此文件夹',
        properties: ['openDirectory'],
      })
      return selection.canceled ? null : selection.filePaths[0] ?? null
    })
    ipcMain.handle('notify', (event, title: unknown, body: unknown) => {
      if (!remote && !mainWindow?.isFocused() && trusted(event) && typeof title === 'string' && typeof body === 'string') {
        const notification = new Notification({ title: title.slice(0, 100), body: body.slice(0, 500) })
        notification.on('click', () => mainWindow?.show())
        notification.show()
      }
    })
    createMain()
    app.on('activate', () => { if (!mainWindow) createMain() })
  }).catch(error => {
    dialog.showErrorBox('Noverin Host', error instanceof Error ? error.message : String(error))
    app.quit()
  })
}

app.on('before-quit', () => host?.stop())
app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit() })
