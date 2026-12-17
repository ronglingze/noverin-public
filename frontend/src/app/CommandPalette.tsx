import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Search, Zap } from 'lucide-react'
import { searchProjectMessages } from '../features/conversations/conversationSearch'
import { ErrorBox } from '../components/ui'
import { rpc } from '../services/rpc/client'
import type { Project } from '../services/rpc/contract'

export type Command = { id: string; label: string; hint: string; run(): void }

export default function CommandPalette({ commands, projects, defaultId, openConversation, close }: {
  commands: Command[]; projects: Project[]; defaultId?: string
  openConversation(id: string, projectId: string): void; close(): void
}) {
  const [term, setTerm] = useState('')
  const [focused, setFocused] = useState(0)
  const [searchTerm, setSearchTerm] = useState('')
  const typed = term.trim()
  useEffect(() => {
    const timer = window.setTimeout(() => setSearchTerm(typed), 250)
    return () => window.clearTimeout(timer)
  }, [typed])
  const search = useQuery({
    queryKey: ['conversation-search', projects.map(project => project.id), searchTerm],
    enabled: !!searchTerm && searchTerm === typed && projects.length > 0,
    queryFn: () => searchProjectMessages(projects, project =>
      rpc.invoke('conversation.search', {
        query: searchTerm, project_id: project.id, limit: 12,
      }).then(result => result.matches),
    ),
  })
  const local = commands.filter(item => `${item.label} ${item.hint}`.toLowerCase().includes(typed.toLowerCase()))
  const currentSearch = typed && typed === searchTerm ? search.data : undefined
  const results = (currentSearch?.matches || []).map(match => ({
    id: `message:${match.message_id}`, label: match.title || '会话',
    hint: match.project.id === defaultId ? '最近对话' : match.project.name,
    snippet: match.content.replace(/\s+/g, ' ').trim(),
    run: () => openConversation(match.conversation_id, match.project.id),
  }))
  const items: Array<Command & { snippet?: string }> = [
    ...results, ...local.filter(item => !currentSearch?.matches.some(match => match.conversation_id === item.id)),
  ]
  const searching = !!typed && (typed !== searchTerm || search.isFetching)
  const execute = (item: Command) => { close(); item.run() }

  return <div className="modal-back" onMouseDown={event => { if (event.target === event.currentTarget) close() }}>
    <section className="command-palette" role="dialog" aria-modal="true" aria-label="搜索和操作" onKeyDown={event => {
      if (event.key === 'ArrowDown') { event.preventDefault(); setFocused(value => (value + 1) % Math.max(1, items.length)) }
      if (event.key === 'ArrowUp') { event.preventDefault(); setFocused(value => (value - 1 + Math.max(1, items.length)) % Math.max(1, items.length)) }
      if (event.key === 'Enter' && !event.nativeEvent.isComposing && items[focused]) { event.preventDefault(); execute(items[focused]) }
      if (event.key === 'Escape') { event.preventDefault(); close() }
    }}>
      <label className="search-field"><Search size={18}/><input autoFocus value={term} aria-label="搜索对话和操作" placeholder="搜索对话和操作" onChange={event => {
        setTerm(event.target.value)
        setFocused(0)
      }}/></label>
      <div className="command-results">{items.map((item, index) =>
        <button key={item.id} className={focused === index ? 'active' : ''} onMouseEnter={() => setFocused(index)} onClick={() => execute(item)}>
          <Zap size={15}/><span>{item.label}{item.snippet && <small className="search-snippet">{item.snippet}</small>}</span><small>{item.hint}</small>
        </button>)}
        {searching && <p className="palette-empty" role="status">正在搜索消息…</p>}
        {!!typed && typed === searchTerm && search.error && <ErrorBox error={search.error}/>}
        {!!currentSearch?.failedProjects && <p className="palette-empty" role="status">
          {currentSearch.failedProjects} 个项目搜索失败，已保留其他项目的结果。
        </p>}
        {!items.length && !searching && !search.error && !currentSearch?.failedProjects &&
          <p className="palette-empty">没有匹配结果</p>}
      </div>
    </section>
  </div>
}
