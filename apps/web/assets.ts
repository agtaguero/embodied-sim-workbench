import {read, type Version} from './run.ts'

export type Kind = 'material'|'weights'
export type Member = {path:string; size:number; sha256:string}
export type External = {library:string; entry:string; sha256:string}
export type Catalog = {total:number; items:{external:External; size:number; count:number}[]}
export type State = 'ready'|'hidden'|'deleting'|'released'
export type Item = Version & {
  label:string|null; family:'pi05'|null; state:State; available:boolean; protected:boolean; external:boolean; registered_at:string
}
export type Listing = {access:'reader'|'editor'|'owner'; items:Item[]; after:string|null}
export type Note = {label:string; source:string; training:string|null; family:'pi05'|null; author:string; submitted_at:string}
export type Action = 'protect'|'unprotect'|'hide'|'release'
export type Link = Version & {kind:Kind|'result'; state:State; available?:boolean}
export type Detail = {
  inventory:{
    version:Version; kind:Kind; manifest:{members:Member[]}; external:External|null
    state:State; available:boolean; protected:boolean; referenced_by:string[]
  }
  can_declare:boolean; note:Note|null; manifest_sha256:string; registered_at:string
  checked:{checked_by:string; checked_at:string; valid:boolean}|null
  dependents:Link[]; dependencies:Link[]; bindings:string[]|null
  blocked:string[]; actions:Action[]; review:string
  runs?:{run_id:string; config:string; task:string; protocol:string; state:string; batches:number; released:boolean; outcomes:Record<string,number>}[]
  candidates?:{name:string; group:string; task:string; seed:number; weights:string}[]
}

export const root = '/api/assets'
export const id = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/
const digest = /^[0-9a-f]{64}$/

export function json(method:'POST'|'PUT', data:unknown): RequestInit {
  return {method, body:JSON.stringify(data), headers:{'Content-Type':'application/json'}}
}

export function pin(ref:Version):Version {
  return {version_id:ref.version_id,sha256:ref.sha256}
}

export function endpoint(ref:Version, suffix:string) {
  return root+'/'+ref.version_id+'/'+suffix+'?sha256='+ref.sha256
}

export function dependencies(text:string, own:string) {
  const seen = new Set([own])
  const rows = text.split(/\r?\n/).map(v=>v.trim()).filter(Boolean).map(line=>{
    const [version_id,sha256,...extra] = line.split(/\s+/)
    if (!id.test(version_id) || !digest.test(sha256) || extra.length || seen.has(version_id)) {
      throw new Error('每行填写一个依赖的版本 ID 和完整 SHA-256。不可重复或引用自身。')
    }
    seen.add(version_id)
    return {version_id,sha256}
  })
  return rows.sort((a,b)=>a.version_id<b.version_id?-1:1)
}

export function decision(data:Detail, action:Action) {
  if (!data.actions.includes(action) || !digest.test(data.review)) throw new Error('请重新核对版本和引用。')
  return {version:pin(data.inventory.version), action, review:data.review}
}

function byPath(a:string,b:string) {
  // JSON manifests are ordered by Unicode code point, including supplementary characters.
  const left=Array.from(a), right=Array.from(b)
  for (let i=0;i<Math.min(left.length,right.length);i++) {
    const diff=left[i].codePointAt(0)!-right[i].codePointAt(0)!
    if (diff) return diff
  }
  return left.length-right.length
}

export function fileset(input:File[]) {
  const seen=new Set<string>()
  return input.map(file=>{
    const path=file.webkitRelativePath ? file.webkitRelativePath.split('/').slice(1).join('/') : file.name
    if (seen.has(path) || path.split('/').some(p=>!p||p==='.'||p==='..') || /[\\:\x00-\x1f]/.test(path)) {
      throw new Error('文件路径为空、重复或含不支持的字符。')
    }
    seen.add(path)
    return {file,path}
  }).sort((a,b)=>byPath(a.path,b.path))
}

async function measure(file:File) {
  // WebCrypto requires a complete buffer. Hash large files incrementally on the loopback gateway.
  if (file.size>16*1024**2 || !globalThis.crypto?.subtle) {
    return read<{size:number;sha256:string}>(root+'/hash',{method:'POST',body:file})
  }
  const bytes=await crypto.subtle.digest('SHA-256',await file.arrayBuffer())
  return {size:file.size,sha256:Array.from(new Uint8Array(bytes),n=>n.toString(16).padStart(2,'0')).join('')}
}

export async function publish(key:string,kind:Kind,input:File[],progress:(text:string)=>void) {
  if (!id.test(key)||!input.length) throw new Error('请填写版本 ID 并选择文件。')
  const files=fileset(input)
  const members:Member[]=[]
  for (const {file,path} of files) {
    progress('核对内容 '+(members.length+1)+' / '+files.length+' · '+path)
    const item=await measure(file)
    if (item.size!==file.size || !digest.test(item.sha256)) throw new Error('读取文件失败，请核对原文件。')
    members.push({path,...item})
  }
  const url=root+'/'+key
  const expected=await read<Version>(url+'/upload',json('PUT',{kind,manifest:{members}}))
  if (expected.version_id!==key || !digest.test(expected.sha256)) throw new Error('上传登记不一致。')
  for (const [index,{file,path}] of files.entries()) {
    progress('上传到暂存区 '+(index+1)+' / '+files.length+' · '+path)
    const reply=await read<{closed:boolean}>(url+'/members/'+index,{method:'PUT',body:file})
    if (reply.closed) break
  }
  progress('正在核对正式对象并登记版本…')
  const result=await read<Version>(url+'/commit',{method:'POST'})
  if (result.version_id!==key || result.sha256!==expected.sha256) throw new Error('版本确认不一致，请保留原件。')
  return result
}
