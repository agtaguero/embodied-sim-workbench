import {test} from 'node:test'
import assert from 'node:assert/strict'
import {control, releaseAxis, memberUrl, outcome, resultFiles, siteLabel, submission} from './run.ts'

test('site identity and available operations come from the gateway',()=>{
  assert.equal(siteLabel({environment:'live',evaluation_only:true}),'正式站 · 仅评测')
  assert.equal(siteLabel({environment:'qualification',evaluation_only:true}),'验收站 · 仅评测')
  assert.equal(siteLabel({environment:'development'}),'开发环境')
  assert.equal(siteLabel({}),'站点待确认')
})

test('submission retries keep both the key and the original selection', () => {
  const pending = submission(true)
  assert.deepEqual(submission(false, pending), pending)
  const next = submission(false)
  assert.equal(next.keep, false)
  assert.notEqual(next.key, pending.key)
})

test('late blur and capture loss leave the newly pressed control axis active',()=>{
  let axis=1
  const step=()=>control({sequence:4,attempt:'active'},'step',axis,-1).action
  assert.deepEqual(step(),[0.35,0,0,0,0,0,-1])
  axis=-2
  axis=releaseAxis(axis,1)
  axis=releaseAxis(axis,1)
  assert.deepEqual(step(),[0,-0.35,0,0,0,0,-1])
  axis=releaseAxis(axis,-2)
  assert.deepEqual(step(),[0,0,0,0,0,0,-1])
})

test('use inventory order and the selected immutable version', () => {
  const ref = {version_id: 'trial-3', sha256: '1'.repeat(64)}
  const files = ['a.json', 'a.mp4']
  assert.equal(memberUrl(ref, files, files[1]), '/api/versions/trial-3/members/1?sha256=' + ref.sha256)
  assert.throws(() => memberUrl(ref, files, 'b.mp4'))
})

test('historical results preserve their outcome without requesting retired files', async t=>{
  const ref={version_id:'batch',sha256:'a'.repeat(64)}
  const fetch=t.mock.method(globalThis,'fetch',async()=>{throw Error('unexpected request')})
  for(const [state,label] of [['hidden','已隐藏'],['deleting','正在回收'],['released','已释放'],[null,'无法确认']]){
    const {notice,paths}=await resultFiles(ref,state,new AbortController().signal)
    assert.ok(notice.includes(label))
    assert.deepEqual(paths,[])
  }
  assert.equal(fetch.mock.callCount(),0)
  assert.equal(outcome('inspected'),'已检查')
  assert.equal(outcome('exported'),'已导出')
})

test('links require fresh matching metadata and an available ready version', async t=>{
  const version={version_id:'batch',sha256:'b'.repeat(64)}
  const known={version,state:'ready',available:true,manifest:{members:[{path:'clip.mp4'}]}}
  let body=known
  const signal=new AbortController().signal
  t.mock.method(globalThis,'fetch',async(path,init)=>{
    assert.equal(path,'/api/versions/batch')
    assert.equal(init.signal,signal)
    return body ? Response.json(body) : new Response(null,{status:503})
  })
  const load=()=>resultFiles(version,'ready',signal)
  assert.deepEqual(await load(),{notice:'',paths:['clip.mp4']})
  for(const change of [{available:false},{state:'hidden'},{state:'released'}]){
    body={...known,...change}
    const row=await load()
    assert.ok(row.notice)
    assert.deepEqual(row.paths,[])
  }
  for(const change of [{version_id:'other'},{sha256:'c'.repeat(64)}]){
    body={...known,version:{...version,...change}}
    await assert.rejects(load(),/版本不符/)
  }
  body=null
  await assert.rejects(load(),/503/)
})

import {attemptFailure, phase} from './run.ts'
test('attempt diagnostics only suggest retry while a run accepts it', () => {
  const info = {failure:'interrupted',uploads:[]}
  assert.match(attemptFailure('preparing',info),/重试/)
  for (const state of ['cancelled','cancelling','completed']) {
    const message=attemptFailure(state,info)
    assert.match(message,/interrupted/)
    assert.doesNotMatch(message,/重试/)
    assert.match(attemptFailure(state,{...info, uploads:['sealed']}),/核对暂存/)
  }
})

test('pending work and maintenance do not hide explicit pause or cancellation', () => {
  const info = {attempts: [], gpu:true, mode:'open', uploads:[]}
  assert.equal(phase('preparing', info), 'GPU 排队中')
  assert.equal(phase('preparing', {...info,window:true,paused:true}), '已暂停')
  assert.equal(phase('running', {...info,attempts:[{}],paused:true}), '正在暂停')
  assert.equal(phase('preparing', {...info,uploads:['pending']}), '有待核对的上传')
  assert.equal(phase('cancelled', {...info,paused:true}), '已取消')
})

import {taskName} from './run.ts'

test('one input is tied to the current attempt and next sequence', () => {
  const cursor = {attempt:'latest', sequence:10}
  const cmd = control(cursor, 'step', -2, 1)
  assert.equal(cmd.attempt, 'latest')
  assert.equal(cmd.sequence, 11)
  assert.deepEqual(cmd.action, [0,-0.35,0,0,0,0,1])
  assert.ok(cmd.expires_ms > Date.now())
  assert.deepEqual(control(cursor, 'finish', -2, 1).action, [])
  assert.deepEqual(control(cursor, 'step', 0, -1).action, [0,0,0,0,0,0,-1])
})

test('distinguish native demonstrations from inspection and scoring', () => {
  assert.equal(taskName(false,'script'),'文件检查')
  assert.equal(taskName(true,'script'),'原生生成')
  assert.equal(taskName(true,'operator'),'在线示范')
  assert.equal(taskName(true,'policy'),'LIBERO 评测')
})

import {blocked} from './run.ts'
test('quality, delivery and inspection have distinct labels', () => {
  assert.equal(taskName(false,'script','quality'),'轨迹质检')
  assert.equal(taskName(false,'script','export'),'数据集交付')
  assert.equal(taskName(true,'script','export'),'原生生成')
})
test('only a single copy may be exported and split, layout and checks must agree', () => {
  const rows = ['A','B','C'].map(trajectory_id=>({trajectory_id,layout:'common'}))
  const checks = ['a','a','b'].map(fingerprint=>({fingerprint,split:'train',issues:[]}))
  assert.ok(blocked(rows,checks,[]))
  assert.match(blocked(rows,checks,[1,0]),/重复/)
  assert.equal(blocked(rows,checks,[2,1]),'')
  checks[1].split='eval'
  assert.match(blocked(rows,checks,[2,1]),/划分/)
  checks[1].split='train'
  rows[2].layout='other'
  assert.match(blocked(rows,checks,[2,1]),/频率/)
  checks[0].issues=['alignment']
  assert.match(blocked(rows,checks,[0]),/异常/)
})
