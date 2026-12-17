import { FileCode } from 'lucide-react'
import type { RunEvent } from '../../services/rpc/contract'

export function RunFileChanges({ events }: { events: RunEvent[] }) {
  const changes = events.flatMap(event => event.tool_result?.file_change
    ? [{ id: event.event_id, step: event.step, change: event.tool_result.file_change }]
    : [])
  if (!changes.length) return <p className="muted">本次运行暂无文件写入记录。</p>
  return <div className="run-file-changes">
    {changes.map(({ id, step, change }) => <details key={id}>
      <summary><FileCode size={15}/><code>{change.path}</code><small>步骤 {step}</small></summary>
      {change.diff ? <pre aria-label={`${change.path} 的变更`}>
        {change.diff.split('\n').map((line, index) => <span key={index} className={
          line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@') ? 'diff-meta'
            : line.startsWith('+') ? 'diff-added' : line.startsWith('-') ? 'diff-removed' : undefined
        }>{line}</span>)}
      </pre> : <p className="muted">{change.preview_limited ? '文件内容超出文本预览范围。' : '文本内容相同。'}</p>}
    </details>)}
  </div>
}
