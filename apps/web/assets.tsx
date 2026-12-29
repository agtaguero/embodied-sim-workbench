import {useEffect, useState} from 'react'
import {read, status, type Version} from './run.ts'
import {ReceiptLine, useProtection} from './safeguards.tsx'
import {
  decision, dependencies, endpoint, id, json, pin, publish, root,
  type Action, type Catalog, type Detail, type External, type Kind, type Listing, type State,
} from './assets.ts'
import './assets.css'

const labels:Record<State,string> = {ready:'已登记',hidden:'已隐藏',deleting:'正在回收',released:'已释放'}
const verbs:Record<Action,string> = {protect:'选择保护',unprotect:'取消保护',hide:'隐藏版本',release:'申请回收'}
const blockers:Record<string,string> = {
  recovery:'站点正在保护或恢复数据', maintenance:'站点正在维护', grant:'暂存授权或宽限期尚未结束',
  queued:'已有待处理的回收申请', referenced:'仍被其他版本或运行引用', binding:'有现役绑定或绑定尚待核对',
  protected:'仍在保护范围内', unavailable:'内容不可用',
  active_input:'未结束的任务仍需要此版本，暂不能隐藏',
}
function time(value:string) {
  return new Date(value).toLocaleString('zh-CN',{hour12:false})
}

function size(bytes:number) {
  const i=Math.min(4,Math.floor(Math.log2(Math.max(1,bytes))/10))
  return (bytes/1024**i).toLocaleString('zh-CN',{maximumFractionDigits:2})+' '+['B','KiB','MiB','GiB','TiB'][i]
}

function useLoad<T>(url:string,revision=0) {
  const key=url+'#'+revision
  const [reply,setReply]=useState<{key:string; value?:T; failure?:string}>()
  useEffect(()=>{
    const controller=new AbortController()
    const signal=controller.signal
    read<T>(url,{signal}).then(value=>{if(!signal.aborted) setReply({key,value})})
      .catch(e=>{if(!signal.aborted) setReply({key,failure:String(e)+'。请刷新后重试。'})})
    return ()=>controller.abort()
  },[key,url])
  return reply?.key===key?reply:undefined
}

type PickerProps={mode:Kind; select:(entry?:External)=>void; chosen?:External}
function CatalogPicker({mode,chosen,select}:PickerProps) {
  const [q,search]=useState('')
  const [page,move]=useState(0)
  const reply=useLoad<Catalog>(root+'/catalog?'+new URLSearchParams({kind:mode,q,page:String(page)}))
  const data=reply?.value
  function change(next:number) {move(next); select()}
  return <>
    <label>查找已配置的只读条目<input type="search" maxLength={128} value={q} onChange={e=>{search(e.target.value);change(0)}}/></label>
    {reply?.failure && <p role="alert">{reply.failure}</p>}
    {data ? <>
      <div className="records">
        {data.items.map(({external:e,size:bytes,count})=>
          <label className="record" key={e.library+'/'+e.entry}>
            <input type="radio" name="entry" checked={chosen?.library===e.library && chosen.entry===e.entry && chosen.sha256===e.sha256} onChange={()=>select(e)}/>
            <span>{e.library} / {e.entry}<small>{count} 个文件 · {size(bytes)}</small><code>{e.sha256}</code></span>
          </label>)}
        {!data.total && <p className="note">没有匹配条目。仅可登记项目已配置的材料。</p>}
      </div>
      {data.total>15 && <div className="controls">
        <button type="button" className="quiet" disabled={!page} onClick={()=>change(page-1)}>上一页</button>
        <small>{page+1} / {Math.ceil(data.total/15)}</small>
        <button type="button" className="quiet" disabled={15*(page+1)>=data.total} onClick={()=>change(page+1)}>下一页</button>
      </div>}
    </> : !reply && <p role="status">正在读取目录…</p>}
  </>
}

