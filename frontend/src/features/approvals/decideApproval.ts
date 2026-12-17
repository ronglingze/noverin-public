import { rpc } from '../../services/rpc/client'
import type { Approval } from '../../services/rpc/contract'
import type { PermissionScope } from './approvalPresentation'

export async function decideApproval(item: Approval, allow: boolean, scope: PermissionScope) {
  return rpc.invoke(allow ? 'approval.approve' : 'approval.deny', { approval_id: item.id, scope: !allow && (scope === 'run_app' || scope === 'run_workspace_write') ? 'once' : scope })
}
