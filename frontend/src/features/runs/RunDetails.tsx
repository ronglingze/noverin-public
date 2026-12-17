import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { FileOutput, RotateCcw } from 'lucide-react'
import { Busy, ErrorBox, Status } from '../../components/ui'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../../components/ui/tabs'
import { TaskSpecEditor } from '../knowledge/TaskSpecEditor'
import { artifactContentUrl } from '../../services/rpc/apiConfig'
import { rpc } from '../../services/rpc/client'
import type { Run, RunEvent, Task } from '../../services/rpc/contract'
import { isActive, useTrace } from './runQueries'
import { contextSteps, eventCategory, eventTitle, formatDuration, formatTokens } from './runInsights'
import { RunFileChanges } from './RunFileChanges'

export function openUrl(url: string) {
  if (window.noverin?.openExternal) void window.noverin.openExternal(url)
  else window.open(url, '_blank', 'noopener,noreferrer')
}

export function useTaskSpecs(projectId: string, conversationId?: string | null, enabled = true) {
  return useQuery({
    queryKey: ['tasks', 'specs', projectId, conversationId ?? null], enabled,
    queryFn: () => rpc.invoke('task.list', { project_id: projectId, conversation_id: conversationId, limit: 500 }).then(data => data.tasks),
  })
}

export function RunDetails({ run, busy, recover, openHistory, includeRequests }: {
  run: Run; busy: boolean; recover(id: string): void; openHistory?(): void; includeRequests?: boolean
}) {
  const trace = useTrace(run.id)
  const tasks = useTaskSpecs(run.project_id, run.conversation_id)
  const [tab, setTab] = useState('overview')
  const data = trace.data
  const events = data?.events ?? []
  const usage = data?.usage_summary
  const hasChanges = events.some(event => event.tool_result?.file_change)
  const lastStep = data?.trace.steps
  const total = usage?.main_agent.total_tokens
  const truncated = run.stop_reason === 'output_truncated'
  const final = [...events].reverse().find(event => event.type === (truncated ? 'assistant_message' : 'agent_completed'))?.message?.content
  const auxiliaryTokens = usage ? usage.provider_total.total_tokens - usage.main_agent.total_tokens : null
  const elapsed = run.started_at && run.completed_at ? Date.parse(run.completed_at) - Date.parse(run.started_at) : null
  const matchingTasks = tasks.data?.filter(item => Array.isArray(item.run_ids) && item.run_ids.includes(run.id)) ?? []

  return <div className="run-detail">
    <Tabs value={!hasChanges && tab === 'changes' ? 'overview' : tab} onValueChange={setTab}>
      <TabsList aria-label="任务详情">
        <TabsTrigger value="overview">概览</TabsTrigger>
        {hasChanges && <TabsTrigger value="changes">变更</TabsTrigger>}
        <TabsTrigger value="trace">Trace</TabsTrigger>
        <TabsTrigger value="evidence">证据</TabsTrigger>
        <TabsTrigger value="spec">Task Spec</TabsTrigger>
      </TabsList>
      {trace.error && <div className="details-retry"><ErrorBox error={trace.error}/><button onClick={() => trace.refetch()}>重试</button></div>}
      {trace.isPending && <Busy/>}
      <TabsContent value="overview" className="detail-content">
        <dl className="detail-facts">
          <dt>状态</dt><dd><Status value={run.status}/></dd>
          <dt>模型</dt><dd>{String(run.configuration.model ?? data?.trace.model ?? '—')}</dd>
          <dt>步骤</dt><dd>{lastStep ?? '—'}</dd>
          <dt>主 Agent 用量</dt><dd>{formatTokens(total)} tokens</dd>
          <dt>耗时</dt><dd>{formatDuration(elapsed)}</dd>
          <dt>Run ID</dt><dd><code>{run.id}</code></dd>
          {run.recovered_from_run_id && <><dt>源 Run</dt><dd><code>{run.recovered_from_run_id}</code></dd></>}
          {run.stop_reason && run.stop_reason !== 'completed' && <><dt>结束原因</dt><dd>{truncated ? '回答被截断' : run.stop_reason}</dd></>}
        </dl>
        {run.error && <ErrorBox error={run.error}/>}
        {data?.recovery.available && <button disabled={busy} onClick={() => recover(run.id)}><RotateCcw size={15}/>从检查点恢复</button>}
        {!isActive(run) && data?.recovery.reason && <p className="muted">{data.recovery.reason}</p>}
        {final && <details className="detail-row"><summary>{truncated ? '已生成的部分回答' : 'Agent 结果'}</summary><pre>{final}</pre></details>}
        {usage && <details className="detail-row"><summary>模型用量与预算</summary>
          <dl className="detail-facts">
            <dt>主 Agent 输入</dt><dd>{formatTokens(usage.main_agent.input_tokens)}</dd>
            {usage.main_agent.cached_input_tokens != null && <><dt>缓存命中的输入</dt><dd>{formatTokens(usage.main_agent.cached_input_tokens)}</dd></>}
            <dt>主 Agent 输出</dt><dd>{formatTokens(usage.main_agent.output_tokens)}</dd>
            <dt>辅助模型用量</dt><dd>{formatTokens(auxiliaryTokens)}</dd>
            <dt>提供商总用量</dt><dd>{formatTokens(usage.provider_total.total_tokens)}</dd>
            <dt>Run 累计 Token</dt><dd>{formatTokens(usage.budget.run_budget_chargeable_tokens)} / {usage.budget.run_budget_hard_tokens ? formatTokens(usage.budget.run_budget_hard_tokens) : '未设上限'}</dd>
            <dt>主模型调用次数</dt><dd>{usage.budget.run_budget_model_calls} / {usage.budget.run_budget_hard_model_calls}</dd>
          </dl>
          <pre>{JSON.stringify(usage, null, 2)}</pre>
        </details>}
        {openHistory && <button className="plain-button" onClick={openHistory}>查看项目运行记录</button>}
      </TabsContent>
      <TabsContent value="changes" className="detail-content"><RunFileChanges events={events}/></TabsContent>
      <TabsContent value="trace" className="detail-content">
        <TraceEvents events={events}/>
        {includeRequests && <ModelRequests runId={run.id}/>}
        {openHistory && <button className="plain-button" onClick={openHistory}>打开完整 Trace</button>}
      </TabsContent>
      <TabsContent value="evidence" className="detail-content">
        <RunEvidence runId={run.id} evidence={data?.evidence}/>
      </TabsContent>
      <TabsContent value="spec" className="detail-content">
        {tasks.error && <ErrorBox error={tasks.error}/>}
        {tasks.isPending ? <Busy/> : matchingTasks.length ? matchingTasks.map(task =>
          <BoundSpec key={task.id} task={task} runId={run.id} refresh={() => tasks.refetch()}/>) :
          <p className="muted">本次运行没有绑定任务要求。</p>}
      </TabsContent>
    </Tabs>
  </div>
}

