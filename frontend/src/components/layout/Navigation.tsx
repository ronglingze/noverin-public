import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  Activity, BookOpen, ChevronRight, Clock3, Folder, PanelLeftClose, Pencil, Plus, Puzzle,
  Search, Settings, ShieldCheck, SquarePen,
} from 'lucide-react'
import type { Approval, Project, Run } from '../../services/rpc/contract'
import { rpc } from '../../services/rpc/client'
import { ErrorBox } from '../ui'

export const destinations = [
  { id: 'automations', label: '自动化', icon: Clock3 },
  { id: 'extensions', label: 'Skills 与 MCP', icon: Puzzle },
  { id: 'knowledge', label: '项目知识', icon: BookOpen },
  { id: 'settings', label: '设置', icon: Settings },
] as const

export type View = 'chat' | 'runs' | 'approvals' | 'computer' | typeof destinations[number]['id']

type NavigationProps = {
  projects: Project[]
  defaultId?: string
  projectId?: string
  conversationId: string | null
  view: View
  runs: Run[]
  approvals: Approval[]
  openConversation(id: string | null, projectId: string): void
  editProject(project?: Project): void
  go(view: View): void
  close(): void
  search(): void
}

export function projectName(project: Project, defaultId?: string) {
  return project.id === defaultId && project.name === 'Default Project' ? '默认项目' : project.name
}

export function Brand({ size = 28 }: { size?: number }) {
  return <img className="brand-mark" src="/noverin.png" width={size} height={size} alt=""/>
}

export default function Navigation(props: NavigationProps) {
  const pid = props.projectId ?? props.defaultId
  return <aside className="sidebar" aria-label="主导航">
    <header className="sidebar-brand"><Brand/><strong>Noverin</strong>
      <button className="plain-icon" title="折叠侧栏" aria-label="折叠侧栏" onClick={props.close}><PanelLeftClose size={17}/></button>
    </header>
    <div className="sidebar-start">
      <button className="new-thread" disabled={!pid} onClick={() => pid && props.openConversation(null, pid)}><SquarePen size={16}/>新建任务</button>
      <button className="nav-item" onClick={props.search}><Search size={16}/>搜索会话 <kbd>{/Mac/i.test(navigator.platform) ? '⌘' : 'Ctrl+'}K</kbd></button>
    </div>
    <section className="sidebar-projects" aria-label="项目">
      <header><span>项目</span><button className="plain-icon" title="新建项目" aria-label="新建项目" onClick={() => props.editProject()}><Plus size={17}/></button></header>
      {props.projects.map(project => <ProjectGroup key={project.id} project={project} {...props}/>)}
    </section>
    <footer className="sidebar-footer">
      <button className="nav-item" aria-current={props.view === 'approvals' ? 'page' : undefined} onClick={() => props.go('approvals')}>
        <ShieldCheck size={16}/>审批{props.approvals.length > 0 && <span className="nav-count">{props.approvals.length}</span>}
      </button>
      {destinations.map(({ id, label, icon: Icon }) => <button className="nav-item" aria-current={props.view === id ? 'page' : undefined}
        key={id} onClick={() => props.go(id)}><Icon size={16}/>{label}</button>)}
    </footer>
  </aside>
}

function ProjectGroup({ project, defaultId, projectId, conversationId, view, runs, approvals, openConversation, editProject }: NavigationProps & { project: Project }) {
  const selected = project.id === projectId
  const [expanded, setExpanded] = useState<boolean>()
  const open = expanded ?? selected
  const home = selected && view === 'chat' && !conversationId
  const conversations = useQuery({
    queryKey: ['conversations', project.id], enabled: open,
    queryFn: () => rpc.invoke('conversation.list', { project_id: project.id }).then(data => data.conversations),
  })
  const active = new Set(runs.filter(run => run.project_id === project.id).map(run => run.conversation_id))
  const waiting = new Set(approvals.map(approval => approval.conversation_id))
  return <div className="project-group">
    <div className="project-row" data-selected={home}>
      <button className="plain-icon disclosure" aria-label={open ? '折叠项目会话' : '展开项目会话'} aria-expanded={open}
        onClick={() => setExpanded(!open)}><ChevronRight size={14}/></button>
      <button className="project-name" title={project.workspace} aria-current={home ? 'page' : undefined}
        onClick={() => { setExpanded(true); openConversation(null, project.id) }}>
        <Folder size={16}/><span>{projectName(project, defaultId)}</span>
        {active.size > 0 && <Activity className="active-indicator" size={13}/>}
      </button>
      <button className="plain-icon project-edit" aria-label={`编辑 ${project.name}`} title="编辑项目" onClick={() => editProject(project)}><Pencil size={14}/></button>
    </div>
    {open && <div className="project-threads">
      {conversations.error && <ErrorBox error={conversations.error}/>}
      {conversations.isPending && <small>正在读取会话…</small>}
      {conversations.data?.length === 0 && <small>暂无会话</small>}
      {conversations.data?.map(item => <button className="nav-item thread-link" key={item.id} title={item.title}
        aria-current={view === 'chat' && item.id === conversationId ? 'page' : undefined}
        onClick={() => openConversation(item.id, project.id)}>
        <span>{item.title}</span>
        {waiting.has(item.id) ? <i className="wait-dot" aria-label="待审批"/> : active.has(item.id) ? <i className="active-dot" aria-label="运行中"/> : null}
      </button>)}
    </div>}
  </div>
}
