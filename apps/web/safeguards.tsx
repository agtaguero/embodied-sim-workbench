import {createContext, useContext, useEffect, useState, type ReactNode} from 'react'
import {read, type Version} from './run.ts'
import {backupAge, batchChoices, counts, receipt, scopes, states, type Report, type Receipt, type Scope} from './protection.ts'

type Summary = Report & {totals: ReturnType<typeof counts>}
type State = {report?: Summary; failed: boolean; refresh: () => void}
const Context = createContext<State>({failed:false, refresh:()=>{}})
export const useProtection = () => useContext(Context)

export function ProtectionProvider({children, active}: {children:ReactNode; active:boolean}) {
  const [revision, setRevision] = useState(0)
  const [report, setReport] = useState<Summary>()
  const [failed, fail] = useState(false)
  function refresh() {
    setReport(undefined)
    fail(false)
    setRevision(n=>n+1)
  }
  useEffect(()=>{
    if (!active) return
    const controller = new AbortController()
    const {signal} = controller
    let timer: number
    async function fetchReport() {
      try {
        const data = await read<Report>('/api/protection', {signal})
        if (!signal.aborted) {setReport({...data, totals:counts(data)}); fail(false)}
      } catch {
        if (!signal.aborted) {setReport(undefined); fail(true)}
      }
      if (!signal.aborted) timer = window.setTimeout(fetchReport, 30000)
    }
    fetchReport()
    return ()=>{controller.abort(); clearTimeout(timer)}
  },[active,revision])
  return <Context.Provider value={{report,failed,refresh}}>{children}</Context.Provider>
}

function time(value: string) {
  return new Date(value).toLocaleString('zh-CN',{hour12:false})
}

export function ReceiptLine({version, selected}: {version:Version; selected?:boolean}) {
  const {report,failed} = useProtection()
  const row = receipt(report,version,selected)
  return row ? <Checked row={row}/> : <small>{failed || report ? '保护状态待核实' : '正在读取保护记录…'}</small>
}

export function BatchProtection({version,runId,evaluation}: {version:Version; runId:string; evaluation:boolean}) {
  const {report,refresh}=useProtection()
  const row=receipt(report,version)
  const choices=batchChoices(row,evaluation)
  const [intent,plan]=useState<{epoch:number;scope:Scope}>()
  const [busy,pending]=useState(false)
  const [message,notify]=useState('')
  const scope=intent && intent.epoch===row?.epoch && choices.includes(intent.scope) ? intent.scope : undefined
  async function confirm() {
    if (!row || !scope || busy) return
    pending(true)
    try {
      const updated=await read<Version>('/api/runs/'+encodeURIComponent(runId)+'/protection',{
        method:'PUT', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({version,scope,epoch:row.epoch}),
      })
      if (updated.version_id!==version.version_id || updated.sha256!==version.sha256) throw Error()
      notify(scope==='none'?'已取消本批选择，已有副本和原件保留。':'已登记，请按最新读回记录核对保护状态。')
    } catch {
      notify('未确认本批变更，请核对权限和最新保护记录。')
    } finally {
      refresh()
      plan(undefined)
      pending(false)
    }
  }
  return <div className="batch-protection">
    <ReceiptLine version={version}/>
    {scope ? <>
      <p>{scope==='full'?'将本批全部附件及所需依赖纳入日常保护，包含录像。':
        scope==='evidence'?'仅保留本批评测证据。日常保护将不再包含本批普通录像。':
        '取消本批日常保护选择。已保存的原件和副本仍会保留。'}</p>
      <div className="controls">
        <button disabled={busy} onClick={confirm}>确认{scopes[scope]}</button>
        <button className="mode" disabled={busy} onClick={()=>plan(undefined)}>返回</button>
      </div>
    </> : row && choices.length>0 && <div className="controls">
      {choices.map(option=><button key={option} className="mode" disabled={busy}
        onClick={()=>{notify('');plan({epoch:row.epoch,scope:option})}}>
        {option==='none'?'取消保护选择':scopes[option]}
      </button>)}
    </div>}
    {message && <small role="status">{message}</small>}
  </div>
}

function Checked({row}: {row: Receipt}) {
  return <span className="receipt">
    <b data-state={row.state}>{states[row.state]}</b>
    {row.scope && row.scope!=='none' && <small>{scopes[row.scope]}</small>}
    {row.checked_at && <small>核对于 {time(row.checked_at)}</small>}
    {row.reason && <small>{row.reason}</small>}
  </span>
}

export function Protection() {
  const {report,failed,refresh} = useProtection()
  const [filter, setFilter] = useState('')
  const [query, search] = useState('')
  const rows = report?.versions.filter(row=>(!filter || filter===row.state) &&
    [row.version_id,row.sha256].some(s=>s.toLowerCase().includes(query.trim().toLowerCase())))
  return <div className="library safeguards">
    <div className="overline">保护与恢复</div>
    <h1>跨盘保护</h1>
    <p className="instruction">日常副本按版本读回核对。整站能否恢复，请查看最近已验恢复点。</p>
    <div className="controls"><button onClick={refresh}>刷新记录</button></div>
    {failed ? <p role="alert">无法读取保护记录，暂时不能确认副本和恢复点。</p> :
      !report ? <p role="status">读取中…</p> : <>
      <div className="grid">
        <section><h2>数据库备份 <small data-state={report.database_overdue?'incomplete':''}>{backupAge(report.database_overdue)}</small></h2>
          {report.database_at ? <time dateTime={report.database_at}>{time(report.database_at)}</time> : '暂无备份记录'}
        </section>
        <section><h2>最近已验恢复点</h2>
          <code>{report.verified_point ?? '暂无通过联合恢复验收的记录'}</code>
        </section>
      </div>
      {report.issue && <p role="alert">{report.issue}</p>}
      <section><h2>项目版本 <small>{rows?.length} / {report.versions.length}</small></h2>
        <div className="coverage" role="group" aria-label="按保护状态筛选">
          {(Object.keys(states) as (keyof typeof states)[]).map(key=>
            <button key={key} data-state={key} aria-pressed={filter===key}
              onClick={()=>setFilter(filter===key ? '' : key)}>
              {states[key]}<b>{report.totals[key]}</b>
            </button>)}
        </div>
        <div className="filters">
          <input type="search" aria-label="检索版本或摘要" placeholder="检索版本或 SHA-256" value={query} onChange={e=>search(e.target.value)}/>
          {(query || filter) && <button className="mode" onClick={()=>{setFilter('');search('')}}>清除筛选</button>}
        </div>
        {!rows?.length && <p className="note">没有匹配的版本。</p>}
        {rows?.map(row=><div key={row.version_id} className="receipt-row">
          <div><b>{row.version_id}</b><code>{row.sha256}</code></div>
          <Checked row={row}/>
        </div>)}
      </section>
    </>}
  </div>
}
