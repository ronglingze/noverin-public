import { queryOptions, useQuery } from '@tanstack/react-query'
import { rpc } from '../../services/rpc/client'
import type { Run, RunListParams } from '../../services/rpc/contract'

export function isActive(run: Pick<Run, 'status'>) {
  return run.status === 'pending' || run.status === 'running'
}

export const latestRuns = (params: RunListParams) => queryOptions({
  queryKey: ['runs', params],
  queryFn: () => rpc.invoke('run.list', params).then(data => data.runs),
  refetchInterval: 10000,
})

export function useTrace(runId?: string | null, enabled = true) {
  return useQuery({
    queryKey: ['trace', runId],
    enabled: !!runId && enabled,
    queryFn: () => rpc.invoke('trace.get', { run_id: runId! }),
    refetchInterval: query => query.state.data && isActive(query.state.data.trace) ? 4000 : false,
  })
}
