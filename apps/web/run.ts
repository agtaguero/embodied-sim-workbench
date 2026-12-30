import {names, type Provider, type Scenario} from './evaluation.ts'

export interface Version {version_id: string; sha256: string}
type AttachmentState = 'ready' | 'hidden' | 'deleting' | 'released'
export interface Episode {
  work_id: string; native_result: string; steps: number
  trajectory: {trajectory_id: string; sidecar:{path:string}} | null
  measurement?: {
    success:boolean; score:number; instruction:string; frame_count:number; observation_count:number
    requests:number; seconds:number; native_seed:number|null; next_seed:number|null; screened:number|null
  } | null
}
export interface Run {
  run_id: string
  request: {sources: Version[]; requirements:{gpus:number}; config: {
    action_source: string; work: {work_id: string; instruction: string}[]
    evaluation?:{benchmark:Provider; scenario:Scenario; vectorized:boolean; retain:number|null}|null
    protocol: Version; policy?:{weights:Version}|null
  }}
  config_sha256: string
  state: 'preparing' | 'running' | 'completed' | 'cancelling' | 'cancelled'
  results: {version: Version; attachment_state: AttachmentState; batch: {batch_index: number; results: Episode[]}}[]
}
export type Trial = {
  revision: string
  environment?: 'development'|'qualification'|'live'
  scheduled: boolean
} & ({evaluation_only:true} | {
  evaluation_only?:false; instruction:string; seed:number; weights:Version; work:string[]
})

export function siteLabel(trial: Trial) {
  const names = {development:'开发环境', qualification:'验收站', live:'正式站'}
  const name = trial.environment && names[trial.environment] || '站点待确认'
  return trial.evaluation_only ? name+' · 仅评测' : name
}

export const status = {
  preparing: '等待执行', running: '执行中', completed: '已完成',
  cancelling: '正在取消', cancelled: '已取消',
}

export function memberUrl(version: Version, paths: string[], path: string) {
  const index = paths.indexOf(path)
  if (index < 0) throw Error('该版本缺少 ' + path)
  return '/api/versions/' + encodeURIComponent(version.version_id) +
    '/members/' + index + '?sha256=' + version.sha256
}

function attachmentNotice(state:AttachmentState) {
  switch (state) {
    case 'ready': return ''
    case 'hidden': return '结果附件已隐藏，暂不提供回放和下载。'
    case 'deleting': return '结果附件正在回收，暂不提供回放和下载。'
    case 'released': return '结果附件已释放，仅保留本批记录。'
    default: return '无法确认结果附件状态。'
  }
}

export async function resultFiles(version:Version, state:AttachmentState, signal:AbortSignal) {
  if (state!=='ready') return {notice:attachmentNotice(state), paths:[]}
  const data=await read<{
    version: Version; state: AttachmentState; available: boolean; manifest: {members:{path:string}[]}
  }>('/api/versions/'+encodeURIComponent(version.version_id),{signal})
  if (data.version.version_id!==version.version_id || data.version.sha256!==version.sha256) {
    throw Error('文件清单与结果版本不符')
  }
  const notice=attachmentNotice(data.state) || (data.available?'':'结果附件不可用。')
  return {notice, paths:notice?[]:data.manifest.members.map(m=>m.path)}
}

export function submission(keep: boolean, pending?: {key: string; keep: boolean}) {
  return pending ?? {key: crypto.randomUUID(), keep}
}

export interface Attempt {
  attempt: string; phase: string; preparation: boolean; job_name: string
  job_uid: string | null; pod_uid: string | null; released: string | null
  log: {role: string; event: string; at: number}[] | null
}
export interface Detail {
  gpu: boolean; paused: boolean; pending: boolean; failure: string | null
  yielding: string | null; attempts: Attempt[]; uploads: string[]; mode: string; window: boolean
}
export type Row = Pick<Run, 'run_id' | 'state'> & Pick<Detail, 'gpu' | 'paused' | 'failure'> &
  {seq: number; phase: string | null; action_source: string; work_id: string
   benchmark?:Provider|null; scenario_task?:string|null; scenario_group?:string|null; evaluation_key?:string|null}
const labels: Record<string,string> = {
  creating: '正在派发', waiting: '等待调度或设备', starting: '正在启动',
  running: '执行中', releasing: '正在释放资源',
}

