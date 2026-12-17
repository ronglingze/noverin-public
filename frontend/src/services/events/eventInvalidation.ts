export const terminalEvents = new Set(['agent_completed', 'agent_failed', 'agent_cancelled', 'agent_interrupted'])

export function queryKeysForAgentEvent(kind: string): string[] {
  if (kind.endsWith('_delta')) return []
  if (kind.startsWith('desktop_')) return ['runs', 'trace']
  if (kind === 'approval_resolved' || kind === 'approval_matched') return ['approvals', 'runs', 'trace']
  if (kind.startsWith('approval_')) return ['approvals', 'trace']
  if (kind === 'agent_started' || terminalEvents.has(kind)) return ['runs', 'tasks', 'trace']
  if (kind.startsWith('post_run') || kind === 'auxiliary_model_completed') return ['trace', 'memory', 'extensions']
  if (kind.startsWith('task_')) return ['tasks', 'trace']
  return ['trace']
}
