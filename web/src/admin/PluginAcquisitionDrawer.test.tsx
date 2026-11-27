import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PluginAcquisitionDrawer } from './PluginAcquisitionDrawer'
import type { CatalogPlugin, PluginAcquisition } from './api'

const { plugin, pending, ready, errored } = vi.hoisted(() => {
  const plugin = {
    id: 'p1',
    package_name: '@scope/demo-plugin',
    display_name: 'Demo Plugin',
    version: '1.0.0',
    description: '',
    status: 'active' as const,
    source_type: 'registry' as const,
    registry_url: null,
    storage_path: null,
    bundle_entry: null,
    checksum: null,
    acquisition_state: 'pending' as const,
    acquisition_stage: 'extract',
    error_detail: '',
    pending_version: null,
    row_ids: [],
  }
  return {
    plugin,
    pending: {
      id: 'p1',
      source_type: 'registry' as const,
      version: '1.0.0',
      pending_version: null,
      state: 'pending' as const,
      stage: 'extract',
      percent: 40,
      log: [
        '2026-11-25T00:00:00+00:00 [fetch] attempt 1: downloading @scope/demo-plugin@1.0.0',
        '2026-11-25T00:00:05+00:00 [extract] extracting the tarball',
      ],
      error: null,
      attempts: 1,
      started_at: '2026-11-25T00:00:00+00:00',
      elapsed_seconds: 7,
    },
    ready: {
      id: 'p1',
      source_type: 'registry' as const,
      version: '1.0.0',
      pending_version: null,
      state: 'ready' as const,
      stage: 'ready',
      percent: 100,
      log: [
        '2026-11-25T00:00:00+00:00 [fetch] attempt 1: downloading @scope/demo-plugin@1.0.0',
        '2026-11-25T00:00:09+00:00 [ready] bundle validated; row_ids discovered',
      ],
      error: null,
      attempts: 1,
      started_at: null,
      elapsed_seconds: null,
    },
    errored: {
      id: 'p1',
      source_type: 'registry' as const,
      version: '1.0.0',
      pending_version: null,
      state: 'error' as const,
      stage: 'error',
      percent: 100,
      log: [
        '2026-11-25T00:00:00+00:00 [fetch] attempt 1: downloading @scope/demo-plugin@1.0.0',
        '2026-11-25T00:00:05+00:00 [extract] extracting the tarball',
        '2026-11-25T00:00:06+00:00 [error] tarball is missing the package/ prefix',
      ],
      error: 'tarball is missing the package/ prefix',
      attempts: 1,
      started_at: null,
      elapsed_seconds: null,
    },
  }
})

vi.mock('./api', () => ({
  adminApi: {
    pluginAcquisition: vi.fn(),
    retryPlugin: vi.fn().mockResolvedValue({}),
    plugins: vi.fn().mockResolvedValue({ items: [] }),
  },
}))

/** Mirrors the page wiring: `plugin` becomes null while the drawer closes. */
function Harness({ row }: { row: CatalogPlugin }) {
  const [open, setOpen] = useState(true)
  return (
    <>
      <button type="button" onClick={() => setOpen(false)}>
        close
      </button>
      <PluginAcquisitionDrawer plugin={open ? row : null} onClose={() => setOpen(false)} />
    </>
  )
}

