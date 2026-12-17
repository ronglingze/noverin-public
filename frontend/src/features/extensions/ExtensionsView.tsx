import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Plus, Trash2 } from 'lucide-react'
import { Busy, ErrorBox, Page, Status } from '../../components/ui'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../../components/ui/tabs'
import { useConfirmAction } from '../../components/ui/ConfirmDialog'
import { SkillReview } from '../knowledge/KnowledgeGovernance'
import { rpc } from '../../services/rpc/client'
import type { ExtensionListResult, ImportPlan, McpAddParams, McpSandbox, Skill } from '../../services/rpc/contract'

export default function ExtensionsView({ projectId }: { projectId: string }) {
  const query = useQueryClient()
  const extensions = useQuery({
    queryKey: ['extensions', projectId],
    queryFn: () => rpc.invoke('extension.list', { project_id: projectId }),
    refetchInterval: 15000,
  })
  const refresh = () => Promise.all([
    query.invalidateQueries({ queryKey: ['extensions'] }),
    query.invalidateQueries({ queryKey: ['model-settings'] }),
  ])
  return <Page title="Skills 与 MCP" subtitle="管理可复用指令和外部工具服务。">
    {extensions.error && <ErrorBox error={extensions.error}/>}
    {extensions.isPending && <Busy/>}
    {extensions.data && <ExtensionManager projectId={projectId} data={extensions.data} refresh={refresh}/>}
  </Page>
}

type Refresh = () => Promise<unknown>

function ExtensionManager({ projectId, data, refresh }: { projectId: string; data: ExtensionListResult; refresh: Refresh }) {
  return <Tabs defaultValue="skills">
    <TabsList aria-label="扩展类型">
      <TabsTrigger value="skills">已安装 Skill</TabsTrigger>
      <TabsTrigger value="mcp">MCP Servers</TabsTrigger>
      <TabsTrigger value="review">Skill 审核与版本</TabsTrigger>
      <TabsTrigger value="import">导入</TabsTrigger>
    </TabsList>
    <TabsContent className="extension-list" value="skills"><InstalledSkills projectId={projectId} data={data} refresh={refresh}/></TabsContent>
    <TabsContent className="extension-list" value="mcp"><McpServers data={data.mcp} refresh={refresh}/></TabsContent>
    <TabsContent className="extension-list" value="review">
      <SkillReview projectId={projectId} skills={data.skill_candidates} installedSkills={data.skills} refresh={refresh}/>
    </TabsContent>
    <TabsContent className="extension-list" value="import"><ExtensionImport projectId={projectId} refresh={refresh}/></TabsContent>
  </Tabs>
}

function InstalledSkills({ projectId, data, refresh }: { projectId: string; data: ExtensionListResult; refresh: Refresh }) {
  const confirm = useConfirmAction()
  const [skill, setSkill] = useState({ name: '', description: '', instructions: '', scope: 'project' as Skill['scope'] })
  const install = useMutation({
    mutationFn: () => rpc.invoke('skill.install', { ...skill, project_id: projectId }),
    onSuccess: () => { setSkill({ ...skill, name: '', description: '', instructions: '' }); return refresh() },
  })
  const toggle = useMutation({
    mutationFn: (item: Skill) => rpc.invoke('skill.set_enabled', { project_id: projectId, name: item.name, scope: item.scope, enabled: !item.enabled }),
    onSuccess: refresh,
  })
  const remove = useMutation({
    mutationFn: (item: Skill) => rpc.invoke('skill.delete', { project_id: projectId, name: item.name, scope: item.scope }),
    onSuccess: refresh,
  })
  async function deleteSkill(item: Skill) {
    if (await confirm({
      title: `删除 Skill “${item.name}”？`, message: '这项 Skill 将从当前作用域移除。', confirmLabel: '删除 Skill', destructive: true,
    })) remove.mutate(item)
  }
  return <>
    {data.skill_diagnostics.length > 0 && <div className="diagnostic-list">
      <AlertTriangle size={17}/><div><strong>Skill 诊断</strong>
        {data.skill_diagnostics.map(item => <p key={`${item.scope}:${item.name}`}>{item.name} · {item.error}</p>)}
      </div>
    </div>}
    {data.skills.length === 0 && <p className="muted">暂无已安装的 Skill。</p>}
    <p className="field-note">用户级 Skill 可跨项目复用。同名时优先使用已启用的项目级 Skill。</p>
    {data.skills.map(item => <div className="extension-row" key={`${item.scope}:${item.name}`}>
      <div><strong>{item.name}</strong><small>{item.scope === 'user' ? '用户级' : '项目级'} · {item.description}</small>
        <small>{item.location}</small></div>
      <div className="row-actions">
        <button disabled={toggle.isPending || remove.isPending} onClick={() => toggle.mutate(item)}>{item.enabled ? '停用' : '启用'}</button>
        <button disabled={toggle.isPending || remove.isPending} className="danger" aria-label={`删除 Skill ${item.name}`}
          onClick={() => void deleteSkill(item)}><Trash2 size={13}/></button>
      </div>
    </div>)}
    {(toggle.error || remove.error) && <ErrorBox error={toggle.error || remove.error}/>}
    <details className="detail-row"><summary>新增 Skill</summary>
      <form className="mini-form" onSubmit={event => { event.preventDefault(); if (!install.isPending) install.mutate() }}>
        <input aria-label="Skill 名称" placeholder="Skill 名称" value={skill.name} onChange={e => setSkill({ ...skill, name: e.target.value })} required/>
        <input aria-label="说明" placeholder="说明" value={skill.description} onChange={e => setSkill({ ...skill, description: e.target.value })}/>
        <select aria-label="安装 Skill 作用域" value={skill.scope} onChange={e => setSkill({ ...skill, scope: e.target.value as Skill['scope'] })}>
          <option value="project">项目级</option><option value="user">用户级</option>
        </select>
        <textarea aria-label="Skill 指令" placeholder="Skill 指令" value={skill.instructions} onChange={e => setSkill({ ...skill, instructions: e.target.value })} required/>
        <button className="primary" disabled={!skill.name.trim() || !skill.instructions.trim() || install.isPending}>安装 Skill</button>
        {install.error && <ErrorBox error={install.error}/>}
      </form>
    </details>
  </>
}

