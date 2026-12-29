import {useEffect, useRef, useState} from 'react'
import {ReceiptLine, useProtection} from './safeguards.tsx'
import {blocked, memberUrl, outcome, read, type Check, type RecordCard, type Run, type Version} from './run.ts'

type Open = {open: (id:string) => void}
type Catalog = {
  episodes: RecordCard[]
  jobs: {run_id:string; name:string|null; count:number; protected:boolean; version:Version}[]
}
type Review = {
  action_limit: number|null
  episodes: RecordCard[]
  export: {name:string; review:Version; indices:number[]}|null
  report: {checks:Check[]; archive:{sha256:string;size:number}|null}
}
type Inventory = {version:Version; protected:boolean; referenced_by:string[]}

const issues:Record<string,string> = {
  alignment:'时序错位', invalid_data:'数据不完整或格式错误', action_limit:'动作超限', split_conflict:'同源跨划分',
}

function Evidence({check}: {check:Check}) {
  return <span className={check.issues.length ? 'warning' : 'evidence'}>
    {check.issues.length ? check.issues.map(k=>issues[k] ?? k).join(' · ') : '通过'}
    {check.duplicate_of!==null && ' · 与第 '+(check.duplicate_of+1)+' 条重复'}
    {check.peak!==null && ' · 动作峰值 '+Number(check.peak.toPrecision(5))}
    {check.split && ' · '+check.split}
    {check.parent_id && ' · 父记录 '+check.parent_id}
  </span>
}

function References({version}: {version:Version}) {
  const [data, setData] = useState<Inventory>()
  const [error, fail] = useState('')
  async function inspect() {
    setData(undefined)
    fail('')
    try {
      const info = await read<Inventory>('/api/versions/'+version.version_id)
      if (info.version.sha256!==version.sha256) throw Error('版本摘要已变化')
      setData(info)
    } catch(e) {fail(String(e))}
  }
  return <details onToggle={e=>{if (e.currentTarget.open) inspect()}}>
    <summary>查看引用与保护 · <code>{version.version_id}</code></summary>
    {error ? <p role="alert">{error}</p> : data ? <>
      <ReceiptLine version={version} selected={data.protected}/>
      <p>引用本版本的任务　{data.referenced_by.join('、') || '无'}</p>
      <code>SHA-256　{version.sha256}</code>
    </> : '读取中…'}
  </details>
}

