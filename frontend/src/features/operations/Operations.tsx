import { useMutation, useQuery } from '@tanstack/react-query'
import { Cpu, ShieldCheck } from 'lucide-react'
import { computerScreenshotUrl } from '../../services/rpc/apiConfig'
import { ApprovalCard } from '../approvals/ApprovalCard'
import type { ComputerPermissionParams } from '../../services/rpc/contract'
import { rpc } from '../../services/rpc/client'
import { Busy, Empty, ErrorBox, Page, Status } from '../../components/ui'

export function Approvals({ projectId, onOpenConversation, onOpenRun, openComputer }: {
  projectId: string; onOpenConversation(id: string): void; onOpenRun(id: string): void; openComputer(): void
}) {
  const pending = useQuery({
    queryKey: ['approvals', 'pending'],
    queryFn: () => rpc.invoke('approval.list', { status: 'pending', limit: 500 }).then(result => result.approvals),
  })
  const history = useQuery({
    queryKey: ['approvals', projectId],
    queryFn: () => rpc.invoke('approval.list', { limit: 100, project_id: projectId }).then(result => result.approvals),
  })
  const items = [...(pending.data ?? []), ...(history.data ?? []).filter(item => item.status !== 'pending')]
  return <Page title="审批与权限" subtitle="查看所有待审批操作与当前项目的审批记录。" actions={<button onClick={openComputer}><Cpu size={16}/>电脑权限</button>}>
    {(pending.error || history.error) && <ErrorBox error={pending.error || history.error}/>}
    {(pending.isPending || history.isPending) && <Busy/>}
    {pending.isSuccess && history.isSuccess && items.length === 0 && <Empty icon={ShieldCheck} title="没有审批请求" hint="需要确认的工具操作会出现在这里。"/>}
    <div className="stack">{items.map(item => <ApprovalCard key={item.id} item={item}>
      {(item.conversation_id || item.run_id) && <div className="row-actions">
        {item.conversation_id && <button className="plain-button" onClick={() => onOpenConversation(item.conversation_id!)}>打开会话</button>}
        {item.run_id && <button className="plain-button" onClick={() => onOpenRun(item.run_id!)}>查看运行</button>}
      </div>}
    </ApprovalCard>)}</div>
  </Page>
}

function ComputerPermissions() {
  const status=useQuery({queryKey:['computer'],queryFn:()=>rpc.invoke('computer.status',{}),refetchInterval:15000})
  const permission=useMutation({mutationFn:(name:ComputerPermissionParams['permission'])=>rpc.invoke('computer.request_permission',{permission:name}),onSuccess:()=>status.refetch()})
  return <article className="card"><Cpu size={24}/><h3>Computer Runtime</h3>{status.error?<ErrorBox error={status.error}/>:status.isLoading?<Busy/>:<><Status value={status.data?.available?'available':'unavailable'}/><dl><dt>平台</dt><dd>{status.data?.platform}</dd><dt>运行时</dt><dd>{status.data?.runtime||'—'}</dd><dt>辅助功能</dt><dd>{status.data?.permissions?.accessibility}</dd><dt>屏幕录制</dt><dd>{status.data?.permissions?.screen_recording}</dd><dt>机器租约</dt><dd>{status.data?.lease?.busy?`Run ${status.data.lease.owner_run_id?.slice(0,8)}`:'空闲'}</dd></dl>{status.data?.platform==='darwin'&&<div className="permission-actions"><button disabled={permission.isPending||status.data?.permissions?.accessibility==='granted'} onClick={()=>permission.mutate('accessibility')}>请求辅助功能权限</button><button disabled={permission.isPending||status.data?.permissions?.screen_recording==='granted'} onClick={()=>permission.mutate('screen_recording')}>请求屏幕录制权限</button></div>}<p>{status.data?.reason}</p>{permission.error&&<ErrorBox error={permission.error}/>}</>}</article>
}

export function Computer() {
  const observation=useQuery({queryKey:['observation'],queryFn:()=>rpc.invoke('computer.latest_observation',{}),refetchInterval:10000})
  return <Page title="电脑" subtitle="查看 agent-desktop MCP 的权限、Run 租约和最新 Accessibility 观察。"><div className="computer-grid"><ComputerPermissions/><article className="observation"><h3>最新观察</h3>{observation.error && <ErrorBox error={observation.error}/>} {observation.isPending ? <Busy/> : observation.data?.observation?<>{observation.data.observation.screenshot_ref ? <img alt="agent-desktop 最新桌面截图" src={computerScreenshotUrl(observation.data.observation.screenshot_ref)}/> : <p>当前观察包含界面信息。</p>}<div className="observation-summary"><span>{observation.data.observation.elements?.length||0} 个界面元素</span><span>{observation.data.observation.windows?.length||0} 个窗口</span></div><details><summary>查看元素树数据</summary><pre>{JSON.stringify(observation.data.observation,null,2)}</pre></details></>:<Empty icon={Cpu} title="没有观察数据" hint="运行电脑控制任务后会显示截图和元素树。"/>}</article></div></Page>
}
