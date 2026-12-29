import {useEffect, useRef, useState} from 'react'
import {receipts} from './receipts.ts'
import {read, status} from './run.ts'
import {
  comparisonRows, conditions, coverage, elapsed, groupTitle, initial, names, plan, prepare, scenarioKey, submitEvaluation,
  type Benchmark, type Catalogue, type Draft, type Listing, type Provider, type Report,
  type Scope, type Selection, type Summary,
} from './evaluation.ts'

type OpenReport = (key:string, other?:string)=>void
const number=(n:number)=>n.toLocaleString('zh-CN')
const percent=(value:number|null)=>value===null?'—':(value*100).toFixed(1)+'%'
const score=(value:number|null)=>value===null?'—':value.toFixed(3)
const title=(task:string)=>task.replaceAll('_',' ')

function useData<T>(url:string, live:boolean|((data:T)=>boolean)=false) {
  const [revision,revise]=useState(0)
  const [result,update]=useState<{url:string; data?:T; error?:string}>()
  useEffect(()=>{
    if (!url) return
    const controller=new AbortController()
    const {signal}=controller
    let timer:number
    async function load() {
      let again=!!live
      try {
        const data=await read<T>(url,{signal})
        if (!signal.aborted) update({url,data})
        if (typeof live==='function') again=live(data)
      } catch {
        if (!signal.aborted) update(previous=>({
          url, data:previous?.url===url ? previous.data : undefined,
          error:live?'数据暂时无法更新，正在重试。':'读取失败，请刷新后重试。',
        }))
      }
      if (again && !signal.aborted) timer=window.setTimeout(load,5000)
    }
    load()
    return ()=>{controller.abort();clearTimeout(timer)}
  },[url,live,revision])
  return {...(result?.url===url ? result : {}), refresh:()=>revise(n=>n+1)}
}

const descriptions:Record<Provider,string> = {
  libero:'按初态顺序评测。每项选满 20 回合时使用向量环境，按原生完成信号判定。',
  robotwin:'从 100000 开始筛选原生种子。常规和随机场景分别统计。',
  robocasa:'按预训练场景与任务步数上限评测，分别统计已见和未见任务。',
  robodojo:'每个种子使用匹配权重。泛化任务区分基础与随机布局，分别统计成功率和完成得分。',
}

const candidate:Partial<Record<Provider,string>> = {
  robotwin:'ALOHA AgileX 第 29,999 步为候选参考权重，配套训练配置仍待核实。',
  robocasa:'多任务评测采用 pretrain 划分，候选参考权重为 pi05_pretrain_human300 第 75,000 步。',
}

function Materials({bench}:{bench:Benchmark}) {
  return <details className="protocol">
    <summary>协议与所需材料</summary>
    <dl>
      <dt>初始化</dt><dd>{bench.initialization}</dd>
      <dt>计分</dt><dd>{bench.metric}</dd>
      <dt>策略</dt><dd>{bench.policy}</dd>
    </dl>
    {bench.programs.map(({digest,program:p,profiles})=><div key={digest}>
      <b>{p.adapter} · 种子 {[...new Set(p.scenarios.map(s=>s.seed))].join('、')}</b>
      <dl>
        <dt>上游修订</dt><dd><code>{p.revision}</code></dd>
        <dt>协议摘要</dt><dd><code>{digest}</code></dd>
        <dt>参考权重</dt><dd><code>{p.reference_weights}</code></dd>
      </dl>
      {!profiles.length && <p className="warning">{bench.reason || '尚无已核验的配置'}</p>}
      {profiles.map(profile=><dl key={profile.digest}>
        <dt>场景版本</dt><dd>{profile.environment.version_id}<code>{profile.environment.sha256}</code></dd>
        <dt>权重版本</dt><dd>{profile.weights.version_id}<code>{profile.weights.sha256}</code></dd>
        <dt>串行所需空闲显存</dt><dd>{number(profile.minimum_mib)} MiB</dd>
        {profile.vectorized_mib && <><dt>20 并行所需空闲显存</dt><dd>{number(profile.vectorized_mib)} MiB</dd></>}
      </dl>)}
    </div>)}
  </details>
}

type Plan = ReturnType<typeof plan>
type Configure = {bench:Benchmark; draft:Draft; change:(d:Partial<Draft>)=>void; result:Plan}

