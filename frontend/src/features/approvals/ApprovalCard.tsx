import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { ShieldAlert } from 'lucide-react'
import { ErrorBox, Status } from '../../components/ui'
import type { Approval } from '../../services/rpc/contract'
import { approvalFacts, approvalTitle, permissionScopeLabel, type PermissionScope } from './approvalPresentation'
import { decideApproval } from './decideApproval'

export function ApprovalCard({ item, online = true, children }: {
  item: Approval; online?: boolean; children?: React.ReactNode
}) {
  const cache = useQueryClient()
  const scopes = item.available_scopes?.length ? item.available_scopes : ['once' as const]
  const [selected, setSelected] = useState<PermissionScope>('once')
  const scope = scopes.includes(selected) ? selected : scopes[0]
  const target = item.desktop_target
  const application = target?.app || target?.app_id
  const decide = useMutation({
    mutationFn: (allow: boolean) => decideApproval(item, allow, scope),
    onSettled: () => cache.invalidateQueries({ queryKey: ['approvals'] }),
  })
  return <article className="inline-approval">
    <div className="approval-heading"><ShieldAlert size={16}/><Status value={item.status}/><code>{item.tool_name}</code></div>
    <strong>{approvalTitle(item)}</strong>
    <p>{item.reason}</p>
    {target && <dl className="approval-facts">
      <div><dt>目标应用</dt><dd>{application || '未确认应用身份'}</dd></div>
      {target.app_id && target.app_id !== application && <div><dt>应用标识</dt><dd>{target.app_id}</dd></div>}
      {(target.window_title || target.window_id) && <div><dt>目标窗口</dt><dd>{target.window_title || target.window_id}</dd></div>}
    </dl>}
    <dl className="approval-facts">{approvalFacts(item.arguments).map(([label, value]) =>
      <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    <details><summary>{item.arguments_redacted ? '参数摘要' : '完整参数'}</summary><pre>{JSON.stringify(item.arguments, null, 2)}</pre></details>
    {item.resolution_scope && <small>授权范围 · {permissionScopeLabel(item.resolution_scope)}</small>}
    {children}
    {item.status === 'pending' && <div className="approval-actions">
      <select aria-label="允许或拒绝的范围" value={scope} onChange={event => setSelected(event.target.value as PermissionScope)}
        disabled={decide.isPending || !online}>
        {scopes.map(value => <option key={value} value={value}>{value === 'run_app' && application
          ? `本次运行内允许 ${application} 的普通操作（必要时切换前台）` : permissionScopeLabel(value)}</option>)}
      </select>
      <button disabled={decide.isPending || !online} onClick={() => decide.mutate(false)}>拒绝</button>
      <button className="primary" disabled={decide.isPending || !online} onClick={() => decide.mutate(true)}>允许</button>
    </div>}
    {decide.error && <ErrorBox error={decide.error}/>}
  </article>
}
