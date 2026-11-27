import { describe, expect, it } from 'vitest'

import type { UsageReport, UsageReportSeries } from '../api'
import { OTHER_SERIES_NAME, buildChartData } from './chartData'

function series(name: string, calls: number[], tokens: number[]): UsageReportSeries {
  return { key: name, label: name, name, calls, quota_tokens: tokens }
}

function report(seriesList: UsageReportSeries[]): UsageReport {
  return {
    meta: {
      from: '2026-11-20',
      to: '2026-11-21',
      bucket: 'day',
      timezone: 'Asia/Shanghai',
      group_by: 'model',
    },
    totals: {
      calls: 0,
      ok_calls: 0,
      failures: 0,
      quota_tokens: 0,
      input_tokens: 0,
      output_tokens: 0,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      avg_quota_tokens: 0,
    },
    buckets: ['2026-11-20', '2026-11-21'],
    series: seriesList,
    rows: [],
  }
}

describe('buildChartData', () => {
  it('sums every series into the total line', () => {
    const data = buildChartData(
      report([series('a', [1, 2], [10, 20]), series('b', [4, 0], [40, 0])]),
      'calls',
    )
    expect(data.folded).toBe(false)
    expect(data.total).toEqual([5, 2])
    expect(data.series.map((item) => item.name)).toEqual(['b', 'a'])
  })

  it('switches to token values without changing the shape', () => {
    const data = buildChartData(report([series('a', [1, 2], [10, 20])]), 'tokens')
    expect(data.series[0]?.data).toEqual([10, 20])
    expect(data.total).toEqual([10, 20])
  })

  it('folds the long tail into one 其他 series', () => {
    const many = Array.from({ length: 10 }, (_, index) =>
      series(`m-${index}`, [index + 1, 0], [index + 1, 0]),
    )
    const data = buildChartData(report(many), 'calls')
    expect(data.folded).toBe(true)
    expect(data.series).toHaveLength(8)
    const last = data.series[7]
    expect(last?.name).toBe(OTHER_SERIES_NAME)
    // The three smallest groups (1 + 2 + 3 calls) fold together.
    expect(last?.data).toEqual([6, 0])
    expect(data.total).toEqual([55, 0])
  })
})