function Scenarios({bench,draft,change,result}:Configure) {
  const [query,search]=useState('')
  const [group,setGroup]=useState('')
  const [seed,setSeed]=useState('')
  const [only,limit]=useState(false)
  const rows=conditions(bench)
  const groups=[...new Set(rows.map(r=>r.group))]
  const seeds=[...new Set(rows.map(r=>r.seed))]
  const {scope,selected}=draft
  const many=scope==='many'
  const shown=rows.filter(r=>
    (!group || group===r.group) && (!seed || seed===String(r.seed)) && (!only || selected.includes(r.key)) &&
    (r.task+' '+title(r.task)+' '+r.group+' '+groupTitle(r.group)).toLowerCase().includes(query.trim().toLowerCase()))
  const hidden=selected.length-shown.filter(r=>selected.includes(r.key)).length
  function select(keys:string[]) {
    change({selected:keys,retain:undefined,interactive:false})
  }
  function chooseScope(mode:Scope) {
    if (mode===scope) return
    const first=shown.find(r=>selected.includes(r.key)) ?? shown[0] ?? rows[0]
    change({scope:mode,selected:mode==='single' && first?[first.key]:selected,count:'1',retain:undefined,interactive:false})
    limit(false)
  }
  return <section className="scenario">
    <h2>任务与条件 <small>已选 {result.selected.length} / {rows.length} 项</small></h2>
    <div className="scope" role="group" aria-label="评测范围">
      {(['single','many','all'] as const).map((mode,i)=>
        <button key={mode} aria-pressed={scope===mode} onClick={()=>chooseScope(mode)}>
          {['单项试跑','选定多项','完整协议'][i]}
        </button>)}
    </div>
    <div className="search">
      <input type="search" value={query} aria-label="查找任务" placeholder="搜索任务或分组" onChange={e=>search(e.target.value)}/>
      <select aria-label="任务组" value={group} onChange={e=>setGroup(e.target.value)}>
        <option value="">全部分组</option>
        {groups.map(g=><option key={g} value={g}>{groupTitle(g)}</option>)}
      </select>
      {seeds.length>1 && <select aria-label="种子" value={seed} onChange={e=>setSeed(e.target.value)}>
        <option value="">所有种子</option>
        {seeds.map(s=><option key={s} value={s}>种子 {s}</option>)}
      </select>}
    </div>
    {many && <div className="tools">
      <button className="text" disabled={!shown.length} onClick={()=>select([...new Set([...selected,...shown.map(r=>r.key)])])}>
        选中筛选结果（{shown.length}）</button>
      <button className="text" disabled={!selected.length} onClick={()=>{select([]);limit(false)}}>清空</button>
      <label><input type="checkbox" checked={only} onChange={e=>limit(e.target.checked)}/>只看已选</label>
    </div>}
    {scope!=='all' && hidden>0 && <div className="tools">
      <small>{hidden} 个已选项不在当前筛选结果中</small>
      <button className="text" onClick={()=>{setGroup('');setSeed('');search('')}}>清除筛选</button>
    </div>}
    {scope==='all' && <p className="warning">全部分组与种子共 {number(bench.episodes)} 回合。筛选只影响浏览。</p>}
    <div className="scenario-list" key={JSON.stringify([query,group,seed,only])}>
      {!shown.length && <p className="note">{only?'当前筛选下没有已选项。':'没有匹配的任务，请调整筛选条件。'}</p>}
      {shown.map(r=><label className="scenario-row" key={r.key}>
        <input type={many || scope==='all'?'checkbox':'radio'} name="scenario" checked={scope==='all' || selected.includes(r.key)}
          disabled={scope==='all'} onChange={e=>select(!many?[r.key]:e.target.checked?[...selected,r.key]:selected.filter(k=>k!==r.key))}/>
        <span><b title={r.task}>{title(r.task)}</b>
          <small>{groupTitle(r.group)} · {r.group} · 种子 {r.seed}</small></span>
        <small>{r.repetitions} 回合<br/>{r.max_steps} 步上限</small>
      </label>)}
    </div>
    <Materials bench={bench}/>
  </section>
}

