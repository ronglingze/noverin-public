import type { ProviderInput, RoleSettings } from '../../services/rpc/contract'
import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { RefreshCw, RotateCcw } from 'lucide-react'
import { rpc } from '../../services/rpc/client'
import { Busy, ErrorBox, Status } from '../../components/ui'
import { useWorkbench, type Theme } from '../../stores/workbench'
import { ScopedSettings } from "./ScopedSettings"

function PreferencesView({ projectId, conversationId, onEditWorkspace, openComputer }: { projectId: string; conversationId: string | null; onEditWorkspace(): void; openComputer(): void }) {
  const query = useQueryClient()
  const { theme, setTheme } = useWorkbench()
  const info = useQuery({ queryKey: ['system', projectId], queryFn: () => rpc.invoke('system.info', { project_id: projectId }) })
  const settings = useQuery({ queryKey: ['model-settings'], queryFn: () => rpc.invoke('model_settings.get') })
  const [selectedProvider, setProvider] = useState<ProviderInput['provider']>()
  const provider = selectedProvider ?? settings.data?.default_provider ?? 'openai'
  const current = useMemo(() => settings.data?.providers?.find(p => p.provider === provider), [settings.data, provider])
  const [draft, setDraft] = useState<Partial<ProviderInput>>({})
  const [roles, setRoles] = useState<Partial<Record<'reflection' | 'maintenance' | 'summary' | 'skill_learning', RoleSettings>>>({})
  useEffect(() => { if (current) setDraft({ ...current, api_key: '' }) }, [current])
  useEffect(() => { if (settings.data) setRoles({ reflection: settings.data.reflection, maintenance: settings.data.maintenance, summary: settings.data.summary, skill_learning: settings.data.skill_learning }) }, [settings.data])

  const input = () => ({ provider, model: draft.model, base_url: draft.base_url || null, api_style: draft.api_style, context_window: draft.context_window, api_key: draft.api_key || undefined })
  const save = useMutation({
    mutationFn: () => rpc.invoke('model_settings.update', {
      default_provider: provider,
      providers: (settings.data?.providers ?? []).map(p => p.provider === provider ? input() : ({ provider: p.provider, model: p.model, base_url: p.base_url, api_style: p.api_style, context_window: p.context_window })),
      reflection: roles.reflection, maintenance: roles.maintenance, summary: roles.summary, skill_learning: roles.skill_learning,
    }),
    onSuccess: result => query.setQueryData(['model-settings'], result),
  })
  const test = useMutation({ mutationFn: () => rpc.invoke('model_settings.test', input()) })
  const restart = useMutation({ mutationFn: () => rpc.invoke('system.restart', {}), onSuccess: () => query.invalidateQueries() })

  return <section className="page">
    <header className="page-head"><div><h1>设置</h1><p>管理外观、默认模型和运行配置。</p></div></header>
    <div className="page-body"><div className="settings-grid">
      <section className="settings-section">
        <h2>外观</h2>
        <label className="inline-actions">主题 <select aria-label="主题" value={theme} onChange={event => setTheme(event.target.value as Theme)}>
          <option value="system">跟随系统</option><option value="light">浅色</option><option value="dark">深色</option>
        </select></label>
        <button onClick={openComputer}>电脑与系统权限</button>
      </section>
      {(info.error || settings.error) && <ErrorBox error={info.error || settings.error}/>}
      {settings.isPending && <Busy/>}
      <ScopedSettings projectId={projectId} conversationId={conversationId}/>
      <section className="settings-section"><div className="section-heading"><h2>Host</h2>{settings.data?.restart_required&&<Status value="restart_required"/>}</div><dl>
        <dt>版本</dt><dd>{info.data?.version}</dd><dt>数据库</dt><dd className="mono">{info.data?.database}</dd>
        <dt>工作区</dt><dd className="mono">{info.data?.workspace} <button onClick={onEditWorkspace}>编辑</button></dd><dt>RPC 方法</dt><dd>{info.data?.rpc_methods?.length || 0}</dd>
        <dt>工作区沙箱</dt><dd>{info.data?.execution_capabilities?.workspace_sandbox==='unavailable'?'不可用：Shell 与默认 MCP 将拒绝启动':info.data?.execution_capabilities?.workspace_sandbox||'未知'}</dd>
      </dl>{settings.data?.restart_required&&<div className="restart-panel"><p>扩展配置已改变，需要重启 Host 内部服务才能生效。</p><button disabled={!settings.data?.can_restart||restart.isPending} onClick={()=>restart.mutate()}><RotateCcw size={14}/>{restart.isPending?'重启中':'安全重启服务'}</button>{!settings.data?.can_restart&&<small>有运行中的任务，完成或中断后才能重启。</small>}</div>}{restart.error&&<p className="form-error">{String(restart.error)}</p>}</section>
      <section className="settings-section"><h2>模型</h2>
        <div className="provider-tabs">{settings.data?.providers.map(p => <button className={provider === p.provider ? 'active' : ''} key={p.provider} onClick={() => setProvider(p.provider)}>{p.label}</button>)}</div>
        {current && <div className="form-grid">
          <label>模型<input value={draft.model || ''} onChange={e => setDraft({ ...draft, model: e.target.value })}/></label>
          <label>上下文窗口（token）<input type="number" min={2} value={draft.context_window ?? ''} placeholder="自动" onChange={e => setDraft({ ...draft, context_window: e.target.value ? Number(e.target.value) : null })}/></label>
          <label>Base URL<input value={draft.base_url || ''} onChange={e => setDraft({ ...draft, base_url: e.target.value })}/></label>
          <label>API 风格<select value={draft.api_style || 'chat_completions'} onChange={e => setDraft({ ...draft, api_style: e.target.value as ProviderInput['api_style'] })}><option value="chat_completions">Chat Completions</option><option value="responses">Responses</option><option value="anthropic_messages">Anthropic Messages</option></select></label>
          <label>API Key<input type="password" value={draft.api_key || ''} placeholder={current.configured ? '已配置（留空保持）' : '请输入 API Key'} onChange={e => setDraft({ ...draft, api_key: e.target.value })}/></label>
          <p className="field-note">密钥来源：{current.key_source==='dpapi'?'Windows DPAPI':current.key_source==='keychain'?'macOS Keychain':current.key_source==='environment'?'环境变量':'未配置'}</p>
          <div className="inline-actions"><button disabled={test.isPending || save.isPending} onClick={() => test.mutate()}>{test.isPending ? <RefreshCw size={14}/> : null}测试连接</button><button className="primary" disabled={save.isPending || test.isPending} onClick={() => save.mutate()}>保存并设为默认</button></div>
          {test.data && <><Status value={test.data.success ? 'available' : 'failed'}/>{test.data.error&&<p className="form-error">{test.data.error}</p>}</>} {save.error && <p className="form-error">{String(save.error)}</p>}
        </div>}
        <div className="role-settings"><h3>后台模型角色</h3>{(['reflection','maintenance','summary','skill_learning'] as const).map(role=>{const value=roles[role]||{};return <div className="role-row" key={role}><span><strong>{{reflection:'运行后反思',maintenance:'记忆维护',summary:'上下文摘要',skill_learning:'技能学习'}[role]}</strong><small>实际使用：{settings.data?.active_roles?.[role]?.provider||'—'} / {settings.data?.active_roles?.[role]?.model||'—'}</small></span><label><input type="checkbox" checked={value.enabled??true} onChange={e=>setRoles({...roles,[role]:{...value,enabled:e.target.checked}})}/>启用</label><label><input type="checkbox" checked={value.inherit_main??true} onChange={e=>setRoles({...roles,[role]:{...value,inherit_main:e.target.checked}})}/>继承主模型</label>{value.inherit_main===false&&<div className="role-override"><select aria-label={`${role} Provider`} value={value.provider||provider} onChange={e=>setRoles({...roles,[role]:{...value,provider:e.target.value as ProviderInput['provider']}})}>{settings.data?.providers.map((item)=><option key={item.provider} value={item.provider}>{item.label}</option>)}</select><input aria-label={`${role} 模型`} placeholder="模型名" value={value.model||''} onChange={e=>setRoles({...roles,[role]:{...value,model:e.target.value}})}/></div>}</div>})}</div>
      </section>

    </div></div>
  </section>
}

export default PreferencesView