function BoundSpec({ task, runId, refresh }: { task: Task; runId: string; refresh(): unknown }) {
  type Spec = Pick<Task, 'goal' | 'constraints' | 'success_criteria'> & { revision: number }
  const bound = (task.spec_bindings as Record<string, number> | undefined)?.[runId]
  const version = bound ?? task.spec_revision
  const spec = version === task.spec_revision ? task
    : (task.spec_history as Spec[] | undefined)?.find(snapshot => snapshot.revision === version)
  return <section className="bound-spec">
    <h3>{task.title}</h3>
    <small>绑定版本 v{version} · 当前版本 v{task.spec_revision}</small>
    {spec ? <>
      <p>{spec.goal}</p>
      {spec.constraints.length > 0 && <><h4>约束</h4><ul>{spec.constraints.map((value, i) => <li key={i}>{value}</li>)}</ul></>}
      {spec.success_criteria.length > 0 && <><h4>验收条件</h4><ul>{spec.success_criteria.map((value, i) => <li key={i}>{value}</li>)}</ul></>}
    </> : <p className="muted">Host 未返回此版本的内容。</p>}
    {task.steps.length > 0 && <ol>{task.steps.map(step => <li key={step.id}>{step.title} · <Status value={step.status}/></li>)}</ol>}
    {['active', 'blocked', 'pending'].includes(task.status) && <TaskSpecEditor key={task.spec_revision} task={task} refresh={refresh}/>}
  </section>
}

