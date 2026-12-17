import type { ContextSnapshot, RunEvent } from '../../services/rpc/contract'

export interface ContextStep {
  step:number
  context:ContextSnapshot
  eventTime:string
}

// Run Trace 的纯展示映射放在这里，避免页面组件重复解释事件结构。
export function traceStep(event:RunEvent):number {
  return typeof event.step==='number'&&event.step>0?event.step:0
}

export function contextSteps(events:RunEvent[]):ContextStep[] {
  return events.filter(event=>event.type==='context_prepared'&&event.context)
    .map(event=>({step:traceStep(event),context:event.context!,eventTime:event.event_time}))
    .sort((left,right)=>left.step-right.step)
}

export function eventCategory(event:RunEvent):'model'|'tools'|'approval'|'context'|'memory' {
  if(event.type.includes('approval'))return 'approval'
  if(event.type.includes('tool')||event.type.startsWith('wiki_')||event.type.startsWith('desktop_'))return 'tools'
  if(event.type.includes('context')||event.type.includes('budget'))return 'context'
  if(event.type.includes('memory')||event.type.includes('post_run')||event.type==='auxiliary_model_completed')return 'memory'
  return 'model'
}

export function eventTitle(event:RunEvent):string {
  const labels:Record<string,string>={
    agent_started:'运行开始',agent_completed:'运行完成',agent_failed:'运行失败',run_recovered:'从检查点恢复',
    context_prepared:'上下文已准备',assistant_message:'模型回复',
    tool_call:'调用工具',tool_result:'工具返回',wiki_search:'检索项目 Wiki',wiki_read:'读取项目 Wiki',
    approval_requested:'等待审批',approval_resolved:'审批已处理',
    approval_matched:'已匹配授权规则',desktop_target:'桌面目标已更新',
    desktop_focus_retry:'等待前台重试',desktop_pause_requested:'请求暂停接管',
    desktop_paused:'桌面已暂停',desktop_resumed:'已恢复桌面运行',
    run_budget_warning:'接近运行预算',run_budget_finalizing:'准备结束运行',run_budget_exceeded:'运行预算超限',
    auxiliary_model_completed:'辅助模型完成',post_run_started:'运行后处理开始',
    post_run_completed:'运行后处理完成',post_run_failed:'运行后处理失败',
  }
  return labels[event.type]||event.type.replaceAll('_',' ')
}

export function toolSteps(events: RunEvent[]) {
  const calls = new Map<string, { event: RunEvent; result?: RunEvent['tool_result'] }>()
  for (const event of events) {
    if (event.tool_call && event.type === 'tool_call') {
      const key = `${event.step}:${event.tool_call.id ?? event.event_id}`
      calls.set(key, { event })
    }
    if (event.tool_result && event.type === 'tool_result') {
      const call = calls.get(`${event.step}:${event.tool_result.tool_call_id}`)
      if (call) call.result = event.tool_result
    }
  }
  return [...calls.values()]
}

export function formatTokens(value:number|null|undefined):string {
  return value===null||value===undefined?'未提供':new Intl.NumberFormat('zh-CN').format(value)
}

export function formatDuration(milliseconds:number|null|undefined):string {
  if(milliseconds===null||milliseconds===undefined)return '未知'
  return milliseconds<1000?`${milliseconds} ms`:`${(milliseconds/1000).toFixed(1)} s`
}