function Select({rows, review, version, open}: Open & {rows:RecordCard[]; review?:Review; version?:Version}) {
  const [query, search] = useState('')
  const [filter, setFilter] = useState('all')
  const [indices, pick] = useState<number[]>([])
  const [limit, setLimit] = useState('')
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const pending = useRef<{body:string; key:string}>(undefined)
  const checks = review?.report.checks
  const visible = rows.map((r,i)=>({r,i})).filter(({r,i}) => {
    const c = checks?.[i]
    const text = [r.robot,r.instruction,r.run_id,r.trajectory_id,r.version.version_id,r.native_result,
      outcome(r.native_result),c?.parent_id,c?.split].join(' ').toLowerCase()
    if (!text.includes(query.trim().toLowerCase())) return false
    if (filter==='selected') return indices.includes(i)
    if (filter==='success') return r.native_result==='success'
    if (filter==='pass') return c && !c.issues.length && c.duplicate_of===null
    if (filter==='warning') return c && (c.issues.length || c.duplicate_of!==null)
    return true
  })
  const reason = checks ? blocked(rows,checks,indices) :
    limit && (!Number.isFinite(Number(limit)) || Number(limit)<=0) ? '动作上限须为正数' : ''
  function toggle(i:number) {
    pick(list=>list.includes(i) ? list.filter(n=>n!==i) : [...list,i])
  }
  async function submit() {
    const body = JSON.stringify(review ? {review:version, indices, name:name.trim()} : {
      items: indices.map(i=>({version:rows[i].version,work_id:rows[i].work_id})),
      action_limit: limit ? Number(limit) : null,
    })
    if (pending.current?.body!==body) pending.current={body,key:crypto.randomUUID()}
    setBusy(true)
    setError('')
    try {
      const path = '/api/datasets/'+(review?'export':'quality')+'/'+pending.current.key
      const run = await read<Run>(path,{method:'PUT',body,headers:{'Content-Type':'application/json'}})
      open(run.run_id)
    } catch (e) {
      setError(String(e)+'。请核对权限、来源版本及同源划分。原选择可直接重试。')
    } finally {setBusy(false)}
  }
  return <>
    <div className="filters">
      <input type="search" aria-label="检索轨迹" placeholder="检索任务、机器人、来源或结果" value={query} onChange={e=>search(e.target.value)}/>
      <select aria-label="筛选轨迹" value={filter} onChange={e=>setFilter(e.target.value)}>
        <option value="all">全部轨迹</option><option value="success">原生成功</option>
        {checks && <option value="pass">通过并去重</option>}
        {checks && <option value="warning">异常或重复</option>}
        <option value="selected">仅看已选</option>
      </select>
    </div>
    <div className="records">
      {!visible.length && <p className="note">{rows.length ? '没有匹配的轨迹' : '还没有留存的轨迹。可从数据生产或评测开始。'}</p>}
      {visible.map(({r,i})=>{
        const order=indices.indexOf(i)
        return <label key={i} className="record">
          <input type="checkbox" checked={order>=0} disabled={busy || (order<0 && indices.length>=64) || !!checks?.[i].issues.length}
            onChange={()=>toggle(i)}/>
          <span><b>{i+1} · {r.robot}</b>　{r.fps} Hz · {r.steps} 步 · {outcome(r.native_result)}
            {order>=0 && <em>已选 {order+1}</em>}
            <span>{r.instruction}</span>
            <small>{r.version.version_id} / {r.work_id} · {r.trajectory_id}</small>
            {checks && <Evidence check={checks[i]}/>}
          </span>
        </label>
      })}
    </div>
    <div className="controls">
      <button className="mode" aria-pressed="false" disabled={busy || !visible.length} onClick={()=>pick(
        visible.filter(({i})=>!checks?.[i].issues.length).map(({i})=>i).slice(0,64)
      )}>选中当前列表{visible.length>64?'前 64 条':''}</button>
      <button className="mode" aria-pressed="false" disabled={busy || !indices.length} onClick={()=>pick([])}>清空</button>
      <small>已选 {indices.length} / {rows.length} 条 · {indices.reduce((n,i)=>n+rows[i].steps,0)} 步</small>
    </div>
    {!!indices.length && <div className="references">
      {[...new Map(indices.map(i=>[rows[i].version.version_id,rows[i].version])).values()]
        .map(version=><References key={version.version_id} version={version}/>)}
    </div>}
    {review ? <>
      <label className="field">交付名称<input type="text" maxLength={80} disabled={busy} placeholder="例如，桌面整理第一批" value={name} onChange={e=>setName(e.target.value)}/></label>
      <p className="note">按勾选顺序组合。改变筛选条件会保留已选项，取消后重选可调整顺序。</p>
    </> : <>
      <label className="field">动作绝对值上限<input type="number" min="0" step="any" placeholder="可选，采用原始单位" value={limit} disabled={busy} onChange={e=>setLimit(e.target.value)}/></label>
      <p className="note">逐帧检查数据、时序与重复内容。仅在动作量纲适用时填写统一上限，质检保留原生判定。</p>
    </>}
    {reason && <p className="note">{reason}</p>}
    {error && <p role="alert">{error}</p>}
    <button disabled={busy || !indices.length || !!reason || (!!review && !name.trim())} onClick={submit}>
      {busy?'正在提交…':review?'组合并导出':'提交质检'}<span>→</span>
    </button>
  </>
}

