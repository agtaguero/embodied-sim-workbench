import {test} from 'node:test'
import assert from 'node:assert/strict'
import {decision,dependencies,endpoint,fileset,publish} from './assets.ts'

const ref={version_id:'model.1',sha256:'1'.repeat(64)}
test('dependencies require complete distinct pins and ordered IDs',()=>{
  assert.deepEqual(dependencies('b '+ref.sha256+'\na '+ref.sha256,'self').map(x=>x.version_id),['a','b'])
  for (const text of ['self '+ref.sha256,'a','a '+ref.sha256+'\na '+ref.sha256,'../../x '+ref.sha256]) {
    assert.throws(()=>dependencies(text,'self'))
  }
})

test('a queue decision always carries the exact observed version and review',()=>{
  const data={actions:['hide'],review:'b'.repeat(64),inventory:{version:{...ref,state:'ready'}}}
  assert.deepEqual(decision(data,'hide'),{version:ref,action:'hide',review:data.review})
  assert.throws(()=>decision(data,'release'))
  assert.equal(endpoint(ref,'detail'),'/api/assets/model.1/detail?sha256='+ref.sha256)
})

test('a selected directory drops only the chosen root and retains canonical member order',()=>{
  assert.deepEqual(fileset([{webkitRelativePath:'root/params/data'},{name:'a'},{name:'𐀀'},{name:'豈'}]).map(r=>r.path),['a','params/data','豈','𐀀'])
  for(const name of ['.','../file','C:/a','a//b','a\\b']) assert.throws(()=>fileset([{name}]))
  assert.throws(()=>fileset([{name:'a'},{name:'a'}]))
})

test('lost replies can be retried with the same key and still require exact commit confirmation',async t=>{
  const requests=[]
  const file=new File(['data'],'local.txt')
  let result=ref
  t.mock.method(globalThis,'fetch',async(path,init)=>{
    requests.push([path,init])
    if (path.endsWith('/members/0')) return Response.json({closed:true})
    if(path.endsWith('/commit')) return Response.json(result)
    return Response.json(ref)
  })
  const retry=()=>publish(ref.version_id,'weights',[file],()=>{})
  assert.deepEqual(await retry(),ref)
  assert.deepEqual(requests.map(([p])=>p),['upload','members/0','commit'].map(p=>'/api/assets/model.1/'+p))
  assert.deepEqual(JSON.parse(requests[0][1].body),{kind:'weights',manifest:{members:[{
    path:'local.txt',size:4,sha256:'3a6eb0790f39ac87c94f3856b2dd2c5d110e6811602261a9a923d3bb23adc8b7',
  }]}})
  result={...ref,sha256:'0'.repeat(64)}
  await assert.rejects(retry())
  assert.deepEqual(requests[0],requests[3])
})

test('large inputs are hashed incrementally, before reservation and transfer',async t=>{
  const file=new File([new Uint8Array(16*1024**2+1)],'weight.bin')
  const calls=[]
  t.mock.method(file,'arrayBuffer',async()=>{throw Error('whole-file buffer')})
  t.mock.method(globalThis,'fetch',async(path,init)=>{
    calls.push(path)
    if(path.endsWith('/hash')){
      assert.equal(init.body,file)
      return Response.json({size:file.size,sha256:ref.sha256})
    }
    if(path.endsWith('/members/0')){
      assert.equal(init.body,file)
      return Response.json({closed:false})
    }
    return Response.json(ref)
  })
  assert.deepEqual(await publish(ref.version_id,'weights',[file],()=>{}),ref)
  assert.deepEqual(calls,['/api/assets/hash',...['upload','members/0','commit'].map(v=>'/api/assets/model.1/'+v)])
})
