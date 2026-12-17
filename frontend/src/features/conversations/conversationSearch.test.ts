import { describe, expect, it } from 'vitest'
import { searchProjectMessages } from './conversationSearch'

const projects = ['alpha', 'beta', 'gamma'].map(id => ({ id, name: id, workspace: `/${id}` }))

describe('cross-project message search', () => {
  it('keeps successful searches and the newest match per conversation', async () => {
    const result = await searchProjectMessages(projects, async ({ id }) => {
      if (id === 'beta') throw new Error('search unavailable')
      return (id === 'alpha' ? [1, 3] : [2]).map(message_id => ({
        conversation_id: id, message_id, title: id, content: 'match',
      }))
    })

    expect(result.failedProjects).toBe(1)
    expect(result.matches.map(match => [match.project.id, match.message_id])).toEqual([
      ['alpha', 3], ['gamma', 2],
    ])
  })

  it('reports an error when every project fails', async () => {
    await expect(searchProjectMessages(projects, async () => {
      throw new Error('Host unavailable')
    })).rejects.toThrow('Host unavailable')
  })
})
