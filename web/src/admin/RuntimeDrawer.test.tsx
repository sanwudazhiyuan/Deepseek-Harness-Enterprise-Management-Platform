import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { RuntimeDrawer } from './RuntimeDrawer'
import type { ProjectRuntime } from './api'

const { project } = vi.hoisted(() => ({
  project: {
    id: 'p1',
    key: 'demo',
    name: 'Demo',
    description: '',
    status: 'active',
    token_quota_monthly: null,
    quota: { token_limit: null, token_used: 0, period_start: '', reset_at: '' },
    groups: [],
    skills: [],
    plugins: [],
    models: [],
  },
}))

vi.mock('./api', () => ({
  adminApi: {
    projectRuntime: vi.fn().mockResolvedValue({ python_requirements: 'anthropic==0.40.0' }),
    replaceProjectRuntime: vi
      .fn()
      .mockResolvedValue({ python_requirements: 'anthropic==0.41.0\nrequests==2.32.3' }),
  },
}))

/** Mirrors the page wiring: `project` becomes null while the drawer closes. */
function Harness() {
  const [open, setOpen] = useState(true)
  return (
    <>
      <button type="button" onClick={() => setOpen(false)}>
        close
      </button>
      <button type="button" onClick={() => setOpen(true)}>
        reopen
      </button>
      <RuntimeDrawer
        project={open ? (project as never) : null}
        onClose={() => setOpen(false)}
      />
    </>
  )
}

function renderDrawer() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <Harness />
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

