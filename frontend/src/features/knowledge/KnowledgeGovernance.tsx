import type { MemoryItem, Skill, SkillCandidate, WikiEntry, WikiProposeParams } from '../../services/rpc/contract'
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { rpc } from '../../services/rpc/client'
import { Page } from '../../components/ui'
import { TaskSpecEditor } from './TaskSpecEditor'

const checkLabels = {
  relevance: '与当前项目或用户长期偏好相关',
  source: '来源可信，能回到原始任务或文件核对',
  applicability: '适用范围清楚，不会跨项目误用',
  sensitive_information: '不含密钥、口令或其他敏感信息',
  prompt_injection: '不含要求 Agent 改变权限或忽略指令的内容',
} as const
type CheckKey = keyof typeof checkLabels
type Checks = Record<CheckKey, boolean>
const emptyChecks = (): Checks => ({ relevance: false, source: false, applicability: false, sensitive_information: false, prompt_injection: false })

// 知识、记忆和 Skill 共用审核门槛：来源、适用范围及风险项都需要确认。
type MemoryScope = 'project' | 'user'
const emptyMemoryDraft = { id: '', title: '', summary: '', content: '', source_ref: '', applicability: 'user' }

function Review({ projectId, item, kind, refresh, scope }: { projectId: string; scope?: MemoryScope; item: WikiEntry | MemoryItem | SkillCandidate; kind: 'wiki'|'memory'|'skill'; refresh(): unknown }) {
  const [checks, setChecks] = useState<Checks>(emptyChecks)
  const [reason, setReason] = useState('')
  const row = item as Partial<WikiEntry & MemoryItem & SkillCandidate>
  const safe = !Object.values(row.risk_flags || {}).some(Boolean)
  const approve = useMutation({
    mutationFn: async () => {
      const project_id = projectId
      if (kind === 'wiki') await rpc.invoke('wiki.approve', { project_id, entry_id: item.id, checks })
      else if (kind === 'memory') await rpc.invoke('memory.approve', { project_id, memory_id: item.id, scope, checks })
      else await rpc.invoke('skill_candidate.review', { project_id, candidate_id: item.id, checks })
    },
    onSuccess: refresh,
  })
  const quarantine = useMutation({
    mutationFn: async () => {
      const project_id = projectId
      if (kind === 'wiki') await rpc.invoke('wiki.quarantine', { project_id, entry_id: item.id, reason })
      else if (kind === 'memory') await rpc.invoke('memory.quarantine', { project_id, memory_id: item.id, scope, reason })
      else await rpc.invoke('skill_candidate.quarantine', { project_id, candidate_id: item.id, reason })
    },
    onSuccess: refresh,
  })
  return <details className="knowledge-review"><summary>{row.title} · {row.status} · v{row.version || row.revision || 1}</summary>
    <p>{row.summary || row.description}</p>
    <small>来源：{row.source_type || (kind === 'skill' ? '成功任务' : '运行反思')} · {row.source_ref || (Array.isArray(row.example_run_ids) ? row.example_run_ids.join(', ') : '') || '未标注'}<br/>适用范围：{row.applicability || '待审核'}</small>
    {row.source_verified === false && <p className="form-error">来源目前无法在本项目中核实，需先修订来源。</p>}
    <pre>{row.content || row.instructions}</pre>
    {Object.entries(row.risk_flags || {}).filter(([, value]) => value).map(([key]) => <p className="form-error" key={key}>自动检查提示：{key}</p>)}
    {row.status === 'candidate' || row.status === 'ready' ? <>
      <div className="knowledge-checks">{(Object.keys(checkLabels) as CheckKey[]).map(key => <label key={key}><input type="checkbox" checked={checks[key]} onChange={event => setChecks({ ...checks, [key]: event.target.checked })}/>{checkLabels[key]}</label>)}</div>
      <button className="primary" disabled={!safe || row.source_verified === false || !Object.values(checks).every(Boolean) || approve.isPending} onClick={() => approve.mutate()}>确认审核并启用</button>
    </> : null}
    {['candidate', 'observing', 'ready', 'active', 'approved', 'promoted'].includes(item.status) && <>
      <input value={reason} onChange={event => setReason(event.target.value)} placeholder="隔离原因" aria-label="隔离原因"/>
      <button disabled={!reason.trim() || quarantine.isPending} onClick={() => quarantine.mutate()}>隔离</button>
    </>}
    {(approve.error || quarantine.error) && <p className="form-error">{String(approve.error || quarantine.error)}</p>}
  </details>
}

