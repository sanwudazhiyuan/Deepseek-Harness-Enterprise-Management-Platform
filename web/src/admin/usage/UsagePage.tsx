import { DownloadOutlined } from '@ant-design/icons'
import { useQuery } from '@tanstack/react-query'
import { Alert, Button, Card, Empty, Typography } from 'antd'
import dayjs from 'dayjs'
import { useState } from 'react'

import { adminApi, type UsageReportFilters, type UsageReportRow } from '../api'
import { downloadCsv } from './csv'
import { UsageChart } from './UsageChart'
import { UsageFilters } from './UsageFilters'
import { UsageKpis } from './UsageKpis'
import { UsageTable } from './UsageTable'

function defaultFilters(): UsageReportFilters {
  const today = dayjs().startOf('day')
  return {
    from: today.subtract(6, 'day').format('YYYY-MM-DD'),
    to: today.format('YYYY-MM-DD'),
    projectIds: [],
    modelKeys: [],
    groupBy: 'model',
  }
}

/**
 * Usage dashboard: project/model filters, headline numbers, a stacked trend
 * chart, and the breakdown table — all from one report request, so the cards,
 * the chart and the table always describe the same snapshot.
 */
export function UsagePage() {
  const [filters, setFilters] = useState<UsageReportFilters>(defaultFilters)

  const report = useQuery({
    queryKey: ['admin', 'usage-report', filters],
    queryFn: () => adminApi.usageReport(filters),
  })
  const projects = useQuery({ queryKey: ['admin', 'projects'], queryFn: adminApi.projects })
  const models = useQuery({ queryKey: ['admin', 'models'], queryFn: adminApi.models })

  const rows = report.data?.rows ?? []
  const filtered = filters.projectIds.length > 0 || filters.modelKeys.length > 0
  const isEmpty = report.data !== undefined && rows.length === 0
  const timezone = report.data?.meta.timezone ?? 'Asia/Shanghai'

  const drill = (row: UsageReportRow) => {
    // The row key is the filter token for its grouping (route key / project
    // uuid), so it round-trips into the request unchanged.
    setFilters(
      filters.groupBy === 'model'
        ? { ...filters, modelKeys: [row.key] }
        : { ...filters, projectIds: [row.key] },
    )
  }

  return (
    <Card className="usage-page">
      <div className="usage-page__header">
        <div>
          <Typography.Title level={4}>总览</Typography.Title>
          <Typography.Paragraph type="secondary" className="usage-page__subtitle">
            按项目和模型查看调用次数与 Tokens；时间按 {timezone} 聚合。
          </Typography.Paragraph>
        </div>
        <Button
          icon={<DownloadOutlined />}
          disabled={rows.length === 0}
          onClick={() => downloadCsv(rows, filters.from, filters.to)}
        >
          导出 CSV
        </Button>
      </div>

      <UsageFilters
        filters={filters}
        projects={projects.data?.items ?? []}
        models={models.data?.items ?? []}
        optionsError={projects.isError || models.isError}
        onChange={setFilters}
        onReset={() => setFilters(defaultFilters())}
      />

      {report.isError ? (
        <Alert
          type="error"
          showIcon
          className="usage-page__error"
          message={report.error instanceof Error ? report.error.message : '用量加载失败'}
          action={
            <Button size="small" onClick={() => void report.refetch()}>
              重试
            </Button>
          }
        />
      ) : null}

      <UsageKpis totals={report.data?.totals} loading={report.isLoading} />

      {isEmpty ? (
        <Empty
          className="usage-page__empty"
          description={
            filtered ? '当前筛选没有匹配的用量，试试放宽条件' : '所选时间范围内没有用量'
          }
        />
      ) : (
        <>
          <Card size="small" title="用量趋势" className="usage-card">
            {report.data ? (
              <UsageChart report={report.data} loading={report.isFetching} />
            ) : (
              <div className="usage-card__placeholder" aria-busy="true" />
            )}
          </Card>

          <Card
            size="small"
            title={filters.groupBy === 'model' ? '模型用量明细' : '项目用量明细'}
            className="usage-card"
          >
            <UsageTable
              rows={rows}
              groupBy={filters.groupBy}
              loading={report.isLoading}
              onDrill={drill}
            />
          </Card>
        </>
      )}
    </Card>
  )
}