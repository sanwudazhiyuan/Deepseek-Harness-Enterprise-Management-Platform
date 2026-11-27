/**
 * Number formatting for the usage dashboard.
 *
 * The tiles and the table show the same values at different sizes, so one
 * compact rule is shared: 1.88K, 1.82M, and plain grouped integers below 1000.
 */

function trimZeros(value: number): string {
  return value
    .toFixed(2)
    .replace(/(\.\d*?)0+$/, '$1')
    .replace(/\.$/, '')
}

export function compactNumber(value: number): string {
  if (!Number.isFinite(value)) return '—'
  const magnitude = Math.abs(value)
  if (magnitude >= 1_000_000_000) return `${trimZeros(value / 1_000_000_000)}B`
  if (magnitude >= 1_000_000) return `${trimZeros(value / 1_000_000)}M`
  if (magnitude >= 1_000) return `${trimZeros(value / 1_000)}K`
  return Math.round(value).toLocaleString('zh-CN')
}

export function integer(value: number): string {
  if (!Number.isFinite(value)) return '—'
  return Math.round(value).toLocaleString('zh-CN')
}

export function percent(share: number): string {
  if (!Number.isFinite(share)) return '—'
  return `${(share * 100).toFixed(1)}%`
}