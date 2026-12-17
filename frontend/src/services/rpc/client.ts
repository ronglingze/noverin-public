import { terminalEvents } from '../events/eventInvalidation'
import { rpcUrl } from './apiConfig'
import type { RpcMethods, RpcNotifications, RpcRequest, RunEvent } from './contract'
import { EventCursor } from './replay'

type Notifications = RpcNotifications & { 'agent.event': { replayed?: boolean } }
type NotificationHandler = (params: unknown) => void
type ConnectionStatus = 'connecting' | 'connected' | 'offline'
type Pending = { resolve(value: any): void; reject(reason: Error): void; timer: number }
type ParametersFor<T> = {} extends T ? [params?: T] : [params: T]

export class RpcError extends Error {
  constructor(public code: number, message: string, public data?: unknown) { super(message) }
}

export class DisconnectedError extends Error {}

class RpcClient {
  private socket: WebSocket | null = null
  private sequence = 0
  private pending = new Map<number, Pending>()
  private handlers = new Map<string, Set<NotificationHandler>>()
  private reconnect?: number
  private cursors = new Map<string, EventCursor>()
  private replays = new Map<string, WebSocket>()
  private activeRuns = new Set<string>()
  status: ConnectionStatus = 'offline'
  onStatus?: (status: ConnectionStatus) => void

  connect(): void {
    if (this.socket && this.socket.readyState !== WebSocket.CLOSED) return
    window.clearTimeout(this.reconnect)
    this.status = 'connecting'
    this.onStatus?.(this.status)
    const socket = new WebSocket(rpcUrl())
    this.socket = socket
    socket.onopen = () => {
      this.status = 'connected'
      this.onStatus?.(this.status)
      for (const runId of this.activeRuns) this.trackRun(runId)
    }
    socket.onmessage = event => {
      if (socket !== this.socket) return
      let message: any
      try { message = JSON.parse(event.data) } catch { return }
      if (message?.jsonrpc !== '2.0') return
      if (message.id != null) {
        const item = this.pending.get(message.id)
        if (!item) return
        this.pending.delete(message.id)
        window.clearTimeout(item.timer)
        if (message.error) item.reject(new RpcError(message.error.code, message.error.message, message.error.data))
        else item.resolve(message.result)
        return
      }
      const params = message.params
      if (message.method === 'agent.event' && Number.isInteger(params?.sequence)) {
        if (params.version !== 1) return
        const cursor = this.merge(params)
        if (cursor.hasGap) this.trackRun(params.run_id)
        return
      }
      if (message.method === 'run.status' && params.status === 'running') this.trackRun(params.run_id)
      this.publish(message.method, params)
    }
    socket.onclose = () => {
      if (socket !== this.socket) return
      this.status = 'offline'
      this.onStatus?.(this.status)
      for (const item of this.pending.values()) {
        window.clearTimeout(item.timer)
        item.reject(new DisconnectedError('Host 连接已断开'))
      }
      this.pending.clear()
      if (this.reconnect) window.clearTimeout(this.reconnect)
      this.reconnect = window.setTimeout(() => this.connect(), 1200)
    }
  }

  private publish(method: string, params: unknown) {
    this.handlers.get(method)?.forEach(handler => handler(params))
  }

  private merge(event: RunEvent, replayed = false): EventCursor {
    let cursor = this.cursors.get(event.run_id)
    if (!cursor) {
      cursor = new EventCursor()
      this.cursors.set(event.run_id, cursor)
    }
    for (const item of cursor.push(event)) {
      if (terminalEvents.has(item.type)) {
        cursor.terminal = true
        this.activeRuns.delete(item.run_id)
      }
      this.publish('agent.event', replayed ? { ...item, replayed: true } : item)
    }
    if (this.cursors.size > 256) {
      for (const runId of this.cursors.keys()) {
        if (runId !== event.run_id && !this.activeRuns.has(runId)) {
          this.cursors.delete(runId)
          break
        }
      }
    }
    return cursor
  }

  trackRun(runId: string): void {
    if (!this.cursors.get(runId)?.terminal) this.activeRuns.add(runId)
    const socket = this.socket
    if (!socket || socket.readyState !== WebSocket.OPEN || this.replays.get(runId) === socket) return
    const cursor = this.cursors.get(runId)
    if (cursor?.terminal && !cursor.hasGap) return
    this.replays.set(runId, socket)
    void this.replay(runId, socket).catch(error => {
      if (!(error instanceof DisconnectedError)) console.warn('Run replay failed', error)
    }).finally(() => {
      if (this.replays.get(runId) === socket) this.replays.delete(runId)
    })
  }

  private async replay(runId: string, socket: WebSocket): Promise<void> {
    let more: boolean
    do {
      const replay = await this.invoke('run.events', {
        run_id: runId, after_sequence: this.cursors.get(runId)?.sequence ?? 0,
      })
      if (socket !== this.socket || socket.readyState !== WebSocket.OPEN) return
      for (const event of replay.events) this.merge(event, true)
      more = replay.has_more
    } while (more)
  }

  invoke<M extends keyof RpcMethods>(
    method: M, ...args: ParametersFor<RpcMethods[M]['params']>
  ): Promise<RpcMethods[M]['result']> {
    return this.call(method, { ...args[0] })
  }

  private async call<T>(method: string, params: Record<string, unknown> = {}): Promise<T> {
    this.connect()
    if (this.socket?.readyState !== WebSocket.OPEN) {
      await new Promise<void>((resolve, reject) => {
        const started = Date.now()
        const timer = window.setInterval(() => {
          if (this.socket?.readyState === WebSocket.OPEN) { window.clearInterval(timer); resolve() }
          else if (Date.now() - started > 6000) {
            window.clearInterval(timer)
            reject(new DisconnectedError('无法连接 Noverin Host'))
          }
        }, 80)
      })
    }
    const id = ++this.sequence
    const socket = this.socket
    if (!socket || socket.readyState !== WebSocket.OPEN) throw new DisconnectedError('Host 连接已断开')
    const request: RpcRequest = { jsonrpc: '2.0', id, method, params }
    return new Promise<T>((resolve, reject) => {
      const timeout = ['conversation.send', 'run.recover'].includes(method) ? 24 * 60 * 60_000 : 30_000
      const timer = window.setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`${method} 请求超时`))
      }, timeout)
      this.pending.set(id, { resolve, reject, timer })
      try {
        socket.send(JSON.stringify(request))
      } catch (error) {
        window.clearTimeout(timer)
        this.pending.delete(id)
        reject(error)
      }
    })
  }

  on<M extends keyof Notifications>(method: M, handler: (params: Notifications[M]) => void) {
    if (!this.handlers.has(method)) this.handlers.set(method, new Set())
    const receive: NotificationHandler = params => handler(params as Notifications[M])
    this.handlers.get(method)!.add(receive)
    return () => { this.handlers.get(method)?.delete(receive) }
  }
}

export const rpc = new RpcClient()
