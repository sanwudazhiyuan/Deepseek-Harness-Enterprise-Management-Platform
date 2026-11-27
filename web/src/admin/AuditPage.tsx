import { useQuery } from '@tanstack/react-query'
import { Card, Input, Space, Table, Typography } from 'antd'
import { useState } from 'react'

import { auditApi, type AuditRow } from './api'

export function AuditPage() {
  const [action, setAction] = useState('')
  const audit = useQuery({
    queryKey: ['admin', 'audit', action],
    queryFn: () => auditApi.list(action || undefined),
  })

  return (
    <Card>
      <Space direction="vertical" style={{ width: '100%' }} size="middle">
        <Typography.Title level={4}>审计</Typography.Title>
        <Typography.Paragraph type="secondary">
          审计记录只能追加，不能修改或删除。
        </Typography.Paragraph>
        <Input.Search
          placeholder="按 action 过滤，例如 quota.rejected"
          allowClear
          onSearch={setAction}
          style={{ maxWidth: 360 }}
        />
        <Table
          rowKey="id"
          loading={audit.isLoading}
          dataSource={audit.data?.items ?? []}
          columns={[
            { title: '时间', dataIndex: 'created_at', width: 220 },
            { title: 'Action', dataIndex: 'action' },
            { title: 'Actor', dataIndex: 'actor_type', width: 100 },
            {
              title: '目标',
              render: (_: unknown, row: AuditRow) => `${row.target_type}:${row.target_id}`,
            },
            {
              title: '详情',
              render: (_: unknown, row: AuditRow) => (
                <code style={{ fontSize: 12 }}>{JSON.stringify(row.detail)}</code>
              ),
            },
          ]}
        />
      </Space>
    </Card>
  )
}