import {test} from 'node:test'
import assert from 'node:assert/strict'
import {memberUrl, submission} from './run.ts'

test('submission retries keep both the key and the original selection', () => {
  const pending = submission(true)
  assert.deepEqual(submission(false, pending), pending)
  const next = submission(false)
  assert.equal(next.keep, false)
  assert.notEqual(next.key, pending.key)
})

test('use inventory order and the selected immutable version', () => {
  const ref = {version_id: 'trial-3', sha256: '1'.repeat(64)}
  const files = ['a.json', 'a.mp4']
  assert.equal(memberUrl(ref, files, files[1]), '/api/versions/trial-3/members/1?sha256=' + ref.sha256)
  assert.throws(() => memberUrl(ref, files, 'b.mp4'))
})

import {phase} from './run.ts'
test('pending work and maintenance do not hide explicit pause or cancellation', () => {
  const info = {attempts: [], gpu:true, mode:'open', uploads:[]}
  assert.equal(phase('preparing', info), 'GPU 排队中')
  assert.equal(phase('preparing', {...info,window:true,paused:true}), '已暂停')
  assert.equal(phase('running', {...info,attempts:[{}],paused:true}), '正在暂停')
  assert.equal(phase('preparing', {...info,uploads:['pending']}), '有待核对的上传')
  assert.equal(phase('cancelled', {...info,paused:true}), '已取消')
})

import {control, taskName} from './run.ts'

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