function Review({result,selection,request,book,close,open}:{
  book:ReturnType<typeof receipts>
  result:Plan; selection:Selection; request:ReturnType<typeof prepare>; close:()=>void; open:OpenReport
}) {
  const dialog=useRef<HTMLDialogElement>(null)
  const {key}=request
  const [busy,setBusy]=useState(false)
  const [error,setError]=useState(()=>book.read()?.key===key?'上次提交结果未确认，请核对原编号或重试原请求。':'')
  const [blocked,block]=useState(false)
  useEffect(()=>{dialog.current?.showModal()},[])
  async function submit() {
    setBusy(true)
    setError('')
    book.remember(request)
    const reply=await submitEvaluation(request)
    if (!dialog.current) return
    setBusy(false)
    if (reply.accepted) {
      book.clear(key)
      return open(key)
    }
    block(reply.blocked)
    setError(reply.blocked
      ? '本次提交受阻。请先按编号核对是否已受理，再检查权限、站点状态和可用配置。'
      : '尚未确认提交结果。请核对原编号，或使用同一编号重试。')
  }
  return <dialog ref={dialog} onCancel={e=>{e.preventDefault();if (!busy) close()}} aria-labelledby="confirm-title">
    <h2 id="confirm-title">核对{result.full?'完整协议':'本次抽样'}</h2>
    <p>{names[selection.benchmark]} · {result.selected.length} 项条件 · {result.profiles.length} 套权重</p>
    <p className="estimate"><b>{number(result.episodes)}</b> 个回合 · {number(result.jobs)} 个运行</p>
    <p>留存 {number(result.retained)} 条{selection.benchmark==='robotwin'?'原生变频记录':'完整轨迹'} · {selection.interactive?'交互优先':'后台排队'}</p>
    {result.full && <p className="warning">将执行全部锁定任务，可能长时间占用设备。</p>}
    <div className="confirm-list">
      {result.profiles.map(p=><p key={p.digest}>{p.weights.version_id} · <code>{p.weights.sha256.slice(0,12)}</code></p>)}
      {selection.cases.map((c,i)=><p key={result.selected[i].key}>
        {c.task} · {groupTitle(c.group)} · 种子 {c.seed} · {c.count} 回合{c.retain!==null?' · 留存第 '+(c.retain+1)+' 回合':''}
      </p>)}
    </div>
    {error && <p role="alert">{error}<br/>评测编号 <code>{key}</code></p>}
    <div className="controls">
      <button className="quiet" disabled={busy} onClick={close}>返回修改</button>
      {error && <button className="quiet" disabled={busy} onClick={()=>open(key)}>按编号核对</button>}
      {!blocked && <button disabled={busy} onClick={submit}>{busy?'提交中…':error?'重试原请求':'确认提交 '+number(result.episodes)+' 个回合'}</button>}
    </div>
  </dialog>
}

