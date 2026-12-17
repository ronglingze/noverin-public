import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useConfirmAction } from '../../components/ui/ConfirmDialog'
import { rpc, DisconnectedError } from '../../services/rpc/client'
import type { Run } from '../../services/rpc/contract'

export function useRunControls(conversationId?: string | null, onRecovered?: (run: Run) => void) {
  const cache = useQueryClient()
  const confirm = useConfirmAction()
  const refresh = (id: string) => Promise.all([
    cache.invalidateQueries({ queryKey: ['runs'] }),
    cache.invalidateQueries({ queryKey: ['trace', id] }),
    cache.invalidateQueries({ queryKey: ['conversation', conversationId] }),
    cache.invalidateQueries({ queryKey: ['approvals'] }),
  ])
  const halt = useMutation({
    mutationFn: ({ id, type }: { id: string; type: 'interrupt' | 'cancel' }) => rpc.invoke(`run.${type}`, { run_id: id }),
    onSettled: (_result, _error, { id }) => refresh(id),
  })
  const recovery = useMutation({
    mutationKey: ['recover', conversationId],
    mutationFn: (id: string) => rpc.invoke('run.recover', { run_id: id }),
    onSuccess: result => onRecovered?.(result.run),
    onSettled: (_result, _error, id) => refresh(id),
  })
  const takeover = useMutation({
    mutationFn: ({ id, type }: { id: string; type: 'pause' | 'resume' }) => rpc.invoke(`run.${type}`, { run_id: id }),
    onSettled: (_result, _error, { id }) => refresh(id),
  })

  async function stop(run: Run, type: 'interrupt' | 'cancel') {
    if (halt.isPending) return
    const agreed = await confirm(type === 'interrupt' ? {
      title: '中断当前运行？', message: '运行将停止。可用的检查点会显示在任务详情中。', confirmLabel: '中断并保存',
    } : {
      title: '取消当前运行？', message: 'Agent 将停止执行。已经完成的操作仍会保留。', confirmLabel: '取消运行', destructive: true,
    })
    if (agreed) {
      recovery.reset()
      halt.mutate({ id: run.id, type })
    }
  }

  const error = halt.error || recovery.error || takeover.error
  return {
    stop,
    recover: (id: string) => { halt.reset(); recovery.mutate(id) },
    stopping: halt.isPending,
    recovering: recovery.isPending,
    takeover: (id: string, type: 'pause' | 'resume') => takeover.mutate({ id, type }),
    takingOver: takeover.isPending,
    error: error instanceof DisconnectedError ? '连接已断开，重连后查看运行状态。' : error,
  }
}
