import {test} from 'node:test'
import assert from 'node:assert/strict'
import {backupAge, batchChoices, counts, receipt} from './protection.ts'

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

test('count the entire project once and never present ambiguous read-back evidence', () => {
  const pending = {version_id:'v1',state:'pending',checked_at:null}
  const verified = {version_id:'v2',state:'protected',checked_at:'2026-12-29T17:00:00Z'}
  const incomplete = {...verified,version_id:'v3',state:'incomplete'}
  assert.deepEqual(counts({versions:[pending,verified,incomplete]}),
    {pending:1,protected:1,unprotected:0,incomplete:1})
  for (const versions of [[pending,verified,{...verified,state:'pending'}],
    [{...verified,checked_at:null}],[{...verified,checked_at:'invalid'}],[{...pending,state:'unknown'}]]) {
    assert.throws(()=>counts({versions}),/无法核对/)
  }
})

test('batch protection distinguishes evidence from a full copy and rejects stale or old metadata',()=>{
  const row={epoch:2,scope:'evidence',state:'pending'}
  assert.deepEqual(batchChoices(row,true),['full','none'])
  assert.deepEqual(batchChoices({...row,scope:'full'},true),['evidence','none'])
  assert.deepEqual(batchChoices({...row,scope:'full'},false),['none'])
  assert.deepEqual(batchChoices({...row,scope:'none',state:'unprotected'},false),['full'])
  for(const bad of [undefined,{}, {...row,epoch:-1},{...row,epoch:undefined},{...row,scope:'unknown'},
    {...row,state:'unprotected'},{...row,scope:'none'}]){
    assert.deepEqual(batchChoices(bad,true),[])
  }
})
