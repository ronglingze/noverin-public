import { useLayoutEffect, useRef, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Ellipsis, FolderInput, Pencil, Trash2 } from 'lucide-react'
import { useConfirmAction } from '../../components/ui/ConfirmDialog'
import { Modal } from '../../components/ui/Modal'
import { ErrorBox } from '../../components/ui'
import { rpc } from '../../services/rpc/client'
import type { Conversation, Project } from '../../services/rpc/contract'

export function ConversationActions({ conversation, projects, busy, open, removed }: {
  conversation: Conversation; projects: Project[]; busy: boolean; open(id: string): void; removed(): void
}) {
  const cache = useQueryClient()
  const confirm = useConfirmAction()
  const [editing, setEditing] = useState<'rename' | 'move' | null>(null)
  const [value, setValue] = useState('')
  const menu = useRef<HTMLDetailsElement>(null)
  const mounted = useRef(false)
  const others = projects.filter(item => item.id !== conversation.project_id)
  useLayoutEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const mutation = useMutation({
    mutationFn: async (request: { action: 'rename' | 'move' | 'delete'; value: string }) => {
      const conversation_id = conversation.id
      if (request.action === 'rename') return rpc.invoke('conversation.rename', { conversation_id, title: request.value.trim() })
      if (request.action === 'move') return rpc.invoke('conversation.move', { conversation_id, project_id: request.value })
      return rpc.invoke('conversation.delete', { conversation_id })
    },
    onSuccess: (_result, request) => {
      void cache.invalidateQueries({ queryKey: ['conversations'] })
      void cache.invalidateQueries({ queryKey: ['conversation', conversation.id] })
      if (!mounted.current) return
      setEditing(null)
      if (request.action === 'move') open(request.value)
      if (request.action === 'delete') removed()
    },
  })
  function start(action: 'rename' | 'move') {
    menu.current?.removeAttribute('open')
    mutation.reset()
    setEditing(action)
    setValue(action === 'rename' ? conversation.title : others[0]?.id ?? '')
  }
  return <>
    <details className="thread-menu" ref={menu} onKeyDown={event => { if (event.key === 'Escape') menu.current?.removeAttribute('open') }}>
      <summary aria-label="会话操作" title="会话操作"><Ellipsis size={20}/></summary>
      <div>
        <button onClick={() => start('rename')}><Pencil size={15}/>重命名</button>
        <button disabled={busy || !others.length} onClick={() => start('move')}><FolderInput size={15}/>移动会话</button>
        <button className="danger" disabled={busy || mutation.isPending} onClick={async () => {
          menu.current?.removeAttribute('open')
          if (await confirm({ title: '删除会话？', message: '这条会话和消息将永久删除。', confirmLabel: '删除会话', destructive: true })) {
            mutation.mutate({ action: 'delete', value: '' })
          }
        }}><Trash2 size={15}/>删除会话</button>
      </div>
    </details>
    {mutation.error && !editing && <ErrorBox error={mutation.error}/>}
    {editing && <Modal titleId="conversation-editor-title" close={() => setEditing(null)} busy={mutation.isPending}><form className="modal-form"
      onSubmit={event => { event.preventDefault(); if (value.trim() && !mutation.isPending) mutation.mutate({ action: editing, value }) }}>
      <h2 id="conversation-editor-title">{editing === 'rename' ? '重命名会话' : '移动会话'}</h2>
      {editing === 'rename' ? <label>会话标题<input autoFocus value={value} onChange={event => setValue(event.target.value)} required maxLength={160}/></label>
        : <label>目标项目<select autoFocus value={value} onChange={event => setValue(event.target.value)}>
          {others.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>}
      {mutation.error && <ErrorBox error={mutation.error}/>}
      <div className="modal-actions">
        <button type="button" disabled={mutation.isPending} onClick={() => setEditing(null)}>取消</button>
        <button type="submit" className="primary" disabled={mutation.isPending || !value.trim()}>保存</button>
      </div>
    </form></Modal>}
  </>
}
