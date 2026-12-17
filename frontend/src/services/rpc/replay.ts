import type { RunEvent } from './contract'

export class EventCursor {
  sequence = 0
  terminal = false
  private waiting = new Map<number, RunEvent>()

  push(event: RunEvent): RunEvent[] {
    if (event.sequence <= this.sequence) return []
    this.waiting.set(event.sequence, event)
    const ready: RunEvent[] = []
    for (let next = this.waiting.get(this.sequence + 1); next; next = this.waiting.get(this.sequence + 1)) {
      this.sequence = next.sequence
      this.waiting.delete(next.sequence)
      ready.push(next)
    }
    return ready
  }

  get hasGap(): boolean {
    return this.waiting.size > 0
  }
}
