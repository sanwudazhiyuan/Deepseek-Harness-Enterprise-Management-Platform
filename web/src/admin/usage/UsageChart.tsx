import { Segmented } from 'antd'
import ReactECharts from 'echarts-for-react'
import { useMemo, useState } from 'react'

import type { UsageReport } from '../api'
import { buildChartData, type UsageMetric } from './chartData'
import { compactNumber } from './format'

/** Fixed palette: one colour per series, stable for a given result order. */
const PALETTE = ['#1677ff', '#9254de', '#13c2c2', '#fa8c16', '#52c41a', '#eb2f96', '#2f54eb']
const OTHER_COLOR = '#bfbfbf'

const METRIC_OPTIONS = [
  { label: '调用次数', value: 'calls' },
  { label: 'Tokens 用量', value: 'tokens' },
]

export function UsageChart({ report, loading }: { report: UsageReport | undefined; loading: boolean }) {
  const [metric, setMetric] = useState<UsageMetric>('calls')

  const option = useMemo(() => {
    if (report === undefined) return {}
    const data = buildChartData(report, metric)
    const axisFormatter = metric === 'tokens' ? compactNumber : undefined
    return {
      color: [...PALETTE, OTHER_COLOR],
      tooltip: {
        trigger: 'axis',
        valueFormatter: (value: number) => `${compactNumber(value)}`,
      },
      legend: { bottom: 0, type: 'scroll' },
      grid: { left: 8, right: 16, top: 24, bottom: 56, containLabel: true },
      xAxis: { type: 'category', data: report.buckets, boundaryGap: true },
      yAxis: { type: 'value', axisLabel: axisFormatter ? { formatter: axisFormatter } : {} },
      series: [
        ...data.series.map((series) => ({
          name: series.name,
          type: 'bar',
          stack: 'usage',
          data: series.data,
          barMaxWidth: 36,
          emphasis: { focus: 'series' },
        })),
        {
          name: '合计',
          type: 'line',
          smooth: true,
          symbol: 'none',
          data: data.total,
          // Neutral grey: the total is a reference line, not another group.
          itemStyle: { color: '#8c8c8c' },
          lineStyle: { width: 1.5, type: 'dashed', color: '#8c8c8c' },
        },
      ],
    }
  }, [report, metric])

  return (
    <div className="usage-chart" aria-label="用量趋势图">
      <div className="usage-chart__header">
        <Segmented
          aria-label="图表指标"
          options={METRIC_OPTIONS}
          value={metric}
          onChange={(value) => setMetric(value as UsageMetric)}
        />
      </div>
      <ReactECharts
        option={option}
        showLoading={loading}
        style={{ height: 320, width: '100%' }}
        notMerge
      />
    </div>
  )
}