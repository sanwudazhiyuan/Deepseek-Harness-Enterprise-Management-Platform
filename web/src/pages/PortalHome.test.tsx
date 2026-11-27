import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PortalHome } from './PortalHome'

afterEach(cleanup)

const { openMock, waitMock, edgeMock } = vi.hoisted(() => ({
  openMock: vi.fn(),
  waitMock: vi.fn(),
  edgeMock: vi.fn().mockResolvedValue(undefined),
}))

const project = {
  id: 'p1',
  key: 'demo',
  name: 'Demo',
  description: '',
  group: { id: 'g1', weight: 1 },
  quota: { period_start: '2026-11-01', token_limit: null, token_used: 0, reset_at: '2026-12-01' },
}

vi.mock('../api/hooks', () => ({
  usePortalProjects: () => ({ data: { items: [project] }, isLoading: false, isError: false }),
  useOpenProject: () => ({ mutateAsync: openMock }),
  useLogout: () => ({ mutate: vi.fn() }),
  waitForInstance: waitMock,
  waitForEdge: edgeMock,
}))

vi.mock('../auth/AuthProvider', () => ({
  useAuth: () => ({
    user: {
      id: 'u1',
      username: 'alice',
      display_name: 'Alice',
      role: 'user',
      must_change_password: false,
    },
    loading: false,
  }),
}))

function renderPage() {
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <MemoryRouter>
        <PortalHome />
      </MemoryRouter>
    </ConfigProvider>,
  )
}

describe('PortalHome', () => {
  it('navigates straight to the url of an already running instance', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', { assign })
    openMock.mockResolvedValue({
      public_id: 'pid',
      state: 'running',
      status_url: null,
      url: '/dsh/pid/',
    })
    renderPage()
    fireEvent.click(screen.getByRole('button', { name: /进入项目/ }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/dsh/pid/'))
    expect(waitMock).not.toHaveBeenCalled()
    // The edge probe runs before navigation so a not-yet-applied route
    // cannot bounce the browser back through the SPA fallback.
    expect(edgeMock).toHaveBeenCalledWith('/dsh/pid/')
    vi.unstubAllGlobals()
  }, 15000)

  it('polls the status url for a fresh provisioning answer', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', { assign })
    openMock.mockResolvedValue({
      public_id: 'pid',
      state: 'provisioning',
      status_url: '/api/portal/instances/pid/status',
    })
    waitMock.mockResolvedValue('pid')
    renderPage()
    fireEvent.click(screen.getByRole('button', { name: /进入项目/ }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/dsh/pid/'))
    expect(waitMock).toHaveBeenCalledWith('/api/portal/instances/pid/status')
    vi.unstubAllGlobals()
  }, 15000)
})