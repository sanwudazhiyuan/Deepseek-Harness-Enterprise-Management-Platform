/**
 * CSV export for the breakdown table.
 *
 * The export covers every row of the current filter set, not the paginated
 * view. Cells are quoted when needed, and a leading `=`, `+`, `-` or `@` is
 * prefixed with `'` so a spreadsheet cannot execute a label as a formula.
 */

import type { UsageReportRow } from '../api'

const HEADER = ['分组', '调用次数', '成功次数', '失败次数', 'Tokens', '输入', '输出', '占比']

export function csvCell(value: string | number): string {
  let text = String(value)
  if (/^[=+\-@]/.test(text)) text = `'${text}`
  if (/[",\n\r]/.test(text)) text = `"${text.replace(/"/g, '""')}"`
  return text
}

export function buildCsv(rows: UsageReportRow[]): string {
  const lines = rows.map((row) =>
    [
      row.label,
      row.calls,
      row.ok_calls,
      row.failures,
      row.quota_tokens,
      row.input_tokens,
      row.output_tokens,
      `${(row.share * 100).toFixed(2)}%`,
    ]
      .map(csvCell)
      .join(','),
  )
  return [HEADER.map(csvCell).join(','), ...lines].join('\r\n')
}

export function csvFilename(from: string, to: string): string {
  return `usage-${from}-${to}.csv`
}

/** Trigger a browser download; the BOM keeps Excel on UTF-8. */
export function downloadCsv(rows: UsageReportRow[], from: string, to: string): void {
  const blob = new Blob(['﻿', buildCsv(rows)], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = csvFilename(from, to)
  document.body.appendChild(link)
  link.click()
  link.remove()
  URL.revokeObjectURL(url)
}