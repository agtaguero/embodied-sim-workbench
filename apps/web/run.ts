export interface Version {version_id: string; sha256: string}
export interface Episode {work_id: string; native_result: string; steps: number; trajectory: {trajectory_id: string} | null}
export interface Run {
  run_id: string
  request: {sources: Version[]; config: {work: {work_id: string}[]}}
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
  {seq: number; phase: string | null}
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
