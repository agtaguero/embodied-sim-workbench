export interface Version {version_id: string; sha256: string}
export interface Episode {work_id: string; native_result: string; steps: number; trajectory: {trajectory_id: string} | null}
export interface Run {
  run_id: string
  config_sha256: string
  state: 'preparing' | 'running' | 'completed' | 'cancelling' | 'cancelled'
  results: {version: Version; batch: {results: Episode[]}}[]
}
export interface Trial {instruction: string; seed: number; weights: Version; work: string[]}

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
