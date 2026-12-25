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
