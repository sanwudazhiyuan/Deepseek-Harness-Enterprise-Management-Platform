import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api/client'
import { ProjectsPage } from './ProjectsPage'
import type { CatalogPlugin } from './api'

const { project } = vi.hoisted(() => ({
  project: {
    id: 'p1',
    key: 'demo',
    name: 'Demo',
    description: '',
    status: 'active' as const,
    token_quota_monthly: 1000,
    quota: {
      token_limit: 1000,
      token_used: 0,
      period_start: '2026-11-01',
      reset_at: '2026-12-01',
    },
    groups: [{ group_id: 'g1', weight: 2 }],
    skills: [],
    plugins: [],
    models: [{ model_route_id: 'm1', enabled: true }],
  },
}))

vi.mock('./api', () => ({
  adminApi: {
    projects: vi.fn().mockResolvedValue({ items: [project] }),
    createProject: vi.fn().mockResolvedValue(project),
    patchProject: vi.fn().mockResolvedValue(project),
    patchQuota: vi.fn().mockResolvedValue(project),
    archiveProject: vi.fn().mockResolvedValue(undefined),
    groups: vi.fn().mockResolvedValue({ items: [{ id: 'g1', name: 'Team', member_ids: [] }] }),
    skills: vi.fn().mockResolvedValue({
      items: [
        {
          id: 's1',
          name: 'pdf',
          description: '',
          version: '1.0.0',
          status: 'active' as const,
          requirements: '',
          deps_state: 'ready',
        },
        {
          id: 's2',
          name: 'ocr',
          description: '',
          version: '0.9.0',
          status: 'active' as const,
          requirements: '',
          deps_state: 'pending',
        },
      ],
    }),
    plugins: vi.fn().mockResolvedValue({ items: [] }),
    models: vi.fn().mockResolvedValue({
      items: [{ id: 'm1', key: 'deepseek', display_name: 'DeepSeek' }],
    }),
    replaceGroups: vi.fn().mockResolvedValue(project),
    replaceSkills: vi.fn().mockResolvedValue(project),
    replacePlugins: vi.fn().mockResolvedValue(project),
    replaceModels: vi.fn().mockResolvedValue(project),
    replaceGrants: vi.fn().mockResolvedValue(project),
    projectApiKeys: vi.fn().mockResolvedValue({ items: [] }),
    createProjectApiKey: vi.fn().mockResolvedValue({ key: 'pkp_x', item: {} }),
    revokeProjectApiKey: vi.fn().mockResolvedValue({ item: {} }),
    projectRuntime: vi.fn().mockResolvedValue({ python_requirements: '' }),
    replaceProjectRuntime: vi.fn().mockResolvedValue({ python_requirements: '' }),
  },
}))

