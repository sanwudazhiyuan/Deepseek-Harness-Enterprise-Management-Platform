import { Button, Progress, Table } from 'antd'
import type { ColumnsType } from 'antd/es/table'

import type { UsageGroupBy, UsageReportRow } from '../api'
import { compactNumber, integer, percent } from './format'

/**
 * Breakdown table for the current filter set.
 *
 * Numeric columns sort locally (the payload is one page of groups, not of
 * requests); 占比 is the row's share of total tokens. 只看… writes that row's
 * ``key`` back into the matching filter, so the action never posts an id the
 * API would reject.
 */
export function UsageTable({
  rows,
  groupBy,
  loading,
  onDrill,
}: {
  rows: UsageReportRow[]
  groupBy: UsageGroupBy
  loading: boolean
  onDrill: (row: UsageReportRow) => void
}) {
  const columns: ColumnsType<UsageReportRow> = [
    {
      title: groupBy === 'model' ? '模型' : '项目',
      dataIndex: 'label',
      key: 'label',
      render: (_value, row) => (
        <div className="usage-table__name">
          <span className="usage-table__key">{row.label}</span>
          {row.name !== row.label ? (
            <span className="usage-table__sub">{row.name}</span>
          ) : null}
        </div>
      ),
    },
    {
      title: '调用次数',
      dataIndex: 'calls',
      key: 'calls',
      align: 'right',
      sorter: (left, right) => left.calls - right.calls,
      render: (value: number) => integer(value),
    },
    {
      title: '失败数',
      dataIndex: 'failures',
      key: 'failures',
      align: 'right',
      sorter: (left, right) => left.failures - right.failures,
      render: (value: number) => integer(value),
    },
    {
      title: 'Tokens 用量',
      dataIndex: 'quota_tokens',
      key: 'quota_tokens',
      align: 'right',
      sorter: (left, right) => left.quota_tokens - right.quota_tokens,
      render: (value: number) => compactNumber(value),
    },
    {
      title: '输入',
      dataIndex: 'input_tokens',
      key: 'input_tokens',
      align: 'right',
      sorter: (left, right) => left.input_tokens - right.input_tokens,
      render: (value: number) => compactNumber(value),
    },
    {
      title: '输出',
      dataIndex: 'output_tokens',
      key: 'output_tokens',
      align: 'right',
      sorter: (left, right) => left.output_tokens - right.output_tokens,
      render: (value: number) => compactNumber(value),
    },
    {
      title: '占比',
      dataIndex: 'share',
      key: 'share',
      width: 160,
      sorter: (left, right) => left.share - right.share,
      render: (value: number) => (
        <Progress percent={Number((value * 100).toFixed(1))} size="small" format={() => percent(value)} />
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 110,
      render: (_value, row) => (
        <Button type="link" size="small" onClick={() => onDrill(row)}>
          {groupBy === 'model' ? '只看该模型' : '只看该项目'}
        </Button>
      ),
    },
  ]

  return (
    <Table<UsageReportRow>
      rowKey="key"
      size="middle"
      loading={loading}
      dataSource={rows}
      columns={columns}
      pagination={{ pageSize: 10, hideOnSinglePage: true }}
      locale={{ emptyText: '所选条件下没有用量' }}
    />
  )
}