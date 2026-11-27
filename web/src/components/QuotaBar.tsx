import { Progress, Tooltip } from 'antd'
import type { QuotaView } from '../api/types'

export function QuotaBar({ quota }: { quota: QuotaView }) {
  const percent =
    quota.token_limit === null
      ? 0
      : Math.min(100, Math.round((quota.token_used / quota.token_limit) * 100))
  const status: 'exception' | 'active' | 'normal' = quota.exhausted
    ? 'exception'
    : percent >= 80
      ? 'active'
      : 'normal'
  return (
    <Tooltip
      title={
        quota.token_limit === null
          ? '不限额度'
          : `${quota.token_used.toLocaleString()} / ${quota.token_limit.toLocaleString()}`
      }
    >
      <Progress
        percent={percent}
        status={status}
        size="small"
        showInfo={quota.token_limit !== null}
      />
    </Tooltip>
  )
}