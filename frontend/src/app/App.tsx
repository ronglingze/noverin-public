import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowLeft, PanelLeft, ShieldCheck } from 'lucide-react'
import Navigation, { destinations, projectName, type View } from '../components/layout/Navigation'
import { ConfirmProvider } from '../components/ui/ConfirmDialog'
import { Busy, ErrorBox } from '../components/ui'
import ConversationWorkspace from '../features/conversations/ConversationWorkspace'
import ProjectEditor, { type ProjectDraft } from '../features/projects/ProjectEditor'
import { latestRuns } from '../features/runs/runQueries'
import { useHostEvents } from '../services/events/useHostEvents'
import { rpc } from '../services/rpc/client'
import type { Project, ProjectListResult } from '../services/rpc/contract'
import { useWorkbench } from '../stores/workbench'
import CommandPalette from './CommandPalette'

import Automations from '../features/operations/Automations'
import RunExplorer from '../features/runs/RunExplorer'
import { Approvals, Computer } from '../features/operations/Operations'
import PreferencesView from '../features/settings/PreferencesView'
import ExtensionsView from '../features/extensions/ExtensionsView'
import ProjectKnowledge from '../features/knowledge/KnowledgeGovernance'

const labels: Partial<Record<View, string>> = {
  runs: '运行记录', approvals: '审批与权限', computer: '电脑',
  ...Object.fromEntries(destinations.map(item => [item.id, item.label])),
}

export default function App() {
  return <ConfirmProvider><Workbench/></ConfirmProvider>
}