function Settings({bench,binding,draft,change,result,open}:Configure & {binding:string|null;open:OpenReport}) {
  const [book]=useState(()=>receipts('evaluation:'+binding+':'+bench.id))
  const [pending,update]=useState(book.read)
  const [review,verify]=useState(false)
  const [request,setRequest]=useState<ReturnType<typeof prepare>>()
  const {selected,programs,profiles,max,selection,reason}=result
  const {retain}=draft
  const target=selected.find(s=>s.key===retain?.target)
  const limit=draft.scope==='all'?target?.repetitions ?? max:Number(draft.count)
  function check() {
    if (!selection) return
    setRequest(prepare(selection,pending ?? request))
    verify(true)
  }
  return <section className="settings">
    <h2>评测设置 <small>{bench.name} · π0.5</small></h2>
    {draft.scope==='single' && selected[0] && <p className="chosen-task">
      {title(selected[0].task)}
      <small>{groupTitle(selected[0].group)} · 种子 {selected[0].seed}</small>
    </p>}
    <h3>已绑定权重 <small>已选 {profiles.length} 套</small></h3>
    {programs.map(p=><div key={p.digest}>
      {bench.programs.length>1 && <small>种子 {p.program.scenarios[0].seed}</small>}
      {!p.profiles.length && <p className="warning">尚未绑定匹配权重</p>}
      {p.profiles.map(row=><label className="weight" key={row.digest}>
        <input type="checkbox" checked={draft.profiles.includes(row.digest)}
          onChange={e=>change({profiles:e.target.checked?[...draft.profiles,row.digest]:draft.profiles.filter(d=>d!==row.digest),interactive:false})}/>
        <span>{row.weights.version_id} {row.reference && <em>参考权重</em>}
          <small><code title={row.weights.sha256}>{row.weights.sha256.slice(0,12)}</code> · 空闲显存 ≥ {number(result.vectorized ? row.vectorized_mib ?? row.minimum_mib : row.minimum_mib)} MiB</small>
        </span>
      </label>)}
    </div>)}
    {!programs.length && <p className="note">选择任务后可查看匹配的权重。</p>}
    {programs.some(p=>p.profiles.length>1) && <p className="note">可多选权重并按相同条件对照，每次最多 3 套。</p>}
    <div className="control-fields">
      {draft.scope==='all' ? <p>按各项协议执行全部回合</p> : <label>
        每项回合数{max>0 && <small>1 – {max}</small>}
        <input type="number" min="1" max={max || 1} disabled={!max} value={draft.count}
          onChange={e=>change({count:e.target.value,interactive:false})}/>
      </label>}
      <label><input type="checkbox" checked={!!retain} disabled={!selected.length}
        onChange={e=>change({retain:e.target.checked?{target:selected[0].key,episode:'1'}:undefined})}/>
        {bench.id==='robotwin'?'留存原生变频记录':'留存完整轨迹'}</label>
      {retain && <>
        {selected.length>1 && <select aria-label="留存任务" value={retain.target} onChange={e=>change({retain:{...retain,target:e.target.value}})}>
          <option value="all">每项均留存</option>
          {selected.map(s=><option key={s.key} value={s.key}>{groupTitle(s.group)} · 种子 {s.seed} · {title(s.task)}</option>)}
        </select>}
        <label>留存第几回合 <input type="number" min="1" max={limit} value={retain.episode}
          onChange={e=>change({retain:{...retain,episode:e.target.value}})}/></label>
        {bench.id==='robotwin' && <p className="note">保留原生时间戳与观测，不生成定频数据集。</p>}
      </>}
      {result.episodes===1 && <label><input type="checkbox" checked={draft.interactive}
        onChange={e=>change({interactive:e.target.checked})}/>交互优先</label>}
    </div>
    <div className="estimate">
      {selection ? <><b>{number(result.episodes)}</b> 个回合 <small>· {result.jobs} 个运行 · 留存 {result.retained} 条</small></> :
        <p className="warning">{reason===bench.reason?'所选条件暂不可运行':reason}</p>}
    </div>
    <p className="note">所有回合均保留原生计分与录像。</p>
    {pending && <div className="note">
      <p>上次提交结果未确认。原编号 <code>{pending.key}</code> 仅用于相同设置。清除编号不会取消任务。</p>
      <div className="controls">
        <button className="quiet" onClick={()=>open(pending.key)}>按编号核对</button>
        <button className="quiet" onClick={()=>{book.clear(pending.key);update(undefined);setRequest(undefined)}}>已核对，清除编号</button>
      </div>
    </div>}
    <button className="primary" disabled={!selection || !!pending && pending.body!==JSON.stringify(selection)} onClick={check}>
      {result.full?'核对完整协议':'核对评测'}<span aria-hidden="true">→</span>
    </button>
    {review && request && selection && <Review request={request} book={book} result={result} selection={selection} open={open} close={()=>{update(book.read());verify(false)}}/>}
  </section>
}

function Planner({bench,binding,open}:{bench:Benchmark;binding:string|null;open:OpenReport}) {
  const [draft,set]=useState(()=>initial(bench))
  const settings={bench,draft,change:(patch:Partial<Draft>)=>set(prev=>({...prev,...patch})),result:plan(bench,binding,draft)}
  return <>
    <p className="description">{descriptions[bench.id]}{candidate[bench.id]}</p>
    {bench.reason && <p className="warning">{bench.reason}</p>}
    <div className="planner">
      <Scenarios {...settings}/>
      <Settings {...settings} binding={binding} open={open}/>
    </div>
  </>
}

export function Benchmarks({open,history}:{open:OpenReport;history:()=>void}) {
  const {data,error,refresh}=useData<Catalogue>('/api/benchmarks')
  const [id,choose]=useState<Provider>('libero')
  const current=data?.benchmarks.find(b=>b.id===id) ?? data?.benchmarks[0]
  return <div className="evaluation">
    <div className="heading">
      <h1>选择基准</h1>
      <div className="tools">
        <button className="text" onClick={refresh}>刷新配置</button>
        <button className="quiet" onClick={history}>评测记录</button>
      </div>
    </div>
    {error && <p role="alert">{error}</p>}
    {!data && !error && <p role="status">正在加载评测目录…</p>}
    <div className="benchmarks" role="group" aria-label="选择基准">
      {data?.benchmarks.map(b=>{
        const ready=b.programs.filter(p=>p.profiles.length).length
        return <button key={b.id} aria-pressed={b===current} onClick={()=>choose(b.id)}>
          <b>{b.name}</b>
          <small>{number(b.episodes)} 回合</small>
          <em data-ready={!!ready}>{!ready?'待核验':ready===b.programs.length?'可用':'部分可用'}</em>
        </button>
      })}
    </div>
    {data && current && <Planner key={current.id+data.binding} bench={current} binding={data.binding} open={open}/>}
  </div>
}

