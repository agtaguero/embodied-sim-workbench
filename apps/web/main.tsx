import {useEffect, useState} from 'react'
import {createRoot} from 'react-dom/client'
import {Production, Recorder} from './production.tsx'
import {attemptFailure, ChangedTemplate, outcome, taskName, read, memberUrl, resultFiles, phase, type Detail, type Row, siteLabel, status, submission, type Version, type Run, type Trial} from './run.ts'
import {Library, DatasetResult} from './datasets.tsx'
import {BatchProtection, Protection, ProtectionProvider, ReceiptLine} from './safeguards.tsx'
import {Assets} from './assets.tsx'
import {Benchmarks, Records, EvaluationReport} from './evaluations.tsx'
import {groupTitle} from './evaluation.ts'
import './style.css'
import './evaluation.css'

function Results({result,open,run}: {run:Run; open:(id:string)=>void; result: Run['results'][number]}) {
  const [files, setFiles] = useState<Awaited<ReturnType<typeof resultFiles>>>()
  const [error, setError] = useState('')
  const {version, batch, attachment_state} = result
  useEffect(() => {
    const controller=new AbortController()
    const {signal}=controller
    resultFiles(version,attachment_state,signal)
      .then(data=>{if(!signal.aborted) setFiles(data)})
      .catch(e=>{if(!signal.aborted) setError('无法核实结果附件。'+e.message+'。请刷新后核对版本状态。')})
    return ()=>controller.abort()
  }, [version.version_id, version.sha256, attachment_state])
  const paths=files?.paths ?? []
  if (paths.includes('report.json') && ['quality','export'].includes(batch.results[0].work_id)) {
    return <DatasetResult version={version} paths={paths} open={open}/>
  }
  const url = (name: string) => paths.includes(name) ? memberUrl(version, paths, name) : undefined
  return <section className="results">
    <h2>已提交结果 <small>批次 {batch.batch_index+1}</small></h2>
    <p>结果版本 <code>{version.version_id}</code></p>
    {['ready','hidden'].includes(attachment_state) && (run.request.requirements.gpus===1
      ? <BatchProtection version={version} runId={run.run_id} evaluation={!!run.request.config.evaluation}/>
      : <ReceiptLine version={version}/>)}
    {files?.notice && <p role="status">{files.notice}</p>}
    {error && <p role="alert">{error}</p>}
    <div className="episodes">{batch.results.map((episode, i) => {
      const name = episode.work_id
      const report = url('summary.json')
      if (report) return <Report key={name} url={report}/>
      if (['quality','export','inspect'].includes(name)) {
        return <article key={name}><b>{taskName(false,'script',name)} · {outcome(episode.native_result)}</b></article>
      }
      const movie = url(name + '.mp4')
      const score = url(name + '.json')
      const sidecar = episode.trajectory && url(episode.trajectory.sidecar.path)
      const measurement = episode.measurement
      const raw = measurement && url(name + '.zip')
      return <article key={name}>
        {movie && <video controls preload={measurement?'none':'metadata'} src={movie} aria-label={'回合 ' + (batch.batch_index+i+1) + ' 录像'}
          onError={()=>setError('回合 '+(batch.batch_index+i+1)+' 录像播放失败。请核对附件状态和浏览器格式支持。')} />}
        <div><b>回合 {batch.batch_index+i+1} · {outcome(episode.native_result)}</b>
          <p>{episode.steps} 步{sidecar ? ' · 已留存轨迹' : raw ? ' · 已留存原生变频记录' : movie && score ? ' · 计分与录像' : ''}</p>
          {measurement && <>
            <p>原生得分 {measurement.score} · {measurement.seconds.toFixed(2)} 秒</p>
            {measurement.native_seed!=null && <p>原生种子 {measurement.native_seed}</p>}
            <details>
              <summary>本回合记录</summary>
              <p>{measurement.instruction}</p>
              <p>{measurement.frame_count} 帧录像 · {measurement.observation_count} 次观测 · {measurement.requests} 次推理</p>
              {measurement.screened!=null && <p>筛除 {measurement.screened} 个种子 · 后续种子 {measurement.next_seed}</p>}
            </details>
            {raw && <a href={raw} download={name+'.zip'}>原生变频记录</a>}
            {url(name+'-initial.npz') && <a href={url(name+'-initial.npz')} download>初次决策观测</a>}
          </>}
          {score && <a href={score} download={name + '.json'}>计分文件</a>}
          {url(name+'.hdf5') && <a href={url(name+'.hdf5')} download={name+'.hdf5'}>原生 HDF5</a>}
          {sidecar && <a href={sidecar} download>轨迹索引</a>}
        </div>
      </article>
    })}</div>
    {paths.length>0 && <details><summary>版本文件（{paths.length}）</summary>
      {paths.map(p => <a key={p} href={url(p)} download={p.split('/').pop()}>{p}</a>)}
    </details>}
  </section>
}

