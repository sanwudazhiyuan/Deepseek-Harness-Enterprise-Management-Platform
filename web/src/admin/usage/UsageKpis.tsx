import { Skeleton } from 'antd'

import type { UsageReportTotals } from '../api'
import { compactNumber, integer, percent } from './format'

/**
 * Four headline numbers. Kept as plain markup rather than ``Statistic`` cards
 * so the numeral size matches the reference console and the row stays one line
 * on a laptop.
 */
export function UsageKpis({
  totals,
  loading,
}: {
  totals: UsageReportTotals | undefined
  loading: boolean
}) {
  if (loading || totals === undefined) {
    return (
      <div className="usage-kpis" aria-busy="true">
        {[0, 1, 2, 3].map((key) => (
          <div className="usage-tile" key={key}>
            <Skeleton active paragraph={{ rows: 1 }} title={false} />
          </div>
        ))}
      </div>
    )
  }

  const failureRate = totals.calls === 0 ? 0 : totals.failures / totals.calls

  return (
    <div className="usage-kpis">
      <div className="usage-tile">
        <div className="usage-tile__label">调用次数</div>
        <div className="usage-tile__value">
          {compactNumber(totals.calls)}
          <span className="usage-tile__unit">次</span>
        </div>
        <div className="usage-tile__hint">
          成功 {integer(totals.ok_calls)} · 失败 {integer(totals.failures)}
        </div>
      </div>
      <div className="usage-tile">
        <div className="usage-tile__label">Tokens 用量</div>
        <div className="usage-tile__value">
          {compactNumber(totals.quota_tokens)}
          <span className="usage-tile__unit">tokens</span>
        </div>
        <div className="usage-tile__hint">
          输入 {compactNumber(totals.input_tokens)} · 输出 {compactNumber(totals.output_tokens)}
        </div>
      </div>
      <div className="usage-tile">
        <div className="usage-tile__label">平均单次</div>
        <div className="usage-tile__value">
          {compactNumber(totals.avg_quota_tokens)}
          <span className="usage-tile__unit">tokens</span>
        </div>
        <div className="usage-tile__hint">按成功调用计算</div>
      </div>
      <div className="usage-tile">
        <div className="usage-tile__label">失败数</div>
        <div className="usage-tile__value">
          {integer(totals.failures)}
          <span className="usage-tile__unit">次</span>
        </div>
        <div className="usage-tile__hint">失败率 {percent(failureRate)}</div>
      </div>
    </div>
  )
}