const mcpDefaults = {
  name: '', command: '', args: '', cwd: '', env: '',
  permission: 'human_approval' as NonNullable<McpAddParams['permission']>,
  filesystem: 'workspace' as NonNullable<McpSandbox['filesystem']>,
  network: 'denied' as NonNullable<McpSandbox['network']>,
  readableRoots: '', writableRoots: '', domains: '',
}

function McpServers({ data, refresh }: { data: ExtensionListResult['mcp']; refresh: Refresh }) {
  const confirm = useConfirmAction()
  const [draft, setDraft] = useState(mcpDefaults)
  const values = (input: string) => input.split(/\r?\n|,/).map(value => value.trim()).filter(Boolean)
  const env = Object.fromEntries(draft.env.split(/\r?\n/).flatMap(line => {
    const separator = line.indexOf('=')
    const key = separator > 0 ? line.slice(0, separator).trim() : ''
    return key ? [[key, line.slice(separator + 1)]] : []
  }))
  const payload: McpAddParams = {
    name: draft.name.trim(), command: draft.command.trim(), cwd: draft.cwd.trim() || null,
    args: draft.args.split(/\r?\n/).map(value => value.trim()).filter(Boolean),
    env, enabled: true, permission: draft.permission,
    sandbox: {
      filesystem: draft.filesystem, network: draft.network,
      readable_roots: values(draft.readableRoots), writable_roots: values(draft.writableRoots), allowed_domains: values(draft.domains),
    },
  }
  const add = useMutation({
    mutationFn: () => rpc.invoke('mcp.add', payload),
    onSuccess: () => { setDraft(mcpDefaults); return refresh() },
  })
  const toggle = useMutation({
    mutationFn: ({ name, enabled }: { name: string; enabled: boolean }) => rpc.invoke('mcp.set_enabled', { name, enabled }),
    onSuccess: refresh,
  })
  const remove = useMutation({ mutationFn: (name: string) => rpc.invoke('mcp.delete', { name }), onSuccess: refresh })
  async function deleteServer(name: string) {
    if (await confirm({
      title: `删除 MCP Server “${name}”？`, message: '此服务器的配置将从 Host 移除。', confirmLabel: '删除 Server', destructive: true,
    })) remove.mutate(name)
  }
  return <>
    {data.servers.length === 0 && <p className="muted">暂无 MCP Server。</p>}
    {data.restart_required && <p className="field-note">在「设置」中重启 Host 服务以应用配置。</p>}
    {data.servers.map(server => <div className="extension-row" key={server.name}>
      <div>
        <strong>{server.name}</strong><small>{server.command} {server.args?.join(' ')} · {server.sandbox_backend}</small>
        {server.error && <small className="form-error">{server.error}</small>}
        <small>{server.tool_names.length} 个工具 · 重启 {server.restart_count} 次</small>
        <details><summary>工具与配置</summary>
          {server.tool_names.length ? <ul>{server.tool_names.map(name => <li key={name}><code>{name}</code></li>)}</ul>
            : <p>当前没有发现工具。</p>}
          <pre>{JSON.stringify({ cwd: server.cwd, args: server.args, permission: server.permission, sandbox: server.sandbox, env_names: server.env_names }, null, 2)}</pre>
        </details>
      </div>
      <div className="row-actions">
        <Status value={server.state}/>
        <button disabled={toggle.isPending || remove.isPending} onClick={() => toggle.mutate({ name: server.name, enabled: !server.enabled })}>
          {server.enabled ? '停用' : '启用'}
        </button>
        <button disabled={toggle.isPending || remove.isPending} className="danger" aria-label={`删除 MCP ${server.name}`}
          onClick={() => void deleteServer(server.name)}><Trash2 size={13}/></button>
      </div>
    </div>)}
    {(toggle.error || remove.error) && <ErrorBox error={toggle.error || remove.error}/>}
    <details className="detail-row"><summary>新增 MCP Server</summary>
      <form className="mini-form" onSubmit={event => { event.preventDefault(); if (!add.isPending) add.mutate() }}>
        <input aria-label="Server 名称" placeholder="Server 名称" value={draft.name} onChange={e => setDraft({ ...draft, name: e.target.value })} required/>
        <input aria-label="命令" placeholder="命令" value={draft.command} onChange={e => setDraft({ ...draft, command: e.target.value })} required/>
        <textarea aria-label="命令参数" placeholder="参数，每行一个" value={draft.args} onChange={e => setDraft({ ...draft, args: e.target.value })}/>
        <input aria-label="工作目录" placeholder="工作目录（可选）" value={draft.cwd} onChange={e => setDraft({ ...draft, cwd: e.target.value })}/>
        <textarea aria-label="环境变量" placeholder="环境变量，每行 NAME=value" value={draft.env} onChange={e => setDraft({ ...draft, env: e.target.value })}/>
        <div className="mcp-options">
          <label>工具调用权限<select value={draft.permission} onChange={e => setDraft({ ...draft, permission: e.target.value as typeof draft.permission })}>
            <option value="human_approval">人工审批</option><option value="allowed">允许</option><option value="forbidden">禁止</option>
          </select></label>
          <label>文件系统<select value={draft.filesystem} onChange={e => setDraft({ ...draft, filesystem: e.target.value as typeof draft.filesystem })}>
            <option value="workspace">仅工作区</option><option value="readonly">只读</option><option value="host">主机</option>
          </select></label>
          <label>网络<select value={draft.network} onChange={e => setDraft({ ...draft, network: e.target.value as typeof draft.network })}>
            <option value="denied">禁止</option><option value="allowed_domains">仅允许域名</option><option value="allowed">允许</option>
          </select></label>
        </div>
        <textarea aria-label="可读目录" placeholder="可读目录（逗号或换行分隔）" value={draft.readableRoots} onChange={e => setDraft({ ...draft, readableRoots: e.target.value })}/>
        <textarea aria-label="可写目录" placeholder="可写目录（逗号或换行分隔）" value={draft.writableRoots} onChange={e => setDraft({ ...draft, writableRoots: e.target.value })}/>
        <textarea aria-label="允许域名" placeholder="允许域名（逗号或换行分隔）" value={draft.domains} onChange={e => setDraft({ ...draft, domains: e.target.value })}/>
        <details><summary>配置预览</summary><pre>{JSON.stringify({ ...payload, env_names: Object.keys(env), env: undefined }, null, 2)}</pre></details>
        <button className="primary" disabled={!payload.name || !payload.command || add.isPending}>添加 MCP</button>
        {add.error && <ErrorBox error={add.error}/>}
      </form>
    </details>
  </>
}

