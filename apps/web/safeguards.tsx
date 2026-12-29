import {createContext, useContext, useEffect, useState, type ReactNode} from 'react'
import {read, type Version} from './run.ts'
import {backupAge, receipt, states, type Report, type Receipt} from './protection.ts'

type State = {report?: Report; failed: boolean; refresh: () => void}
const Context = createContext<State>({failed:false, refresh:()=>{}})
export const useProtection = () => useContext(Context)

export function ProtectionProvider({children, active}: {children:ReactNode; active:boolean}) {
  const [revision, setRevision] = useState(0)
  const [report, setReport] = useState<Report>()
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
        if (!signal.aborted) {setReport(data); fail(false)}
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

function Checked({row}: {row: Receipt}) {
  return <span className="receipt">
    <b data-state={row.state}>{states[row.state]}</b>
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
    <p className="instruction">按版本核对最近一次读回记录。日常副本只覆盖所列内容。</p>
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
        <div className="filters">
          <input type="search" aria-label="检索版本或摘要" placeholder="检索版本或 SHA-256" value={query} onChange={e=>search(e.target.value)}/>
          <select aria-label="筛选保护状态" value={filter} onChange={e=>setFilter(e.target.value)}>
            <option value="">全部状态</option>
            {Object.entries(states).map(([key,title])=><option key={key} value={key}>
              {title}（{report.versions.filter(r=>r.state===key).length}）
            </option>)}
          </select>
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
