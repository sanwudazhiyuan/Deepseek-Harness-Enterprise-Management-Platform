/**
 * Turn a usage report into chart series.
 *
 * Pure, so the cap and the "其他" fold are testable without a DOM. A long tail
 * of models makes a stacked chart unreadable, so the seven largest groups keep
 * their own series and everything else is summed into one grey 其他 series.
 * The table still lists every group.
 */

import type { UsageReport } from '../api'

export type UsageMetric = 'calls' | 'tokens'

export interface ChartSeriesData {
  name: string
  data: number[]
}

export interface ChartData {
  series: ChartSeriesData[]
  total: number[]
  /** True when at least one group was folded into 其他. */
  folded: boolean
}

export const OTHER_SERIES_NAME = '其他'
export const MAX_CHART_SERIES = 8

function valuesOf(report: UsageReport, metric: UsageMetric): ChartSeriesData[] {
  return report.series.map((series) => ({
    name: series.name,
    data: metric === 'calls' ? [...series.calls] : [...series.quota_tokens],
  }))
}

function sum(values: number[]): number {
  return values.reduce((total, value) => total + value, 0)
}

function totals(data: ChartSeriesData[], length: number): number[] {
  const total = new Array<number>(length).fill(0)
  for (const series of data) {
    series.data.forEach((value, index) => {
      total[index] = (total[index] ?? 0) + value
    })
  }
  return total
}

export function buildChartData(report: UsageReport, metric: UsageMetric): ChartData {
  const length = report.buckets.length
  const all = valuesOf(report, metric).sort((left, right) => sum(right.data) - sum(left.data))
  if (all.length <= MAX_CHART_SERIES) {
    return { series: all, total: totals(all, length), folded: false }
  }
  const kept = all.slice(0, MAX_CHART_SERIES - 1)
  const folded: ChartSeriesData = {
    name: OTHER_SERIES_NAME,
    data: totals(all.slice(MAX_CHART_SERIES - 1), length),
  }
  const series = [...kept, folded]
  return { series, total: totals(series, length), folded: true }
}