function RunResults({run,open}:{run:Run;open:(id:string)=>void}) {
  const [page,move]=useState(0)
  const count=run.results.length
  const start=page*10
  return <>
    {count>10 && <div className="controls result-pages">
      <button disabled={!page} onClick={()=>move(page-1)}>上一页</button>
      <small>结果批次 {start+1} – {Math.min(start+10,count)} / {count}</small>
      <button disabled={start+10>=count} onClick={()=>move(page+1)}>下一页</button>
    </div>}
    {run.results.slice(start,start+10).map(r=><Results key={r.version.version_id+':'+r.attachment_state} result={r} open={open} run={run}/>)}
  </>
}

function Inspection({open}: {open: (run: Run) => void}) {
  const [file, choose] = useState<Blob>()
  const [textMode, setTextMode] = useState(false)
  const [key, setKey] = useState('')
  const [version, setVersion] = useState<Version>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function proceed() {
    if (!file) return
    setBusy(true)
    setError('')
    try {
      if (!version) setVersion(await read<Version>('/api/inputs/' + key, {method: 'PUT', body: file}))
      else open(await read<Run>('/api/inspections/' + key, {
        method: 'PUT', headers: {'Content-Type':'application/json'}, body: JSON.stringify(version),
      }))
    } catch {setError('未能确认操作结果，请重试同一文件。')}
    finally {setBusy(false)}
  }
  return <section className="upload">
    <h2>文件检查 <small>CPU 任务</small></h2>
    <p>上传一个文件，检查字节分布并生成可下载的摘要。</p>
    <div className="controls">
      <button className="mode" aria-pressed={!textMode} disabled={busy} onClick={()=>{
        if (textMode) {setTextMode(false); choose(undefined); setVersion(undefined); setError('')}
      }}>本地文件</button>
      <button className="mode" aria-pressed={textMode} disabled={busy} onClick={()=>{
        if (!textMode) {setTextMode(true); choose(undefined); setVersion(undefined); setError('')}
      }}>输入文本</button>
    </div>
    {textMode ? <label className="picker">文本内容
      <textarea disabled={busy} rows={4} maxLength={2**20} placeholder="输入需要检查的文本" onChange={e=>{
        choose(new Blob([e.target.value],{type:'text/plain'})); setVersion(undefined)
        setError(''); setKey(crypto.randomUUID())
      }}/>
    </label> : <label className="picker">选择文件
      <input type="file" disabled={busy} onChange={e => {
        choose(e.target.files?.[0]); setVersion(undefined); setError(''); setKey(crypto.randomUUID())
      }}/>
    </label>}
    <p className="note">单个文件 · 1 字节至 1 MiB{file ? ' · 已选 '+file.size+' 字节' : ''}</p>
    {version && <p role="status">已提交输入版本 <code>{version.version_id}</code></p>}
    {error && <p role="alert">{error}</p>}
    <button onClick={proceed} disabled={busy || !file?.size || file.size > 2**20}>
      {busy ? '正在确认…' : version ? '创建 CPU 任务' : '上传文件'} <span>→</span>
    </button>
  </section>
}