type AddProps={mode:Kind; external:boolean; close:(version?:Version)=>void}
function Add({mode,external,close}:AddProps) {
  const [version,key]=useState('')
  const [chosen,select]=useState<External>()
  const [privateCopy,protect]=useState(true)
  const [files,setFiles]=useState<File[]>([])
  const [directory,folder]=useState(false)
  const [progress,update]=useState('')
  const [error,fail]=useState('')
  async function send() {
    fail('')
    update('正在逐项核对材料…')
    try {
      if(external){
        if(!chosen) throw Error('请选择项目目录中的条目。')
        const row=await read<Detail['inventory']>(root+'/'+version+'/external',json('PUT',{kind:mode,external:chosen,private:privateCopy}))
        if(row.version.version_id!==version || row.version.sha256!==chosen.sha256 || row.kind!==mode) throw Error('登记回执与选择不符。')
        close(row.version)
      }else close(await publish(version,mode,files,update))
    } catch(e) {
      fail(String(e)+' 请核对权限、版本是否已占用以及内容是否改变。响应中断后可用同一版本和原文件重试。')
      update('')
    }
  }
  return <section className="asset-form">
    <h2>{external?'登记只读材料':mode==='weights'?'上传权重版本':'上传资源版本'}</h2>
    <form onSubmit={e=>{e.preventDefault();void send()}}>
      <fieldset disabled={!!progress}>
        <label>版本 ID<input value={version} required maxLength={128} placeholder={mode==='weights'?'pi05-adapter-v1':'task-assets-v1'} onChange={e=>key(e.target.value)}/></label>
        <p className="note">以英文字母或数字开头，支持点、短横线和下划线。版本内容登记后不能覆盖。</p>
        {external?<>
          <CatalogPicker mode={mode} chosen={chosen} select={select}/>
          <label className="toggle"><input type="checkbox" checked={privateCopy} onChange={e=>protect(e.target.checked)}/>新登记的原件加入跨盘保护</label>
          <p className="note">原件仍在只读材料库。确认可重新取得的公开材料可以取消选择。</p>
        </>:<>
          <label className="toggle"><input type="checkbox" checked={directory} onChange={e=>{folder(e.target.checked);setFiles([])}}/>选择文件夹，保留内部相对路径</label>
          <input key={String(directory)} aria-label="选择上传内容" type="file" multiple
            ref={node=>{if(node && directory) node.setAttribute('webkitdirectory','')}}
            onChange={e=>setFiles(Array.from(e.target.files??[]))}/>
          <p className="note">{files.length} 个文件 · {size(files.reduce((s,f)=>s+f.size,0))} · 提交成功后默认加入跨盘保护</p>
        </>}
        <div className="controls">
          <button disabled={!id.test(version) || (external?!chosen:!files.length)}>{external?'核验并登记':'核验并上传'}</button>
          <button type="button" className="quiet" onClick={()=>close()}>返回版本列表</button>
        </div>
      </fieldset>
    </form>
    {progress && <p role="status">{progress}</p>}
    {error && <p role="alert">{error}</p>}
  </section>
}

function Declaration({data,done}:{data:Detail;done:()=>void}) {
  const {version,kind}=data.inventory
  const [error,fail]=useState('')
  const [busy,wait]=useState(false)
  async function save(form:HTMLFormElement) {
    wait(true);fail('')
    try {
      const values=new FormData(form)
      const take=(key:string)=>String(values.get(key)||'').trim()
      const body={version,label:take('label'),source:take('source'),training:take('training')||null,
        family:take('family')||null, dependencies:dependencies(take('refs'),version.version_id)}
      await read<Version>(root+'/source',json('PUT',body))
      done()
    } catch(e){fail(String(e)+' 请核对来源、依赖和登记权限。');wait(false)}
  }
  return <details>
    <summary>补充来源和依赖</summary>
    <p className="note">来源声明随版本保留，一经登记不能修改。仅填写可在项目内共享的信息。</p>
    <form onSubmit={e=>{e.preventDefault();void save(e.currentTarget)}}>
      <fieldset disabled={busy}>
        <label>名称<input name="label" maxLength={100} required/></label>
        <label>来源<input name="source" maxLength={512} required placeholder="例如上游仓库及修订号，或采集批次"/></label>
        {kind==='weights' && <>
          <label>模型族<select name="family"><option value="">待确认</option><option value="pi05">π0.5</option></select></label>
          <label>训练来源<textarea name="training" rows={2} maxLength={512} placeholder="记录微调基础版本、训练集和步数"/></label>
        </>}
        <label>依赖版本<textarea name="refs" rows={2} placeholder="每行填写版本 ID、空格和完整 SHA-256，可从其他版本详情复制引用"/></label>
        <div className="controls"><button>登记来源</button></div>
      </fieldset>
    </form>
    {error && <p role="alert">{error}</p>}
  </details>
}

