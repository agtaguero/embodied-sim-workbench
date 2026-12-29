import assert from 'node:assert/strict'
import {test} from 'node:test'
import {comparisonRows, conditions, coverage, elapsed, initial, plan, prepare, scenarioKey, submitEvaluation} from './evaluation.ts'
import {taskName} from './run.ts'

const model=(digest,reference=false)=>({digest,reference,weights:{sha256:digest}})
function program(seed,profiles) {
  const scenarios=[
    {task:'sort',group:'Precision',seed,repetitions:50,max_steps:100},
    {task:'sort',group:'Generalization',seed,repetitions:25,max_steps:200},
    {task:'sort_random',group:'Generalization',seed,repetitions:25,max_steps:200},
  ]
  return {digest:'p'+seed,program:{scenarios},profiles}
}
const suite={id:'robodojo',episodes:300,programs:[0,1,2].map(s=>program(s,[model('m'+s,true)]))}
const weights={...suite,episodes:100,programs:[program(0,[model('alt'),model('m0',true)])]}
const request=(b,patch={})=>plan(b,'binding',{...initial(b),...patch})
const keys=conditions(suite).map(r=>r.key)

test('only a full LIBERO condition requires vector memory, including the full suite',()=>{
  const env=program(7,[model('m7')])
  for(const s of env.program.scenarios) s.repetitions=20
  const bench={id:'libero',programs:[env]}
  assert.equal(request(bench,{count:'19'}).vectorized,false)
  assert.equal(request(bench,{count:'20'}).vectorized,true)
  assert.equal(request(bench,{scope:'all'}).vectorized,true)
  assert.equal(request(suite,{count:'20'}).vectorized,false)
})

test('default is one condition, one episode and reference model, with no client launch fields',()=>{
  assert.deepEqual(request(weights).selection,{
    benchmark:'robodojo',binding:'binding',profiles:['m0'],interactive:false,
    cases:[{group:'Precision',task:'sort',seed:0,count:1,retain:null}],
  })
  assert.equal(request(suite,{interactive:true}).selection.interactive,true)
  assert.equal(taskName(true,'policy','episode-0','robotwin'),'RoboTwin 评测')
  assert.equal(taskName(true,'policy','episode-0',null),'LIBERO 评测')
})

test('matching seed profiles do not multiply other conditions or silently drop any',()=>{
  const all=request(suite,{scope:'all',count:'1',interactive:true})
  assert.equal(all.full,true)
  assert.equal(all.episodes,300)
  assert.equal(all.jobs,9)
  assert.deepEqual(all.selection.profiles,['m0','m1','m2'])
  assert.deepEqual(all.selection.cases.map(c=>c.count),[50,25,25,50,25,25,50,25,25])
  assert.equal(all.selection.interactive,false)
  const subset=request(suite,{scope:'many',selected:[keys[1],keys[2],keys[8]],count:'3'})
  assert.deepEqual(subset.selection.profiles,['m0','m2'])
  assert.equal(subset.episodes,9)
  assert.equal(subset.full,false)
  assert.equal(subset.max,25)
})

test('different installed weights expand jobs and disable interactive priority',()=>{
  const result=request(weights,{profiles:['m0','alt'],interactive:true,retain:{target:keys[0],episode:'1'}})
  assert.equal(result.jobs,2)
  assert.equal(result.episodes,2)
  assert.equal(result.retained,2)
  assert.equal(result.selection.interactive,false)
  const many={...suite,programs:[program(0,['a','b','c','d'].map(d=>model(d)))]}
  assert.equal(request(many,{profiles:['a','b','c','d']}).selection,undefined)
})

test('retention uses one-based UI numbers and only the selected conditions',()=>{
  const result=request(suite,{scope:'all',retain:{target:keys[0],episode:'50'}})
  assert.equal(result.retained,1)
  assert.equal(result.selection.cases[0].retain,49)
  assert.ok(result.selection.cases.slice(1).every(c=>c.retain===null))
  const all=request(suite,{scope:'all',retain:{target:'all',episode:'25'}})
  assert.equal(all.retained,9)
  assert.ok(all.selection.cases.every(c=>c.retain===24))
  for (const episode of ['','0','-1','3.1','26','abc'])
    assert.equal(request(suite,{scope:'all',retain:{target:'all',episode}}).selection,undefined)
  assert.equal(request(suite,{retain:{target:keys[3],episode:'1'}}).selection,undefined)
})