export function Records({open,create}:{open:OpenReport;create:()=>void}) {
  const [pages,move]=useState<number[]>([])
  const [base,select]=useState<Listing>()
  const before=pages.at(-1)
  const {data,error}=useData<Listing[]>('/api/evaluations'+(before?'?before='+before:''),true)
  return <div className="evaluation">
    <div className="heading"><h1>评测记录</h1><button className="quiet" onClick={create}>发起评测</button></div>
    <section className="listing">
      <h2>最近评测 <small>第 {pages.length+1} 页</small></h2>
      {error && <p role="alert">{error}</p>}
      {!data && !error && <p role="status">正在查询评测…</p>}
      {data?.length===0 && <p className="note">还没有评测记录。示例评测和数据生产可在任务列表中查看。</p>}
      {base && <div className="notice">
        已选 {names[base.benchmark]} · {base.key.slice(0,8)}，请选另一批相同基准的评测。
        <button className="text" onClick={()=>select(undefined)}>取消对照</button>
      </div>}
      {data?.slice(0,10).map(r=><div className="record-row" key={r.key}>
        <div><b>{names[r.benchmark]}</b> <code title={r.key}>{r.key.slice(0,8)}</code>
          <small>{new Date(r.submitted_at).toLocaleString('zh-CN',{hour12:false})}</small></div>
        <div>
          <b>{r.completed} / {r.jobs} 个运行已完成</b>
          <small>{r.cancelled>0 && r.cancelled+' 个取消 '}{r.failed>0 && r.failed+' 个中断'}</small>
          <progress aria-label="已完成的运行" value={r.completed} max={r.jobs}/>
        </div>
        <div className="tools">
          <button className="text" disabled={!!base && (base.benchmark!==r.benchmark || base.key===r.key)}
            onClick={()=>base?open(base.key,r.key):select(r)}>{!base?'选作对照':base.key===r.key?'已选择':'对比报告'}</button>
          <button className="quiet" onClick={()=>open(r.key)}>查看报告</button>
        </div>
      </div>)}
      {(pages.length>0 || data && data.length>10) && <div className="controls">
        <button disabled={!pages.length} onClick={()=>move(pages.slice(0,-1))}>上一页</button>
        <button disabled={!data || data.length<=10} onClick={()=>data && move([...pages,data[9].seq])}>下一页</button>
      </div>}
    </section>
  </div>
}

function Scores({row}:{row:Report['groups'][number]|Summary}) {
  return <div className="scores">
    <span><small>有效回合</small>{row.valid} / {row.requested}</span>
    <span><small>成功率</small>{percent(row.success_rate)}</span>
    <span><small>平均得分</small>{score(row.mean_score)}</span>
  </div>
}

function RunRow({row,open,origin}:{row:Summary;open:(id:string)=>void;origin?:string}) {
  const done=['completed','cancelled','cancelling'].includes(row.state)
  const label=done?status[row.state]:row.failure?'中断':row.paused?'已暂停':status[row.state]
  return <div className="run-row">
    <div>
      {origin ? <small>批次 {origin.slice(0,8)}</small> : <>
        <b>{title(row.task)}</b>
        <small>{groupTitle(row.group)} · 种子 {row.seed}</small>
      </>}
      <details>
        <summary>{row.weights.version_id} · <code>{row.weights.sha256.slice(0,10)}</code></summary>
        <p>权重 <code>{row.weights.sha256}</code></p>
        <p>协议 <code>{row.protocol}</code></p>
        {row.comparison ? <p>对照条件 <code>{row.comparison}</code></p> :
          row.valid>0 && <p className="warning">记录缺少可核对的场景信息，无法跨权重对照。</p>}
        <p>成功 {row.successes} 回合 · 原生失败 {row.native_failures} 回合 · 缺 {row.missing} 回合</p>
        {row.benchmark==='robotwin' && <p>筛除 {row.screened} 个原生种子</p>}
      </details>
      <small>{elapsed(row)}</small>
      {row.failure && <p className="warning">{row.failure}</p>}
    </div>
    <Scores row={row}/>
    <div>
      <small>{label}</small>
      <button className="text" onClick={()=>open(row.run_id)}>查看运行 ›</button>
    </div>
  </div>
}