function History({open,report}: {open: (id: string) => void; report:(key:string)=>void}) {
  const [rows, setRows] = useState<Row[]>([])
  const [pages, setPages] = useState<number[]>([])
  const [error, setError] = useState(false)
  useEffect(() => {
    let active = true
    const before = pages[pages.length-1]
    async function refresh() {
      try {
        const updated = await read<Row[]>('/api/runs' + (before ? '?before=' + before : ''))
        if (active) {setRows(updated); setError(false)}
      } catch {if (active) setError(true)}
    }
    refresh()
    const timer = window.setInterval(refresh, 5000)
    return () => {active=false; clearInterval(timer)}
  },[pages])
  return <section className="history">
    <h2>最近任务 <small>第 {pages.length+1} 页</small></h2>
    {error ? <p role="alert">暂时无法读取列表，正在重试。</p> :
      !rows.length && <p className="note">还没有任务。提交后可在这里查看进度。</p>}
    {rows.slice(0,10).map(r => <div key={r.seq} className="task-row">
      <button className="row" onClick={() => open(r.run_id)}>
      <b>{taskName(r.gpu, r.action_source, r.work_id,r.benchmark)}
        {r.scenario_task && <small>{groupTitle(r.scenario_group ?? '')} · {r.scenario_task.replaceAll('_',' ')}</small>}
      </b>
      <code>{r.run_id.slice(0,8)}</code>
      <span>{['completed','cancelled','cancelling'].includes(r.state) ? status[r.state] :
        r.failure ? '中断' : r.paused ? '暂停' : status[r.state]} ›</span>
      </button>
      {r.evaluation_key && <button className="see-report" onClick={()=>report(r.evaluation_key!)}>评测报告</button>}
    </div>)}
    {(pages.length>0 || rows.length>10) && <div className="controls">
      <button disabled={!pages.length} onClick={() => setPages(pages.slice(0,-1))}>上一页</button>
      <button disabled={rows.length<=10} onClick={() => setPages([...pages, rows[9].seq])}>下一页</button>
    </div>}
  </section>
}

function DetailPanel({run, info}: {run: Run; info: Detail}) {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const active = info.attempts.some(a => !a.released)
  async function act(action: string) {
    setBusy(true); setError('')
    try {await read('/api/runs/' + run.run_id + '/' + action, {method: 'POST'})}
    catch {setError('状态已变化或站点正在维护，请核对最新进度。')}
    finally {setBusy(false)}
  }
  const {evaluation,policy,protocol} = run.request.config
  const completed = run.results.reduce((n,r) => n + r.batch.results.length, 0)
  return <section className="detail">
    <h2>{taskName(info.gpu, run.request.config.action_source, run.request.config.work[0].work_id, evaluation?.benchmark)} <small role="status">{phase(run.state, info)}</small></h2>
    {evaluation && <div className="run-plan">
      <b>{evaluation.scenario.task.replaceAll('_',' ')}</b>
      <p>{groupTitle(evaluation.scenario.group)} · 种子 {evaluation.scenario.seed} · {evaluation.scenario.max_steps} 步上限</p>
      <p>{run.request.config.work.length} / {evaluation.scenario.repetitions} 回合
        {evaluation.vectorized && ' · 向量环境'}
        {evaluation.retain!==null && ' · 留存第 '+(evaluation.retain+1)+' 回合'}</p>
      <p>权重 {policy?.weights.version_id} · <code title={policy?.weights.sha256}>{policy?.weights.sha256.slice(0,12)}</code>
        {' · 协议 '}<code title={protocol.sha256}>{protocol.sha256.slice(0,12)}</code></p>
    </div>}
    <p>已提交 {completed} / {run.request.config.work.length} 个工作项</p>
    <code className="run">{run.run_id}</code>
    {info.gpu && run.request.config.action_source !== 'policy' && <p>{run.request.config.work[0].instruction}</p>}
    {run.state==='running' && run.request.config.action_source==='operator' && !info.failure && active &&
      <Recorder key={run.run_id} runId={run.run_id} yielding={!!(info.yielding || info.paused || info.window || info.mode!=='open')}/>}
    {run.request.sources.map(v => <p key={v.version_id}>输入版本 <code>{v.version_id}</code></p>)}
    {info.failure && <p role="alert">{attemptFailure(run.state,info)}</p>}
    {info.uploads.map(name => <p key={name}>待核对 <code>{name}</code></p>)}
    {['running','preparing'].includes(run.state) && <div className="controls">
      {info.failure ? <button disabled={busy || active || !!info.uploads.length} onClick={() => act('retry')}>重试</button> :
        info.paused ? <button disabled={busy || active} onClick={() => act('resume')}>继续</button> :
        <button disabled={busy} onClick={() => act('pause')}>暂停</button>}
      <button disabled={busy} className="cancel" onClick={() => act('cancel')}>取消任务</button>
    </div>}
    {error && <p role="alert">{error}</p>}
    {info.attempts.map(a => <details key={a.attempt}>
      <summary>{a.preparation ? '准备' : '执行'}日志 · {a.phase} · {a.attempt.slice(0,8)}</summary>
      <code>Job {a.job_name} · {a.job_uid}<br/>Pod {a.pod_uid ?? '等待绑定'}</code>
      {a.log?.map((l,i) => <p className="note" key={i}>{new Date(l.at*1000).toLocaleTimeString()}　{l.role} · {l.event}</p>)}
    </details>)}
  </section>
}

