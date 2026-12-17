import { spawn, type ChildProcess } from 'node:child_process'
import { randomBytes, randomUUID } from 'node:crypto'
import { existsSync } from 'node:fs'
import { createServer } from 'node:net'
import path from 'node:path'
import { homedir } from 'node:os'
import { setTimeout as delay } from 'node:timers/promises'

export function pythonHostCommand(override = process.env.NOVERIN_PYTHON) {
  const locale = process.env.LC_ALL || process.env.LC_CTYPE || process.env.LANG || ''
  const env = process.platform === 'darwin' && !/^[a-z]{2,3}_[a-z]{2}\.UTF-?8$/i.test(locale)
    ? { LC_ALL: 'en_US.UTF-8' }
    : {}
  if (override) return { command: override, args: ['-X', 'utf8'], env }
  return {
    command: process.env.CONDA_EXE || 'conda',
    args: ['run', '--no-capture-output', '--name', process.env.NOVERIN_CONDA_ENV || 'noverin', 'python', '-X', 'utf8'],
    env,
  }
}

export class LocalHost {
  url = ''
  token = ''
  private child?: ChildProcess
  private loading?: Promise<void>
  private failures = 0
  private stopped = false

  constructor(private readonly backend: string, private readonly web: string, private readonly data: string,
    private readonly developmentUrl?: string) {
  }

  start(): Promise<void> {
    return this.loading ??= this.boot()
  }

  private async boot() {
    if (this.stopped) throw new Error('Host is shutting down')
    if (!this.url) {
      const configured = process.env.NOVERIN_LOCAL_PORT
      const port = configured ? Number(configured) : await this.availablePort()
      if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Invalid NOVERIN_LOCAL_PORT')
      this.url = `http://127.0.0.1:${port}`
    }
    const instance = randomUUID()
    const token = randomBytes(32).toString('hex')
    const source = path.join(this.backend, 'src')
    const port = new URL(this.url).port
    const python = pythonHostCommand()
    let startupError: Error | undefined
    let wasReady = false
    const child = spawn(python.command, [...python.args, '-m', 'noverin.server', '--host', '127.0.0.1', '--port', port], {
      cwd: existsSync(this.backend) ? this.backend : process.cwd(),
      stdio: ['pipe', 'inherit', 'inherit'], windowsHide: true,
      env: {
        ...process.env,
        ...python.env,
        PYTHONPATH: existsSync(source) ? source : process.env.PYTHONPATH,
        NOVERIN_HOST_INSTANCE: instance, NOVERIN_PARENT_PIPE: '1',
        NOVERIN_HOST_TOKEN: token,
        NOVERIN_ALLOWED_HOSTS: '127.0.0.1',
        NOVERIN_DATA_DIR: process.env.NOVERIN_DATA_DIR || this.data,
        NOVERIN_WEB_DIR: this.web,
        // Finder-launched packaged apps may not inherit Homebrew/npm's PATH.
        PATH: [process.env.PATH, '/opt/homebrew/bin', '/usr/local/bin',
          path.join(homedir(), '.local', 'bin'),
          process.env.APPDATA && path.join(process.env.APPDATA, 'npm')].filter(Boolean).join(path.delimiter),
        NOVERIN_COMPUTER_ENABLED: process.env.NOVERIN_COMPUTER_ENABLED || 'true',
        NOVERIN_ALLOWED_ORIGINS: [this.url, this.developmentUrl && new URL(this.developmentUrl).origin,
          process.env.NOVERIN_ALLOWED_ORIGINS].filter(Boolean).join(','),
      },
    })
    this.child = child
    child.once('error', error => { startupError = error })
    child.once('exit', (code, signal) => {
      if (this.child === child) {
        this.child = undefined
        this.token = ''
      }
      startupError = new Error(`Noverin Host exited (${code ?? signal})`)
      if (wasReady && !this.stopped && this.failures < 3) {
        this.failures += 1
        void delay(this.failures * 1000).then(() => {
          if (!this.stopped) this.loading = this.boot().catch(error => { console.error(error) })
        })
      }
    })
    for (let attempt = 0; attempt < 120 && !this.stopped; attempt += 1) {
      if (startupError) throw startupError
      try {
        const response = await fetch(`${this.url}/health`, { signal: AbortSignal.timeout(500) })
        const state = await response.json()
        if (response.ok && state.instance_id === instance && state.protocol_version === 1) {
          if (startupError || this.child !== child) throw startupError || new Error('Local Noverin Host exited')
          this.token = token
          wasReady = true
          return
        }
      } catch {
        // Retry while the owned Host is loading its database.
      }
      await delay(250)
    }
    this.stop()
    throw new Error('Local Noverin Host did not become ready')
  }

  private availablePort(): Promise<number> {
    return new Promise((resolve, reject) => {
      const reservation = createServer()
      reservation.once('error', reject)
      reservation.listen(0, '127.0.0.1', () => {
        const address = reservation.address()
        reservation.close(error => {
          if (error) reject(error)
          else if (!address || typeof address === 'string') reject(new Error('Host port unavailable'))
          else resolve(address.port)
        })
      })
    })
  }

  stop(): void {
    this.stopped = true
    this.token = ''
    this.child?.stdin?.end()
  }
}
