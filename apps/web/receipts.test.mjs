import assert from 'node:assert/strict'
import {test} from 'node:test'
import {prepare} from './evaluation.ts'
import {receipts} from './receipts.ts'

test('reload and navigation preserve an ambiguous submission under its original binding',()=>{
  const values=new Map()
  globalThis.sessionStorage={
    getItem:name=>values.get(name) ?? null,
    setItem:(name,value)=>values.set(name,value),
    removeItem:name=>values.delete(name),
  }
  try {
    const original=prepare({benchmark:'libero',cases:[{task:'pick',count:1}]})
    const scope='evaluation:binding-a:libero'
    receipts(scope).remember(original)
    const next=receipts(scope).read()
    assert.deepEqual(next,original)
    assert.equal(prepare(JSON.parse(original.body),next).key,original.key)
    assert.notEqual(prepare({benchmark:'libero',cases:[]},next).key,original.key)
    assert.equal(receipts('evaluation:binding-b:libero').read(),undefined)
    assert.equal(receipts('production:binding-a').read(),undefined)
    const later={key:crypto.randomUUID(),body:'a'.repeat(64)}
    receipts(scope).remember(later)
    receipts(scope).clear(original.key)
    assert.deepEqual(receipts(scope).read(),later)
    receipts(scope).clear(later.key)
    assert.equal(receipts(scope).read(),undefined)
    assert.equal(values.size,0)
  } finally {delete globalThis.sessionStorage}
})

test('a missing or invalid tab store cannot supply a malformed request key',()=>{
  for(const raw of ['{','null',JSON.stringify({key:'../runs',body:'abc'}),JSON.stringify({key:crypto.randomUUID(),body:[]})]) {
    globalThis.sessionStorage={getItem:()=>raw}
    try {assert.equal(receipts('damaged').read(),undefined)} finally {delete globalThis.sessionStorage}
  }
  const scope='production:demo'
  const request={key:crypto.randomUUID(),body:'1'.repeat(64)}
  receipts(scope).remember(request)
  assert.deepEqual(receipts(scope).read(),request)
  receipts(scope).clear(request.key)
  assert.equal(receipts(scope).read(),undefined)
})
