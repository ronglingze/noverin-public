import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type { ExecutionSettings, SettingsScopeParams } from '../../services/rpc/contract'
import { rpc } from '../../services/rpc/client'
import { ErrorBox } from '../../components/ui'

const application = { scope: 'application' } as const

export function settingsOptions(params: SettingsScopeParams) {
  return { queryKey: ['execution-settings', params], queryFn: () => rpc.invoke('settings.get', params) }
}

export function ModelSelector({ projectId, conversationId, disabled, openSettings }: {
  projectId: string; conversationId: string | null; disabled: boolean; openSettings(): void
}) {
  const cache = useQueryClient()
  const project = { scope: 'project', project_id: projectId } as const
  const conversation = { scope: 'conversation', conversation_id: conversationId } as const
  const model = useQuery({ queryKey: ['model-settings'], queryFn: () => rpc.invoke('model_settings.get') })
  const global = useQuery(settingsOptions(application))
  const projectSettings = useQuery(settingsOptions(project))
  const thread = useQuery({ ...settingsOptions(conversation), enabled: !!conversationId })
  const target = conversationId ? thread : projectSettings
  const providers = model.data?.providers ?? []
  const activeProvider = model.data?.active_provider
  let currentProvider = activeProvider
  let currentModel = model.data?.active_model
  for (const scope of [global.data, projectSettings.data, thread.data]) {
    const values = scope?.values
    if (values?.provider && values.provider !== currentProvider) {
      currentProvider = values.provider
      currentModel = providers.find(item => item.provider === currentProvider)?.model
    }
    if (values?.model) currentModel = values.model
  }
  const change = useMutation({
    mutationKey: ['change-model', conversationId ?? projectId],
    mutationFn: (provider: string) => {
      const { provider: _provider, model: _model, base_url: _url, api_style: _style, context_window, ...execution } =
        target.data?.values ?? {}
      const preset = providers.find(item => item.provider === provider)
      const values: ExecutionSettings = preset ? {
        ...execution, provider: preset.provider, model: preset.model,
        context_window: preset.provider === currentProvider && preset.model === currentModel ? context_window : undefined,
      } : execution
      return rpc.invoke('settings.update', { ...(conversationId ? conversation : project), values })
    },
    onSuccess: result => cache.setQueryData(settingsOptions(conversationId ? conversation : project).queryKey, result),
  })
  const label = `${currentModel || '模型设置'} · ${conversationId ? '会话' : '项目'}`
  return <div className="model-selector">
    <select aria-label="选择模型" title={label} value="" disabled={disabled || change.isPending || !target.data}
      onChange={event => event.target.value === 'settings' ? openSettings() : change.mutate(event.target.value)}>
      <option value="" disabled>{change.isPending ? '正在切换模型…' : label}</option>
      <option value="inherit">继承上级模型配置</option>
      {providers.filter(item => item.configured && item.model).map(item =>
        <option key={item.provider} value={item.provider}>{item.label} · {item.model}</option>)}
      <option value="settings">打开模型设置</option>
    </select>
    {(change.error || target.error || model.error || global.error) && <ErrorBox error={change.error || target.error || model.error || global.error}/>}
  </div>
}