function Report({url}: {url: string}) {
  const [summary, setSummary] = useState<{bytes: number; distinct: number; sha256: string}>()
  const [error, setError] = useState(false)
  useEffect(() => {read<NonNullable<typeof summary>>(url).then(setSummary).catch(() => setError(true))}, [url])
  return <div>{summary && <><b>{summary.bytes} 字节 · {summary.distinct} 种字节值</b>
    <p>输入 SHA-256　<code>{summary.sha256}</code></p></>}
    {error && <p role="alert">预览失败，请检查版本。</p>}
    <a href={url} download="summary.json">下载摘要</a></div>
}

const tabs = [
  ['bench','Benchmark'], ['material','资源库'], ['weights','模型库'], ['records','实验与运行'], ['datasets','数据集'],
] as const
const tools = [['cpu','文件检查'],['list','任务列表'],['protection','保护与恢复']] as const
const benchmarkTabs = [['bench','基准评测'],['gpu','新建评测'],['produce','数据生产']] as const
type View = typeof tabs[number][0] | typeof tools[number][0] | typeof benchmarkTabs[number][0]
const reportLink = /^#evaluations\/([A-Za-z0-9][A-Za-z0-9_.-]{0,127})(?:\/([A-Za-z0-9][A-Za-z0-9_.-]{0,127}))?$/.exec(location.hash)

