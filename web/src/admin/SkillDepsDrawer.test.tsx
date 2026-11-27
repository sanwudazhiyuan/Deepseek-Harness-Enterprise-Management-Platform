import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api/client'
import { SkillDepsDrawer } from './SkillDepsDrawer'
import type { CatalogSkill, SkillDepsProgress } from './api'

const { skill, pending, ready, errored, none } = vi.hoisted(() => ({
  skill: {
    id: 's1',
    name: 'zipskill',
    description: 'From a zip',
    version: '1.0.0',
    status: 'active',
    requirements: 'six==1.17.0',
    deps_state: 'pending' as const,
  },
  pending: {
    state: 'pending' as const,
    stage: 'download',
    percent: 70,
    log: [
      '2026-11-25T00:00:00+00:00 [resolve] attempt 1: validating requirements (online)',
      '2026-11-25T00:00:01+00:00 [download] fetching wheels from the index',
    ],
    error: null,
    wheel_count: null,
    requirements: '',
  },
  ready: {
    state: 'ready' as const,
    stage: 'ready',
    percent: 100,
    log: [
      '2026-11-25T00:00:00+00:00 [resolve] attempt 1: validating requirements (online)',
      '2026-11-25T00:00:02+00:00 [ready] stored 1 direct pins; fetched 1 wheels (full closure)',
    ],
    error: null,
    wheel_count: 1,
    requirements: 'six==1.17.0',
  },
  errored: {
    state: 'error' as const,
    stage: 'error',
    percent: 100,
    log: [
      '2026-11-25T00:00:00+00:00 [resolve] attempt 1: validating requirements (offline)',
      '2026-11-25T00:00:01+00:00 [download] checking staged wheels',
      '2026-11-25T00:00:02+00:00 [error] error: no compatible wheel for sdist-only',
    ],
    error: 'no compatible wheel for sdist-only',
    wheel_count: null,
    requirements: '',
  },
  none: {
    state: 'none' as const,
    stage: '',
    percent: 100,
    log: [],
    error: null,
    wheel_count: null,
    requirements: '',
  },
}))

vi.mock('./api', () => ({
  adminApi: {
    skillDeps: vi.fn(),
    retrySkillDeps: vi.fn().mockResolvedValue({ state: 'pending' }),
    skills: vi.fn().mockResolvedValue({ items: [] }),
  },
}))

/** Mirrors the page wiring: `skill` becomes null while the drawer closes. */
function Harness({
  row,
  preview,
  warnings,
}: {
  row: CatalogSkill
  preview?: string
  warnings?: string[]
}) {
  const [open, setOpen] = useState(true)
  return (
    <>
      <button type="button" onClick={() => setOpen(false)}>
        close
      </button>
      <button type="button" onClick={() => setOpen(true)}>
        reopen
      </button>
      <SkillDepsDrawer
        skill={open ? row : null}
        preview={preview}
        warnings={warnings}
        onClose={() => setOpen(false)}
      />
    </>
  )
}

function renderDrawer(
  row: CatalogSkill = skill as CatalogSkill,
  extra: { preview?: string; warnings?: string[] } = {},
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <Harness row={row} {...extra} />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
})

afterEach(() => {
  cleanup()
})