function Workbench() {
  const cache = useQueryClient()
  const status = useHostEvents()
  const { sidebar, setSidebar, setInspector, theme } = useWorkbench()
  const projects = useQuery({ queryKey: ['projects'], queryFn: () => rpc.invoke('project.list') })
  const defaultId = projects.data?.default_project_id
  const [location, setLocation] = useState(() => ({
    projectId: localStorage.getItem('noverin:project'),
    conversationId: localStorage.getItem('noverin:conversation'),
  }))
  const project = projects.data?.projects.find(item => item.id === location.projectId)
    ?? projects.data?.projects.find(item => item.id === defaultId)
  const conversationId = project?.id === location.projectId ? location.conversationId : null
  const [view, setView] = useState<View>('chat')
  const [runId, setRunId] = useState<string | null>(null)
  const [editor, setEditor] = useState<ProjectDraft | null>(null)
  const [search, setSearch] = useState(false)
  const [navigationError, setNavigationError] = useState<unknown>()
  const navigation = useRef(0)
  const running = useQuery(latestRuns({ status: 'running', limit: 500 }))
  const pending = useQuery(latestRuns({ status: 'pending', limit: 500 }))
  const approvals = useQuery({
    queryKey: ['approvals', 'pending'],
    queryFn: () => rpc.invoke('approval.list', { status: 'pending', limit: 500 }).then(data => data.approvals),
    refetchInterval: 10000,
  })

  useEffect(() => {
    for (const run of running.data ?? []) rpc.trackRun(run.id)
  }, [running.data])
  useEffect(() => { document.documentElement.dataset.theme = theme }, [theme])
  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k' && !document.querySelector('[aria-modal="true"]')) {
        event.preventDefault()
        setSearch(true)
      }
    }
    window.addEventListener('keydown', shortcut)
    return () => window.removeEventListener('keydown', shortcut)
  }, [])

  function go(next: View, id: string | null = null) {
    navigation.current += 1
    setNavigationError(undefined)
    setView(next)
    if (next !== 'chat') setInspector(false)
    setRunId(id)
    if (window.innerWidth <= 820) setSidebar(false)
  }

  function openConversation(id: string | null, projectId: string) {
    go('chat')
    setLocation({ projectId, conversationId: id })
    localStorage.setItem('noverin:project', projectId)
    if (id) localStorage.setItem('noverin:conversation', id)
    else localStorage.removeItem('noverin:conversation')
  }

  async function openById(id: string) {
    const revision = ++navigation.current
    try {
      const { conversation } = await rpc.invoke('conversation.get', { conversation_id: id })
      if (revision === navigation.current) openConversation(id, conversation.project_id)
    } catch (error) {
      if (revision === navigation.current) setNavigationError(error)
    }
  }

  async function openRunById(id: string) {
    const revision = ++navigation.current
    try {
      const { run } = await rpc.invoke('run.get', { run_id: id })
      if (revision !== navigation.current) return
      if (run.project_id !== project?.id) openConversation(run.conversation_id, run.project_id)
      go('runs', id)
    } catch (error) {
      if (revision === navigation.current) setNavigationError(error)
    }
  }

  function editProject(item?: Project) {
    setEditor(item ?? { name: '', workspace: '' })
  }

  function projectSaved(saved: Project) {
    cache.setQueryData<ProjectListResult>(['projects'], current => current && ({
      ...current,
      projects: current.projects.some(item => item.id === saved.id)
        ? current.projects.map(item => item.id === saved.id ? saved : item)
        : [...current.projects, saved],
    }))
    for (const key of ['projects', 'system', 'extensions', 'wiki-governance', 'trace']) {
      void cache.invalidateQueries({ queryKey: [key] })
    }
    if (!editor?.id || saved.id !== project?.id) openConversation(null, saved.id)
    setEditor(null)
  }

  const allProjects = projects.data?.projects ?? []
  const waiting = approvals.data ?? []
  return <div className="desktop-shell">
    {sidebar && <Navigation projects={allProjects} defaultId={defaultId} projectId={project?.id} conversationId={conversationId}
      view={view} runs={[...(running.data ?? []), ...(pending.data ?? [])]} approvals={waiting}
      go={go} editProject={editProject} openConversation={openConversation} close={() => setSidebar(false)} search={() => setSearch(true)}/>}
    {sidebar && <button className="navigation-scrim" aria-label="关闭导航" onClick={() => setSidebar(false)}/>}
    <main className="desktop-main">
      <header className="desktop-bar">
        {!sidebar && <button className="plain-icon" aria-label="展开侧栏" onClick={() => setSidebar(true)}><PanelLeft size={18}/></button>}
        <div className="desktop-location">
          {project && <button className="plain-button" title={project.workspace} onClick={() => openConversation(null, project.id)}>
            {projectName(project, defaultId)}
          </button>}
          {view !== 'chat' && <span>{labels[view]}</span>}
        </div>
        <div className="desktop-actions">
          {waiting.length > 0 && view !== 'approvals' && <button className="plain-button waiting-action" onClick={() => go('approvals')}><ShieldCheck size={15}/>{waiting.length} 项待审批</button>}
          <span className="connection-state" data-status={status} role="status"><i/>{status === 'connected' ? 'Host 在线' : status === 'connecting' ? '正在连接' : '连接断开 · 自动重连'}</span>
          {view !== 'chat' && <button className="plain-button" onClick={() => go('chat')}><ArrowLeft size={15}/>返回对话</button>}
        </div>
      </header>
      {navigationError != null && <ErrorBox error={navigationError}/>}
      {!project ? <div className="startup">{projects.error ? <><ErrorBox error={projects.error}/><button onClick={() => projects.refetch()}>重试加载项目</button></> : <Busy/>}</div>
        : view === 'chat' ? <ConversationWorkspace key={`${project.id}:${conversationId ?? 'new'}`} project={project}
          projects={allProjects} projectLabel={projectName(project, defaultId)} conversationId={conversationId} connected={status === 'connected'} approvals={conversationId ? waiting.filter(item => item.conversation_id === conversationId) : []} openConversation={openConversation}
          openRun={id => id ? void openRunById(id) : go('runs')} go={go} editProject={() => editProject(project)}/>
        : <div className="management-view" key={`${project.id}:${view}`}>
          {view === 'runs' && <RunExplorer projectId={project.id} initialRunId={runId} onOpenConversation={openById}/>}
          {view === 'approvals' && <Approvals projectId={project.id} onOpenConversation={openById} onOpenRun={openRunById} openComputer={() => go('computer')}/>}
          {view === 'automations' && <Automations projectId={project.id} openRun={id => go('runs', id)}/>}
          {view === 'computer' && <Computer/>}
          {view === 'knowledge' && <ProjectKnowledge projectId={project.id}/>}
          {view === 'extensions' && <ExtensionsView projectId={project.id}/>}
          {view === 'settings' && <PreferencesView projectId={project.id} conversationId={conversationId} onEditWorkspace={() => editProject(project)} openComputer={() => go('computer')}/>}
        </div>}
    </main>
    {editor && <ProjectEditor initial={editor} close={() => setEditor(null)} saved={projectSaved}/>}
    {search && <CommandPalette projects={allProjects} defaultId={defaultId} openConversation={openConversation} close={() => setSearch(false)}
      commands={[
        ...(project ? [{ id: 'new', label: '新建任务', hint: project.name, run: () => openConversation(null, project.id) }] : []),
        { id: 'project', label: '新建项目', hint: '', run: () => editProject() },
        ...destinations.map(item => ({ id: item.id, label: item.label, hint: '', run: () => go(item.id) })),
      ]}/>}
  </div>
}
