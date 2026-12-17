import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { FolderOpen } from 'lucide-react'
import { rpc } from '../../services/rpc/client'
import { Modal } from '../../components/ui/Modal'
import { ErrorBox } from '../../components/ui/index'

import type { Project } from '../../services/rpc/contract'
export type ProjectDraft = Pick<Project, 'name' | 'workspace'> & { id?: string }

export default function ProjectEditor({ initial, close, saved }: {
  initial: ProjectDraft
  close(): void
  saved(project: Project): void
}) {
  const [draft, setDraft] = useState(initial)
  const nativePicker = !!window.noverin?.selectWorkspaceFolder
  const [picking, setPicking] = useState(false)
  const [pickerError, setPickerError] = useState<string | null>(null)
  const save = useMutation({
    mutationFn: () => draft.id
      ? rpc.invoke('project.update', { project_id: draft.id, name: draft.name, workspace: draft.workspace })
      : rpc.invoke('project.create', { name: draft.name, workspace: draft.workspace }),
    onSuccess: result => saved(result.project),
  })

  async function selectWorkspaceFolder() {
    if (!window.noverin?.selectWorkspaceFolder) return
    setPicking(true)
    setPickerError(null)
    try {
      const folder = await window.noverin.selectWorkspaceFolder()
      if (folder) setDraft(current => ({ ...current, workspace: folder }))
    } catch (error) {
      setPickerError(error instanceof Error ? error.message : String(error))
    } finally {
      setPicking(false)
    }
  }

  return <Modal titleId="project-form-title" close={close} busy={save.isPending || picking}><form className="modal-form"
      onSubmit={event => { event.preventDefault(); if (!save.isPending && !picking) save.mutate() }}>
      <h2 id="project-form-title">{draft.id ? '编辑项目' : '新建项目'}</h2>
      <label>名称<input autoFocus required maxLength={120} value={draft.name}
        onChange={event => setDraft({ ...draft, name: event.target.value })}/></label>
      <div className="project-workspace-field">
        <label htmlFor="project-workspace">工作区</label>
        <div className="project-workspace-chooser">
          <input id="project-workspace" required readOnly={nativePicker} placeholder={nativePicker ? '尚未选择文件夹' : 'Host 工作区绝对路径'}
            value={draft.workspace} onChange={event => setDraft(current => ({ ...current, workspace: event.target.value }))}/>
          {window.noverin?.selectWorkspaceFolder && <button type="button" disabled={save.isPending || picking}
            onClick={() => void selectWorkspaceFolder()}>
            <FolderOpen size={16}/>{picking ? '选择中…' : '选择文件夹'}
          </button>}
        </div>
        <p className="project-workspace-note">{nativePicker ? 'Agent 将在所选工作区读取、修改文件和运行命令。' : '请输入 Host 上的工作区路径。'}</p>
      </div>
      {pickerError && <ErrorBox error={pickerError}/>}
      {save.error && <ErrorBox error={save.error}/>}
      <div className="modal-actions">
        <button type="button" disabled={save.isPending || picking} onClick={close}>取消</button>
        <button className="primary" disabled={save.isPending || picking || !draft.name.trim() || !draft.workspace.trim()} type="submit">保存</button>
      </div>
    </form></Modal>
}
