import { useId, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { ErrorBox } from '../../components/ui'
import type { Task } from '../../services/rpc/contract'
import { rpc } from '../../services/rpc/client'

const lines = (text: string) => text.split('\n').map(value => value.trim()).filter(Boolean)

export function TaskSpecEditor({ task, refresh }: { task: Task; refresh(): unknown }) {
  const id = useId()
  const [goal, setGoal] = useState(task.goal ?? '')
  const [constraints, setConstraints] = useState(task.constraints.join('\n'))
  const [criteria, setCriteria] = useState(task.success_criteria.join('\n'))
  const revise = useMutation({
    mutationFn: () => rpc.invoke('task.spec_revise', {
      task_id: task.id, goal, constraints: lines(constraints), success_criteria: lines(criteria),
    }),
    onSuccess: refresh,
  })
  return <details className="knowledge-review">
    <summary>{task.title} · Spec v{task.spec_revision}</summary>
    <small>新版本在下一次 Run 中生效。历史 Run 保留绑定版本。</small>
    <form className="spec-form" onSubmit={event => { event.preventDefault(); if (!revise.isPending) revise.mutate() }}>
      <label htmlFor={`${id}-goal`}>目标</label>
      <textarea id={`${id}-goal`} value={goal} onChange={event => setGoal(event.target.value)}/>
      <label htmlFor={`${id}-constraints`}>约束（每行一条）</label>
      <textarea id={`${id}-constraints`} value={constraints} onChange={event => setConstraints(event.target.value)}/>
      <label htmlFor={`${id}-criteria`}>验收条件（每行一条）</label>
      <textarea id={`${id}-criteria`} value={criteria} onChange={event => setCriteria(event.target.value)}/>
      <button disabled={revise.isPending}>保存新 Spec 版本</button>
      {revise.error && <ErrorBox error={revise.error}/>}
    </form>
  </details>
}