export function Library({open}: Open) {
  const [catalog, set] = useState<Catalog>()
  const [error, fail] = useState('')
  useEffect(()=>{read<Catalog>('/api/datasets').then(set).catch(e=>fail(e.message))},[])
  if (error) return <p role="alert">{error}</p>
  if (!catalog) return <p>正在读取轨迹…</p>
  return <><div className="overline">数据集</div><h1>轨迹与交付</h1>
    <div className="grid library">
      <section><h2>选择轨迹 <small>每次最多 64 条</small></h2>
        <Select rows={catalog.episodes} open={open}/>
      </section>
      <section className="history"><h2>质检与交付记录</h2>
        {!catalog.jobs.length && <p className="note">质检完成后，在报告中筛选并组合轨迹。排队中的任务可在任务列表查看。</p>}
        {catalog.jobs.map(j=><button className="row" key={j.run_id} onClick={()=>open(j.run_id)}>
          <b>{j.name || '轨迹质检'} · {j.count} 条</b>
          {j.name ? <ReceiptLine version={j.version} selected={j.protected}/> : <small>查看报告</small>}
          <code>{j.version.version_id}</code>
        </button>)}
      </section>
    </div></>
}

export function DatasetResult({version, paths, open}:Open & {version:Version; paths:string[]}) {
  const {refresh} = useProtection()
  const [review, setReview] = useState<Review>()
  const [inventory, setInventory] = useState<Inventory>()
  const [error, fail] = useState('')
  const [busy, setBusy] = useState(false)
  const path='/api/datasets/'+version.version_id
  const digest='?sha256='+version.sha256
  useEffect(()=>{
    read<Review>(path+digest).then(setReview).catch(e=>fail(e.message))
    read<Inventory>('/api/versions/'+version.version_id).then(setInventory).catch(e=>fail(e.message))
  },[path,digest,version.version_id])
  async function protect() {
    setBusy(true)
    fail('')
    try {
      setInventory(await read<Inventory>(path+'/protection/selection'+digest+'&enabled='+!inventory?.protected,{method:'PUT'}))
    } catch(e) {fail(String(e))} finally {refresh(); setBusy(false)}
  }
  const delivery=review?.export
  const archive=review?.report.archive
  return <section className="results library">
    {error && <p role="alert">{error}</p>}
    {review && <>
      <h2>{delivery?.name ?? '质检报告'} <small>{review.episodes.length} 条 · {review.episodes.reduce((n,e)=>n+e.steps,0)} 步</small></h2>
      <p>版本 <code>{version.version_id}</code> · 动作上限 {review.action_limit ?? '未设置'}</p>
      <a href={memberUrl(version,paths,'report.json')} download="report.json">下载检查记录</a>
      {delivery && archive ? <>
        <a href={memberUrl(version,paths,'dataset.zip')} download="dataset.zip">下载 LeRobot v2.1 交付包（{(archive.size/1048576).toFixed(2)} MiB）</a>
        <p>ZIP SHA-256　<code>{archive.sha256}</code></p>
        <details><summary>组合顺序和来源 · {delivery.review.version_id}</summary>
          {review.episodes.map((e,i)=><p key={i}>{i+1}. 报告第 {delivery.indices[i]+1} 条 · {e.version.version_id} / {e.work_id} · {e.steps} 步 · {outcome(e.native_result)}</p>)}
        </details>
        {inventory && <div className="protection">
          <b>{inventory.protected?'已登记保护':'未选择保护'}</b>
          <ReceiptLine version={version} selected={inventory.protected}/>
          <p>引用本版本的任务　{inventory.referenced_by.join('、') || '无'}</p>
          <p>选择只绑定当前版本。跨盘复制并读回核对后，状态才会变为已保护。</p>
          <button disabled={busy} onClick={protect}>{inventory.protected?'撤销保护选择':'登记保护选择'}</button>
        </div>}
      </> : <Select rows={review.episodes} review={review} version={version} open={open}/>}
    </>}
  </section>
}