function Model({data,open}:{data:Detail;open:(id:string)=>void}) {
  const [q,filter]=useState('')
  const cases=data.candidates??[]
  const history=data.runs??[]
  return <div className="asset-model">
    <h3>任务匹配与验证</h3>
    <p>{cases.length?'π0.5 · '+[...new Set(cases.map(item=>item.name))].join('、')+' · 匹配 '+cases.length+' 条参考任务条件':'该清单未匹配协议中的参考权重。其他已安装权重的可用任务请查看基准评测页。'}</p>
    {cases.length>0 && <details>
      <summary>按清单摘要匹配的候选任务</summary>
      <p className="note">匹配仅说明协议选用了相同内容，执行资格还需独立验收。</p>
      <input aria-label="筛选候选任务" type="search" placeholder="按分组或任务名查找" value={q} onChange={e=>filter(e.target.value)}/>
      <ul className="asset-scroll">
        {cases.filter(r=>(r.group+' '+r.task).toLowerCase().includes(q.toLowerCase())).map(r=>
          <li key={JSON.stringify(r)}>{r.group} · 种子 {r.seed}<br/><code>{r.task}</code></li>)}
      </ul>
    </details>}
    {data.bindings===null?<p className="note">现役模板待核实。</p>:<p className="note">现役任务绑定 · {data.bindings.join('、')||'无'}</p>}
    {!history.length?<p className="note">暂无使用此版本的策略运行。</p>:
      <details><summary>策略运行记录 · {history.length}</summary>
        {history.map(r=><div className="asset-attempt" key={r.run_id}>
          <button className="link" onClick={()=>open(r.run_id)}>{r.task} · {status[r.state as keyof typeof status]??r.state}</button>
          <small>协议 {r.protocol} · {r.batches} 批 · {r.released?'一次或多次执行成功并释放设备':'尚无成功释放记录'}</small>
          {Object.keys(r.outcomes).length>0 && <small>原生结果 · {Object.entries(r.outcomes).map(([reason,count])=>reason+' × '+count).join('、')}</small>}
          <code>{r.config}</code>
        </div>)}
      </details>}
  </div>
}

