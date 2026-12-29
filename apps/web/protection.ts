import type {Version} from './run.ts'

export const states = {
  incomplete: '保护不完整', pending: '待保护', protected: '已保护', unprotected: '未保护',
}

export type Receipt = Version & {
  state: keyof typeof states
  checked_at: string|null
  reason: string|null
}

export type Report = {
  database_at: string|null
  database_overdue: boolean|null
  verified_point: string|null
  issue: string|null
  versions: Receipt[]
}

export function counts(report: Report) {
  const totals = {incomplete:0, pending:0, protected:0, unprotected:0}
  const seen = new Set<string>()
  for (const row of report.versions) {
    if (seen.has(row.version_id) || !Object.hasOwn(totals, row.state)
      || (row.state === 'protected' && !row.checked_at)
      || (row.checked_at !== null && !Number.isFinite(Date.parse(row.checked_at)))) {
      throw new Error('无法核对版本保护记录')
    }
    seen.add(row.version_id)
    totals[row.state]++
  }
  return totals
}

export function receipt(report: Report|undefined, version: Version, selected?: boolean) {
  const row = report?.versions.find(r => r.version_id === version.version_id && r.sha256 === version.sha256)
  if (!row || selected !== undefined && selected !== (row.state !== 'unprotected')) return
  if (row.state === 'protected' && (!row.checked_at || !Number.isFinite(Date.parse(row.checked_at)))) return
  return row
}

export function backupAge(overdue: Report['database_overdue']) {
  return overdue === null ? '未设时限' : overdue ? '已逾期' : '未逾期'
}
