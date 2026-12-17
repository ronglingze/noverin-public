import { describe, expect, it } from 'vitest'
import type { RunEvent } from './contract'
import { EventCursor } from './replay'

const event = (sequence: number): RunEvent => ({
  run_id: 'run', project_id: 'project', conversation_id: 'conversation',
  event_id: `event-${sequence}`, sequence, event_time: '1', type: 'tool_result', version: 1,
})

describe('durable event replay', () => {
  it('merges missing events and out-of-order notifications exactly once', () => {
    const cursor = new EventCursor()
    expect(cursor.push(event(2))).toEqual([])
    expect(cursor.hasGap).toBe(true)
    expect(cursor.push(event(1))).toEqual([event(1), event(2)])
    expect(cursor.hasGap).toBe(false)
    expect(cursor.sequence).toBe(2)
    expect(cursor.push(event(2))).toEqual([])
  })
})