function ExtensionImport({ projectId, refresh }: { projectId: string; refresh: Refresh }) {
  const [source, setSource] = useState('')
  const [scope, setScope] = useState<Skill['scope']>('project')
  const [plan, setPlan] = useState<ImportPlan | null>(null)
  const params = { project_id: projectId, input: source.trim(), skill_scope: scope, mcp_permission: 'human_approval' as const }
  const preview = useMutation({
    mutationFn: () => rpc.invoke('extension.import.preview', params),
    onSuccess: result => setPlan(result.plan),
  })
  const apply = useMutation({
    mutationFn: (fingerprint: string) => rpc.invoke('extension.import.apply', { ...params, fingerprint, confirmed: true }),
    onSuccess: () => { setSource(''); setPlan(null); return refresh() },
  })
  const busy = preview.isPending || apply.isPending
  return <>
    <form className="import-row" onSubmit={event => { event.preventDefault(); if (!busy && params.input) preview.mutate() }}>
      <input aria-label="扩展来源" placeholder="扩展路径、GitHub URL 或 mcpServers JSON" value={source} disabled={busy}
        onChange={event => { setSource(event.target.value); setPlan(null) }}/>
      <select aria-label="导入 Skill 作用域" value={scope} disabled={busy}
        onChange={event => { setScope(event.target.value as Skill['scope']); setPlan(null) }}>
        <option value="project">项目级 Skill</option><option value="user">用户级 Skill</option>
      </select>
      <button disabled={!params.input || busy}><Plus size={14}/>预览导入</button>
    </form>
    {plan && <div className="import-plan">
      <strong>将执行 {plan.actions?.length ?? 0} 项变更</strong>
      <ul>{plan.actions?.map(action => <li key={action}>{action}</li>)}</ul>
      {plan.warnings?.map(warning => <p key={warning}>{warning}</p>)}
      <div className="row-actions">
        <button disabled={busy} onClick={() => setPlan(null)}>取消</button>
        <button className="primary" disabled={busy} onClick={() => apply.mutate(plan.fingerprint)}>确认并导入</button>
      </div>
    </div>}
    {(preview.error || apply.error) && <ErrorBox error={preview.error || apply.error}/>}
  </>
}
