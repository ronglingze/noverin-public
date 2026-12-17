import { describe, expect, it } from 'vitest'
import type { StreamEvent } from '../rpc/contract'
import { appendDelta, clearThroughStep } from './liveState'

const delta = (step: number, event_id: string, content: string): StreamEvent => ({
  run_id: 'run', project_id: 'project', conversation_id: 'conversation',
  event_id, step, event_time: '', version: 1, type: 'assistant_delta', delta: content,
})

describe('stream preview', () => {
  it('joins fragments and discards duplicate notifications', () => {
    const first = delta(1, 'first', '你')
    const second = delta(1, 'second', '好')
    const preview = appendDelta(appendDelta(null, first), second)
    expect(preview?.content).toBe('你好')
    expect(appendDelta(preview, second)).toBe(preview)
  })

  it('clears previews when durable replies arrive and preserves newer steps during replay', () => {
    const first = appendDelta(null, delta(1, 'first', 'Opening file'))
    expect(clearThroughStep(first, 1)).toBeNull()
    const next = appendDelta(first, delta(2, 'second', 'Done'))
    expect(next?.content).toBe('Done')
    expect(clearThroughStep(next, 1)).toBe(next)
    expect(appendDelta(next, delta(1, 'late', 'Stale content'))).toBe(next)
  })

  it('omits reasoning from the user-facing reply preview', () => {
    expect(appendDelta(null, { ...delta(1, 'reasoning', 'thinking'), type: 'reasoning_delta' })).toBeNull()
  })
})