function renderDrawer(row: CatalogPlugin = plugin as CatalogPlugin) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <Harness row={row} />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('PluginAcquisitionDrawer', () => {
  it('renders the four stages, progress, log and the server-side elapsed time', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.pluginAcquisition).mockReset().mockResolvedValue(pending as PluginAcquisition)
    renderDrawer()

    const log = await screen.findByTestId('acquisition-log', {}, { timeout: 10000 })
    expect(log).toHaveTextContent('extracting the tarball')
    expect(screen.getByText('下载')).toBeInTheDocument()
    expect(screen.getByText('解包校验')).toBeInTheDocument()
    expect(screen.getByText('探测兼容')).toBeInTheDocument()
    expect(screen.getByText('就绪')).toBeInTheDocument()
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '40')
    // fetch finished; 解包校验 is the running step.
    expect(document.querySelectorAll('.ant-steps-item-finish')).toHaveLength(1)
    expect(document.querySelectorAll('.ant-steps-item-process')).toHaveLength(1)
    // Elapsed comes from the response, not a client timer.
    expect(screen.getByTestId('acquisition-elapsed')).toHaveTextContent('本次尝试耗时 7 秒')
  }, 15000)

  it('renders a staged upgrade as serving -> staged', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.pluginAcquisition)
      .mockReset()
      .mockResolvedValue({ ...pending, pending_version: '2.0.0', stage: 'discover' } as PluginAcquisition)
    renderDrawer()

    expect(
      await screen.findByText(/1\.0\.0 → 2\.0\.0/, {}, { timeout: 10000 }),
    ).toBeInTheDocument()
    expect(await screen.findByTestId('acquisition-upgrade-note', {}, { timeout: 10000 })).toHaveTextContent(
      '正在获取 2.0.0，当前 1.0.0 继续提供服务',
    )
  }, 15000)

  it('polls while pending and stops once the state is terminal', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.pluginAcquisition)
      .mockReset()
      .mockResolvedValueOnce(pending as PluginAcquisition)
      .mockResolvedValue(ready as PluginAcquisition)
    renderDrawer()

    // The first poll flips the row to ready (1.5 s interval).
    await waitFor(() => expect(adminApi.pluginAcquisition).toHaveBeenCalledTimes(2), {
      timeout: 6000,
    })
    expect(await screen.findByTestId('acquisition-log', {}, { timeout: 10000 })).toHaveTextContent(
      'row_ids discovered',
    )
    expect(document.querySelectorAll('.ant-steps-item-finish')).toHaveLength(4)

    // Terminal state: no further polls, even across several intervals.
    const calls = vi.mocked(adminApi.pluginAcquisition).mock.calls.length
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 3500))
    })
    expect(vi.mocked(adminApi.pluginAcquisition).mock.calls.length).toBe(calls)
  }, 25000)

  it('shows the error reason, marks the failed stage and retries back into polling', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.pluginAcquisition)
      .mockReset()
      .mockResolvedValueOnce(errored as PluginAcquisition)
      .mockResolvedValue(ready as PluginAcquisition)
    const retried = {
      ...(pending as PluginAcquisition),
      stage: 'fetch' as const,
      attempts: 2,
      log: [
        '2026-11-25T00:00:10+00:00 [fetch] retry requested by admin',
      ],
    }
    vi.mocked(adminApi.retryPlugin).mockReset().mockResolvedValue(retried)
    renderDrawer()

    const alert = await screen.findByTestId('acquisition-error', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent('tarball is missing the package/ prefix')
    // The failure happened while extracting: fetch finished, extract failed.
    expect(document.querySelectorAll('.ant-steps-item-error')).toHaveLength(1)
    expect(document.querySelectorAll('.ant-steps-item-finish')).toHaveLength(1)

    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }))
    await waitFor(() => expect(adminApi.retryPlugin).toHaveBeenCalledWith('p1'))
    // The drawer seeds the 202 view, so the new attempt's log appears before
    // the next poll instead of the stale error view.
    await waitFor(() =>
      expect(screen.getByTestId('acquisition-log')).toHaveTextContent(
        'retry requested by admin',
      ),
    )
    // Seeded pending resumes polling; the next poll reaches ready.
    await waitFor(() => expect(adminApi.pluginAcquisition).toHaveBeenCalledTimes(2), {
      timeout: 6000,
    })
    expect(await screen.findByTestId('acquisition-log', {}, { timeout: 10000 })).toHaveTextContent(
      'row_ids discovered',
    )
    expect(screen.queryByTestId('acquisition-error')).not.toBeInTheDocument()
  }, 15000)

  it('treats pending + stage=error as 准备中 (first step running, not failed)', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.pluginAcquisition)
      .mockReset()
      .mockResolvedValue({ ...(pending as PluginAcquisition), state: 'pending', stage: 'error', percent: 0 })
    renderDrawer()

    await screen.findByTestId('acquisition-log', {}, { timeout: 10000 })
    // No error step: the row is pending between a retry's 202 and the task's
    // first stage transition.
    expect(document.querySelectorAll('.ant-steps-item-error')).toHaveLength(0)
    expect(document.querySelectorAll('.ant-steps-item-process')).toHaveLength(1)
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '0')
  }, 15000)

  it('surfaces a retry failure inline', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.pluginAcquisition).mockReset().mockResolvedValue(errored as PluginAcquisition)
    vi.mocked(adminApi.retryPlugin).mockReset().mockRejectedValue(new Error('network_error'))
    renderDrawer()

    await screen.findByTestId('acquisition-error', {}, { timeout: 10000 })
    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }))
    const alert = await screen.findByTestId('acquisition-retry-error', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent('network_error')
  }, 15000)
})