describe('RuntimeDrawer', () => {
  it('loads the current pinned requirements', async () => {
    renderDrawer()
    const editor = screen.getByLabelText('Python 依赖')
    await waitFor(() => expect(editor).toHaveValue('anthropic==0.40.0'))
    // The editor is the baseline, so saving is a no-op until it changes.
    expect(screen.getByRole('button', { name: /保\s*存/ })).toBeDisabled()
  }, 10000)

  it('saves the edited requirements and confirms', async () => {
    const { adminApi } = await import('./api')
    renderDrawer()
    const editor = screen.getByLabelText('Python 依赖')
    await waitFor(() => expect(editor).toHaveValue('anthropic==0.40.0'))

    fireEvent.change(editor, {
      target: { value: 'anthropic==0.41.0\nrequests==2.32.3' },
    })
    const save = screen.getByRole('button', { name: /保\s*存/ })
    await waitFor(() => expect(save).not.toBeDisabled())
    fireEvent.click(save)

    await waitFor(() =>
      expect(adminApi.replaceProjectRuntime).toHaveBeenCalledWith(
        'p1',
        'anthropic==0.41.0\nrequests==2.32.3',
      ),
    )
    expect(await screen.findByText('运行时依赖已保存', {}, { timeout: 10000 })).toBeInTheDocument()
    // The persisted, normalised text becomes the new baseline.
    await waitFor(() => expect(screen.getByRole('button', { name: /保\s*存/ })).toBeDisabled())
  }, 15000)

  it('renders a validation error from the server inline and keeps the text', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.replaceProjectRuntime).mockRejectedValueOnce(
      new Error("invalid requirement line: 'anthropic>=0.41'"),
    )
    renderDrawer()
    const editor = screen.getByLabelText('Python 依赖')
    await waitFor(() => expect(editor).toHaveValue('anthropic==0.40.0'))

    fireEvent.change(editor, { target: { value: 'anthropic>=0.41' } })
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }))

    const alert = await screen.findByTestId('runtime-error', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent("invalid requirement line: 'anthropic>=0.41'")
    // A failed save must not discard what the user typed.
    expect(screen.getByLabelText('Python 依赖')).toHaveValue('anthropic>=0.41')
  }, 15000)

  it('disables editing and offers a retry when the current value cannot be loaded', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.projectRuntime)
      .mockReset()
      .mockRejectedValueOnce(new Error('network_error'))
      .mockResolvedValue({ python_requirements: 'anthropic==0.40.0' })
    renderDrawer()

    expect(await screen.findByText('network_error', {}, { timeout: 10000 })).toBeInTheDocument()
    expect(screen.getByLabelText('Python 依赖')).toBeDisabled()
    // Without a loaded baseline an empty editor equals an empty baseline, so
    // "changed" alone must not enable a save that would overwrite unseen pins.
    expect(screen.getByRole('button', { name: /保\s*存/ })).toBeDisabled()

    fireEvent.click(screen.getByRole('button', { name: /重\s*试/ }))
    await waitFor(() =>
      expect(screen.getByLabelText('Python 依赖')).toHaveValue('anthropic==0.40.0'),
    )
    expect(screen.getByLabelText('Python 依赖')).not.toBeDisabled()
  }, 15000)

  it('re-seeds the editor with the saved value after closing and reopening', async () => {
    const { adminApi } = await import('./api')
    // The server now reports the saved pins, so a refetch after the save (and
    // again on reopen) must return the new value.
    vi.mocked(adminApi.projectRuntime)
      .mockReset()
      .mockResolvedValueOnce({ python_requirements: 'anthropic==0.40.0' })
      .mockResolvedValue({ python_requirements: 'anthropic==0.41.0' })
    vi.mocked(adminApi.replaceProjectRuntime).mockResolvedValueOnce({
      python_requirements: 'anthropic==0.41.0',
    })
    renderDrawer()
    const editor = screen.getByLabelText('Python 依赖')
    await waitFor(() => expect(editor).toHaveValue('anthropic==0.40.0'))

    fireEvent.change(editor, { target: { value: 'anthropic==0.41.0' } })
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }))
    await waitFor(() => expect(adminApi.replaceProjectRuntime).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByRole('button', { name: /保\s*存/ })).toBeDisabled())

    fireEvent.click(screen.getByText('close'))
    fireEvent.click(screen.getByText('reopen'))

    // Regression: without refreshing the query cache a reopen would reseed from
    // the pre-edit snapshot (0.40.0) and show the change as lost.
    await waitFor(() =>
      expect(screen.getByLabelText('Python 依赖')).toHaveValue('anthropic==0.41.0'),
    )
    expect(screen.getByRole('button', { name: /保\s*存/ })).toBeDisabled()
  }, 20000)

  it('finishes a save that resolves after the drawer was closed', async () => {
    const { adminApi } = await import('./api')
    let resolvePut!: (value: { python_requirements: string }) => void
    const pending = new Promise<{ python_requirements: string }>((resolve) => {
      resolvePut = resolve
    })
    vi.mocked(adminApi.projectRuntime)
      .mockReset()
      .mockResolvedValueOnce({ python_requirements: 'anthropic==0.40.0' })
      .mockResolvedValue({ python_requirements: 'anthropic==0.41.0' })
    vi.mocked(adminApi.replaceProjectRuntime).mockReset().mockReturnValueOnce(pending)
    renderDrawer()
    const editor = screen.getByLabelText('Python 依赖')
    await waitFor(() => expect(editor).toHaveValue('anthropic==0.40.0'))

    fireEvent.change(editor, { target: { value: 'anthropic==0.41.0' } })
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }))
    await waitFor(() =>
      expect(adminApi.replaceProjectRuntime).toHaveBeenCalledWith('p1', 'anthropic==0.41.0'),
    )

    // Close while the PUT is in flight: onSuccess must rely on the mutation
    // variables, never on the (now null) `project` prop.
    fireEvent.click(screen.getByText('close'))
    await act(async () => {
      resolvePut({ python_requirements: 'anthropic==0.41.0' })
      await pending
    })

    fireEvent.click(screen.getByText('reopen'))
    await waitFor(() =>
      expect(screen.getByLabelText('Python 依赖')).toHaveValue('anthropic==0.41.0'),
    )
    expect(screen.getByRole('button', { name: /保\s*存/ })).toBeDisabled()
  }, 20000)

  it('shows the skill breakdown, effective set and coverage hint', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.projectRuntime).mockReset().mockResolvedValue({
      python_requirements: 'anthropic==0.40.0',
      skills: [
        {
          name: 'pdf',
          deps_state: 'ready' as const,
          requirements: 'pypdf==5.1.0',
          contributes: true,
        },
        { name: 'ocr', deps_state: 'pending' as const, requirements: '', contributes: false },
      ],
      effective_requirements: 'anthropic==0.40.0\npypdf==5.1.0',
      coverage_warnings: ['no compatible wheel staged for pypdf==5.1.0'],
    })
    renderDrawer()
    await waitFor(() =>
      expect(screen.getByLabelText('Python 依赖')).toHaveValue('anthropic==0.40.0'),
    )

    expect(screen.getByText('pdf')).toBeInTheDocument()
    expect(screen.getByText('pypdf==5.1.0')).toBeInTheDocument()
    expect(screen.getByText('依赖解析中，完成后带入锁定版本')).toBeInTheDocument()
    const effective = screen.getByTestId('runtime-effective')
    expect(effective).toHaveTextContent('anthropic==0.40.0')
    expect(effective).toHaveTextContent('pypdf==5.1.0')
    expect(screen.getByTestId('runtime-coverage')).toHaveTextContent(
      'no compatible wheel staged for pypdf==5.1.0',
    )
  }, 15000)

  it('keeps the breakdown visible after a save until the refetch lands', async () => {
    const { adminApi } = await import('./api')
    const view = (manual: string): ProjectRuntime => ({
      python_requirements: manual,
      skills: [
        { name: 'pdf', deps_state: 'ready', requirements: 'pypdf==5.1.0', contributes: true },
      ],
      effective_requirements: `${manual}\npypdf==5.1.0`,
      coverage_warnings: [],
    })
    vi.mocked(adminApi.projectRuntime)
      .mockReset()
      .mockResolvedValueOnce(view('anthropic==0.40.0'))
      .mockResolvedValue(view('anthropic==0.41.0'))
    // The PUT response carries only the manual text (contract unchanged).
    vi.mocked(adminApi.replaceProjectRuntime)
      .mockReset()
      .mockResolvedValue({ python_requirements: 'anthropic==0.41.0' })
    renderDrawer()
    const editor = screen.getByLabelText('Python 依赖')
    await waitFor(() => expect(editor).toHaveValue('anthropic==0.40.0'))

    fireEvent.change(editor, { target: { value: 'anthropic==0.41.0' } })
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }))
    expect(await screen.findByText('运行时依赖已保存', {}, { timeout: 10000 })).toBeInTheDocument()

    // Regression: replacing the cache with the PUT result alone would drop
    // the breakdown/effective/coverage sections until the refetch lands.
    expect(screen.getByText('pdf')).toBeInTheDocument()
    expect(screen.getByTestId('runtime-effective')).toHaveTextContent('pypdf==5.1.0')
    expect(screen.getByTestId('runtime-coverage-ok')).toBeInTheDocument()
  }, 15000)

  it('surfaces a pin conflict in the same detail the gates report', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.projectRuntime).mockReset().mockResolvedValue({
      python_requirements: 'six==1.16.0',
      skills: [
        {
          name: 'pdf',
          deps_state: 'ready' as const,
          requirements: 'six==1.17.0',
          contributes: true,
        },
      ],
      effective_requirements: 'six==1.16.0\nsix==1.17.0',
      coverage_warnings: [],
      conflicts: 'conflicting python requirements: six (project==1.16.0, skill:pdf==1.17.0)',
    })
    renderDrawer()
    const alert = await screen.findByTestId('runtime-conflicts', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent('project==1.16.0')
    expect(alert).toHaveTextContent('skill:pdf==1.17.0')
  }, 15000)

  it('keeps a retried skill last-good pins visible while flagging no contribution', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.projectRuntime).mockReset().mockResolvedValue({
      python_requirements: '',
      // Retried back to pending: the stored pins survive but contribute nothing.
      skills: [
        {
          name: 'pdf',
          deps_state: 'pending' as const,
          requirements: 'pypdf==5.1.0',
          contributes: false,
        },
      ],
      effective_requirements: '',
      coverage_warnings: [],
      conflicts: null,
    })
    renderDrawer()
    await waitFor(() => expect(screen.getByText('pdf')).toBeInTheDocument())
    expect(screen.getByText('pypdf==5.1.0')).toBeInTheDocument()
    expect(screen.getByText('依赖解析中，完成后带入锁定版本')).toBeInTheDocument()
    expect(screen.queryByTestId('runtime-conflicts')).not.toBeInTheDocument()
  }, 15000)
})