/** Minimal plugin row for the grants gate (acquisition fields are what matter). */
function pluginItem(overrides: Partial<CatalogPlugin> = {}): CatalogPlugin {
  return {
    id: 'p1',
    package_name: '@scope/demo-plugin',
    display_name: 'Demo Plugin',
    version: '1.0.0',
    description: '',
    status: 'active',
    source_type: 'registry',
    registry_url: null,
    storage_path: null,
    bundle_entry: null,
    checksum: null,
    acquisition_state: 'ready',
    acquisition_stage: 'ready',
    error_detail: '',
    pending_version: null,
    row_ids: [],
    ...overrides,
  }
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <ProjectsPage />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('ProjectsPage', () => {
  it('offers edit, grants, quota and archive actions per row', async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: /编\s*辑/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /授\s*权/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /配\s*额/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /归\s*档/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /外部接入/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /运行时/ })).toBeInTheDocument()
    // Same budget as the rest of the file: this is the first test, so it pays
    // the cold antd/transform cost and can exceed the 5 s default under load.
  }, 15000)

  it('saves every grant list in exactly one atomic request', async () => {
    const { adminApi } = await import('./api')
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /授\s*权/ }))
    const save = await screen.findByRole('button', { name: /保\s*存\s*授\s*权/ }, { timeout: 10000 })
    fireEvent.click(save)
    await waitFor(() => expect(adminApi.replaceGrants).toHaveBeenCalledTimes(1))
    expect(adminApi.replaceGrants).toHaveBeenCalledWith('p1', {
      groups: [{ group_id: 'g1', weight: 2 }],
      skills: [],
      plugins: [],
      models: [{ model_route_id: 'm1', enabled: true }],
    })
    // The per-list PUTs must not be issued: four sequential writes are exactly
    // the partial-save bug the atomic endpoint removes.
    expect(adminApi.replaceGroups).not.toHaveBeenCalled()
    expect(adminApi.replaceSkills).not.toHaveBeenCalled()
    expect(adminApi.replacePlugins).not.toHaveBeenCalled()
    expect(adminApi.replaceModels).not.toHaveBeenCalled()
  }, 15000)

  it('surfaces a requirements_conflict 409 inline and writes nothing else', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.replaceGrants)
      .mockReset()
      .mockRejectedValue(
        new ApiError(
          409,
          'requirements_conflict',
          'conflicting python requirements: six (project==1.16.0, skill:pdf==1.17.0)',
        ),
      )
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /授\s*权/ }))
    const pdf = await screen.findByRole('checkbox', { name: /pdf \(1\.0\.0\)/ }, { timeout: 10000 })
    fireEvent.click(pdf)
    fireEvent.click(screen.getByRole('button', { name: /保\s*存\s*授\s*权/ }))

    const alert = await screen.findByTestId('grants-error', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent('six (project==1.16.0, skill:pdf==1.17.0)')
    // A rejected atomic save performs no partial write: only the one request
    // was attempted, and no per-list PUT was issued as a fallback.
    expect(adminApi.replaceGrants).toHaveBeenCalledTimes(1)
    expect(adminApi.replaceGroups).not.toHaveBeenCalled()
    expect(adminApi.replaceSkills).not.toHaveBeenCalled()
    expect(adminApi.replacePlugins).not.toHaveBeenCalled()
    expect(adminApi.replaceModels).not.toHaveBeenCalled()
    // The drawer stays open so the admin can resolve the conflict.
    expect(screen.getByRole('button', { name: /保\s*存\s*授\s*权/ })).toBeInTheDocument()
  }, 30000)

  it('surfaces a skill_deps_not_ready 409 inline', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.replaceGrants)
      .mockReset()
      .mockRejectedValue(
        new ApiError(409, 'skill_deps_not_ready', 'skill pdf dependencies are not ready'),
      )
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /授\s*权/ }))
    const pdf = await screen.findByRole('checkbox', { name: /pdf \(1\.0\.0\)/ }, { timeout: 10000 })
    fireEvent.click(pdf)
    fireEvent.click(screen.getByRole('button', { name: /保\s*存\s*授\s*权/ }))

    const alert = await screen.findByTestId('grants-error', {}, { timeout: 10000 })
    expect(alert).toHaveTextContent('skill pdf dependencies are not ready')
  }, 15000)

  it('disables not-ready skills with a tooltip instead of a dead click', async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /授\s*权/ }))
    const ocr = await screen.findByRole('checkbox', { name: /ocr \(0\.9\.0\)/ }, { timeout: 10000 })
    expect(ocr).toBeDisabled()
    expect(screen.getByRole('checkbox', { name: /pdf \(1\.0\.0\)/ })).not.toBeDisabled()

    fireEvent.mouseEnter(screen.getByText('ocr (0.9.0)'))
    expect(
      await screen.findByText('依赖未就绪，无法启用；待依赖就绪后再授权', {}, { timeout: 5000 }),
    ).toBeInTheDocument()
  }, 15000)

  it('keeps an already-enabled pending skill toggleable (disable is always allowed)', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.projects)
      .mockReset()
      .mockResolvedValue({ items: [{ ...project, skills: [{ skill_id: 's2', enabled: true }] }] })
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /授\s*权/ }))
    const ocr = await screen.findByRole('checkbox', { name: /ocr \(0\.9\.0\)/ }, { timeout: 10000 })
    expect(ocr).toBeChecked()
    expect(ocr).not.toBeDisabled()
  }, 15000)

  // Renamed from "after a partially applied save": the save is atomic now, so a
