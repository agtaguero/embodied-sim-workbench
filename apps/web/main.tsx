import {useEffect, useState} from 'react'
import {createRoot} from 'react-dom/client'
import {memberUrl, status, submission, type Run, type Trial} from './run.ts'
import './style.css'

async function read<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch(url, options)
  if (!response.ok) throw Error('请求未完成（' + response.status + '）')
  return response.json()
}

function Results({result}: {result: Run['results'][number]}) {
  const [paths, setPaths] = useState<string[]>([])
  const [error, setError] = useState('')
  const {version, batch} = result
  useEffect(() => {
    read<{manifest: {members: {path: string}[]}, version: typeof version}>('/api/versions/' + version.version_id)
      .then(data => {
        if (data.version.sha256 !== version.sha256) throw Error('版本已变化，请重新核对')
        setPaths(data.manifest.members.map(m => m.path))
      }).catch(e => setError(e.message))
  }, [version])
  const url = (name: string) => paths.includes(name) ? memberUrl(version, paths, name) : undefined
  return <section className="results">
    <h2>评测结果</h2>
    <p>结果版本 <code>{version.version_id}</code></p>
    {error && <p role="alert">{error}</p>}
    <div className="episodes">{batch.results.map((episode, i) => {
      const name = episode.work_id
      const movie = url(name + '.mp4')
      return <article key={name}>
        {movie && <video controls preload="metadata" src={movie} aria-label={'回合 ' + (i+1) + ' 录像'} />}
        <div><b>回合 {i+1} · {episode.native_result === 'success' ? '成功' : '未成功'}</b>
          <p>{episode.steps} 步 · {episode.trajectory ? '已留存轨迹' : '计分与录像'}</p>
          <a href={url(name + '.json')} download={name + '.json'}>计分文件</a>
          {episode.trajectory && <a href={url('sidecars/' + name + '.json')} download>轨迹索引</a>}
        </div>
      </article>
    })}</div>
    <details><summary>版本文件（{paths.length}）</summary>
      {paths.map(p => <a key={p} href={url(p)} download={p.split('/').pop()}>{p}</a>)}
    </details>
  </section>
}

function App() {
  const [trial, setTrial] = useState<Trial>()
  const [keep, setKeep] = useState(false)
  const [run, setRun] = useState<Run>()
  const [pending, setPending] = useState<ReturnType<typeof submission>>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [id, setId] = useState(location.hash.slice(1))
  useEffect(() => {
    read<Trial>('/api/trial').then(setTrial).catch(e => setError(e.message))
  }, [])
  useEffect(() => {
    if (!id) return
    let active = true
    let timer: number
    async function refresh() {
      try {
        const data = await read<Run>('/api/runs/' + encodeURIComponent(id))
        if (!active) return
        setRun(data)
        setError('')
        if (['completed', 'cancelled'].includes(data.state)) return
      } catch {
        if (!active) return
        setError('暂时无法读取运行状态，正在重试。')
      }
      timer = window.setTimeout(refresh, 2500)
    }
    refresh()
    return () => {active = false; clearTimeout(timer)}
  }, [id])

  async function submit() {
    const request = submission(keep, pending)
    setBusy(true)
    setPending(request)
    setError('')
    try {
      const data = await read<Run>('/api/requests/' + request.key, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({keep: request.keep}),
      })
      history.replaceState(null, '', '#' + data.run_id)
      setRun(data)
      setId(data.run_id)
      setPending(undefined)
    } catch {
      setError('提交结果未知，请按原请求重试。')
    } finally {setBusy(false)}
  }
  return <>
    <header><div><span className="brand"><svg width="30" height="30" viewBox="0 0 32 32" aria-hidden="true">
      <path d="M16 2 29 9v14l-13 7-13-7V9Z M3 9l13 7 13-7M16 16v14M9 6l13 7v7"
        fill="none" stroke="currentColor" strokeWidth="2.3" strokeLinejoin="round"/></svg>仿真工作台</span>
      <span className="site">开发环境</span></div></header>
    <main>
      <div className="overline">LIBERO <span>/</span> SPATIAL 00</div>
      <h1>将黑碗放到盘子上</h1>
      <p lang="en" className="instruction">{trial?.instruction}</p>
      {error && <p role="alert">{error}</p>}
      <div className="grid">
        <section className="views">
          <h2>初态预览 <small>回合 1</small></h2>
          <div className="cameras">{['主相机','腕部相机'].map((name, i) =>
            <figure key={name}><img src={'/preview/' + i} alt={name + '初态'}/><figcaption>{name}</figcaption></figure>
          )}</div>
          <footer><span>Panda</span><span>双路 RGB · 256 × 256</span><span>20 Hz</span></footer>
        </section>
        <section className="config">
          <h2>{id ? '运行详情' : '评测设置'}</h2>
          <dl>
            <dt>策略</dt><dd title={trial?.weights.sha256}>π0.5 · LIBERO</dd>
            <dt>评测范围</dt><dd>{trial?.work.length} 个初态 · 种子 {trial?.seed}</dd>
            <dt>执行方式</dt><dd>单环境 · 每 5 步重规划</dd>
          </dl>
          {id ? <>
            <p role="status">{run ? status[run.state] : '正在查询'}</p>
            <code className="run">{id}</code>
            <a href="/">新建评测</a>
          </> : <>
            <label><input type="checkbox" checked={keep} disabled={!!pending} onChange={e => setKeep(e.target.checked)}/>
              留存回合 1 的完整轨迹</label>
            <p className="note">两个回合均保留计分文件和预览录像。</p>
            <button disabled={busy || !trial} onClick={submit}>{busy ? '提交中…' : pending ? '重试原请求' : '提交评测'} <span>→</span></button>
          </>}
        </section>
      </div>
      {run?.results.map(r => <Results key={r.version.version_id} result={r}/>)}
      <p className="note">采用 OpenPI 示例配置，仅用于开发验证。提交后由本机编排器手动派发。</p>
    </main>
  </>
}

createRoot(document.getElementById('root')!).render(<App/>)
