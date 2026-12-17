import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import type { Approval } from '../rpc/contract'
import { rpc } from '../rpc/client'
import { queryKeysForAgentEvent, terminalEvents } from './eventInvalidation'
import { appendDelta, clearThroughStep, type StreamPreview } from './liveState'

export function useHostEvents() {
  const cache = useQueryClient()
  const [status, setStatus] = useState(rpc.status)

  useEffect(() => {
    const keys = new Map<string, string[]>()
    let refresh: number | undefined
    const invalidate = (...key: string[]) => {
      keys.set(JSON.stringify(key), key)
      refresh ??= window.setTimeout(() => {
        refresh = undefined
        for (const queryKey of keys.values()) void cache.invalidateQueries({ queryKey })
        keys.clear()
      }, 40)
    }
    rpc.onStatus = next => {
      setStatus(next)
      if (next === 'connected') void cache.invalidateQueries({ refetchType: 'active' })
    }
    const unsubscribe = [
      rpc.on('agent.event', event => {
        const { run_id: runId, conversation_id: cid, type } = event
        const streamKey = ['stream-preview', runId]
        if (!('sequence' in event)) {
          if (type === 'assistant_delta') cache.setQueryData<StreamPreview | null>(streamKey, current => appendDelta(current, event))
          return
        }
        if (type === 'assistant_message') {
          if (cache.getQueryData(streamKey)) {
            cache.setQueryData<StreamPreview | null>(streamKey, current => clearThroughStep(current, event.step ?? 0))
          }
          if (cid) invalidate('conversation', cid)
        }
        if (type === 'agent_started' && cid) {
          invalidate('conversation', cid)
          invalidate('conversations', event.project_id)
          invalidate('automations', event.project_id)
        }
        if (terminalEvents.has(type)) {
          if (cache.getQueryData(streamKey)) cache.setQueryData(streamKey, null)
          if (cid) invalidate('conversation', cid)
        }
        for (const key of queryKeysForAgentEvent(type)) {
          if (key === 'trace') invalidate(key, runId)
          else invalidate(key)
        }
        if (type === 'tool_result' && event.tool_result?.tool_name === 'wiki_propose') invalidate('wiki-governance')
      }),
      rpc.on('run.status', event => {
        invalidate('runs')
        invalidate('trace', event.run_id)
        if (event.conversation_id) invalidate('conversation', event.conversation_id)
      }),
      rpc.on('approval.required', item => {
        cache.setQueryData<Approval[]>(['approvals', 'pending'], current =>
          [item, ...(current ?? []).filter(approval => approval.id !== item.id)])
        invalidate('approvals')
        if (item.ui_scope === 'desktop') void window.noverin?.notify('Noverin', '电脑操作等待审批')
      }),
      rpc.on('approval.resolved', item => {
        cache.setQueryData<Approval[]>(['approvals', 'pending'], current => current?.filter(approval => approval.id !== item.id))
        invalidate('approvals')
      }),
      rpc.on('artifact.created', () => invalidate('artifacts')),
      rpc.on('conversation.updated', event => {
        if (event.title != null) invalidate('conversations')
        invalidate('conversation', event.conversation_id)
      }),
    ]
    rpc.connect()
    return () => {
      rpc.onStatus = undefined
      window.clearTimeout(refresh)
      unsubscribe.forEach(stop => stop())
    }
  }, [cache])

  return status
}
