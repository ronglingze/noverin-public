import { useState } from 'react'
import { ArrowUpRight, Check, Circle, Clock, Loader2, X } from 'lucide-react'
import { ErrorBox, Status } from '../../components/ui'
import type { Run } from '../../services/rpc/contract'
import { useTrace, isActive } from './runQueries'
import { formatDuration, toolSteps } from './runInsights'
import { toolLabel } from './toolLabels'
import { useRunControls } from './RunControls'

export function RunProgress({ run, waiting, details }: { run: Run; waiting: boolean; details(): void }) {
  const active = isActive(run)
  const [expanded, setExpanded] = useState(false)
  const trace = useTrace(run.id)
  const controls = useRunControls(run.conversation_id)
  const desktop = run.desktop
  const paused = desktop?.state === 'paused'
  const pausing = desktop?.state === 'pausing'
  const steps = toolSteps(trace.data?.events ?? [])
  const shown = expanded ? steps : steps.slice(-3)
  const files = new Set(steps.flatMap(step => step.result?.file_change?.path ?? [])).size
  return <section className="run-progress" aria-label="执行进度">
    <header>
      {active && !waiting && !paused ? <Loader2 size={15} className="spin"/> : waiting || paused ? <Clock size={15}/> : run.status === 'completed' ? <Check size={16}/> : <Circle size={14}/>}
      <strong>{paused ? '已暂停 · 可接管' : pausing ? '正在暂停' : waiting ? '等待你的审批' : <Status value={run.status}/>}</strong>
      {desktop && <button className="plain-button" disabled={pausing || controls.takingOver}
        onClick={() => controls.takeover(run.id, paused ? 'resume' : 'pause')}>{paused ? '继续运行' : '暂停并接管'}</button>}
      {files > 0 && <small>{files} 个文件有变更</small>}
      {steps.length > 3 && <button className="plain-button" onClick={() => setExpanded(!expanded)} aria-expanded={expanded}>{expanded ? '收起步骤' : `全部步骤（${steps.length}）`}</button>}
      <button className="plain-icon" title="打开任务详情" aria-label="打开任务详情" onClick={details}><ArrowUpRight size={16}/></button>
    </header>
    {desktop && <small>{[
      desktop.target?.app, desktop.target?.window_title || desktop.target?.window_id,
      desktop.app_granted ? '本次运行已授权普通操作' : null,
    ].filter(Boolean).join(' · ')}</small>}
    {paused && <p>{desktop?.reason === 'user_takeover' ? '处理完目标应用后，点击继续运行。' : desktop?.reason}</p>}
    {controls.error && <ErrorBox error={controls.error}/>}
    {trace.error && <ErrorBox error={trace.error}/>}
    {shown.map(({ event, result }, index) => {
      const name = event.tool_call!.name
      const rawTarget = event.tool_call?.arguments?.path ?? event.tool_call?.arguments?.command ?? event.tool_call?.arguments?.pattern
      const target = typeof rawTarget === 'string' ? rawTarget : undefined
      const Icon = result?.success === true ? Check : result?.success === false ? X : active ? Clock : Circle
      const awaitingApproval = waiting && !result && index === shown.length - 1
      return <details className="tool-step" key={event.event_id}>
        <summary><Icon size={14}/><span>{toolLabel(name)}{target && <small>{target}</small>}</span>
          <small>{result?.outcome === 'uncertain' ? '结果待核实' : result ? formatDuration(result.duration_ms) : awaitingApproval ? '待审批' : active ? '处理中' : '无结果'}</small>
        </summary>
        <dl><dt>工具</dt><dd><code>{name}</code></dd><dt>参数</dt><dd><pre>{JSON.stringify(event.tool_call?.arguments ?? {}, null, 2)}</pre></dd>
          {result?.output != null && <><dt>输出</dt><dd><pre>{typeof result.output === 'string' ? result.output : JSON.stringify(result.output, null, 2)}</pre></dd></>}
          {result?.error && <><dt>错误</dt><dd>{result.error}</dd></>}
        </dl>
      </details>
    })}
    {run.error && <p className="form-error">{run.error}</p>}
  </section>
}