const filters = [
  ['all', '全部'], ['model', '模型'], ['tools', '工具'], ['approval', '审批'], ['context', '上下文'], ['memory', '后台'],
] as const

function TraceEvents({ events }: { events: RunEvent[] }) {
  const [filter, setFilter] = useState<typeof filters[number][0]>('all')
  const items = events.filter(event => filter === 'all' || eventCategory(event) === filter)
  const contexts = filter === 'context' ? contextSteps(events) : []
  return <>
    <label className="trace-filter">筛选 <select value={filter} onChange={event => setFilter(event.target.value as typeof filter)}>
      {filters.map(([value, label]) => <option value={value} key={value}>{label}</option>)}
    </select></label>
    {contexts.map(({ step, context, eventTime }) => <details className="detail-row" key={`${step}:${eventTime}`}>
      <summary>步骤 {step} · 输入 {formatTokens(context.prepared_input_tokens)} tokens</summary>
      <pre>{JSON.stringify(context, null, 2)}</pre>
    </details>)}
    {!items.length && <p className="muted">暂无匹配事件</p>}
    {items.map(event => <details className="detail-row trace-event" key={event.event_id}>
      <summary>
        <span><strong>{eventTitle(event)}</strong><small>{event.type} · #{event.sequence}</small></span>
        <span>{event.tool_call?.name || event.tool_result?.tool_name || event.model || event.role}
          <small>{event.error || event.tool_result?.error ? '有错误' : event.tool_result ? formatDuration(event.tool_result.duration_ms) : new Date(event.event_time).toLocaleTimeString()}</small>
        </span>
      </summary>
      <pre>{JSON.stringify(event, null, 2)}</pre>
    </details>)}
  </>
}

function ModelRequests({ runId }: { runId: string }) {
  const [open, setOpen] = useState(false)
  const requests = useQuery({
    queryKey: ['trace', runId, 'model-requests'], enabled: open,
    queryFn: () => rpc.invoke('trace.get', { run_id: runId, include_model_requests: true }),
    select: result => result.events.filter(event => event.request),
  })
  return <details className="detail-row" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>原始模型请求</summary>
    {requests.isFetching && <Busy/>}
    {requests.error && <ErrorBox error={requests.error}/>}
    {requests.data?.length === 0 && <p className="muted">暂无请求记录</p>}
    {requests.data?.map(event => <details className="detail-row" key={event.event_id}>
      <summary>步骤 {event.step} · {event.model}</summary><pre>{JSON.stringify(event.request, null, 2)}</pre>
    </details>)}
  </details>
}

function RunEvidence({ runId, evidence }: { runId: string; evidence?: import('../../services/rpc/contract').Evidence[] }) {
  const artifacts = useQuery({
    queryKey: ['artifacts', 'run', runId],
    queryFn: () => rpc.invoke('artifact.list', { run_id: runId, limit: 500 }).then(result => result.artifacts),
  })
  return <>
    <h3>执行证据</h3>
    {evidence?.length === 0 && <p className="muted">暂无证据记录</p>}
    {evidence?.map(item => <details key={item.id} className="detail-row">
      <summary>{typeof item.data.tool_name === 'string' ? item.data.tool_name : item.kind} · {new Date(item.created_at).toLocaleTimeString()}</summary>
      {item.content_sha256 && <code className="digest">{item.content_sha256}</code>}
      <pre>{JSON.stringify(item.data, null, 2)}</pre>
    </details>)}
    <h3>交付物</h3>
    {artifacts.error && <ErrorBox error={artifacts.error}/>}
    {artifacts.isPending && <Busy/>}
    {artifacts.data?.length === 0 && <p className="muted">本次运行暂无交付物</p>}
    {artifacts.data?.map(item => <div className="artifact-row" key={item.id}>
      <FileOutput size={16}/><span><strong>{item.title}</strong><small>{item.description || item.filename}</small></span>
      {item.kind === 'file' ? <a className="button" href={artifactContentUrl(item.id)}>下载</a>
        : item.source_url && <button onClick={() => openUrl(item.source_url!)}>打开</button>}
    </div>)}
  </>
}