test('partial installation remains browsable, unavailable selections cannot run',()=>{
  const partial={...suite,programs:[program(0,[]),program(1,[model('m1')])],reason:'缺少对应种子材料'}
  assert.equal(conditions(partial).length,6)
  assert.equal(request(partial).selection.cases[0].seed,1)
  assert.equal(request(partial,{selected:[keys[0]]}).reason,partial.reason)
  assert.equal(request(partial,{scope:'all'}).selection,undefined)
  assert.equal(plan(suite,null,initial(suite)).selection,undefined)
  for (const patch of [{profiles:[]},{selected:[]},{selected:[keys[0],keys[1]]},
    {scope:'many',selected:[keys[0],keys[0]]},{scope:'many',selected:[keys[0],'unknown']},
    {profiles:['m1']},{count:'51'},{count:'NaN'},{count:'0'},{count:'1.1'}]) {
    assert.equal(request(suite,patch).selection,undefined)
  }
})

const reports=conditions(suite).map(r=>({
  run_id:r.key,benchmark:suite.id,group:r.group,seed:r.seed,task:r.task,
  comparison:'same',protocol:r.program.digest,weights:{sha256:'m'+r.seed},
  maximum:r.repetitions,requested:r.repetitions,valid:0,
}))
const report=runs=>({benchmark:suite.id,runs})
const first={...reports[0],valid:3}
const other={...first,run_id:'other',weights:{sha256:'different'}}

test('full scope requires each model to cover the entire matching protocol, irrespective of execution progress',()=>{
  assert.equal(coverage(report(reports),suite),'完整协议')
  assert.equal(coverage(report(reports.slice(0,-1)),suite),'本次抽样')
  assert.equal(coverage(report([...reports.slice(1),other]),suite),'本次抽样')
  assert.equal(coverage(report([...reports.slice(1),{...first,requested:1}]),suite),'本次抽样')
  assert.equal(coverage(report([{...first,protocol:'previous'}]),suite),'协议待核对')
  assert.equal(coverage(report(reports)),'协议待核对')
})

test('only distinct weights under identical comparison conditions can be paired',()=>{
  assert.notEqual(scenarioKey(reports[0]),scenarioKey(reports[1]))
  assert.deepEqual(comparisonRows(report([first,other])),[[first,other]])
  assert.deepEqual(comparisonRows(report([first,...reports.slice(1)]),report([other])),[[first,other]])
  for (const change of [{comparison:'other'},{weights:first.weights},{task:'other'},
    {protocol:'other'},{requested:1},{valid:2},{group:'other'},{benchmark:'robotwin'},{seed:2}]) {
    assert.deepEqual(comparisonRows(report([first]),report([{...other,...change}])),[])
  }
  assert.deepEqual(comparisonRows(report([first,other]),report([])),[])
})


test('reopening an unchanged review preserves the exact request, a new selection uses a new key',()=>{
  const pending=prepare(request(weights).selection)
  assert.deepEqual(prepare(request(weights).selection,pending),pending)
  const changed=prepare(request(weights,{count:'2'}).selection,pending)
  assert.notEqual(changed.key,pending.key)
  assert.equal(JSON.parse(changed.body).cases[0].count,2)
})

test('missing comparison identities fail closed and a repeated report is never paired with itself',()=>{
  assert.deepEqual(comparisonRows(report([{...first,comparison:null},{...other,comparison:null}])),[])
  assert.deepEqual(comparisonRows(report([first,other]),report([first,other])),[])
})

test('comparison requires at least one observed episode',()=>{
  assert.deepEqual(comparisonRows(report([{...first,valid:0},{...other,valid:0}])),[])
})

test('timing distinguishes a parallel batch from the serial sum and no committed results',()=>{
  const row={valid:20,seconds:12.375,vectorized:true}
  assert.equal(elapsed(row),'向量批用时 12.38 秒')
  assert.equal(elapsed({...row,vectorized:false}),'串行回合合计 12.38 秒')
  assert.equal(elapsed({...row,valid:0,seconds:0}),'暂无有效回合计时')
})

test('a lost reply followed by maintenance keeps the same key for read-only verification',async()=>{
  const pending=prepare(request(weights).selection)
  const calls=[]
  const send=async(url,options)=>{
    calls.push([url,options.body])
    if(calls.length===1) throw Error('lost response after commit')
    if(calls.length===2) return new Response(null,{status:409})
    return Response.json({key:pending.key})
  }
  assert.deepEqual(await submitEvaluation(pending,send),{key:pending.key,accepted:false,blocked:false})
  const retry=prepare(request(weights).selection,pending)
  assert.deepEqual(await submitEvaluation(retry,send),{key:pending.key,accepted:false,blocked:true})
  assert.deepEqual(await submitEvaluation(retry,send),{key:pending.key,accepted:true,blocked:false})
  assert.deepEqual(calls,Array(3).fill(['/api/evaluations/'+pending.key,pending.body]))
  assert.equal((await submitEvaluation(retry,async()=>Response.json({key:'wrong'}))).accepted,false)
})
