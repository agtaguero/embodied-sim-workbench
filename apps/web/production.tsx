import {useEffect, useRef, useState} from 'react'
import {receipts} from './receipts.ts'
import {control, read, releaseAxis, type Frame, type Run} from './run.ts'

type Option = {
  id: string; name: string; operation: string; reason: string|null; digest: string|null
  recipe: {task: string; revision: string; seed: number; limit: number; recording_seconds: number|null; parent: string|null} | null
}

export function Production({open,revision}: {open: (run: string)=>void; revision:string}) {
  const [options,setOptions] = useState<Option[]>()
  const [book] = useState(()=>receipts('production:'+revision))
  const [pending,setPending] = useState(book.read)
  const mounted=useRef(false)
  const [error,setError] = useState('')
  const [busy,setBusy] = useState(false)
  useEffect(()=>{
    mounted.current=true
    read<Option[]>('/api/production').then(setOptions).catch(()=>setError('暂时无法加载站点配置。'))
    return ()=>{mounted.current=false}
  },[])
  async function create(digest: string) {
    if (busy || pending && pending.body!==digest) return
    const request=pending ?? {body:digest,key:crypto.randomUUID()}
    book.remember(request)
    setBusy(true)
    setError('')
    setPending(request)
    try {
      const run=await read<Run>('/api/production/'+digest+'/'+request.key,{method:'PUT'})
      if (!mounted.current) return
      if (!/^[0-9a-f]{32}$/.test(run.run_id)) throw Error()
      book.clear(request.key)
      setPending(undefined)
      open(run.run_id)
    } catch {
      setError('尚未确认提交，请核对站点状态并重试原请求。')
    } finally {setBusy(false)}
  }
  return <>
    <div className="overline">原生轨迹</div>
    <h1>数据生产</h1>
    <p className="instruction">每次生成一条训练示范。保留原生文件、判定和转换后的轨迹。</p>
    {error && <p role="alert">{error}</p>}
    {pending && !busy && <div className="note">
      <p>上次请求 <code>{pending.key}</code> 可能已受理。重试会沿用原编号，清除编号不会取消任务。</p>
      <button className="mode" onClick={()=>{book.clear(pending.key);setPending(undefined);setError('')}}>已核对任务列表，清除编号</button>
    </div>}
    {!options && !error && <p>正在查询可用任务…</p>}
    <div className="recipes">{options?.map(({id,name,operation,recipe,digest,reason})=>
      <section key={id}>
        <h2>{name} <small>{operation}</small></h2>
        {recipe && digest ? <>
          <p className="task-title">{recipe.task.replaceAll('_',' ')}</p>
          <dl>
            <dt>上游版本</dt><dd><code title={recipe.revision}>{recipe.revision.slice(0,10)}</code></dd>
            <dt>{id==='robotwin' ? '起始种子' : '种子'}</dt><dd>{recipe.seed}</dd>
            {recipe.recording_seconds && <><dt>录制时限</dt><dd>{recipe.recording_seconds} 秒</dd></>}
            {recipe.parent && <><dt>父示范</dt><dd>{recipe.parent}</dd></>}
            <dt>单条上限</dt><dd>{recipe.limit} 步{id==='libero' && ' · 仿真 '+recipe.limit/20+' 秒'}</dd>
          </dl>
          <p className="note">{id==='libero' ? '进入预览后开始录制。空闲 5 分钟将释放设备。' : '后台运行，可在任务列表查看进度。'}</p>
          <button disabled={busy || !!pending && pending.body!==digest} onClick={()=>create(digest)}>
            {pending?.body===digest ? busy ? '正在提交…' : '重试原请求' : id==='libero' ? '申请预览' : '提交生成'} <span>→</span>
          </button>
        </> : <p className="note">{reason}</p>}
      </section>
    )}</div>
  </>
}

const axes=['X','Y','Z','绕 X','绕 Y','绕 Z']

