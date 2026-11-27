import { ReloadOutlined } from '@ant-design/icons'
import { Button, DatePicker, Segmented, Select, Typography } from 'antd'
import dayjs, { type Dayjs } from 'dayjs'

import type { AdminProject, CatalogModel, UsageGroupBy, UsageReportFilters } from '../api'

const { RangePicker } = DatePicker

const GROUP_OPTIONS = [
  { label: '按模型', value: 'model' },
  { label: '按项目', value: 'project' },
]

/** Calendar-day presets in the browser's zone; the server buckets in its own. */
const DATE_PRESETS = [
  { label: '今天', value: [dayjs().startOf('day'), dayjs().startOf('day')] as [Dayjs, Dayjs] },
  {
    label: '近 7 天',
    value: [dayjs().startOf('day').subtract(6, 'day'), dayjs().startOf('day')] as [Dayjs, Dayjs],
  },
  {
    label: '近 30 天',
    value: [dayjs().startOf('day').subtract(29, 'day'), dayjs().startOf('day')] as [Dayjs, Dayjs],
  },
]

export function UsageFilters({
  filters,
  projects,
  models,
  optionsError,
  onChange,
  onReset,
}: {
  filters: UsageReportFilters
  projects: AdminProject[]
  models: CatalogModel[]
  optionsError: boolean
  onChange: (next: UsageReportFilters) => void
  onReset: () => void
}) {
  const projectOptions = projects.map((project) => ({
    value: project.id,
    label: `${project.name}（${project.key}）${project.status === 'archived' ? ' 已归档' : ''}`,
  }))
  const modelOptions = models.map((model) => ({
    value: model.key,
    label: `${model.display_name}（${model.key}）${model.status === 'disabled' ? ' 已禁用' : ''}`,
  }))

  return (
    <div className="usage-filters">
      <div className="usage-filters__field">
        <Typography.Text type="secondary">项目</Typography.Text>
        <Select
          mode="multiple"
          allowClear
          maxTagCount="responsive"
          placeholder="全部项目"
          aria-label="按项目筛选"
          style={{ minWidth: 220 }}
          value={filters.projectIds}
          options={projectOptions}
          onChange={(projectIds: string[]) => onChange({ ...filters, projectIds })}
        />
      </div>
      <div className="usage-filters__field">
        <Typography.Text type="secondary">模型</Typography.Text>
        <Select
          mode="multiple"
          allowClear
          maxTagCount="responsive"
          placeholder="全部模型"
          aria-label="按模型筛选"
          style={{ minWidth: 220 }}
          value={filters.modelKeys}
          options={modelOptions}
          onChange={(modelKeys: string[]) => onChange({ ...filters, modelKeys })}
        />
      </div>
      <div className="usage-filters__field">
        <Typography.Text type="secondary">时间</Typography.Text>
        <RangePicker
          allowClear={false}
          aria-label="按时间范围筛选"
          presets={DATE_PRESETS}
          value={[dayjs(filters.from), dayjs(filters.to)]}
          onChange={(value) => {
            if (value === null || value[0] === null || value[1] === null) return
            onChange({
              ...filters,
              from: value[0].format('YYYY-MM-DD'),
              to: value[1].format('YYYY-MM-DD'),
            })
          }}
        />
      </div>
      <div className="usage-filters__field">
        <Typography.Text type="secondary">分组</Typography.Text>
        <Segmented
          aria-label="分组方式"
          options={GROUP_OPTIONS}
          value={filters.groupBy}
          onChange={(value) => onChange({ ...filters, groupBy: value as UsageGroupBy })}
        />
      </div>
      {optionsError ? (
        <Typography.Text type="warning">项目/模型列表加载失败</Typography.Text>
      ) : null}
      <Button icon={<ReloadOutlined />} onClick={onReset} className="usage-filters__reset">
        重置
      </Button>
    </div>
  )
}