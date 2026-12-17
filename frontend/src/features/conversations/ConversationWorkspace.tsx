import { Fragment, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { ArrowUp, Activity, BookOpen, ChevronRight, Ellipsis, Folder, PanelRight, Square, X } from 'lucide-react'
import { Brand, type View } from '../../components/layout/Navigation'
import { Busy, ErrorBox, Status } from '../../components/ui'
import type { Approval, Project, Task } from '../../services/rpc/contract'
import type { StreamPreview } from '../../services/events/liveState'
import { rpc } from '../../services/rpc/client'
import { useWorkbench } from '../../stores/workbench'
import { ApprovalCard } from '../approvals/ApprovalCard'
import { RunDetails, useTaskSpecs, openUrl } from '../runs/RunDetails'
import { RunProgress } from '../runs/RunProgress'
import { isActive, latestRuns, useTrace } from '../runs/runQueries'
import { useRunControls } from '../runs/RunControls'
import { ModelSelector } from './ModelSelector'
import { ConversationActions } from './ConversationActions'
import { useConversationSend } from './useConversationSend'

type Props = {
  project: Project
  projects: Project[]
  projectLabel: string
  conversationId: string | null
  connected: boolean
  approvals: Approval[]
  openConversation(id: string | null, projectId: string): void
  openRun(id: string | null): void
  go(view: View): void
  editProject(): void
}

export default function ConversationWorkspace({ project, projects, projectLabel, conversationId, connected, approvals, openConversation, openRun, go, editProject }: Props) {
  const cache = useQueryClient()
  const { inspector, setInspector } = useWorkbench()
  const [selectedRunId, setSelectedRunId] = useState<string>()
  const [mode, setMode] = useState<'normal' | 'plan'>('normal')
  const draftKey = `noverin:draft:${conversationId || project.id}`
  const [input, setInput] = useState(() => sessionStorage.getItem(draftKey) ?? '')
  const mounted = useRef(false)
  const submitting = useRef(false)
  const feed = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  useLayoutEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  useEffect(() => {
    if (input) sessionStorage.setItem(draftKey, input)
    else sessionStorage.removeItem(draftKey)
  }, [draftKey, input])

  const detail = useQuery({
    queryKey: ['conversation', conversationId], enabled: !!conversationId,
    queryFn: () => rpc.invoke('conversation.get', { conversation_id: conversationId! }),
  })
  const runs = useQuery({ ...latestRuns({ conversation_id: conversationId, limit: 500 }), enabled: !!conversationId })
  const actualProject = detail.data?.conversation.project_id
  useEffect(() => {
    if (conversationId && actualProject && actualProject !== project.id) openConversation(conversationId, actualProject)
  }, [conversationId, actualProject, project.id, openConversation])

  const tasks = useTaskSpecs(project.id, conversationId, !!conversationId)
  const active = runs.data?.find(isActive)
  const latest = active ?? runs.data?.[0]
  const selectedRun = runs.data?.find(run => run.id === selectedRunId) ?? latest
  const eligible = latest && ['failed', 'cancelled', 'interrupted'].includes(latest.status)
  const recovery = useTrace(latest?.id, !!eligible)
  const stream = useQuery<StreamPreview | null>({
    queryKey: ['stream-preview', active?.id], enabled: false, queryFn: () => Promise.resolve(null),
  })
  const controls = useRunControls(conversationId, () => setSelectedRunId(undefined))
  const send = useConversationSend({
    projectId: project.id, conversationId, previousRun: runs.data?.[0]?.id ?? null,
    opened: id => { if (mounted.current) openConversation(id, project.id) },
  })
  const recovering = useIsMutating({
    mutationKey: ['recover', conversationId], exact: true,
  })
  const changingModel = useIsMutating({
    mutationKey: ['change-model', conversationId ?? project.id], exact: true,
  })
  const busy = !!active || send.pending || !!recovering
  const sendError = send.problem && !runs.data?.some(run =>
    run.id !== send.problem?.previousRun && run.user_message === send.problem?.text && run.id === latest?.id)
    ? send.problem.message : null
  const planDecision = useMutation({
    mutationFn: ({ task, accept }: { task: Task; accept: boolean }) =>
      rpc.invoke(accept ? 'task.plan_accept' : 'task.plan_reject', { task_id: task.id }),
    onSuccess: () => cache.invalidateQueries({ queryKey: ['tasks'] }),
  })

  const messages = detail.data?.messages ?? []
  const lastUser = messages.reduce((last, message, index) => message.role === 'user' ? index : last, -1)
  const progressIndex = latest && !latest.recovered_from_run_id && messages[lastUser]?.content === latest.user_message ? lastUser : -1
  const hasReply = messages.slice(lastUser + 1).some(message => message.role === 'assistant' && message.content && !message.tool_calls?.length)
  const preview = active && stream.data?.content && (active.recovered_from_run_id || !hasReply) ? stream.data.content : null
  useLayoutEffect(() => {
    if (follow.current && feed.current) feed.current.scrollTop = feed.current.scrollHeight
  }, [messages, preview, latest?.status, tasks.data])

  const ready = connected && !changingModel && (!conversationId || (!!detail.data && actualProject === project.id && runs.isSuccess))
  async function submit() {
    const text = input.trim()
    if (!text || !ready || busy || submitting.current) return
    submitting.current = true
    follow.current = true
    setInput('')
    sessionStorage.removeItem(draftKey)
    const dispatched = await send.send(text, mode)
    if (!dispatched) {
      if (mounted.current) setInput(current => current || text)
      else if (!sessionStorage.getItem(draftKey)) sessionStorage.setItem(draftKey, text)
    }
    submitting.current = false
  }

  function showRun() {
    setSelectedRunId(latest?.id)
    setInspector(true)
  }

  const progress = latest && <RunProgress key={latest.id} run={latest} waiting={approvals.some(item => item.run_id === latest.id)} details={showRun}/>
  return <div className="conversation-workspace">
    <section className="conversation-main" aria-label="对话">
      <header className="thread-header">
        <div className="thread-title">
          <h1>{conversationId ? detail.data?.conversation.title ?? '会话' : projectLabel}</h1>
          <span title={project.workspace}><Folder size={13}/><span>{project.workspace}</span></span>
        </div>
        <div className="thread-actions">
          {latest && <Status value={latest.status}/>}
          {conversationId ? <>
            <button className="plain-icon" title="运行与交付物" aria-label="运行与交付物" aria-expanded={inspector}
              onClick={() => setInspector(!inspector)}><PanelRight size={18}/></button>
            {detail.data && <ConversationActions conversation={detail.data.conversation} projects={projects} busy={busy}
              open={id => openConversation(conversationId, id)} removed={() => openConversation(null, project.id)}/>}
          </> : <button className="plain-icon" title="编辑项目" aria-label="编辑当前项目" onClick={editProject}><Ellipsis size={20}/></button>}
        </div>
      </header>

      <div className="thread-feed" ref={feed} onScroll={event => {
        const element = event.currentTarget
        follow.current = element.scrollHeight - element.scrollTop - element.clientHeight < 110
      }}>
        {!conversationId ? <div className="welcome">
          <Brand size={48}/>
          <h2>开始一项任务</h2>
          <p>描述你要完成的工作。Agent 将在此项目的工作区执行。</p>
          <div className="welcome-links">
            <button onClick={() => go('knowledge')}><BookOpen size={16}/>项目知识<ChevronRight size={14}/></button>
            <button onClick={() => openRun(null)}><Activity size={16}/>运行记录<ChevronRight size={14}/></button>
          </div>
        </div> : <div className="thread-measure">
          {detail.isPending && <Busy/>}
          {detail.error && <><ErrorBox error={detail.error}/><button onClick={() => detail.refetch()}>重试加载会话</button></>}
          {runs.error && <><ErrorBox error={runs.error}/><button onClick={() => runs.refetch()}>重试加载运行</button></>}
          {detail.isSuccess && !messages.length && !busy && <p className="empty-thread">发送一条消息，开始工作。</p>}
          {messages.map((message, index) => <Fragment key={index}>
            {message.role === 'user' && <MessageBubble role="user" content={message.content || ''}/>}
            {message.role === 'assistant' && message.content &&
              <MessageBubble role="assistant" content={message.content}/>}
            {index === progressIndex && progress}
          </Fragment>)}
          {progressIndex === -1 && progress}
          {preview && <MessageBubble role="assistant" content={preview} live/>}
          {!active && busy && <p className="muted" role="status">正在启动运行…</p>}
          {eligible && recovery.data?.recovery.available && <button className="recover-inline" disabled={!connected || busy} onClick={() => controls.recover(latest.id)}>从检查点恢复</button>}
          {tasks.data?.filter(task => task.status === 'pending').map(task =>
            <section className="plan-decision" key={task.id}>
              <strong>{task.title}</strong><p>{task.goal || task.description}</p>
              <ol>{task.steps.map(step => <li key={step.id}>{step.title}</li>)}</ol>
              <div className="row-actions">
                <button disabled={planDecision.isPending || !connected} onClick={() => planDecision.mutate({ task, accept: false })}>拒绝计划</button>
                <button className="primary" disabled={planDecision.isPending || !connected}
                  onClick={() => planDecision.mutate({ task, accept: true })}>接受计划</button>
              </div>
            </section>)}
        </div>}
      </div>

      <footer className="thread-footer">
        {approvals.length > 0 && <div className="approval-tray">{approvals.map(item => <ApprovalCard key={item.id} item={item} online={connected}/>)}</div>}
        {(send.createError || sendError || controls.error || planDecision.error) && <ErrorBox error={send.createError || sendError || controls.error || planDecision.error}/>}
        <form className="chat-composer" onSubmit={event => { event.preventDefault(); void submit() }}>
          <textarea aria-label="消息内容" value={input} placeholder={conversationId ? '继续这项任务…' : '描述你要完成的任务…'}
            onChange={event => setInput(event.target.value)} onKeyDown={event => {
              if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault()
                void submit()
              }
            }}/>
          <div className="composer-controls">
            <div>
              <ModelSelector projectId={project.id} conversationId={conversationId} disabled={!connected || busy} openSettings={() => go('settings')}/>
              <select aria-label="运行模式" value={mode} onChange={event => setMode(event.target.value as typeof mode)}>
                <option value="normal">执行模式</option><option value="plan">计划模式</option>
              </select>
            </div>
            <div>
              {active ? <>
                <button type="button" className="plain-button cancel-run" disabled={!connected || (controls.stopping)}
                  onClick={() => void controls.stop(active, 'cancel')}>取消</button>
                <button type="button" className="send-button" disabled={!connected || (controls.stopping)}
                  title="中断并保存" aria-label="中断运行" onClick={() => void controls.stop(active, 'interrupt')}><Square size={14} fill="currentColor"/></button>
              </> : <button className="send-button" type="submit" aria-label="发送消息" title="发送消息" disabled={!input.trim() || busy || !ready}><ArrowUp size={20}/></button>}
            </div>
          </div>
        </form>
      </footer>
    </section>
    {conversationId && inspector && <aside className="thread-inspector" aria-label="运行检查器">
      <header><h2>任务详情</h2><button className="plain-icon" aria-label="关闭检查器" onClick={() => setInspector(false)}><X size={17}/></button></header>
      {selectedRun ? <>
        <label className="run-picker">运行<select value={selectedRun.id} onChange={event => setSelectedRunId(event.target.value)}>
          {runs.data?.map(run => <option key={run.id} value={run.id}>{new Date(run.created_at).toLocaleString()} · {run.user_message.slice(0, 64)}</option>)}
        </select></label>
        <RunDetails key={selectedRun.id} run={selectedRun} busy={busy || !connected} recover={controls.recover} openHistory={() => openRun(selectedRun.id)}/>
      </> : <p className="inspector-empty">发送消息后可查看运行详情。</p>}
    </aside>}
  </div>
}

function MessageBubble({ role, content, live }: { role: 'assistant' | 'user'; content: string; live?: boolean }) {
  return <article className={`thread-message ${role}${live ? ' live-message' : ''}`} aria-label={role === 'user' ? '你的消息' : 'Agent 回复'}>
    <div className="message-body">{role === 'user' ? <p>{content}</p> : <ReactMarkdown remarkPlugins={[remarkGfm]}
      components={{ a: ({ href, children }) => <a href={href} onClick={event => {
        if (href?.startsWith('#')) return
        event.preventDefault()
        if (href && /^https?:\/\//i.test(href)) openUrl(href)
      }}>{children}</a> }}>{content}</ReactMarkdown>}</div>
  </article>
}
