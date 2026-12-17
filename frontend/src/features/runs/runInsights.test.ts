import { describe, expect, it } from 'vitest'
import { contextSteps, eventCategory, toolSteps } from './runInsights'
import type { RunEvent } from '../../services/rpc/contract'

function event(type:string, step:number, extra:Partial<RunEvent>={}):RunEvent {
  return {event_id:`${type}-${step}`,run_id:'run',conversation_id:'conversation',project_id:'project',type,step,sequence:step,event_time:'2026-10-02T08:00:00Z',...extra}
}

describe('run detail presentation',()=>{
  it('keeps context snapshots separate for each model step',()=>{
    const snapshots=contextSteps([
      event('context_prepared',2,{context:{estimated_tokens:500,original_estimated_tokens:500,prepared_input_tokens:500,context_window:4000,max_input_tokens:3000,working_input_budget:2500,tool_result_budget_tokens:1000,tool_schema_tokens_estimated:50,tool_result_tokens_before:20,tool_result_tokens_after:20,breakdown:{system:100,messages:330,tool_results:20,tool_schemas:50},compacted:false,compaction_stage:'none',summary_validated:false,summary_updated:false,dropped_messages:0}}),
      event('context_prepared',1,{context:{estimated_tokens:300,original_estimated_tokens:600,prepared_input_tokens:300,context_window:4000,max_input_tokens:3000,working_input_budget:2500,tool_result_budget_tokens:1000,tool_schema_tokens_estimated:50,tool_result_tokens_before:200,tool_result_tokens_after:40,breakdown:{system:100,messages:110,tool_results:40,tool_schemas:50},compacted:true,compaction_stage:'summary_then_history',summary_validated:true,summary_updated:true,dropped_messages:3}}),
    ])
    expect(snapshots.map(item=>item.step)).toEqual([1,2])
    expect(snapshots[0].context.original_estimated_tokens).toBe(600)
    expect(snapshots[1].context.breakdown.tool_results).toBe(20)
  })

  it('pairs tool results by step and call ID without guessing a pending outcome', () => {
    const calls = toolSteps([
      event('tool_call', 1, { tool_call: { id: 'read-1', name: 'read' } }),
      event('tool_result', 1, { tool_result: { tool_call_id: 'read-1', success: true, duration_ms: 80 } }),
      event('tool_call', 2, { tool_call: { id: 'read-1', name: 'write' } }),
    ])
    expect(calls).toHaveLength(2)
    expect(calls[0].result).toMatchObject({ success: true, duration_ms: 80 })
    expect(calls[1].result).toBeUndefined()
    expect(eventCategory(event('auxiliary_model_completed', 2))).toBe('memory')
  })
})