// partial write cannot happen. The guarantee exercised here is that a rejected
// save commits nothing and reopening re-seeds from the unchanged server row.
  it('re-seeds the grants form from the unchanged row after a rejected save', async () => {
    const { adminApi } = await import('./api')
    // The atomic save is rejected, so nothing committed: the server row still
    // has pdf disabled.
    vi.mocked(adminApi.replaceGrants)
      .mockReset()
      .mockRejectedValue(
        new ApiError(409, 'requirements_conflict', 'conflicting python requirements: six'),
      )
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: '授权' }))
    const pdf = await screen.findByRole('checkbox', { name: /pdf \(1\.0\.0\)/ }, { timeout: 10000 })
    fireEvent.click(pdf)
    fireEvent.click(screen.getByRole('button', { name: /保\s*存\s*授\s*权/ }))
    await screen.findByTestId('grants-error', {}, { timeout: 10000 })
    expect(adminApi.replaceGrants).toHaveBeenCalledTimes(1)

    fireEvent.click(document.querySelector('.ant-drawer-close')!)
    await waitFor(() => expect(screen.queryByTestId('grants-error')).not.toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: '授权' }))

    // Reopening the SAME project must re-seed: the attempted enable never
    // committed, so showing it checked would contradict the unchanged row.
    const reopened = await screen.findByRole(
      'checkbox',
      { name: /pdf \(1\.0\.0\)/ },
      { timeout: 10000 },
    )
    expect(reopened).not.toBeChecked()
    expect(screen.queryByTestId('grants-error')).not.toBeInTheDocument()
  }, 20000)

  it('disables a not-ready plugin with a tooltip and keeps ready ones enabled', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValue({
        items: [
          pluginItem({ id: 'pr', display_name: 'Ready Plugin' }),
          pluginItem({
            id: 'pp',
            display_name: 'Pending Plugin',
            acquisition_state: 'pending',
            acquisition_stage: 'extract',
          }),
        ],
      })
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /授\s*权/ }))
    const pendingPlugin = await screen.findByRole(
      'checkbox',
      { name: 'Pending Plugin' },
      { timeout: 10000 },
    )
    expect(pendingPlugin).toBeDisabled()
    expect(screen.getByRole('checkbox', { name: 'Ready Plugin' })).not.toBeDisabled()

    fireEvent.mouseEnter(screen.getByText('Pending Plugin'))
    expect(
      await screen.findByText(
        '插件获取未就绪，无法启用；待获取就绪后再授权',
        {},
        { timeout: 5000 },
      ),
    ).toBeInTheDocument()
  }, 25000)

  it('keeps an already-enabled pending plugin toggleable (disable is always allowed)', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.projects)
      .mockReset()
      .mockResolvedValue({ items: [{ ...project, plugins: [{ plugin_id: 'pp', enabled: true }] }] })
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValue({
        items: [
          pluginItem({
            id: 'pp',
            display_name: 'Pending Plugin',
            acquisition_state: 'pending',
            acquisition_stage: 'extract',
          }),
        ],
      })
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /授\s*权/ }))
    const pendingPlugin = await screen.findByRole(
      'checkbox',
      { name: 'Pending Plugin' },
      { timeout: 10000 },
    )
    expect(pendingPlugin).toBeChecked()
    expect(pendingPlugin).not.toBeDisabled()
  }, 25000)

  it('toasts an inline-coded 409 that lands after the drawer closed', async () => {
    const { adminApi } = await import('./api')
    let fail: (err: Error) => void = () => {}
    vi.mocked(adminApi.replaceGrants)
      .mockReset()
      .mockImplementation(
        () =>
          new Promise<never>((_resolve, reject) => {
            fail = reject
          }),
      )
    renderPage()
    await waitFor(() => expect(screen.getByText('Demo')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: '授权' }))
    const pdf = await screen.findByRole('checkbox', { name: /pdf \(1\.0\.0\)/ }, { timeout: 10000 })
    fireEvent.click(pdf)
    fireEvent.click(screen.getByRole('button', { name: /保\s*存\s*授\s*权/ }))
    await waitFor(() => expect(adminApi.replaceGrants).toHaveBeenCalled())

    fireEvent.click(document.querySelector('.ant-drawer-close')!)
    fail(new ApiError(409, 'requirements_conflict', 'conflicting python requirements: six'))

    // The inline alert has nowhere to render once the drawer is closed, so the
    // rejection must still reach the admin as a toast.
    expect(
      await screen.findByText('conflicting python requirements: six', {}, { timeout: 10000 }),
    ).toBeInTheDocument()
    expect(screen.queryByTestId('grants-error')).not.toBeInTheDocument()
  }, 20000)
})
