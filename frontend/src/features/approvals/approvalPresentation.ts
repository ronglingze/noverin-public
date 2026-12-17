import type { Approval } from '../../services/rpc/contract'
import { toolLabel } from '../runs/toolLabels'

export type PermissionScope = NonNullable<Approval['resolution_scope']>

const scopeLabels: Record<PermissionScope, string> = {
  once: '仅本次操作',
  run: '本次运行（相同参数）',
  run_workspace_write: '本次运行内允许修改工作区普通文件',
  run_app: '本次运行内允许此应用的普通操作（必要时切换前台）',
  conversation: '当前会话',
  global: '当前项目',
}

// 将工具名和目标整理成人能直接核对的审批标题。
export function approvalTitle(approval: Pick<Approval, 'tool_name'|'arguments'>): string {
  const base = toolLabel(approval.tool_name)
  const target = approval.arguments.path || approval.arguments.app || approval.arguments.host || approval.arguments.url_origin
  return target ? `${base}：${String(target)}` : base
}

export function approvalFacts(argumentsValue: Record<string, unknown>): Array<[string, string]> {
  const friendly: Record<string, string> = { path:'路径', command:'命令', timeout_seconds:'超时（秒）', app:'应用', window_id:'窗口', host:'主机', method:'方式', text:'输入内容', key:'按键', combo:'快捷键', headed:'切换到前台', activate:'切换到前台', url:'网址', url_origin:'来源', server_name:'服务' }
  const replacements = argumentsValue.edits
  const fields = Object.entries(argumentsValue)
    .filter(([,value]) => ['string','number','boolean'].includes(typeof value))
    .slice(0, 8)
    .map<[string, string]>(([key,value]) => {
      if ((key === 'headed' || key === 'activate') && typeof value === 'boolean') return [friendly[key], value ? '是' : '否']
      return [friendly[key] || key, key === 'text' ? redactText(String(value)) : String(value)]
    })
  if (Array.isArray(replacements)) fields.push(['精确替换', `${replacements.length} 处 · 在完整参数中查看修改内容`])
  return fields
}

export function permissionScopeLabel(scope: PermissionScope): string {
  return scopeLabels[scope]
}

function redactText(value: string): string {
  if (value.length <= 80) return value
  return `${value.slice(0, 77)}…`
}