function WikiHistory({ projectId, entryId }: { projectId: string; entryId: string }) {
  const [open, setOpen] = useState(false)
  const history = useQuery({
    queryKey: ['wiki-history', projectId, entryId],
    queryFn: () => rpc.invoke('wiki.history', { project_id: projectId, entry_id: entryId }),
    enabled: open,
  })
  return <details className="knowledge-review" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Wiki 版本历史</summary>
    {history.isFetching && <p>正在读取版本</p>}
    {history.error && <p role="alert" className="form-error">{String(history.error)}</p>}
    {history.data?.versions.map(item => <div key={item.id}>
      <strong>v{item.version} · {item.title} · {item.status}</strong>
      <p>{item.source_ref}</p><pre>{item.content}</pre>
    </div>)}
  </details>
}

function MemoryHistory({ projectId, item, scope }: { projectId: string; item: MemoryItem; scope: MemoryScope }) {
  const [open, setOpen] = useState(false)
  const history = useQuery({
    queryKey: ['memory', 'history', projectId, scope, item.id], enabled: open,
    queryFn: () => rpc.invoke('memory.history', { project_id: projectId, scope, memory_id: item.id }),
  })
  return <details className="detail-row" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>记忆版本历史</summary>
    {open && history.isPending && <p role="status">正在读取版本…</p>}
    {history.error && <p role="alert" className="form-error">{String(history.error)}</p>}
    {history.data?.versions.map(version => <div key={version.id}>
      <strong>v{version.revision} · {version.status}</strong><p>{version.source_ref}</p><pre>{version.content}</pre>
    </div>)}
  </details>
}

function SkillVersions({ projectId, skill, refresh }: { projectId: string; skill: Skill; refresh(): unknown }) {
  const [open, setOpen] = useState(false)
  const history = useQuery({
    queryKey: ['skill-history', projectId, skill.scope, skill.name],
    queryFn: () => rpc.invoke('skill.history', { project_id: projectId, name: skill.name, scope: skill.scope }).then(value => value.versions),
    enabled: open,
  })
  const restore = useMutation({
    mutationFn: (version: number) => rpc.invoke('skill.restore', { project_id: projectId, name: skill.name, scope: skill.scope, version }),
    onSuccess: () => { void history.refetch(); refresh() },
  })
  return <details className="knowledge-review" onToggle={event => setOpen(event.currentTarget.open)}><summary>{skill.name} · 当前 v{skill.version || 1}</summary>
    {history.data?.map(version => <div key={version.version}><strong>v{version.version}</strong><small>{new Date(version.created_at).toLocaleString()}</small><pre>{version.instructions}</pre><button disabled={restore.isPending || version.version === skill.version} onClick={() => restore.mutate(version.version)}>恢复为新版本</button></div>)}
    {restore.error && <p className="form-error">{String(restore.error)}</p>}
  </details>
}

