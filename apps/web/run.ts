export interface Version {version_id: string; sha256: string}
export interface Episode {work_id: string; native_result: string; steps: number; trajectory: {trajectory_id: string} | null}
export interface Run {
  run_id: string
  request: {sources: Version[]; config: {action_source: string; work: {work_id: string; instruction: string}[]}}
  config_sha256: string
  state: 'preparing' | 'running' | 'completed' | 'cancelling' | 'cancelled'
  results: {version: Version; batch: {batch_index: number; results: Episode[]}}[]
}
export interface Trial {scheduled: boolean; instruction: string; seed: number; weights: Version; work: string[]}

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
  {seq: number; phase: string | null; action_source: string}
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

export async function read<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch(url, options)
  if (!response.ok) throw Error('请求未完成（' + response.status + '）')
  return response.json()
}

export function taskName(gpu: boolean, source: string) {
  if (!gpu) return '文件检查'
  return source === 'operator' ? '在线示范' : source === 'script' ? '原生生成' : 'LIBERO 评测'
}

export type Frame = {
  attempt: string; sequence: number; steps: number; limit: number; recording_seconds: number
  jpeg: string; phase: 'preview'|'recording'|'sealed'
}

export function control(frame: Frame, kind: 'start'|'step'|'finish', axis: number, grip: number) {
  const action = Array.from({length: 6}, (_, i) => Math.abs(axis)===i+1 ? Math.sign(axis)*0.35 : 0)
  return {attempt: frame.attempt, sequence: frame.sequence+1, expires_ms: Date.now()+700, kind,
    action: kind==='step' ? [...action, grip] : []}
}


export function outcome(reason: string) {
  const reasons: Record<string,string> = {success:'成功', operator_stop:'手动结束', step_limit:'达到步数上限',
    time_limit:'达到录制时限', native_failure:'原生判定未成功', engine_limit:'达到引擎上限'}
  return reasons[reason] ?? '未成功'
}
