import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { DisconnectedError, RpcError, rpc } from '../../services/rpc/client'

type SendProblem = { text: string; previousRun: string | null; message: string }

export function useConversationSend({ projectId, conversationId, previousRun, opened }: {
  projectId: string; conversationId: string | null; previousRun: string | null; opened(id: string): void
}) {
  const cache = useQueryClient()
  const create = useMutation({
    mutationKey: ['create-conversation', projectId],
    mutationFn: () => rpc.invoke('conversation.create', { project_id: projectId }),
  })
  const creating = useIsMutating({ mutationKey: ['create-conversation', projectId], exact: true })
  const sending = useIsMutating({ mutationKey: ['send', conversationId], exact: true })
  const problem = useQuery<SendProblem | null>({
    queryKey: ['send-problem', conversationId], enabled: false, queryFn: () => Promise.resolve(null),
  })

  async function send(text: string, mode: 'normal' | 'plan') {
    let cid = conversationId
    if (!cid) {
      const { conversation } = await create.mutateAsync().catch(() => ({ conversation: null }))
      if (!conversation) return false
      cid = conversation.id
      void cache.invalidateQueries({ queryKey: ['conversations', projectId] })
    }
    const destination = cid
    const errorKey = ['send-problem', destination]
    cache.setQueryData(errorKey, null)
    const request = cache.getMutationCache().build(cache, {
      mutationKey: ['send', destination],
      mutationFn: () => rpc.invoke('conversation.send', { conversation_id: destination, project_id: projectId, content: text, mode }),
      onError: error => {
        if (error instanceof RpcError && error.code === -32001 && error.message === 'Request cancelled') return
        cache.setQueryData<SendProblem | null>(errorKey, () => ({
          text,
          previousRun,
          message: error instanceof DisconnectedError
            ? '连接中断，发送结果待确认。重连后请查看会话与运行记录。'
            : error instanceof Error ? error.message : String(error),
        }))
      },
      onSettled: () => Promise.all([
        cache.invalidateQueries({ queryKey: ['conversation', destination] }),
        cache.invalidateQueries({ queryKey: ['runs'] }),
        cache.invalidateQueries({ queryKey: ['tasks'] }),
      ]),
    })
    const sent = request.execute(undefined)
    if (!conversationId) opened(destination)
    await sent.catch(() => undefined)
    return true
  }

  return {
    send,
    pending: conversationId ? sending > 0 : creating > 0,
    createError: create.error,
    problem: problem.data,
  }
}
