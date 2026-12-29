// Tab-local, one outstanding submission per installation and operation.
// Never replay a stored payload. A new click must reproduce the original body.
export type Receipt = {key:string;body:string}
const memory=new Map<string,string|null>()

export function receipts(scope:string) {
  const name='workbench:pending:'+scope
  function read():Receipt|undefined {
    let raw=memory.get(name)
    if (raw===undefined) {
      try { raw=sessionStorage.getItem(name) } catch { return }
    }
    if (!raw) return
    try {
      const item=JSON.parse(raw)
      if (typeof item?.key==='string' && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(item.key)
          && typeof item.body==='string') return {key:item.key,body:item.body}
    } catch { /* Corrupt storage does not identify a request. */ }
  }
  function write(raw:string|null) {
    try {
      if (raw===null) sessionStorage.removeItem(name)
      else sessionStorage.setItem(name,raw)
      memory.delete(name)
    } catch {
      // Navigation within this page still works if tab storage is disabled.
      memory.set(name,raw)
    }
  }
  return {
    read,
    remember:(request:Receipt)=>write(JSON.stringify(request)),
    clear:(key:string)=>{if(read()?.key===key) write(null)},
  }
}
