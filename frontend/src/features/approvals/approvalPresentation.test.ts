import { describe, expect, it } from 'vitest'
import { approvalFacts, approvalTitle, permissionScopeLabel } from './approvalPresentation'

describe('approval presentation', () => {
  it('turns protocol data into a human-readable action', () => {
    expect(approvalTitle({tool_name:'write_file',arguments:{path:'reports/final.md'}})).toContain('reports/final.md')
    expect(approvalTitle({tool_name:'write',arguments:{path:'reports/final.md'}}))
      .toBe(approvalTitle({tool_name:'write_file',arguments:{path:'reports/final.md'}}))
    expect(approvalTitle({tool_name:'edit',arguments:{path:'notes.txt'}})).toBe('局部修改文件：notes.txt')
    expect(approvalFacts({edits:[{oldText:'a',newText:'b'}]})).toEqual([['精确替换', '1 处 · 在完整参数中查看修改内容']])
    expect(approvalFacts({text:'x'.repeat(100)})[0][1]).toHaveLength(78)
    expect(approvalFacts({window_id:'w-123',combo:'cmd+s',headed:true})).toEqual([
      ['窗口', 'w-123'], ['快捷键', 'cmd+s'], ['切换到前台', '是'],
    ])
    expect(permissionScopeLabel('conversation')).toBe('当前会话')
  })
})