type InfoProps={data:Detail; access:Listing['access']; open:(run:string)=>void; refresh:()=>void}
function Info({data,access,open,refresh}:InfoProps) {
  const {inventory:v,note,checked}=data
  const {version:ref,manifest:{members}}=v
  const [pending,review]=useState<Action>()
  const [confirm,type]=useState('')
  const [error,fail]=useState('')
  const [busy,wait]=useState(false)
  const [copied,copy]=useState(false)
  async function change(action:Action|'check') {
    wait(true);fail('')
    try {
      if(action==='check') await read(endpoint(ref,'check'),{method:'POST'})
      else await read(root+'/decisions',json('POST',decision(data,action)))
      refresh()
    }catch(e){fail(String(e)+' 请刷新并重新核对内容、权限、保护和引用。');wait(false);review(undefined)}
  }
  async function copyRef(){
    try{await navigator.clipboard.writeText(ref.version_id+' '+ref.sha256);copy(true)}
    catch{fail('浏览器没有复制权限，请手动复制版本 ID 和摘要。')}
  }
  const active=v.state==='ready'||v.state==='hidden'
  return <>
    <div className="asset-title"><h2>{note?.label||ref.version_id}</h2><small>{labels[v.state]}</small></div>
    {note && <code>{ref.version_id}</code>}
    <p className="note">{v.external?'外部材料 · '+v.external.library+' / '+v.external.entry:'平台上传'} · {time(data.registered_at)}</p>
    <div className="asset-check">
      <strong>{!active?'版本已停用':!v.available?'内容不可用':checked?.valid?'全部成员已复核':'已通过登记校验'}</strong>
      {checked && <small>上次复核{checked.valid?'通过':'失败'} · {time(checked.checked_at)} · {checked.checked_by}</small>}
      {active && access!=='reader' && <button className="link" disabled={busy} onClick={()=>change('check')}>重新核对内容</button>}
    </div>
    <dl>
      <dt>版本摘要</dt><dd><code>{ref.sha256}</code><button className="link" onClick={copyRef}>{copied?'已复制引用':'复制引用'}</button></dd>
      <dt>文件规模</dt><dd>{members.length} 个 · {size(members.reduce((s,m)=>s+m.size,0))}</dd>
      {note && <>
        <dt>声明来源</dt><dd>{note.source}</dd>
        {note.family && <><dt>声明模型族</dt><dd>π0.5</dd></>}
        {note.training && <><dt>训练来源</dt><dd>{note.training}</dd></>}
        <dt>登记人</dt><dd>{note.author} · {time(note.submitted_at)}</dd>
      </>}
    </dl>
    {data.can_declare && v.state==='ready' && v.available && <Declaration data={data} done={refresh}/>}
    <details><summary>文件清单与下载</summary>
      <small>清单摘要</small><br/><code>{data.manifest_sha256}</code>
      <ul className="asset-scroll">{members.map((m,i)=><li key={m.path}>
        {v.available && v.state==='ready'?<a download href={endpoint(ref,'members/'+i)}>{m.path}</a>:m.path}
        <small>{size(m.size)}</small><br/><code>{m.sha256}</code>
      </li>)}</ul>
    </details>
    {v.kind==='weights' && <Model data={data} open={open}/>}
    {v.kind==='material' && <p className="note">现役任务绑定 · {data.bindings?.join('、')??'待核实'}{data.bindings?.length===0 && '无'}</p>}
    <h3>依赖与引用</h3>
    {data.dependencies.length===0 && !data.dependents.length && !v.referenced_by.length && <small>没有已登记的依赖和运行引用。</small>}
    {data.dependencies.map(d=><p key={d.version_id}>依赖 <b>{d.version_id}</b> · {d.available?labels[d.state]:'内容不可用'}<br/><code>{d.sha256}</code></p>)}
    {data.dependents.map(d=><p key={d.version_id}>被 <b>{d.version_id}</b> 引用 · {labels[d.state]}</p>)}
    {v.referenced_by.map(key=><button key={key} className="link" onClick={()=>open(key)}>查看引用运行 · {key}</button>)}
    {active && <div className="protection">
      <ReceiptLine version={ref} selected={v.protected}/>
      {data.blocked.length>0 && <p className="note">暂不能回收 · {data.blocked.map(b=>blockers[b]??b).join('、')}</p>}
      {access==='owner' && !pending && <div className="controls">
        {data.actions.map(a=><button key={a} className={a==='hide'||a==='release'?'cancel':'quiet'} disabled={busy} onClick={()=>{review(a);type('')}}>{verbs[a]}</button>)}
      </div>}
      {pending && <div className="asset-confirm" role="group" aria-label="操作复核">
        <strong>{verbs[pending]} · {ref.version_id}</strong>
        <p>{pending==='hide'?'隐藏后不能用作新输入，历史引用仍保留。勾选列表上方的显示选项可再次查看。':
          pending==='release'?(v.external?'回收只解除平台登记，外部原件仍由材料库保管。':'回收申请生效后将删除平台对象，操作无法撤销。'):
          pending==='protect'?'加入跨盘保护范围，复制完成后另行核验。':'解除本版本的保护选择。已有归档仍按原保留规则处理。'}</p>
        {pending==='release' && <label>输入版本 ID 确认<input value={confirm} onChange={e=>type(e.target.value)}/></label>}
        <div className="controls">
          <button disabled={busy || (pending==='release' && confirm!==ref.version_id)} onClick={()=>change(pending)}>确认{verbs[pending]}</button>
          <button className="quiet" disabled={busy} onClick={()=>review(undefined)}>返回</button>
        </div>
      </div>}
    </div>}
    {busy && <p role="status">正在核对版本，请稍候…</p>}
    {error && <p role="alert">{error}</p>}
  </>
}

