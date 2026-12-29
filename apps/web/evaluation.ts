import type {Run, Version} from './run.ts'

export const names = {
  libero: 'LIBERO', robotwin: 'RoboTwin', robocasa: 'RoboCasa365', robodojo: 'RoboDojo',
}
export type Provider = keyof typeof names
export type Scenario = {group:string; task:string; seed:number; repetitions:number; max_steps:number}
export type Profile = {
  digest:string; weights:Version; environment:Version; reference:boolean; minimum_mib:number; vectorized_mib:number|null
}
export type Program = {
  digest:string; profiles:Profile[]
  program:{benchmark:Provider; revision:string; adapter:string; reference_weights:string; scenarios:Scenario[]}
}
export type Benchmark = {
  id:Provider; name:string; programs:Program[]; episodes:number
  initialization:string; metric:string; policy:string; reason:string|null
}
export type Catalogue = {binding:string|null; benchmarks:Benchmark[]}
export type Scope = 'single'|'many'|'all'
export type Choice = Pick<Scenario,'group'|'task'|'seed'> & {count:number; retain:number|null}
export type Selection = {
  benchmark:Provider; binding:string; profiles:string[]; cases:Choice[]; interactive:boolean
}
export type Draft = {
  scope:Scope; selected:string[]; profiles:string[]; count:string; interactive:boolean
  retain?:{target:string; episode:string}
}

const groups:Record<string,string> = {
  libero_spatial:'空间关系', libero_object:'物体识别', libero_goal:'目标理解', libero_10:'长时序',
  demo_clean:'常规场景', demo_randomized:'随机场景',
  atomic_seen:'原子任务 · 已见', composite_seen:'组合任务 · 已见', composite_unseen:'组合任务 · 未见',
  Generalization:'泛化', Precision:'精确操作', 'Long-Horizon':'长时序', Memory:'记忆', Open:'开放任务',
}
export function groupTitle(group:string) {return groups[group] ?? group}
export function scenarioKey(s:Pick<Scenario,'group'|'task'|'seed'>) {
  return [s.group, s.task, s.seed].join('/')
}
export function conditions(b:Benchmark) {
  return b.programs.flatMap(p=>p.program.scenarios.map(s=>({...s, key:scenarioKey(s), program:p})))
}

export function initial(b:Benchmark):Draft {
  const rows=conditions(b)
  const first=rows.find(r=>r.program.profiles.length) ?? rows[0]
  return {
    scope:'single', selected:first?[first.key]:[], count:'1', interactive:false,
    profiles:b.programs.flatMap(p=>{
      const profile=p.profiles.find(v=>v.reference) ?? p.profiles[0]
      return profile?[profile.digest]:[]
    }),
  }
}

// Only selected programs contribute profiles. A seed-specific model never multiplies other seeds.
export function plan(b:Benchmark, binding:string|null, draft:Draft) {
  const rows=conditions(b)
  const all=draft.scope==='all'
  const selected=rows.filter(r=>all || draft.selected.includes(r.key))
  const programs=[...new Set(selected.map(r=>r.program))]
  const chosen=(p:Program)=>p.profiles.filter(model=>draft.profiles.includes(model.digest))
  const profiles=programs.flatMap(chosen)
  const max=selected.length ? Math.min(...selected.map(r=>r.repetitions)) : 0
  const count=Number(draft.count)
  const keep=draft.retain
  const targets=(key:string)=>keep && (keep.target==='all' || keep.target===key)
  const cases=selected.map(({group,task,seed,repetitions,key})=>({
    group, task, seed, count:all?repetitions:count, retain:targets(key)?Number(keep?.episode)-1:null,
  }))
  const vectorized=b.id==='libero' && cases.some(c=>c.count===20)
  const full=cases.length===rows.length && cases.every((c,i)=>c.count===rows[i].repetitions)
  let jobs=0, episodes=0, retained=0
  selected.forEach((r,i)=>{
    const copies=chosen(r.program).length
    jobs+=copies
    episodes+=copies*cases[i].count
    if (cases[i].retain!==null) retained+=copies
  })
  const reason =
    !binding ? '本站尚未绑定评测环境' :
    !selected.length ? '请先选择任务' :
    !all && (selected.length!==draft.selected.length || draft.scope==='single' && selected.length!==1) ? '请重新核对任务选择' :
    programs.some(p=>!p.profiles.length) ? b.reason || '所选任务缺少已核验的环境和权重' :
    programs.some(p=>!chosen(p).length) ? '请为所选条件分别选择可用权重' :
    profiles.length>3 ? '一次最多选择 3 套权重' :
    !all && (!Number.isSafeInteger(count) || count<1 || count>max) ? '每项请选择 1 至 '+max+' 个回合' :
    keep && (!retained || cases.some(c=>c.retain!==null && (!Number.isSafeInteger(c.retain) || c.retain<0 || c.retain>=c.count))) ? '留存回合须在已选范围内' :
    ''
  const selection:Selection|undefined=reason || !binding ? undefined : {
    benchmark:b.id, binding, profiles:profiles.map(p=>p.digest), cases,
    interactive:episodes===1 && draft.interactive,
  }
  return {selection,reason,programs,selected,profiles,full,max,jobs,episodes,retained,vectorized}
}