function ReportRows({report,other,open}:{report:Report;other?:Report;open:(id:string)=>void}) {
  const [query,setQuery]=useState('')
  const [group,filter]=useState('')
  const paired=comparisonRows(report,other)
  const [compare,toggle]=useState(!!other)
  const groups=[...new Set(report.runs.map(r=>r.group))]
  const match=(r:Summary)=>(!group || r.group===group) &&
    (r.task+' '+title(r.task)+' '+r.weights.version_id+' '+r.weights.sha256).toLowerCase().includes(query.trim().toLowerCase())
  const rows=report.runs.filter(match)
  const pairs=paired.filter(rr=>rr.some(match))
  const ids=new Set(report.runs.map(r=>r.run_id))
  return <section>
    <h2>{compare?'跨权重对照':'任务明细'} <small>{compare?pairs.length+' 组可比条件':rows.length+' 个运行'}</small></h2>
    {other && <p className="description">对照批次 <code>{other.key}</code></p>}
    <div className="search">
      <input type="search" value={query} placeholder="搜索任务或权重" aria-label="搜索任务或权重" onChange={e=>setQuery(e.target.value)}/>
      <select aria-label="筛选分组" value={group} onChange={e=>filter(e.target.value)}>
        <option value="">全部分组</option>
        {groups.map(g=><option value={g} key={g}>{groupTitle(g)}</option>)}
      </select>
      <button className="quiet" aria-pressed={compare} onClick={()=>toggle(!compare)}>
        {compare?'本批任务':'跨权重对照'}
      </button>
    </div>
    <p className="note">
      用时含重置、等待策略和录像，不含仿真器启动与提交。
      {report.benchmark==='libero' && '向量批从共同起点计到最后一个环境结束。'}
      {report.benchmark==='robotwin' && 'RoboTwin 的用时还包含专家筛选种子。'}
    </p>
    {compare ? <>
      <p className="note">仅对照任务、协议、运行条件相同，且已提交的场景与指令顺序一致的不同权重。</p>
      {!pairs.length && <p className="notice">当前没有可对照的权重。可在评测记录中选择另一批评测。</p>}
      {pairs.map(rr=><div key={rr[0].run_id} className="pair">
        <h3>{title(rr[0].task)} <small>{groupTitle(rr[0].group)} · 种子 {rr[0].seed} · 每套 {rr[0].requested} 回合</small></h3>
        {rr.map(row=><RunRow key={row.run_id} row={row} open={open} origin={ids.has(row.run_id)?report.key:other?.key}/>)}
      </div>)}
    </> : <>
      {!rows.length && <p className="note">没有匹配的运行。</p>}
      {rows.map(row=><RunRow key={row.run_id} row={row} open={open}/>)}
    </>}
  </section>
}