describe('SkillDepsDrawer', () => {
  it('renders Steps, Progress and the log while pending', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue(pending)
    renderDrawer()

    const log = await screen.findByTestId('deps-log', {}, { timeout: 10000 })
    expect(log).toHaveTextContent('fetching wheels from the index')
    expect(screen.getByText('解析')).toBeInTheDocument()
    expect(screen.getByText('锁定版本')).toBeInTheDocument()
    expect(screen.getByText('下载 wheel')).toBeInTheDocument()
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '70')
    // resolve finished, 锁定版本 finished at the boundary, download running.
    expect(document.querySelectorAll('.ant-steps-item-finish')).toHaveLength(2)
    expect(document.querySelectorAll('.ant-steps-item-process')).toHaveLength(1)
  }, 15000)

  it('shows the upload preview and offline warnings', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue(pending)
    renderDrawer(skill as CatalogSkill, {
      preview: 'six>=1.16',
      warnings: ['no compatible wheel staged for six==1.17.0'],
    })

    expect(await screen.findByTestId('deps-preview', {}, { timeout: 10000 })).toHaveTextContent(
      'six>=1.16',
    )
    expect(screen.getByTestId('upload-warnings')).toHaveTextContent(
      'no compatible wheel staged for six==1.17.0',
    )
  }, 15000)

  it('polls while pending and stops once the state is terminal', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps)
      .mockReset()
      .mockResolvedValueOnce(pending)
      .mockResolvedValue(ready)
    renderDrawer()

    // The first poll flips the row to ready (1.5 s interval).
    await waitFor(() => expect(adminApi.skillDeps).toHaveBeenCalledTimes(2), { timeout: 6000 })
    expect(await screen.findByTestId('deps-pins', {}, { timeout: 10000 })).toHaveTextContent(
      'six==1.17.0',
    )
    expect(screen.getByTestId('deps-wheel-count')).toHaveTextContent('1')

    // Terminal state: no further polls, even across several intervals.
    const calls = vi.mocked(adminApi.skillDeps).mock.calls.length
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 3500))
    })
    expect(vi.mocked(adminApi.skillDeps).mock.calls.length).toBe(calls)
  }, 15000)

  it('shows the error reason and retries back into polling', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps)
      .mockReset()
      .mockResolvedValueOnce(errored)
      .mockResolvedValue(ready)
    vi.mocked(adminApi.retrySkillDeps).mockReset().mockResolvedValue({ state: 'pending' })
    renderDrawer()

    const alert = await screen.findByTestId('deps-error', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent('no compatible wheel for sdist-only')
    // The failure happened during download: that step is the failed one.
    expect(document.querySelectorAll('.ant-steps-item-error')).toHaveLength(1)

    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }))
    await waitFor(() => expect(adminApi.retrySkillDeps).toHaveBeenCalledWith('s1'))
    // Optimistic pending resumes polling; the next poll reaches ready.
    await waitFor(() => expect(adminApi.skillDeps).toHaveBeenCalledTimes(2), { timeout: 6000 })
    expect(await screen.findByTestId('deps-pins', {}, { timeout: 10000 })).toHaveTextContent(
      'six==1.17.0',
    )
  }, 15000)

  it('absorbs a deps_pending 409 as pending without an error', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps)
      .mockReset()
      .mockResolvedValueOnce(errored)
      .mockResolvedValue(pending)
    vi.mocked(adminApi.retrySkillDeps)
      .mockReset()
      .mockRejectedValue(new ApiError(409, 'deps_pending', 'deps_pending'))
    renderDrawer()

    await screen.findByTestId('deps-error', {}, { timeout: 10000 })
    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }))
    await waitFor(() => expect(adminApi.retrySkillDeps).toHaveBeenCalled())

    // Another attempt is already in flight: the drawer adopts pending.
    expect(await screen.findByText('解析完成后显示锁定的版本。', {}, { timeout: 10000 })).toBeInTheDocument()
    expect(screen.queryByTestId('deps-retry-error')).not.toBeInTheDocument()
    expect(screen.queryByTestId('deps-error')).not.toBeInTheDocument()
  }, 15000)

  it('surfaces a retry failure inline while the drawer is open', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue(errored)
    vi.mocked(adminApi.retrySkillDeps).mockReset().mockRejectedValue(new Error('network_error'))
    renderDrawer()

    await screen.findByTestId('deps-error', {}, { timeout: 10000 })
    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }))
    const alert = await screen.findByTestId('deps-retry-error', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent('network_error')
  }, 15000)

  it('shows a muted state for skills without dependencies', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue(none)
    renderDrawer({ ...(skill as CatalogSkill), deps_state: 'none', requirements: '' })

    expect(await screen.findByTestId('deps-none', {}, { timeout: 10000 })).toHaveTextContent(
      '该技能没有 Python 依赖',
    )
    expect(screen.queryByTestId('deps-log')).not.toBeInTheDocument()
  }, 15000)

  it('finishes a retry that resolves after the drawer was closed', async () => {
    const { adminApi } = await import('./api')
    let resolveRetry!: (value: { state: string }) => void
    const inFlight = new Promise<{ state: string }>((resolve) => {
      resolveRetry = resolve
    })
    vi.mocked(adminApi.skillDeps)
      .mockReset()
      .mockResolvedValueOnce(errored)
      .mockResolvedValue(ready)
    vi.mocked(adminApi.retrySkillDeps).mockReset().mockReturnValueOnce(inFlight)
    renderDrawer()

    await screen.findByTestId('deps-error', {}, { timeout: 10000 })
    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }))
    await waitFor(() => expect(adminApi.retrySkillDeps).toHaveBeenCalledWith('s1'))

    // Close while the POST is in flight: onSuccess must rely on the mutation
    // variables, never on the (now null) `skill` prop.
    fireEvent.click(screen.getByText('close'))
    await act(async () => {
      resolveRetry({ state: 'pending' })
      await inFlight
    })

    fireEvent.click(screen.getByText('reopen'))
    expect(await screen.findByTestId('deps-pins', {}, { timeout: 10000 })).toHaveTextContent(
      'six==1.17.0',
    )
    expect(screen.queryByTestId('deps-retry-error')).not.toBeInTheDocument()
  }, 20000)

  it('shows ready pins from the deps payload even when the catalog row lags', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue(ready)
    // Right after upload the catalog row still carries empty requirements;
    // the deps payload (same row read as the state) must win.
    renderDrawer({ ...(skill as CatalogSkill), requirements: '' })

    expect(await screen.findByTestId('deps-pins', {}, { timeout: 10000 })).toHaveTextContent(
      'six==1.17.0',
    )
  }, 15000)

  it('renders at most 200 log lines and auto-scrolls to the tail', async () => {
    const { adminApi } = await import('./api')
    const line = (n: number) =>
      `2026-11-25T00:00:00+00:00 [download] line-${String(n).padStart(3, '0')}`
    const longLog = { ...pending, log: Array.from({ length: 250 }, (_, i) => line(i + 1)) }
    vi.mocked(adminApi.skillDeps)
      .mockReset()
      .mockResolvedValueOnce({ ...pending, log: [line(1)] })
      .mockResolvedValue(longLog)
    renderDrawer()

    const log = await screen.findByTestId('deps-log', {}, { timeout: 10000 })
    // jsdom has no layout; give the pre a scrollable height so the auto-scroll
    // effect has something to set.
    Object.defineProperty(log, 'scrollHeight', { configurable: true, value: 500 })
    // The next poll delivers the 250-line tail window.
    await waitFor(() => expect(log).toHaveTextContent('line-250'), { timeout: 6000 })
    const rendered = (log.textContent ?? '').split('\n')
    expect(rendered).toHaveLength(200)
    expect(rendered[0]).toContain('line-051')
    expect(log).not.toHaveTextContent('line-050')
    expect(log.scrollTop).toBe(500)
  }, 15000)
})