export function phase(state: Run['state'], info: Detail) {
  if (['cancelled', 'completed', 'cancelling'].includes(state)) return status[state]
  const current = info.attempts.find(a => !a.released)
  if (info.uploads.length && !current) return '有待核对的上传'
  if (info.failure) return '执行中断'
  if (info.paused) return current ? '正在暂停' : '已暂停'
  if (info.yielding) return '将在本批提交后让出'
  if (current) return (current.preparation ? '输入准备 · ' : '') + (labels[current.phase] ?? current.phase)
  if (info.mode !== 'open') return '等待维护结束'
  if (info.pending) return '等待准备输入'
  if (info.gpu && info.window) return '等待验收用卡结束'
  return info.gpu ? 'GPU 排队中' : 'CPU 排队中'
}

export function attemptFailure(state:Run['state'], info:Detail) {
  if (!info.failure) return ''
  if (info.uploads.length) return info.failure+' · 请先核对暂存和提交记录。'
  if (state==='preparing' || state==='running') {
    return info.failure+' · 检查下方日志和运行环境，恢复后可从已提交位置重试。'
  }
  return '任务'+status[state]+'。最近一次尝试出现异常（'+info.failure+'），请核对日志。'
}

export class ChangedTemplate extends Error {}

export async function read<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch(url, options)
  if (response.status === 412) throw new ChangedTemplate('可用配置已更新。请在任务列表核对上次提交，再刷新页面选择新配置。')
  if (!response.ok) throw Error('请求未完成（' + response.status + '）')
  return response.json()
}

export function taskName(gpu: boolean, source: string, work?: string, benchmark?:Provider|null) {
  if (benchmark) return names[benchmark]+' 评测'
  if (!gpu && work === 'quality') return '轨迹质检'
  if (!gpu && work === 'export') return '数据集交付'
  if (!gpu) return '文件检查'
  return source === 'operator' ? '在线示范' : source === 'script' ? '原生生成' : 'LIBERO 评测'
}

export type Frame = {
  attempt: string; sequence: number; steps: number; limit: number; recording_seconds: number
  jpeg: string; phase: 'preview'|'recording'|'sealed'
}

// A new button receives pointerdown before the old button loses focus.
export function releaseAxis(active:number, released:number) {
  return active===released ? 0 : active
}

export function control(frame: Frame, kind: 'start'|'step'|'finish', axis: number, grip: number) {
  const action = Array.from({length: 6}, (_, i) => Math.abs(axis)===i+1 ? Math.sign(axis)*0.35 : 0)
  return {attempt: frame.attempt, sequence: frame.sequence+1, expires_ms: Date.now()+700, kind,
    action: kind==='step' ? [...action, grip] : []}
}


export function outcome(reason: string) {
  const reasons: Record<string,string> = {success:'成功', operator_stop:'手动结束', step_limit:'达到步数上限',
    inspected:'已检查', exported:'已导出',
    time_limit:'达到录制时限', native_failure:'原生判定未成功', engine_limit:'达到引擎上限'}
  return reasons[reason] ?? '未成功'
}

export type RecordCard = {
  version: Version; work_id: string; robot: string; instruction: string; fps: number; layout: string
  steps: number; native_result: string; trajectory_id: string; run_id: string
}
export type Check = {
  split: string|null; parent_id: string|null; issues: string[]; peak: number|null
  duplicate_of: number|null; fingerprint: string|null
}

export function blocked(rows: RecordCard[], checks: Check[], indices: number[]) {
  const selected = indices.map(i => checks[i])
  if (!indices.length) return '请选择要组合的轨迹'
  if (selected.some(c => c.issues.length || !c.fingerprint)) return '请移除质检异常的轨迹'
  if (new Set(indices.map(i => rows[i].layout)).size > 1) return '请选择相同机器人、特征和频率的轨迹'
  if (new Set(selected.map(c => c.split)).size > 1) return '请分开交付不同划分的轨迹'
  if (!['train','eval'].includes(selected[0].split ?? '')) return '该划分尚不支持交付'
  if (new Set(selected.map(c => c.fingerprint)).size < indices.length ||
      new Set(indices.map(i => rows[i].trajectory_id)).size < indices.length) return '重复轨迹只能保留一份'
  return ''
}
