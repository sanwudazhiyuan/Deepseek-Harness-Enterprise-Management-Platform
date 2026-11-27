import { describe, expect, it } from 'vitest'

import type { UsageReportRow } from '../api'
import { buildCsv, csvCell, csvFilename } from './csv'

function row(overrides: Partial<UsageReportRow> = {}): UsageReportRow {
  return {
    key: 'm-one',
    label: 'm-one',
    name: 'Model One',
    calls: 10,
    ok_calls: 9,
    failures: 1,
    quota_tokens: 1500,
    input_tokens: 1000,
    output_tokens: 500,
    share: 0.4286,
    ...overrides,
  }
}

describe('csvCell', () => {
  it('quotes separators and embedded quotes', () => {
    expect(csvCell('a,b')).toBe('"a,b"')
    expect(csvCell('say "hi"')).toBe('"say ""hi"""')
  })

  it('neutralises formula prefixes', () => {
    expect(csvCell('=SUM(A1)')).toBe("'=SUM(A1)")
    expect(csvCell('@cmd')).toBe("'@cmd")
    expect(csvCell('-1')).toBe("'-1")
    expect(csvCell(42)).toBe('42')
  })
})

describe('buildCsv', () => {
  it('writes a header and one line per row', () => {
    const text = buildCsv([row(), row({ key: 'm-two', label: 'm-two', calls: 5, share: 0.1 })])
    const lines = text.split('\r\n')
    expect(lines[0]).toBe('分组,调用次数,成功次数,失败次数,Tokens,输入,输出,占比')
    expect(lines[1]).toBe('m-one,10,9,1,1500,1000,500,42.86%')
    expect(lines[2]).toBe('m-two,5,9,1,1500,1000,500,10.00%')
    expect(lines).toHaveLength(3)
  })

  it('exports the full row set, not a page', () => {
    const rows = Array.from({ length: 25 }, (_, index) =>
      row({ key: `m-${index}`, label: `m-${index}` }),
    )
    expect(buildCsv(rows).split('\r\n')).toHaveLength(26)
  })
})

describe('csvFilename', () => {
  it('names the file after the range', () => {
    expect(csvFilename('2026-11-20', '2026-11-26')).toBe('usage-2026-11-20-2026-11-26.csv')
  })
})