export function prepare(selection:Selection, pending?:{key:string;body:string}) {
  const body=JSON.stringify(selection)
  return pending?.body===body ? pending : {key:crypto.randomUUID(),body}
}

export async function submitEvaluation({key,body}:ReturnType<typeof prepare>, send=fetch) {
  try {
    const response=await send('/api/evaluations/'+encodeURIComponent(key),{
      method:'PUT',headers:{'Content-Type':'application/json'},body,
    })
    if (response.ok && (await response.json()).key===key) return {key,accepted:true,blocked:false}
    // A retry refused during maintenance says nothing about a lost first response.
    return {key,accepted:false,blocked:[400,403,404,409,412,413,422].includes(response.status)}
  } catch {
    return {key,accepted:false,blocked:false}
  }
}

export type Listing = {
  seq:number; key:string; submitted_at:string; benchmark:Provider
  jobs:number; completed:number; cancelled:number; failed:number
}
type Scores = {
  group:string; seed:number; requested:number; valid:number; success_rate:number|null; mean_score:number|null
}
export type Summary = Scores & {
  benchmark:Provider; run_id:string; state:Run['state']; failure:string|null; paused:boolean
  task:string; weights:Version; protocol:string; comparison:string|null; maximum:number
  successes:number; score_sum:number; seconds:number
  missing:number; native_failures:number; vectorized:boolean; screened:number
}
export type Native = {
  weights:{seed:number;sha256:string}[]; reference:boolean; complete:boolean; filled:number; required:number
  groups:{
    group:string; filled:number; required:number
    success_rate:number|null; mean_score:number|null; success_std:number|null; score_std:number|null
  }[]
  cells:{group:string;task:string;seed:number;valid:number;required:number;success_rate:number|null;mean_score:number|null}[]
}
export type Report = {
  key:string; benchmark:Provider; runs:Summary[]
  groups:(Scores & {weights:string; tasks:number; missing:number})[]
  native:Native[]
}

export function coverage(report:Report, b?:Benchmark) {
  if (!b || report.benchmark!==b.id || !report.runs.length) return '协议待核对'
  const matched=new Map<string, Set<string>>()
  for (const row of report.runs) {
    const program=b.programs.find(p=>p.digest===row.protocol)
    const task=program?.program.scenarios.find(s=>scenarioKey(s)===scenarioKey(row))
    if (!task || row.maximum!==task.repetitions) return '协议待核对'
    if (row.requested!==task.repetitions) return '本次抽样'
    const key=row.protocol+'/'+row.weights.sha256
    const seen=matched.get(key) ?? new Set()
    seen.add(scenarioKey(row))
    matched.set(key,seen)
  }
  // Each weight must cover its entire program. Combining disjoint model samples is insufficient.
  for (const p of b.programs) {
    const sets=[...matched.entries()].filter(([key])=>key.startsWith(p.digest+'/'))
    if (!sets.length || sets.some(([,seen])=>seen.size!==p.program.scenarios.length)) return '本次抽样'
  }
  return '完整协议'
}

export function elapsed(row:Pick<Summary,'vectorized'|'seconds'|'valid'>) {
  if (!row.valid) return '暂无有效回合计时'
  return (row.vectorized?'向量批用时 ':'串行回合合计 ')+row.seconds.toFixed(2)+' 秒'
}

export function comparisonRows(primary:Report, other?:Report) {
  const byTask=new Map<string, Summary[]>()
  const key=(r:Summary)=>[r.benchmark,scenarioKey(r),r.protocol,r.requested,r.valid,r.comparison].join('/')
  for (const row of primary.runs) {
    if (!row.valid || !row.comparison || !row.protocol || row.benchmark!==primary.benchmark) continue
    const k=key(row)
    if (!byTask.has(k)) byTask.set(k,[])
    byTask.get(k)!.push(row)
  }
  const primaryRuns=new Set(primary.runs.map(r=>r.run_id))
  if (other?.benchmark===primary.benchmark) {
    for (const row of other.runs) {
      if (!primaryRuns.has(row.run_id)) byTask.get(key(row))?.push(row)
    }
  }
  return [...byTask.values()].filter(rows=>{
    if (other && rows.every(r=>primaryRuns.has(r.run_id))) return false
    return new Set(rows.map(r=>r.weights.sha256)).size>1
  })
}