type Props={mode:Kind;open:(run:string)=>void}
export function Assets({mode,open}:Props) {
  const model=mode==='weights'
  const [adding,add]=useState<'upload'|'external'>()
  const [selected,select]=useState<Version>()
  const [q,search]=useState('')
  const [hidden,include]=useState(false)
  const [pages,move]=useState<string[]>([])
  const [revision,rev]=useState(0)
  const protection=useProtection()
  const params=new URLSearchParams({kind:mode,q,show_hidden:String(hidden)})
  if(pages.length) params.set('after',pages[pages.length-1])
  const reply=useLoad<Listing>(root+'?'+params,revision)
  const list=reply?.value
  const current=selected??list?.items[0]
  function refresh(){rev(v=>v+1);protection.refresh()}
  function reset(){select(undefined);move([])}
  function close(version?:Version){
    add(undefined)
    if(version){reset();search(version.version_id);include(false);select(version);refresh()}
  }
  return <div className="library assets">
    <div className="asset-title">
      <h1>{model?'模型库':'资源库'}</h1>
      {list && list.access!=='reader' && !adding && <div className="controls">
        <button className="quiet" onClick={()=>add('external')}>登记外部材料</button>
        <button onClick={()=>add('upload')}>{model?'上传权重':'上传资源'}</button>
      </div>}
    </div>
    <p className="instruction">{model?'管理 π0.5 权重版本，核对训练来源、适用任务与运行记录。':'按版本核对材料来源、文件清单与使用情况。'}</p>
    {adding?<Add mode={mode} external={adding==='external'} close={close}/>:<div className="asset-grid">
      <section>
        <div className="asset-title"><h2>版本</h2><button className="link" onClick={refresh}>刷新</button></div>
        <input type="search" aria-label="查找版本" maxLength={128} placeholder="搜索版本、来源或摘要" value={q} onChange={e=>{reset();search(e.target.value)}}/>
        <label className="toggle"><input type="checkbox" checked={hidden} onChange={e=>{reset();include(e.target.checked)}}/>包含已隐藏与已释放版本</label>
        {!reply && <p role="status">正在读取版本…</p>}
        {reply?.failure && <p role="alert">{reply.failure}</p>}
        {list && <>
          {!list.items.length && <p className="note">{q?'没有匹配的版本。':'尚无可见版本。'}</p>}
          {list.items.map(row=><button className="asset-item" key={row.version_id}
            aria-pressed={row.version_id===current?.version_id} onClick={()=>select(pin(row))}>
            <strong>{row.label||row.version_id}</strong>
            {model && <small>{row.family==='pi05'?'声明模型族 · π0.5':'模型族尚未声明'}</small>}
            <small>{row.label && row.version_id+' · '}{row.external?'外部登记':'平台上传'} · {row.available?labels[row.state]:row.state==='ready'?'内容不可用':labels[row.state]}</small>
            <code>{row.sha256.slice(0,16)}…</code>
          </button>)}
          {(!!pages.length||list.after) && <div className="controls">
            <button className="quiet" disabled={!pages.length} onClick={()=>{select(undefined);move(pages.slice(0,-1))}}>上一页</button>
            <button className="quiet" disabled={!list.after} onClick={()=>{select(undefined);move([...pages,list.after!])}}>下一页</button>
          </div>}
        </>}
      </section>
      <section>{list && current?<Selected key={current.version_id+':'+revision} refId={current} access={list.access} open={open} refresh={()=>{select(prev=>prev??pin(current));refresh()}}/>:
        <small>选择版本查看详细记录。</small>}</section>
    </div>}
  </div>
}

function Selected({refId,...props}:Omit<InfoProps,'data'>&{refId:Version}) {
  const reply=useLoad<Detail>(endpoint(refId,'detail'))
  if(!reply) return <p role="status">正在核对版本…</p>
  if(!reply.value) return <p role="alert">{reply.failure}</p>
  return <Info {...props} data={reply.value}/>
}