function NativeResults({report}:{report:Report}) {
  const dojo=report.benchmark==='robodojo'
  const versions=new Map(report.runs.map(r=>[r.weights.sha256,r.weights.version_id]))
  return <section className="native">
    <h2>原生协议统计 <small>仅计回合齐全的任务单元</small></h2>
    <p className="note">{dojo?
      '每个任务与种子的组合为一个单元。泛化任务需基础和随机布局各 25 回合，其余需 50 回合。每个能力维度先按种子分别计算已齐全任务的均值，再对有数据的种子取平均。± 表示种子间的总体标准差。':
      '同一任务在每种条件下须完成规定的所有回合，才纳入该组统计。'} 缺测不计零分。</p>
    {report.native?.map(bundle=><div className="bundle" key={bundle.weights.map(w=>w.seed+'-'+w.sha256).join('/')}>
      <h3>{bundle.reference?'参考权重':'其他权重'} · 已齐全 {bundle.filled} / {bundle.required} 个单元
        <small>{bundle.complete?'本组权重覆盖完整':'尚缺 '+(bundle.required-bundle.filled)+' 个单元'}</small>
      </h3>
      {bundle.weights.map(w=><p key={w.seed+'-'+w.sha256} className="description">种子 {w.seed} · {versions.get(w.sha256) ?? '权重'} · <code title={w.sha256}>{w.sha256.slice(0,12)}</code></p>)}
      <table aria-label="原生分组结果">
        <thead><tr><th>分组</th><th>齐全单元</th><th>成功率</th><th>平均得分</th></tr></thead>
        <tbody>{bundle.groups.map(row=><tr key={row.group}>
          <th scope="row">{groupTitle(row.group)}</th>
          <td>{row.filled} / {row.required}</td>
          <td>{percent(row.success_rate)}
            {dojo && row.success_std!=null && <small> ±{percent(row.success_std)}</small>}
          </td>
          <td>{score(row.mean_score)}
            {dojo && row.score_std!=null && <small> ±{score(row.score_std)}</small>}
          </td>
        </tr>)}</tbody>
      </table>
      <details>
        <summary>查看任务单元（{bundle.cells.length}）</summary>
        <div className="cells" tabIndex={0} aria-label="逐任务覆盖">
          {bundle.cells.map(cell=><div key={scenarioKey(cell)}>
            <b>{title(cell.task)}</b>
            <small>{groupTitle(cell.group)} · 种子 {cell.seed} · 有效 {cell.valid} / {cell.required} 回合</small>
            <small>成功率 {percent(cell.success_rate)} · 平均得分 {score(cell.mean_score)}</small>
          </div>)}
        </div>
      </details>
    </div>)}
    {!report.native?.length && <p className="notice">暂无可核对的原生协议统计。</p>}
  </section>
}

function inProgress(report:Report) {
  return report.runs.some(r=>r.state!=='completed' && r.state!=='cancelled')
}

export function EvaluationReport({id,other,open,back}:{
  id:string; other?:string; open:(run:string)=>void; back:()=>void
}) {
  const {data:catalog}=useData<Catalogue>('/api/benchmarks')
  const {data:report,error}=useData<Report>('/api/evaluations/'+encodeURIComponent(id),inProgress)
  const second=useData<Report>(other?'/api/evaluations/'+encodeURIComponent(other):'',inProgress)
  const bench=catalog?.benchmarks.find(b=>b.id===report?.benchmark)
  const rows=report?.runs ?? []
  const scope=report && coverage(report,bench)
  const details=useRef<HTMLDivElement>(null)
  const requested=rows.reduce((s,r)=>s+r.requested,0)
  const valid=rows.reduce((s,r)=>s+r.valid,0)
  const done=rows.filter(r=>r.state==='completed').length
  return <div className="evaluation evaluation-report">
    <div className="heading">
      <h1>{report && names[report.benchmark]} 评测报告</h1>
      <button className="quiet" onClick={back}>返回评测记录</button>
    </div>
    {(error || second.error) && <p role="alert">{error || second.error}</p>}
    {!report && !error && <p role="status">正在读取报告…</p>}
    {report && <>
      <section>
        <h2>{scope==='完整协议'?'完整协议排程':scope} <small>{done} / {rows.length} 个运行已完成</small></h2>
        <div className="tools">
          <p className="description">评测编号 <code>{report.key}</code></p>
          <button className="text" onClick={()=>details.current?.scrollIntoView()}>查看任务与对照 ↓</button>
        </div>
        <div className="estimate"><b>{number(valid)}</b> / {number(requested)} 个有效回合 <small>· 尚缺 {number(requested-valid)} 回合</small></div>
        <progress value={valid} max={requested} aria-label="有效回合进度"/>
        <p className="note">仅统计已提交的有效回合。未执行和中断部分不计入失败。参考权重表示文件摘要与协议清单一致。{candidate[report.benchmark]}本次结果尚未经官方核验。</p>
      </section>
      <NativeResults report={report}/>
      <section>
        <h2>已提交样本均值 <small>按种子与权重分别统计</small></h2>
        {report.groups.map(row=><div className="group-row" key={[row.group,row.seed,row.weights].join('/')}>
          <div><b>{groupTitle(row.group)}</b> · 种子 {row.seed}
            <small>{row.tasks} 项任务 · 权重 <code title={row.weights}>{row.weights.slice(0,12)}</code> · 缺 {row.missing} 回合</small>
          </div>
          <Scores row={row}/>
        </div>)}
      </section>
      <div ref={details} className="report-details">
      {other && !second.data ? !second.error && <p role="status">正在读取对照批次…</p> :
        <ReportRows report={report} other={second.data} open={open}/>}
      </div>
    </>}
  </div>
}