export function Recorder({runId,yielding}: {runId: string; yielding: boolean}) {
  const address='/api/runs/'+runId
  const [frame,setFrame]=useState<Frame>()
  const [lost,setLost]=useState(false)
  const [record,setRecord]=useState(false)
  const [retry,setRetry]=useState(0)
  const [grip,setGrip]=useState(-1)
  const cursor=useRef<Frame|undefined>(undefined)
  const axis=useRef(0)
  const gripper=useRef(-1)
  const finish=useRef(false)

  useEffect(()=>{
    let live=true
    let timer:number
    async function preview() {
      try {
        const next=await read<Frame>(address+'/preview',{signal:AbortSignal.timeout(1500)})
        if (!live) return
        cursor.current=next
        setFrame(next)
        setLost(false)
      } catch {
        if (live) timer=window.setTimeout(preview,600)
      }
    }
    preview()
    return ()=>{live=false;clearTimeout(timer)}
  },[address,retry])

  useEffect(()=>{
    if (!record) return
    let timer:number
    let active=true
    function freeze() {
      active=false
      axis.current=0
      setRecord(false)
      setLost(true)
    }
    async function send() {
      const before=cursor.current
      if (!before || !active) return
      const started=performance.now()
      const kind=before.phase==='preview' ? 'start' : finish.current && before.steps ? 'finish' : 'step'
      const cmd=control(before,kind,axis.current,gripper.current)
      try {
        const after=await read<Frame>(address+'/control',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify(cmd),signal:AbortSignal.timeout(1300)})
        if (!active) return
        if (after.attempt!==cmd.attempt || after.sequence!==cmd.sequence) throw Error()
        cursor.current=after
        setFrame(after)
        if (after.phase==='sealed') {setRecord(false); return}
        timer=window.setTimeout(send,Math.max(0,50-(performance.now()-started)))
      } catch {if (active) freeze()}
    }
    function hide() {if (document.hidden) freeze()}
    window.addEventListener('blur',freeze)
    document.addEventListener('visibilitychange',hide)
    send()
    return ()=>{
      active=false
      clearTimeout(timer)
      window.removeEventListener('blur',freeze)
      document.removeEventListener('visibilitychange',hide)
    }
  },[address,record])

  if (!frame) return <p className="note">等待原生环境和第一帧…</p>
  const sealed=frame.phase==='sealed'
  return <div className="recorder">
    <figure>
      <img src={'data:image/jpeg;base64,'+frame.jpeg} alt="主相机实时画面" draggable={false}/>
      <figcaption>已确认 #{frame.sequence}　{frame.steps} / {frame.limit} 步</figcaption>
    </figure>
    <div>
      <b>{sealed ? '录制结束，等待提交' : record ? '正在录制' : '示范预览'} · 限时 {frame.recording_seconds} 秒 · 仿真 {frame.limit/20} 秒</b>
      {yielding && <p className="note">正在等待释放设备，当前示范可录完。</p>}
      {!sealed && <>
        <p className="note">按住调整末端位置或角度，松开停止移动。失联后最多等待 5 秒。</p>
        <div className="axes">{axes.flatMap((name,index)=>[-1,1].map(sign=>{
          const id=(index+1)*sign
          const release=()=>{axis.current=releaseAxis(axis.current,id)}
          return <button key={id} disabled={!record} onPointerDown={e=>{
            e.currentTarget.setPointerCapture(e.pointerId)
            axis.current=id
          }} onLostPointerCapture={release}
            onKeyDown={e=>{if(e.key===' ') axis.current=id}}
            onKeyUp={e=>{if(e.key===' ') release()}} onBlur={release}>{name} {sign>0 ? '+' : '−'}</button>
        }))}</div>
        <div className="controls">
          {[-1,1].map(value=><button className="mode" key={value} disabled={!record} aria-pressed={value===grip}
            onClick={()=>{gripper.current=value; setGrip(value)}}>{value<0 ? '张开' : '夹紧'}</button>)}
          {lost ? <button onClick={()=>{setFrame(undefined);setRetry(n=>n+1)}}>重新核对画面</button> :
            record ? <button disabled={!frame.steps} onClick={()=>{finish.current=true}}>结束并提交</button> :
            <button disabled={yielding && frame.phase==='preview'} onClick={()=>{finish.current=false;setRecord(true)}}>
              {frame.phase==='preview' ? '开始录制' : '继续录制'}</button>}
        </div>
        {lost && <p role="alert">输入已停止。请重新核对实例和画面，超时需重新录制。</p>}
      </>}
    </div>
  </div>
}
