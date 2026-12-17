import type { StreamEvent } from '../rpc/contract'

export type StreamPreview = {
  step: number
  content: string
  eventIds: Set<string>
}

export function appendDelta(current: StreamPreview | null | undefined, event: StreamEvent): StreamPreview | null {
  if (event.type !== 'assistant_delta' || (current && (current.step > event.step || current.eventIds.has(event.event_id)))) {
    return current ?? null
  }
  const prefix = current?.step === event.step ? current : undefined
  return {
    step: event.step,
    content: (prefix?.content ?? '') + event.delta,
    eventIds: new Set([...(prefix?.eventIds ?? []), event.event_id]),
  }
}

export function clearThroughStep(current: StreamPreview | null | undefined, step: number): StreamPreview | null {
  return current && current.step > step ? current : null
}