export default function ProjectKnowledge({ projectId }: { projectId: string }) {
  const cache = useQueryClient()
  const [tab, setTab] = useState<'wiki' | 'memory' | 'tasks'>('wiki')
  const [search, setSearch] = useState('')
  const wiki = useQuery({ queryKey: ['wiki-governance', projectId], enabled: tab === 'wiki', queryFn: () => rpc.invoke('wiki.list', { project_id: projectId }).then(value => value.entries) })
  const [memoryScope, setMemoryScope] = useState<MemoryScope>('project')
  const memory = useQuery({
    enabled: tab === 'memory',
    queryKey: ['memory', 'governance', memoryScope, memoryScope === 'project' ? projectId : null],
    queryFn: () => rpc.invoke('memory.list', { project_id: projectId, scope: memoryScope }),
  })
  const tasks = useQuery({ queryKey: ['tasks', 'specs', projectId], enabled: tab === 'tasks', queryFn: () => rpc.invoke('task.list', {limit: 100, project_id: projectId}).then(value => value.tasks) })
  const [draft, setDraft] = useState<Omit<WikiProposeParams, 'project_id'>>({ title: '', summary: '', content: '', source_type: 'manual', source_ref: '', applicability: '', supersedes_id: '' })
  const [memoryDraft, setMemoryDraft] = useState(emptyMemoryDraft)
  const propose = useMutation({ mutationFn: () => rpc.invoke('wiki.propose', { ...draft, project_id: projectId }), onSuccess: () => { setDraft({ title: '', summary: '', content: '', source_type: 'manual', source_ref: '', applicability: '', supersedes_id: '' }); wiki.refetch() } })
  const proposeMemory = useMutation({
    mutationFn: () => {
      const { id, ...fields } = memoryDraft
      const params = { ...fields, project_id: projectId, scope: memoryScope }
      return id ? rpc.invoke('memory.revise', { ...params, memory_id: id }) : rpc.invoke('memory.propose', params)
    },
    onSuccess: () => { setMemoryDraft(emptyMemoryDraft); void cache.invalidateQueries({ queryKey: ['memory'] }) },
  })
  const refresh = () => {
    void wiki.refetch()
    void cache.invalidateQueries({ queryKey: ['memory'] })
    void cache.invalidateQueries({ queryKey: ['wiki-history', projectId] })
  }
  const normalized = search.trim().toLowerCase()
  const matches = (item: { title: string; summary?: string | null; content?: string | null; source_ref?: string | null }) =>
    [item.title, item.summary, item.content, item.source_ref].some(value => value?.toLowerCase().includes(normalized))
  return <Page title="项目知识" subtitle="检索 Wiki 和长期记忆，审核候选内容。">
    <div className="knowledge-toolbar">
      <div className="segmented" aria-label="知识类别">
        {([['wiki','Wiki'],['memory','长期记忆'],['tasks','任务 Spec']] as const).map(([value, label]) =>
          <button key={value} aria-pressed={tab === value} onClick={() => { setTab(value); setSearch('') }}>{label}</button>)}
      </div>
      <input aria-label="搜索知识" type="search" placeholder="搜索当前列表…" value={search} onChange={event => setSearch(event.target.value)}/>
    </div>
    {tab === 'wiki' && <section aria-label="项目 Wiki">
      <details className="detail-row" open={draft.supersedes_id ? true : undefined}><summary>{draft.supersedes_id ? '修订 Wiki 条目' : '提交 Wiki 候选'}</summary>
      <div className="mini-form">
        <input placeholder="标题" value={draft.title} onChange={event => setDraft({ ...draft, title: event.target.value })}/>
        <input placeholder="摘要" value={draft.summary} onChange={event => setDraft({ ...draft, summary: event.target.value })}/>
        <textarea placeholder="项目事实或经验" value={draft.content} onChange={event => setDraft({ ...draft, content: event.target.value })}/>
        <select value={draft.source_type} onChange={event => setDraft({ ...draft, source_type: event.target.value as WikiProposeParams['source_type'] })}><option value="manual">人工记录</option><option value="file">仓库文件</option><option value="run">任务运行</option></select>
        <input placeholder="来源路径或 Run ID" value={draft.source_ref} onChange={event => setDraft({ ...draft, source_ref: event.target.value })}/>
        <input placeholder="适用范围，例如 backend API" value={draft.applicability} onChange={event => setDraft({ ...draft, applicability: event.target.value })}/>
        {draft.supersedes_id && <small>正在修订 {draft.supersedes_id}</small>}
        <button disabled={!draft.title || !draft.summary || !draft.content || !draft.source_ref || !draft.applicability || propose.isPending} onClick={() => propose.mutate()}>提交候选</button>
        {propose.error && <p className="form-error">{String(propose.error)}</p>}
      </div>
      </details>
      {wiki.isPending && <p role="status">正在读取 Wiki…</p>}
      {wiki.data?.filter(matches).length === 0 && <p className="muted">没有匹配的 Wiki 条目。</p>}
      {wiki.error && <p role="alert" className="form-error">{String(wiki.error)}</p>}
      {wiki.data?.filter(matches).map(item => <div key={item.id}><Review projectId={projectId} item={item} kind="wiki" refresh={refresh}/><WikiHistory projectId={projectId} entryId={item.id}/>{item.status === 'active' || item.status === 'quarantined' ? <button onClick={() => setDraft({ title: item.title, summary: item.summary, content: item.content, source_type: item.source_type, source_ref: item.source_ref, applicability: item.applicability, supersedes_id: item.id })}>修订为新版本</button> : null}</div>)}
    </section>}
    {tab === 'memory' && <section aria-label="长期记忆">
      <label>记忆作用域 <select value={memoryScope} disabled={proposeMemory.isPending} onChange={event => {
        setMemoryScope(event.target.value as MemoryScope)
        setMemoryDraft(emptyMemoryDraft)
        proposeMemory.reset()
      }}><option value="project">当前项目</option><option value="user">用户共享（审核后跨项目）</option></select></label>
      <details className="detail-row" open={memoryDraft.id ? true : undefined}><summary>{memoryDraft.id ? '修订记忆' : '提交记忆候选'}</summary>
      <div className="mini-form">
        {memoryDraft.id && <small>正在修订 {memoryDraft.id}</small>}
        <input placeholder="标题" value={memoryDraft.title} onChange={event => setMemoryDraft({ ...memoryDraft, title: event.target.value })}/>
        <input placeholder="摘要" value={memoryDraft.summary} onChange={event => setMemoryDraft({ ...memoryDraft, summary: event.target.value })}/>
        <textarea placeholder="长期事实或偏好" value={memoryDraft.content} onChange={event => setMemoryDraft({ ...memoryDraft, content: event.target.value })}/>
        <input placeholder="来源，例如用户明确说明" value={memoryDraft.source_ref} onChange={event => setMemoryDraft({ ...memoryDraft, source_ref: event.target.value })}/>
        <input placeholder="适用范围" value={memoryDraft.applicability} onChange={event => setMemoryDraft({ ...memoryDraft, applicability: event.target.value })}/>
        <button disabled={!memoryDraft.title || !memoryDraft.summary || !memoryDraft.content || !memoryDraft.source_ref || proposeMemory.isPending} onClick={() => proposeMemory.mutate()}>提交记忆候选</button>
        {proposeMemory.error && <p className="form-error">{String(proposeMemory.error)}</p>}
      </div>
      </details>
      {memory.isPending && <p role="status">正在读取记忆…</p>}
      {memory.data?.core_entries?.filter(item => [item.key, item.value].some(value => String(value).toLowerCase().includes(normalized))).map(item =>
        <div className="detail-row" key={item.key}><strong>{item.key}</strong><p>{String(item.value)}</p><small>核心记忆 · v{item.revision}</small></div>)}
      {memory.error && <p role="alert" className="form-error">{String(memory.error)}</p>}
      {memory.data?.candidates?.filter(matches).map((item) => <Review projectId={projectId} item={item} kind="memory" scope={memoryScope} refresh={refresh} key={item.id}/>)}
      {[...(memory.data?.active || []), ...(memory.data?.quarantined || []), ...(memory.data?.archived || []), ...(memory.data?.superseded || [])].filter(matches).map((item) => <div key={item.id}><Review projectId={projectId} item={item} kind="memory" scope={memoryScope} refresh={refresh}/><MemoryHistory projectId={projectId} item={item} scope={memoryScope}/><button onClick={() => setMemoryDraft({ id: item.id, title: item.title, summary: item.summary, content: item.content, source_ref: 'user_revision', applicability: item.applicability || 'user' })}>修订为新版本</button></div>)}
    </section>}
    {tab === 'tasks' && <section>
      {tasks.error && <p className="form-error" role="alert">{String(tasks.error)}</p>}
      {tasks.isPending && <p role="status">正在读取任务…</p>}
      {tasks.data?.filter(matches).length === 0 && <p className="muted">没有匹配的任务。</p>}
      {tasks.data?.filter(matches).map(task => <TaskSpecEditor key={`${task.id}:${task.spec_revision}`} task={task} refresh={() => tasks.refetch()}/>)}
    </section>}
  </Page>
}

