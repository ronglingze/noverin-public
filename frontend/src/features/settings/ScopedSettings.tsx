import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../../components/ui/tabs'
import type { ExecutionSettings } from '../../services/rpc/contract'
import { rpc } from '../../services/rpc/client'
import { settingsOptions } from '../conversations/ModelSelector'
import { ErrorBox } from '../../components/ui/index'

type Scope = 'application' | 'project' | 'conversation'
const providers = ['openai', 'deepseek', 'qwen', 'anthropic'] as const

export function ScopedSettings({ projectId, conversationId }: { projectId: string; conversationId: string | null }) {
  const cache = useQueryClient()
  const [scope, setScope] = useState<Scope>('project')
  const active = scope === 'conversation' && !conversationId ? 'project' : scope
  const params = active === 'application' ? { scope: active } : active === 'project'
    ? { scope: active, project_id: projectId } : { scope: active, conversation_id: conversationId }
  const options = settingsOptions(params)
  const settings = useQuery(options)
  const save = useMutation({
    mutationFn: (values: ExecutionSettings) => rpc.invoke('settings.update', { ...params, values }),
    onSuccess: result => cache.setQueryData(options.queryKey, result),
  })
  return <section className="settings-section span-2">
    <h2>运行配置</h2>
    <Tabs value={active} onValueChange={value => { save.reset(); setScope(value as Scope) }}>
      <TabsList aria-label="配置作用域">
        <TabsTrigger value="application">全局</TabsTrigger>
        <TabsTrigger value="project">项目</TabsTrigger>
        <TabsTrigger value="conversation" disabled={!conversationId}>会话</TabsTrigger>
      </TabsList>
      <TabsContent value={active}>
        {settings.data && <form key={`${active}:${JSON.stringify(params)}:${settings.data.version}`} className="scope-form"
          onSubmit={event => {
            event.preventDefault()
            const form = new FormData(event.currentTarget)
            const string = (key: string) => String(form.get(key) || '').trim() || undefined
            const number = (key: string) => string(key) ? Number(string(key)) : undefined
            save.mutate({
              provider: providers.find(provider => form.get('provider') === provider), model: string('model'), base_url: string('base_url'),
              context_window: number('context_window'), max_steps: number('max_steps'), timeout_seconds: number('timeout_seconds'), api_style: settings.data?.values.api_style,
            })
          }}>
          <label>Provider<select name="provider" defaultValue={settings.data.values.provider || ''}>
            <option value="">继承</option>
            {providers.map(provider => <option key={provider}>{provider}</option>)}
          </select></label>
          <label>模型<input name="model" defaultValue={settings.data.values.model ?? undefined} placeholder="继承"/></label>
          <label>API 地址<input name="base_url" type="url" defaultValue={settings.data.values.base_url ?? undefined} placeholder="继承"/></label>
          <label>上下文窗口（token）<input name="context_window" type="number" min={2} defaultValue={settings.data.values.context_window ?? undefined} placeholder="继承"/></label>
          <label>最大步数<input name="max_steps" type="number" min={1} max={1000} defaultValue={settings.data.values.max_steps ?? undefined} placeholder="继承"/></label>
          <label>执行超时（秒）<input name="timeout_seconds" type="number" min={1} max={86400} defaultValue={settings.data.values.timeout_seconds ?? undefined} placeholder="继承"/></label>
          <button type="submit" className="primary" disabled={save.isPending}>保存运行配置</button>
          {save.isSuccess && <span role="status">已保存</span>}
        </form>}
        {(settings.error || save.error) && <ErrorBox error={settings.error || save.error}/>}
      </TabsContent>
    </Tabs>
  </section>
}
