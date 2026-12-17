import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Activity, ArrowRight, RefreshCw } from 'lucide-react'
import { Busy, Empty, ErrorBox, Page, Status } from '../../components/ui'
import { rpc } from '../../services/rpc/client'
import { RunDetails } from './RunDetails'
import { isActive, latestRuns } from './runQueries'
import { useRunControls } from './RunControls'

export default function RunExplorer({ projectId, onOpenConversation, initialRunId }: {
  projectId: string; onOpenConversation(id: string): void; initialRunId?: string | null
}) {
  const [selection, setSelection] = useState(initialRunId)
  const [filter, setFilter] = useState('all')
  const runs = useQuery(latestRuns({ project_id: projectId, limit: 500 }))
  const visible = runs.data?.filter(run => filter === 'all' || (filter === 'active' ? isActive(run) : ['failed', 'interrupted', 'cancelled'].includes(run.status))) ?? []
  const selected = selection ?? visible[0]?.id
  const snapshot = useQuery({
    queryKey: ['runs', 'detail', selected], enabled: !!selected && !runs.data?.some(run => run.id === selected),
    queryFn: () => rpc.invoke('run.get', { run_id: selected! }).then(result => result.run),
  })
  const run = runs.data?.find(item => item.id === selected) ?? snapshot.data
  const control = useRunControls(run?.conversation_id, recovered => setSelection(current => current === selected ? recovered.id : current))
  return <Page title="运行记录" subtitle="按运行查看输出、工具证据和任务要求。"
    actions={<button onClick={() => runs.refetch()}><RefreshCw size={15}/>刷新</button>}>
    <div className="run-history">
      <section aria-label="运行列表">
        <label className="trace-filter">筛选 <select value={filter} onChange={event => { setSelection(null); setFilter(event.target.value) }}>
          <option value="all">全部运行</option><option value="active">进行中</option><option value="attention">需处理</option>
        </select></label>
        {runs.error && <ErrorBox error={runs.error}/>}
        {runs.isPending ? <Busy/> : visible.length ? <div className="run-history-list">
          {visible.map(item => <button key={item.id} aria-current={selected === item.id ? 'true' : undefined} onClick={() => setSelection(item.id)}>
            <strong>{item.user_message || item.id}</strong>
            <small><Status value={item.status}/> · {new Date(item.created_at).toLocaleString()}</small>
          </button>)}
        </div> : <Empty icon={Activity} title="没有匹配的运行" hint="从会话或自动化发起运行。"/>}
      </section>
      <section className="history-details">
        {snapshot.error && <ErrorBox error={snapshot.error}/>}
        {selected && !run && snapshot.isFetching && <Busy/>}
        {run && <>
          <div className="section-heading">
            <h2>{run.user_message || run.id}</h2>
            {run.conversation_id && <button className="plain-button" onClick={() => onOpenConversation(run.conversation_id!)}>打开会话<ArrowRight size={15}/></button>}
          </div>
          {isActive(run) && <div className="row-actions">
            {run.desktop && <button disabled={control.takingOver || run.desktop.state === 'pausing'}
              onClick={() => control.takeover(run.id, run.desktop?.state === 'paused' ? 'resume' : 'pause')}>
              {run.desktop.state === 'paused' ? '继续运行' : run.desktop.state === 'pausing' ? '正在暂停' : '暂停并接管'}
            </button>}
            <button disabled={control.stopping} onClick={() => void control.stop(run, 'interrupt')}>中断并保存</button>
            <button disabled={control.stopping} onClick={() => void control.stop(run, 'cancel')}>取消运行</button>
          </div>}
          {control.error && <ErrorBox error={control.error}/>}
          <RunDetails key={run.id} run={run} busy={control.stopping || control.recovering || !!runs.data?.some(item => item.conversation_id === run.conversation_id && isActive(item))} recover={control.recover} includeRequests/>
        </>}
      </section>
    </div>
  </Page>
}