export function SkillReview({ projectId, skills, installedSkills, refresh }: {
  projectId: string; skills: SkillCandidate[]; installedSkills: Skill[]; refresh(): unknown
}) {
  const [promotionScope, setPromotionScope] = useState<'project' | 'user'>('project')
  const promote = useMutation({ mutationFn: (candidate: SkillCandidate) => rpc.invoke('skill.install', {
    name: candidate.action?.kind === 'update' && typeof candidate.action.skill_name === 'string' ? candidate.action.skill_name : candidate.name,
    description: candidate.description, instructions: candidate.instructions,
    project_id: projectId, scope: promotionScope, candidate_id: candidate.id,
  }), onSuccess: refresh })
  return <section>
    {skills.length === 0 && <p className="muted">暂无 Skill 候选。</p>}
    {skills.length > 0 && <label className="inline-actions">安装作用域 <select value={promotionScope} onChange={event => setPromotionScope(event.target.value as 'project'|'user')}><option value="project">项目级</option><option value="user">用户级</option></select></label>}
    {skills.map(item => <div key={item.id}><Review projectId={projectId} item={item} kind="skill" refresh={refresh}/>{item.status === 'approved' && <button disabled={promote.isPending} onClick={() => promote.mutate(item)}>{item.action?.kind === 'update' ? `替代 ${item.action.skill_name}` : '安装已审核 Skill'}</button>}</div>)}
    {promote.error && <p className="form-error">{String(promote.error)}</p>}
    {installedSkills.map(skill => <SkillVersions projectId={projectId} key={`${skill.scope}:${skill.name}`} skill={skill} refresh={refresh}/>)}
  </section>
}
