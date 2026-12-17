import type { MessageMatch, Project } from '../../services/rpc/contract'

type SearchProject = Pick<Project, 'id' | 'name' | 'workspace'>
type SearchMatch = Pick<MessageMatch, 'message_id' | 'conversation_id' | 'title' | 'content'>

export async function searchProjectMessages(
  projects: SearchProject[],
  search: (project: SearchProject) => Promise<SearchMatch[]>,
) {
  const groups = await Promise.allSettled(projects.map(async project =>
    (await search(project)).map(match => ({ ...match, project })),
  ))
  const failed = groups.filter(group => group.status === 'rejected')
  if (failed.length > 0 && failed.length === groups.length) throw failed[0].reason

  const matches = groups.flatMap(group => group.status === 'fulfilled' ? group.value : [])
  const latest = new Map(matches.sort((a, b) => a.message_id - b.message_id)
    .map(match => [match.conversation_id, match]))
  return {
    matches: [...latest.values()].sort((a, b) => b.message_id - a.message_id).slice(0, 20),
    failedProjects: failed.length,
  }
}
