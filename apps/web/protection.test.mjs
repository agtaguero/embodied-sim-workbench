import {test} from 'node:test'
import assert from 'node:assert/strict'
import {backupAge, receipt} from './protection.ts'

test('a selection or historical receipt cannot imply present protection', () => {
  const version = {version_id:'v1', sha256:'0'.repeat(64)}
  const row = {...version, state:'protected', checked_at:'2026-12-29T10:02:04+08:00'}
  const report = {versions:[row]}
  assert.equal(receipt(report,version,true),row)
  assert.equal(receipt(report,version,false),undefined)
  assert.equal(receipt(report,{...version,sha256:'1'.repeat(64)}),undefined)
  assert.equal(receipt(report,{...version,version_id:'v2'}),undefined)
  assert.equal(receipt(undefined,version,true),undefined)
  for (const checked_at of [null,'bad']) {
    assert.equal(receipt({versions:[{...row,checked_at}]},version),undefined)
  }
  assert.equal(receipt({versions:[{...row,state:'incomplete'}]},version,true).state,'incomplete')
})

test('an unset database objective is distinct from a met or missed one', () => {
  assert.deepEqual([null,true,false].map(backupAge),['未设时限','已逾期','未逾期'])
})
