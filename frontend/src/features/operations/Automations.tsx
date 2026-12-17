import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Clock3, Plus } from 'lucide-react'
import { Modal } from '../../components/ui/Modal'
import { Busy, Empty, ErrorBox, Page, Status } from '../../components/ui'
import { useConfirmAction } from '../../components/ui/ConfirmDialog'
import { rpc } from '../../services/rpc/client'
import type { Automation, AutomationCreateParams } from '../../services/rpc/contract'
import { latestRuns } from '../runs/runQueries'

type Action = 'pause' | 'resume' | 'cancel'

export default function Automations({ projectId, openRun }: { projectId: string; openRun(id: string): void }) {
  const cache = useQueryClient()
  const confirm = useConfirmAction()
  const [creating, setCreating] = useState(false)
  const [selected, setSelected] = useState<string>()
  const list = useQuery({
    queryKey: ['automations', projectId],
    queryFn: () => rpc.invoke('automation.list', { project_id: projectId }).then(result => result.automations),
    refetchInterval: 15000,
  })
  const current = list.data?.find(item => item.id === selected) ?? list.data?.[0]
  const action = useMutation({
    mutationFn: ({ type, id }: { type: Action; id: string }) => rpc.invoke(`automation.${type}`, { project_id: projectId, automation_id: id }),
    onSuccess: () => cache.invalidateQueries({ queryKey: ['automations', projectId] }),
  })

  async function cancel(item: Automation) {
    if (await confirm({ title: `取消“${item.title}”？`, message: '此计划会停止触发。已经启动的 Run 可在运行详情中管理。', confirmLabel: '取消计划', destructive: true })) {
      action.mutate({ type: 'cancel', id: item.id })
    }
  }

  return <Page title="自动化" subtitle="安排 Agent 的执行时间，查看每次触发的运行。"
    actions={<button className="primary" onClick={() => setCreating(true)}><Plus size={16}/>新建</button>}>
    {list.error && <ErrorBox error={list.error}/>}
    {list.isPending && <Busy/>}
    {list.isSuccess && !current && <Empty icon={Clock3} title="暂无自动化" hint="支持一次性、固定间隔和 Cron 计划。"/>}
    {current && <div className="run-history">
      <div className="run-history-list" aria-label="自动化列表">
        {list.data?.map(item => <button aria-current={item.id === current.id ? 'true' : undefined} key={item.id} onClick={() => { action.reset(); setSelected(item.id) }}>
          <strong>{item.title}</strong><small><Status value={item.status}/></small>
        </button>)}
      </div>
      <article className="history-details">
        <div className="section-heading"><h2>{current.title}</h2><Status value={current.status}/></div>
        <p className="automation-prompt">{current.prompt}</p>
        <dl className="detail-facts">
          <dt>频率</dt><dd>{scheduleLabel(current)}</dd>
          <dt>时区</dt><dd>{current.schedule.timezone}</dd>
          <dt>下次运行</dt><dd>{localTime(current.next_run_at)}</dd>
          <dt>上次运行</dt><dd>{localTime(current.last_run_at)}</dd>
        </dl>
        <div className="row-actions">
          {current.status === 'active' && <button disabled={action.isPending} onClick={() => action.mutate({ type: 'pause', id: current.id })}>暂停</button>}
          {current.status === 'paused' && <button disabled={action.isPending} onClick={() => action.mutate({ type: 'resume', id: current.id })}>恢复</button>}
          {['active', 'paused'].includes(current.status) && <button className="danger" disabled={action.isPending} onClick={() => void cancel(current)}>取消计划</button>}
        </div>
        {action.error && <ErrorBox error={action.error}/>}
        <AutomationHistory key={current.id} item={current} openRun={openRun}/>
      </article>
    </div>}
    {creating && <AutomationForm projectId={projectId} close={() => setCreating(false)} done={id => {
      setSelected(id)
      setCreating(false)
      void list.refetch()
    }}/>}
  </Page>
}

function localTime(stamp?: string | null) {
  return stamp ? new Date(stamp).toLocaleString() : '—'
}

function scheduleLabel(item: Automation) {
  if (item.schedule.kind === 'once') return `一次 · ${localTime(item.schedule.run_at)}`
  if (item.schedule.kind === 'interval') return `每 ${item.schedule.interval_seconds} 秒`
  return `Cron ${item.schedule.cron_expr}`
}

function AutomationHistory({ item, openRun }: { item: Automation; openRun(id: string): void }) {
  const query = useQuery(latestRuns({ project_id: item.project_id, limit: 500 }))
  const related = query.data?.filter(run => run.source === 'automation' && run.source_id === item.id) ?? []
  return <section className="automation-history">
    <h3>执行历史</h3>
    {query.error && <ErrorBox error={query.error}/>}
    {query.isPending && <Busy/>}
    {query.isSuccess && !related.length && !item.last_run_id && <p className="muted">尚无执行记录。</p>}
    {item.last_run_id && query.isSuccess && !related.some(run => run.id === item.last_run_id) &&
      <button onClick={() => openRun(item.last_run_id!)}>查看最近运行</button>}
    {related.map(run => <button className="automation-run" key={run.id} onClick={() => openRun(run.id)}>
      <span>{localTime(run.triggered_at ?? run.created_at)}</span><Status value={run.status}/>
    </button>)}
  </section>
}

function AutomationForm({ projectId, close, done }: { projectId: string; close(): void; done(id: string): void }) {
  const [kind, setKind] = useState<AutomationCreateParams['kind']>('once')
  const create = useMutation({
    mutationFn: (data: FormData) => {
      const field = (key: string) => String(data.get(key) ?? '').trim()
      return rpc.invoke('automation.create', {
        project_id: projectId, title: field('title'), prompt: field('prompt'), kind, timezone: field('timezone'),
        ...(kind === 'once' ? { run_at: new Date(field('run_at')).toISOString() } : {}),
        ...(kind === 'interval' ? { interval_seconds: Number(field('interval_seconds')) } : {}),
        ...(kind === 'cron' ? { cron_expr: field('cron_expr') } : {}),
      })
    },
    onSuccess: result => done(result.automation.id),
  })
  return <Modal titleId="automation-title" close={close} busy={create.isPending}><form className="modal-form"
      onSubmit={event => { event.preventDefault(); if (!create.isPending) create.mutate(new FormData(event.currentTarget)) }}>
    <h2 id="automation-title">新建自动化</h2>
    <label>标题<input autoFocus name="title" required/></label>
    <label>任务<textarea name="prompt" required/></label>
    <label>类型<select value={kind} onChange={event => setKind(event.target.value as typeof kind)}>
      <option value="once">一次</option><option value="interval">间隔</option><option value="cron">Cron</option>
    </select></label>
    {kind === 'once' && <label>运行时间（本机时区）<input name="run_at" type="datetime-local" required/></label>}
    {kind === 'interval' && <label>间隔秒数<input name="interval_seconds" type="number" min={1} defaultValue={3600} required/></label>}
    {kind === 'cron' && <label>Cron 表达式<input name="cron_expr" defaultValue="0 9 * * *" required/></label>}
    <label>IANA 时区<input name="timezone" defaultValue={Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'} required/></label>
    {create.error && <ErrorBox error={create.error}/>}
    <div className="modal-actions">
      <button type="button" disabled={create.isPending} onClick={close}>取消</button>
      <button type="submit" className="primary" disabled={create.isPending}>{create.isPending ? '创建中…' : '创建'}</button>
    </div>
  </form></Modal>
}