function App() {
  const [info, setInfo] = useState<Detail>()
  const [page, setView] = useState<View>(reportLink?'records':'gpu')
  const [report,setReport]=useState<{key:string;other?:string}|undefined>(reportLink?{key:reportLink[1],other:reportLink[2]}:undefined)
  const [interactive, setInteractive] = useState(false)
  const [trial, setTrial] = useState<Trial>()
  const [keep, setKeep] = useState(false)
  const [run, setRun] = useState<Run>()
  const [pending, setPending] = useState<ReturnType<typeof submission>>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [id, setId] = useState(reportLink?'':location.hash.slice(1))
  const limited = trial?.evaluation_only
  const view = limited && page==='gpu' ? 'bench' : page
  const active = id || view==='list' ? 'records' :
    view==='cpu' ? 'material' : view==='gpu' || view==='produce' ? 'bench' : view
  useEffect(() => {
    read<Trial>('/api/trial').then(setTrial)
      .catch(e => setError('无法读取站点配置。'+e.message+'。请刷新重试。'))
  }, [])
  useEffect(() => {
    setInfo(undefined)
    setRun(undefined)
    if (!id || !trial) return
    let active = true
    let timer: number
    async function refresh() {
      try {
        const data = await read<Run>('/api/runs/' + encodeURIComponent(id))
        const next = trial?.scheduled ? await read<Detail>('/api/runs/'+encodeURIComponent(id)+'/status') : undefined
        if (!active) return
        setInfo(next)
        setRun(data)
        setError('')
        if (['completed', 'cancelled'].includes(data.state) && !next?.attempts.some(a=>!a.released)) return
      } catch {
        if (!active) return
        setError('暂时无法读取运行状态，正在重试。')
      }
      timer = window.setTimeout(refresh, 2500)
    }
    refresh()
    return () => {active = false; clearTimeout(timer)}
  }, [id,trial])
  function show(next: string) {
    window.scrollTo(0,0)
    history.replaceState(null,'',next ? '#'+next : '/')
    setId(next)
    setError('')
  }

  function visit(next:View) {
    show('')
    setReport(undefined)
    setView(next)
  }
  function openReport(key:string,other?:string) {
    visit('records')
    setReport({key,other})
    history.replaceState(null,'','#evaluations/'+key+(other?'/'+other:''))
  }

  async function submit() {
    const request = submission(keep, pending)
    setBusy(true)
    setPending(request)
    setError('')
    try {
      const data = await read<Run>('/api/requests/' + request.key, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({keep: request.keep, interactive, revision: trial?.revision}),
      })
      show(data.run_id)
      setPending(undefined)
    } catch (e) {
      setError(e instanceof ChangedTemplate ? e.message : '提交结果未知，请按原请求重试。')
    } finally {setBusy(false)}
  }
  return <>
    <header><div><span className="brand"><svg width="30" height="30" viewBox="0 0 32 32" aria-hidden="true">
      <path d="M16 2 29 9v14l-13 7-13-7V9Z M3 9l13 7 13-7M16 16v14M9 6l13 7v7"
        fill="none" stroke="currentColor" strokeWidth="2.3" strokeLinejoin="round"/></svg>仿真工作台</span>
      {trial && <span className="site" data-environment={trial.environment}>{siteLabel(trial)}</span>}
      {trial?.scheduled && <div className="utilities">{tools.filter(([v])=>!limited || v!=='cpu').map(([v,label])=>
        <button key={v} aria-pressed={!id && v===view} onClick={()=>visit(v)}>{label}</button>
      )}</div>}
    </div></header>
    <main>
      {trial?.scheduled && <>
        <nav aria-label="工作台">{tabs.filter(([v])=>!limited || v==='bench' || v==='records').map(([v,label])=>
          <button key={v} aria-pressed={active===v} onClick={()=>visit(v)}>{label}</button>
        )}</nav>
        {!limited && active==='bench' && <div className="subnav" role="group" aria-label="基准操作">
          {benchmarkTabs.map(([v,label])=><button key={v} aria-pressed={view===v} onClick={()=>visit(v)}>
            {label}{v==='gpu' && <small>OpenPI 示例</small>}
          </button>)}
        </div>}
        {id && report && <button className="back-report" onClick={()=>openReport(report.key,report.other)}>‹ 返回评测报告</button>}
      </>}
      <ProtectionProvider key={id || 'tab:'+view} active={!!id || ['protection','datasets','material','weights'].includes(view)}>
      {error && <p role="alert">{error}</p>}
      {!trial ? !error && <p role="status">正在读取站点配置…</p> :
       id && trial.scheduled ? info && run?.run_id===id ? <DetailPanel run={run} info={info}/> : <p>正在查询任务…</p> :
       view==='bench' ? <Benchmarks open={openReport} history={()=>visit('records')}/> :
       view==='material' || view==='weights' ? <Assets key={view} mode={view} open={show}/> :
       view==='records' ? report ?
          <EvaluationReport key={report.key} id={report.key} other={report.other} open={show} back={()=>visit('records')}/> :
          <Records open={openReport} create={()=>visit('bench')}/> :
       view==='protection' ? <Protection/> :
       view==='datasets' ? <Library open={show}/> : view==='produce' ? <Production open={show} revision={trial.revision}/> : view==='list' ? <History open={show} report={openReport}/> : view==='cpu' ? <Inspection open={data=>show(data.run_id)}/> :
       trial.evaluation_only ? null : <><div className="overline">LIBERO <span>/</span> SPATIAL 00</div>
      <h1>将黑碗放到盘子上</h1>
      <p lang="en" className="instruction">{trial?.instruction}</p>
      <div className="grid">
        <section className="views">
          <h2>初态预览 <small>回合 1</small></h2>
          <div className="cameras">{['主相机','腕部相机'].map((name, i) =>
            <figure key={name}><img src={'/preview/' + i} alt={name + '初态'}/><figcaption>{name}</figcaption></figure>
          )}</div>
          <footer><span>Panda</span><span>双路 RGB · 256 × 256</span><span>20 Hz</span></footer>
        </section>
        <section className="config">
          <h2>{id ? '运行详情' : '评测设置'}</h2>
          <dl>
            <dt>策略</dt><dd title={trial?.weights.sha256}>π0.5 · LIBERO</dd>
            <dt>评测范围</dt><dd>{trial?.work.length} 个初态 · 种子 {trial?.seed}</dd>
            <dt>执行方式</dt><dd>单环境 · 每 5 步重规划</dd>
          </dl>
          {id ? <>
            <p role="status">{run ? status[run.state] : '正在查询'}</p>
            <code className="run">{id}</code>
            <a href="/">新建评测</a>
          </> : <>
            <label><input type="checkbox" checked={keep} disabled={!!pending} onChange={e => setKeep(e.target.checked)}/>
              留存回合 1 的完整轨迹</label>
            {trial?.scheduled && <label><input type="checkbox" checked={interactive} disabled={!!pending}
              onChange={e=>setInteractive(e.target.checked)}/>交互优先</label>}
            <p className="note">两个回合均保留计分文件和预览录像。</p>
            <button disabled={busy || !trial} onClick={submit}>{busy ? '提交中…' : pending ? '重试原请求' : '提交评测'} <span>→</span></button>
          </>}
        </section>
      </div>
      <p className="note">采用 OpenPI 示例配置，仅用于开发验证。{trial?.scheduled ? '提交后自动排队。' : '由本机编排器手动派发。'}</p></>}
      {id && run?.run_id===id && <RunResults key={id} run={run} open={show}/>}
      </ProtectionProvider>
    </main>
  </>
}

createRoot(document.getElementById('root')!).render(<App/>)
