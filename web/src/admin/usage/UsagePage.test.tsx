import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { UsageReport } from '../api'
import { UsagePage } from './UsagePage'

const { usageReport, projects, models } = vi.hoisted(() => ({
  usageReport: vi.fn(),
  projects: vi.fn(),
  models: vi.fn(),
}))

vi.mock('../api', () => ({
  adminApi: { usageReport, projects, models },
}))

// echarts needs a canvas; the page is what is under test here.
vi.mock('echarts-for-react', () => ({
  default: () => <div data-testid="usage-chart" />,
}))

afterEach(() => {
  cleanup()
  usageReport.mockReset()
  projects.mockReset()
  models.mockReset()
})

function report(overrides: Partial<UsageReport> = {}): UsageReport {
  return {
    meta: {
      from: '2026-11-20',
      to: '2026-11-26',
      bucket: 'day',
      timezone: 'Asia/Shanghai',
      group_by: 'model',
    },
    totals: {
      calls: 1880,
      ok_calls: 1874,
      failures: 6,
      quota_tokens: 1820000,
      input_tokens: 900000,
      output_tokens: 500000,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      avg_quota_tokens: 971.2,
    },
    buckets: ['2026-11-20', '2026-11-21'],
    series: [
      {
        key: 'm-one',
        label: 'm-one',
        name: 'Model One',
        calls: [4, 6],
        quota_tokens: [100, 250],
      },
    ],
    rows: [
      {
        key: 'm-one',
        label: 'm-one',
        name: 'Model One',
        calls: 1303,
        ok_calls: 1300,
        failures: 3,
        quota_tokens: 1334565,
        input_tokens: 700000,
        output_tokens: 400000,
        share: 0.72,
      },
    ],
    ...overrides,
  }
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <UsagePage />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

function setup(data: UsageReport = report()) {
  projects.mockResolvedValue({ items: [] })
  models.mockResolvedValue({ items: [] })
  usageReport.mockResolvedValue(data)
}

describe('UsagePage', () => {
  it('renders the headline numbers from the report', async () => {
    setup()
    const { container } = renderPage()
    expect(await screen.findByRole('heading', { name: '总览' })).toBeInTheDocument()
    await screen.findByText('m-one')
    const values = [...container.querySelectorAll('.usage-tile__value')].map(
      (node) => node.textContent,
    )
    expect(values).toEqual(['1.88K次', '1.82Mtokens', '971tokens', '6次'])
    expect(screen.getByTestId('usage-chart')).toBeInTheDocument()
    expect(screen.getByText('1,303')).toBeInTheDocument()
  })

  it('asks for the default range with no filters', async () => {
    setup()
    renderPage()
    await waitFor(() => expect(usageReport).toHaveBeenCalledTimes(1))
    const filters = usageReport.mock.calls[0]?.[0] as Record<string, unknown>
    expect(filters).toMatchObject({ projectIds: [], modelKeys: [], groupBy: 'model' })
    expect(String(filters.from)).toMatch(/^\d{4}-\d{2}-\d{2}$/)
    expect(String(filters.to)).toMatch(/^\d{4}-\d{2}-\d{2}$/)
  })

  it('narrows the filter to one model from a table row', async () => {
    setup()
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: '只看该模型' }))
    await waitFor(() => expect(usageReport).toHaveBeenCalledTimes(2))
    expect(usageReport.mock.calls[1]?.[0]).toMatchObject({ modelKeys: ['m-one'] })
  })

  it('switches grouping from the filter bar', async () => {
    setup()
    renderPage()
    fireEvent.click(await screen.findByText('按项目'))
    await waitFor(() => expect(usageReport).toHaveBeenCalledTimes(2))
    expect(usageReport.mock.calls[1]?.[0]).toMatchObject({ groupBy: 'project' })
  })

  it('explains an empty range differently from an empty filter', async () => {
    const empty = report({ series: [], rows: [], totals: { ...report().totals, calls: 0 } })
    setup(empty)
    const { container } = renderPage()
    expect(await screen.findByText('所选时间范围内没有用量')).toBeInTheDocument()
    expect(container.querySelector('.usage-tile__value')?.textContent).toBe('0次')
  })

  it('surfaces a failed report with a retry action', async () => {
    projects.mockResolvedValue({ items: [] })
    models.mockResolvedValue({ items: [] })
    usageReport.mockRejectedValueOnce(new Error('报表加载失败'))
    renderPage()
    expect(await screen.findByText('报表加载失败')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重试' })).toBeInTheDocument()
  })
})