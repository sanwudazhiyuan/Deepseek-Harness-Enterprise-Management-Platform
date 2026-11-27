import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api/client'
import { CatalogPage } from './CatalogPage'
import type { CatalogPlugin, PluginAcquisition } from './api'

const { model } = vi.hoisted(() => ({
  model: {
    id: 'm1',
    key: 'deepseek',
    display_name: 'DeepSeek',
    protocol: 'openai-chat',
    upstream_base_url: 'https://api.deepseek.com',
    upstream_model_id: 'deepseek-chat',
    context_window: 32000,
    max_output_tokens: 1024,
    max_concurrency: null,
    status: 'active',
    project_count: 0,
  },
}))

const wheelRow = {
  filename: 'demo-1.0.0-py3-none-any.whl',
  package: 'demo',
  version: '1.0.0',
  size: 2048,
  modified_at: '2026-11-26T00:00:00+00:00',
  python_tag: 'py3',
  compatible: true,
  referenced_by: [] as string[],
}

const { skillRow, depsPending } = vi.hoisted(() => ({
  skillRow: {
    id: 's1',
    name: 'zipskill',
    description: 'From a zip',
    version: '1.0.0',
    status: 'active',
    requirements: '',
    deps_state: 'pending' as const,
  },
  depsPending: {
    state: 'pending' as const,
    stage: 'resolve',
    percent: 30,
    log: ['2026-11-25T00:00:00+00:00 [resolve] requirements.txt detected; resolution pending'],
    error: null,
    wheel_count: null,
    requirements: '',
  },
}))

function pluginRow(overrides: Partial<CatalogPlugin> = {}): CatalogPlugin {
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

function acquisition(overrides: Partial<PluginAcquisition> = {}): PluginAcquisition {
  return {
    id: 'p1',
    source_type: 'registry',
    version: '1.0.0',
    pending_version: null,
    state: 'pending',
    stage: 'fetch',
    percent: 10,
    log: ['2026-11-25T00:00:00+00:00 [fetch] attempt 1: downloading @scope/demo-plugin@1.0.0'],
    error: null,
    attempts: 1,
    started_at: '2026-11-25T00:00:00+00:00',
    elapsed_seconds: 3,
    ...overrides,
  }
}

vi.mock('./api', () => ({
  adminApi: {
    skills: vi.fn().mockResolvedValue({ items: [] }),
    plugins: vi.fn().mockResolvedValue({ items: [] }),
    models: vi.fn().mockResolvedValue({ items: [model] }),
    createModel: vi.fn().mockResolvedValue(model),
    patchModel: vi.fn().mockResolvedValue(model),
    deleteModel: vi.fn().mockResolvedValue(undefined),
    createPlugin: vi.fn().mockResolvedValue({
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
      acquisition_state: 'pending',
      acquisition_stage: 'fetch',
      error_detail: '',
      pending_version: null,
      row_ids: [],
    }),
    uploadPlugin: vi.fn().mockResolvedValue({
      id: 'p1',
      package_name: '@scope/demo-plugin',
      display_name: 'Demo Plugin',
      version: '1.0.0',
      description: '',
      status: 'active',
      source_type: 'upload',
      registry_url: null,
      storage_path: null,
      bundle_entry: null,
      checksum: null,
      acquisition_state: 'pending',
      acquisition_stage: 'extract',
      error_detail: '',
      pending_version: null,
      row_ids: [],
    }),
    patchPlugin: vi.fn().mockResolvedValue({}),
    deletePlugin: vi.fn().mockResolvedValue(undefined),
    pluginAcquisition: vi.fn().mockResolvedValue({
      id: 'p1',
      source_type: 'registry',
      version: '1.0.0',
      pending_version: null,
      state: 'pending',
      stage: 'fetch',
      percent: 10,
      log: ['2026-11-25T00:00:00+00:00 [fetch] attempt 1: downloading @scope/demo-plugin@1.0.0'],
      error: null,
      attempts: 1,
      started_at: '2026-11-25T00:00:00+00:00',
      elapsed_seconds: 3,
    }),
    retryPlugin: vi.fn().mockResolvedValue({
      id: 'p1',
      source_type: 'registry',
      version: '1.0.0',
      pending_version: null,
      state: 'pending',
      stage: 'fetch',
      percent: 10,
      log: ['2026-11-25T00:00:00+00:00 [fetch] retry requested by admin'],
      error: null,
      attempts: 2,
      started_at: '2026-11-25T00:00:00+00:00',
      elapsed_seconds: 0,
    }),
    uploadSkill: vi.fn().mockResolvedValue({}),
    patchSkill: vi.fn().mockResolvedValue({}),
    deleteSkill: vi.fn().mockResolvedValue(undefined),
    skillDeps: vi.fn().mockResolvedValue(depsPending),
    retrySkillDeps: vi.fn().mockResolvedValue({ state: 'pending' }),
    wheels: vi.fn().mockResolvedValue({ items: [] }),
    uploadWheels: vi.fn().mockResolvedValue({ count: 1, filenames: ['demo-1.0.0-py3-none-any.whl'] }),
    deleteWheel: vi.fn().mockResolvedValue(undefined),
  },
}))

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <CatalogPage />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

// antd Tabs renders overflow copies of every tab inside a hidden dropdown;
// only the nav-list copy actually switches the panel.
function clickTab(name: string) {
  const tab = screen
    .getAllByRole('tab', { name })
    .find((el) => !el.closest('.ant-tabs-dropdown'))
  fireEvent.click(tab!)
}

afterEach(() => {
  cleanup()
  // Keep call history from leaking into the next test; implementations are
  // installed per test or by the module factory.
  vi.clearAllMocks()
})

describe('CatalogPage', () => {
  it('offers skill upload on the default tab', () => {
    renderPage()
    expect(screen.getByRole('button', { name: /上\s*传\s*技\s*能/ })).toBeInTheDocument()
  }, 15000)

  it('offers model create, edit and disable actions', async () => {
    renderPage()
    clickTab('模型')
    await waitFor(() => expect(screen.getByText('DeepSeek')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: /创\s*建\s*模\s*型/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /编\s*辑/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /停\s*用/ })).toBeInTheDocument()
  }, 15000)

  it('edits a model without rotating the key when left blank', async () => {
    const { adminApi } = await import('./api')
    renderPage()
    clickTab('模型')
    await waitFor(() => expect(screen.getByText('DeepSeek')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /编\s*辑/ }))
    const url = await screen.findByDisplayValue('https://api.deepseek.com')
    fireEvent.change(url, { target: { value: 'https://new.example.com' } })
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))
    await waitFor(() => expect(adminApi.patchModel).toHaveBeenCalled())
    const [id, body] = vi.mocked(adminApi.patchModel).mock.calls[0]!
    expect(id).toBe('m1')
    expect(body).toMatchObject({ upstream_base_url: 'https://new.example.com' })
    expect(body).not.toHaveProperty('upstream_api_key')
    expect(body).not.toHaveProperty('key')
    expect(body).not.toHaveProperty('protocol')
  }, 30000)

  it('still toggles a model between disabled and enabled', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.patchModel).mockReset().mockResolvedValue({ ...model, status: 'disabled' })
    renderPage()
    clickTab('模型')
    await waitFor(() => expect(screen.getByText('DeepSeek')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /停\s*用/ }))
    await waitFor(() =>
      expect(adminApi.patchModel).toHaveBeenCalledWith('m1', { status: 'disabled' }),
    )
  }, 15000)

  it('confirms a model delete as irreversible without a cascade promise', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.models)
      .mockReset()
      .mockResolvedValue({ items: [{ ...model, project_count: 3 }] })
    renderPage()
    clickTab('模型')
    await waitFor(() => expect(screen.getByText('DeepSeek')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    expect(
      await screen.findByText('删除该模型？删除不可恢复。'),
    ).toBeInTheDocument()
    expect(screen.queryByText(/个项目将失去该路由/)).not.toBeInTheDocument()
  }, 15000)

  it('hard-deletes a model and drops it from the list without a reload', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.models)
      .mockReset()
      .mockResolvedValueOnce({ items: [model] })
      .mockResolvedValue({ items: [] })
    vi.mocked(adminApi.deleteModel).mockReset().mockResolvedValue(undefined)
    renderPage()
    clickTab('模型')
    await waitFor(() => expect(screen.getByText('DeepSeek')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))
    await waitFor(() => expect(adminApi.deleteModel).toHaveBeenCalledWith('m1'))
    await waitFor(() => expect(adminApi.models).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByText('DeepSeek')).not.toBeInTheDocument())
  }, 15000)

  it('explains a 409 model_in_use with the usage count', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.models).mockReset().mockResolvedValue({ items: [model] })
    vi.mocked(adminApi.deleteModel)
      .mockReset()
      .mockRejectedValue(
        new ApiError(409, 'model_in_use', 'model is in use', undefined, {
          usage_records: 5,
        }),
      )
    renderPage()
    clickTab('模型')
    await waitFor(() => expect(screen.getByText('DeepSeek')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))
    expect(await screen.findAllByText('无法删除模型')).not.toHaveLength(0)
    expect(screen.getByText('该模型已有 5 条用量记录，不能删除。')).toBeInTheDocument()
    expect(screen.getByText(/改用“停用”/)).toBeInTheDocument()
  }, 15000)

  it('names the projects in a 409 model_in_use', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.models).mockReset().mockResolvedValue({ items: [model] })
    vi.mocked(adminApi.deleteModel)
      .mockReset()
      .mockRejectedValue(
        new ApiError(409, 'model_in_use', 'model is in use', undefined, {
          projects: [{ key: 'proj-m', name: 'Model Project' }],
          usage_records: 0,
        }),
      )
    renderPage()
    clickTab('模型')
    await waitFor(() => expect(screen.getByText('DeepSeek')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))
    // Wait for this modal's distinct project line: an earlier 409 test may
    // leave a modal mounted with the same title/footer, so those are not
    // reliable signals that this mutation's error modal has rendered.
    expect(
      (await screen.findAllByText('proj-m（Model Project）')).length,
    ).toBeGreaterThan(0)
    expect(screen.getAllByText('无法删除模型').length).toBeGreaterThan(0)
    expect(screen.getAllByText(/请先取消相关授权/).length).toBeGreaterThan(0)
  }, 15000)

  it('offers plugin registration', async () => {
    renderPage()
    clickTab('插件')
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /注\s*册\s*插\s*件/ })).toBeInTheDocument(),
    )
  }, 15000)

  it('uploads a zip with the size hint and previews requirements + warnings', async () => {
    const { adminApi } = await import('./api')
    // The list starts empty: the optimistic insert must surface the row, and
    // the post-invalidate refetch then reconciles it with the server's view.
    vi.mocked(adminApi.skills)
      .mockReset()
      .mockResolvedValueOnce({ items: [] })
      .mockResolvedValue({ items: [skillRow] })
    vi.mocked(adminApi.uploadSkill).mockReset().mockResolvedValue({
      ...skillRow,
      requirements_preview: 'six>=1.16',
      warnings: ['no compatible wheel staged for six==1.17.0'],
    })
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue(depsPending)
    renderPage()

    fireEvent.click(screen.getByRole('button', { name: /上\s*传\s*技\s*能/ }))
    // The dropzone advertises the compressed-size cap.
    expect(await screen.findByText(/50 MB/, {}, { timeout: 10000 })).toBeInTheDocument()
    const input = document.querySelector('input[type="file"]')!
    const file = new File(['zip-bytes'], 'skill.zip', { type: 'application/zip' })
    fireEvent.change(input, { target: { files: [file] } })
    await screen.findByText('skill.zip')
    fireEvent.change(screen.getByLabelText('版本'), { target: { value: '1.0.0' } })
    // A zip takes its name from the frontmatter: the name field stays empty.
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))

    await waitFor(() => expect(adminApi.uploadSkill).toHaveBeenCalled())
    const form = vi.mocked(adminApi.uploadSkill).mock.calls[0]![0]
    expect(form.get('version')).toBe('1.0.0')
    expect(form.get('file')).toBeInstanceOf(File)
    expect((form.get('file') as File).name).toBe('skill.zip')

    // The pending row's drawer opens with the upload preview and warnings.
    expect(await screen.findByTestId('deps-preview', {}, { timeout: 10000 })).toHaveTextContent(
      'six>=1.16',
    )
    expect(screen.getByTestId('upload-warnings')).toHaveTextContent(
      'no compatible wheel staged for six==1.17.0',
    )
    expect(screen.getByText('解析中')).toBeInTheDocument()
    // The post-invalidate refetch replaces the cache wholesale, so the
    // optimistic row is reconciled with the server's view rather than doubled.
    expect(screen.getAllByText('zipskill')).toHaveLength(1)
  }, 45000)

  it('upserts the uploaded row when the list already delivered it', async () => {
    const { adminApi } = await import('./api')
    // The real duplicate window: a refetch (e.g. on window focus) delivers the
    // committed row BEFORE the upload's onSuccess runs. The follow-up refetch
    // is left pending so it cannot mask a blind append by replacing the cache.
    vi.mocked(adminApi.skills)
      .mockReset()
      .mockResolvedValueOnce({ items: [skillRow] })
      .mockImplementation(() => new Promise(() => {}))
    vi.mocked(adminApi.uploadSkill)
      .mockReset()
      .mockResolvedValue({ ...skillRow, requirements_preview: 'six>=1.16' })
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue(depsPending)
    renderPage()
    await waitFor(() => expect(screen.getByText('zipskill')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /上\s*传\s*技\s*能/ }))
    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File(['zip-bytes'], 'skill.zip', { type: 'application/zip' })] },
    })
    await screen.findByText('skill.zip')
    fireEvent.change(screen.getByLabelText('版本'), { target: { value: '1.0.0' } })
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))
    await screen.findByTestId('deps-preview', {}, { timeout: 10000 })

    // A blind append would leave two rows with the same react rowKey.
    expect(screen.getAllByText('zipskill')).toHaveLength(1)
  }, 45000)

  it('lists the deps state and opens the detail drawer from a row', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skills)
      .mockReset()
      .mockResolvedValue({ items: [{ ...skillRow, deps_state: 'ready' as const, requirements: 'six==1.17.0' }] })
    vi.mocked(adminApi.skillDeps).mockReset().mockResolvedValue({
      state: 'ready' as const,
      stage: 'ready',
      percent: 100,
      log: ['2026-11-25T00:00:02+00:00 [ready] stored 1 direct pins; fetched 1 wheels (full closure)'],
      error: null,
      wheel_count: 1,
      requirements: 'six==1.17.0',
    })
    renderPage()

    expect(await screen.findByText('就绪', {}, { timeout: 10000 })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /详\s*情/ }))
    expect(await screen.findByTestId('deps-pins', {}, { timeout: 10000 })).toHaveTextContent(
      'six==1.17.0',
    )
    expect(screen.getByTestId('deps-wheel-count')).toHaveTextContent('1')
  }, 45000)

  it('toggles a skill between disabled and enabled over PATCH', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skills)
      .mockReset()
      .mockResolvedValueOnce({ items: [skillRow] })
      .mockResolvedValue({ items: [{ ...skillRow, status: 'disabled' }] })
    vi.mocked(adminApi.patchSkill)
      .mockReset()
      .mockResolvedValue({ ...skillRow, status: 'disabled' })
    renderPage()

    await waitFor(() => expect(screen.getByText('zipskill')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /停\s*用/ }))
    await waitFor(() =>
      expect(adminApi.patchSkill).toHaveBeenCalledWith('s1', { status: 'disabled' }),
    )
    // The refetch now returns the disabled row, so the button flips to 启用.
    fireEvent.click(await screen.findByRole('button', { name: /启\s*用/ }))
    await waitFor(() =>
      expect(adminApi.patchSkill).toHaveBeenCalledWith('s1', { status: 'active' }),
    )
  }, 15000)

  it('deletes a skill and drops it from the list without a reload', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skills)
      .mockReset()
      .mockResolvedValueOnce({ items: [skillRow] })
      .mockResolvedValue({ items: [] })
    vi.mocked(adminApi.deleteSkill).mockReset().mockResolvedValue(undefined)
    renderPage()

    await waitFor(() => expect(screen.getByText('zipskill')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    expect(await screen.findByText('删除该技能？删除不可恢复。')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))
    await waitFor(() => expect(adminApi.deleteSkill).toHaveBeenCalledWith('s1'))
    await waitFor(() => expect(adminApi.skills).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByText('zipskill')).not.toBeInTheDocument())
  }, 15000)

  it('surfaces a skill_in_use 409 with the referencing projects', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.skills).mockReset().mockResolvedValue({ items: [skillRow] })
    vi.mocked(adminApi.deleteSkill)
      .mockReset()
      .mockRejectedValue(
        new ApiError(409, 'skill_in_use', 'skill is in use', undefined, {
          projects: [{ key: 'proj-a', name: 'Project A' }],
        }),
      )
    renderPage()

    await waitFor(() => expect(screen.getByText('zipskill')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))
    // The footer is unique to the skill modal; the project line can appear in a
    // stale model modal left by an earlier test, so wait on the footer first.
    expect(
      (await screen.findAllByText(/请先在这些项目中取消授权/)).length,
    ).toBeGreaterThan(0)
    expect(screen.getAllByText('proj-a（Project A）').length).toBeGreaterThan(0)
    expect(screen.getAllByText('无法删除技能').length).toBeGreaterThan(0)
  }, 15000)
})

describe('CatalogPage plugins', () => {
  it('registers a registry plugin and opens the 202 row while it acquires', async () => {
    const { adminApi } = await import('./api')
    const created = pluginRow({ acquisition_state: 'pending', acquisition_stage: 'fetch' })
    // The post-202 refetch returns the committed row (real server behaviour);
    // the drawer only opens once the list carries it.
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValueOnce({ items: [] })
      .mockResolvedValue({ items: [created] })
    vi.mocked(adminApi.createPlugin).mockReset().mockResolvedValue(created)
    vi.mocked(adminApi.pluginAcquisition)
      .mockReset()
      .mockResolvedValue(acquisition({ state: 'pending', stage: 'fetch' }))
    renderPage()
    clickTab('插件')

    fireEvent.click(await screen.findByRole('button', { name: /注\s*册\s*插\s*件/ }))
    // Default source is the npm registry: package + version + optional URL/token.
    expect(await screen.findByLabelText('包名')).toBeInTheDocument()
    expect(screen.getByLabelText('Registry URL（可选）')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('包名'), {
      target: { value: '@scope/demo-plugin' },
    })
    fireEvent.change(screen.getByLabelText('显示名'), { target: { value: 'Demo Plugin' } })
    fireEvent.change(screen.getByLabelText('版本'), { target: { value: '1.0.0' } })
    fireEvent.change(screen.getByLabelText('Registry URL（可选）'), {
      target: { value: 'https://registry.example.com' },
    })
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))

    await waitFor(() => expect(adminApi.createPlugin).toHaveBeenCalled())
    const body = vi.mocked(adminApi.createPlugin).mock.calls[0]![0] as Record<string, unknown>
    expect(body).toMatchObject({
      package_name: '@scope/demo-plugin',
      display_name: 'Demo Plugin',
      version: '1.0.0',
      source_type: 'registry',
      registry_url: 'https://registry.example.com',
    })
    expect(body).not.toHaveProperty('registry_token')

    // The list refreshes and the new pending row's drawer opens immediately.
    expect(vi.mocked(adminApi.plugins).mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(await screen.findByTestId('acquisition-log', {}, { timeout: 10000 })).toHaveTextContent(
      'downloading @scope/demo-plugin@1.0.0',
    )
  }, 45000)

  it('uploads a local .tgz through the source selector', async () => {
    const { adminApi } = await import('./api')
    const uploaded = pluginRow({
      source_type: 'upload',
      acquisition_state: 'pending',
      acquisition_stage: 'extract',
    })
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValueOnce({ items: [] })
      .mockResolvedValue({ items: [uploaded] })
    vi.mocked(adminApi.createPlugin).mockReset()
    vi.mocked(adminApi.uploadPlugin).mockReset().mockResolvedValue(uploaded)
    vi.mocked(adminApi.pluginAcquisition)
      .mockReset()
      .mockResolvedValue(
        acquisition({ source_type: 'upload', state: 'pending', stage: 'extract', percent: 40 }),
      )
    renderPage()
    clickTab('插件')

    fireEvent.click(await screen.findByRole('button', { name: /注\s*册\s*插\s*件/ }))
    fireEvent.click(screen.getByRole('radio', { name: '本地 tgz' }))
    // Identity comes from package.json: no package-name field on this path.
    expect(screen.queryByLabelText('包名')).not.toBeInTheDocument()

    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: {
        files: [new File(['tgz-bytes'], 'demo-plugin-1.0.0.tgz', { type: 'application/gzip' })],
      },
    })
    await screen.findByText('demo-plugin-1.0.0.tgz')
    fireEvent.change(screen.getByLabelText('版本（可选，须与包内一致）'), {
      target: { value: '1.0.0' },
    })
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))

    await waitFor(() => expect(adminApi.uploadPlugin).toHaveBeenCalled())
    const form = vi.mocked(adminApi.uploadPlugin).mock.calls[0]![0]
    expect(form.get('file')).toBeInstanceOf(File)
    expect((form.get('file') as File).name).toBe('demo-plugin-1.0.0.tgz')
    expect(form.get('version')).toBe('1.0.0')
    expect(adminApi.createPlugin).not.toHaveBeenCalled()
    expect(await screen.findByTestId('acquisition-log', {}, { timeout: 10000 })).toBeInTheDocument()
  }, 45000)

  it('registers a builtin plugin without registry fields', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins).mockReset().mockResolvedValue({ items: [] })
    vi.mocked(adminApi.createPlugin)
      .mockReset()
      .mockResolvedValue(
        pluginRow({ source_type: 'builtin', acquisition_state: 'ready', acquisition_stage: 'ready' }),
      )
    renderPage()
    clickTab('插件')

    fireEvent.click(await screen.findByRole('button', { name: /注\s*册\s*插\s*件/ }))
    fireEvent.click(screen.getByRole('radio', { name: '内置' }))
    expect(screen.queryByLabelText('Registry URL（可选）')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Registry Token（可选，私有源）')).not.toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('包名'), { target: { value: 'builtin-plugin' } })
    fireEvent.change(screen.getByLabelText('显示名'), { target: { value: 'Builtin' } })
    fireEvent.change(screen.getByLabelText('版本'), { target: { value: '1.0.0' } })
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))

    await waitFor(() => expect(adminApi.createPlugin).toHaveBeenCalled())
    const body = vi.mocked(adminApi.createPlugin).mock.calls[0]![0] as Record<string, unknown>
    expect(body).toMatchObject({
      package_name: 'builtin-plugin',
      display_name: 'Builtin',
      version: '1.0.0',
      source_type: 'builtin',
    })
    expect(body).not.toHaveProperty('registry_url')
    expect(body).not.toHaveProperty('registry_token')
  }, 45000)

  it('shows source, stage label, compact progress and the inline error reason', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValue({
        items: [
          pluginRow({
            id: 'p1',
            package_name: '@scope/pending',
            acquisition_state: 'pending',
            acquisition_stage: 'extract',
          }),
          pluginRow({
            id: 'p2',
            package_name: '@scope/ready',
            source_type: 'builtin',
            acquisition_state: 'ready',
            acquisition_stage: 'ready',
          }),
          pluginRow({
            id: 'p3',
            package_name: '@scope/failed',
            source_type: 'upload',
            acquisition_state: 'error',
            acquisition_stage: 'error',
            error_detail: 'tarball is missing the package/ prefix',
          }),
        ],
      })
    renderPage()
    clickTab('插件')

    expect(await screen.findByText('@scope/pending', {}, { timeout: 10000 })).toBeInTheDocument()
    expect(screen.getByText('registry')).toBeInTheDocument()
    expect(screen.getByText('内置')).toBeInTheDocument()
    expect(screen.getByText('本地')).toBeInTheDocument()
    // Stage labels per state. `就绪` can also appear in the hidden skills panel
    // (still mounted from an earlier test's mock), so match at least one.
    expect(screen.getByText('解包校验')).toBeInTheDocument()
    expect(screen.getAllByText('就绪').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('失败')).toBeInTheDocument()
    // Compact bar for the pending row, mirrored from the stage percentage.
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '40')
    // The error row shows its reason inline (tooltip carries the full text).
    expect(screen.getByTestId('plugin-error-p3')).toHaveTextContent(
      'tarball is missing the package/ prefix',
    )
  }, 45000)

  it('opens the acquisition log drawer from a row', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins).mockReset().mockResolvedValue({ items: [pluginRow()] })
    vi.mocked(adminApi.pluginAcquisition)
      .mockReset()
      .mockResolvedValue(
        acquisition({
          state: 'ready',
          stage: 'ready',
          percent: 100,
          elapsed_seconds: null,
          log: ['2026-11-25T00:00:09+00:00 [ready] bundle validated; row_ids discovered'],
        }),
      )
    renderPage()
    clickTab('插件')

    expect(await screen.findByText('@scope/demo-plugin', {}, { timeout: 10000 })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /进\s*度/ }))
    expect(await screen.findByTestId('acquisition-log', {}, { timeout: 10000 })).toHaveTextContent(
      'bundle validated',
    )
  }, 45000)

  it('polls the plugin list while a row is pending and stops once it is ready', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValueOnce({
        items: [pluginRow({ acquisition_state: 'pending', acquisition_stage: 'extract' })],
      })
      .mockResolvedValue({
        items: [pluginRow({ acquisition_state: 'ready', acquisition_stage: 'ready' })],
      })
    renderPage()
    clickTab('插件')

    expect(
      await screen.findByText('@scope/demo-plugin', {}, { timeout: 10000 }),
    ).toBeInTheDocument()
    // The LIST refetches on its own 1.5 s interval: no drawer is open.
    await waitFor(() => expect(adminApi.plugins).toHaveBeenCalledTimes(2), { timeout: 6000 })
    expect(screen.queryByText('解包校验')).not.toBeInTheDocument()
    expect(screen.getAllByText('就绪').length).toBeGreaterThanOrEqual(1)

    // Terminal: the list stops polling, even across several intervals.
    const calls = vi.mocked(adminApi.plugins).mock.calls.length
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 3500))
    })
    expect(vi.mocked(adminApi.plugins).mock.calls.length).toBe(calls)
  }, 45000)

  it('labels a retry 202 (pending + stage error) as 准备中, not 失败', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValue({
        items: [pluginRow({ acquisition_state: 'pending', acquisition_stage: 'error' })],
      })
    renderPage()
    clickTab('插件')

    expect(
      await screen.findByText('@scope/demo-plugin', {}, { timeout: 10000 }),
    ).toBeInTheDocument()
    expect(screen.getByText('准备中')).toBeInTheDocument()
    expect(screen.queryByText('失败')).not.toBeInTheDocument()
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '0')
  }, 45000)

  it('starts an upgrade with the version input', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins).mockReset().mockResolvedValue({ items: [pluginRow()] })
    vi.mocked(adminApi.patchPlugin)
      .mockReset()
      .mockResolvedValue(
        pluginRow({ pending_version: '2.0.0', acquisition_state: 'pending', acquisition_stage: 'fetch' }),
      )
    renderPage()
    clickTab('插件')

    expect(await screen.findByText('@scope/demo-plugin', {}, { timeout: 10000 })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /升\s*级/ }))
    fireEvent.change(await screen.findByLabelText(/新版本/), { target: { value: '2.0.0' } })
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))

    await waitFor(() => expect(adminApi.patchPlugin).toHaveBeenCalledWith('p1', { version: '2.0.0' }))
  }, 45000)

  it('cancels a staged upgrade', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValue({
        items: [
          pluginRow({
            pending_version: '2.0.0',
            acquisition_state: 'pending',
            acquisition_stage: 'discover',
          }),
        ],
      })
    vi.mocked(adminApi.patchPlugin).mockReset().mockResolvedValue(pluginRow())
    renderPage()
    clickTab('插件')

    expect(await screen.findByText('2.0.0', {}, { timeout: 10000 })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /取\s*消\s*升\s*级/ }))
    await waitFor(() =>
      expect(adminApi.patchPlugin).toHaveBeenCalledWith('p1', { cancel_upgrade: true }),
    )
  }, 45000)

  it('surfaces a delete 409 as a toast', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins).mockReset().mockResolvedValue({ items: [pluginRow()] })
    vi.mocked(adminApi.deletePlugin)
      .mockReset()
      .mockRejectedValue(new ApiError(409, 'plugin_in_use', 'a project still references this plugin'))
    renderPage()
    clickTab('插件')

    expect(await screen.findByText('@scope/demo-plugin', {}, { timeout: 10000 })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))
    expect(
      await screen.findByText('a project still references this plugin', {}, { timeout: 10000 }),
    ).toBeInTheDocument()
  }, 45000)

  it('disables upgrade/delete with a tooltip for upload, not-ready and builtin rows', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.plugins)
      .mockReset()
      .mockResolvedValue({
        items: [
          pluginRow({
            id: 'p-up',
            package_name: '@scope/uploaded',
            source_type: 'upload',
            acquisition_state: 'ready',
          }),
          pluginRow({
            id: 'p-pending',
            package_name: '@scope/pending',
            acquisition_state: 'pending',
            acquisition_stage: 'extract',
          }),
          pluginRow({ id: 'p-ok', package_name: '@scope/ready' }),
          pluginRow({
            id: 'p-builtin',
            package_name: '@scope/builtin',
            source_type: 'builtin',
            acquisition_state: 'ready',
            acquisition_stage: 'ready',
          }),
        ],
      })
    renderPage()
    clickTab('插件')

    expect(await screen.findByText('@scope/uploaded', {}, { timeout: 10000 })).toBeInTheDocument()
    const upgrades = screen.getAllByRole('button', { name: /升\s*级/ })
    expect(upgrades).toHaveLength(4)
    expect(upgrades[0]).toBeDisabled() // upload
    expect(upgrades[1]).toBeDisabled() // not ready
    expect(upgrades[2]).not.toBeDisabled()
    expect(upgrades[3]).toBeDisabled() // builtin

    fireEvent.mouseEnter(upgrades[0]!)
    expect(
      await screen.findByText('本地 tgz 插件不支持在线升级，请删除后重新上传新版本', {}, { timeout: 5000 }),
    ).toBeInTheDocument()
    fireEvent.mouseEnter(upgrades[1]!)
    expect(
      await screen.findByText('插件获取未就绪，就绪后才能升级', {}, { timeout: 5000 }),
    ).toBeInTheDocument()
    fireEvent.mouseEnter(upgrades[3]!)
    expect(
      await screen.findByText('内置插件随镜像发布，不能在线升级', {}, { timeout: 5000 }),
    ).toBeInTheDocument()

    // A builtin row cannot be deleted either (image-resident).
    const deletes = screen.getAllByRole('button', { name: /删\s*除/ })
    expect(deletes).toHaveLength(4)
    expect(deletes[0]).not.toBeDisabled()
    expect(deletes[3]).toBeDisabled()
  }, 45000)
})

describe('CatalogPage wheels', () => {
  it('lists wheels with compatibility and reference flags and a total size', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.wheels).mockReset().mockResolvedValue({
      items: [
        wheelRow,
        {
          ...wheelRow,
          filename: 'demo-2.0.0-cp312-cp312-manylinux_2_28_x86_64.whl',
          package: 'demo',
          version: '2.0.0',
          python_tag: 'cp312',
          compatible: false,
          size: 1024,
          referenced_by: ['pinner'],
        },
      ],
    })
    renderPage()
    clickTab('Python 包')
    expect(await screen.findByText('demo-1.0.0-py3-none-any.whl')).toBeInTheDocument()
    expect(screen.getByText('demo-2.0.0-cp312-cp312-manylinux_2_28_x86_64.whl')).toBeInTheDocument()
    // The column header is also 兼容, so one row tag plus the header match.
    expect(screen.getAllByText('兼容').length).toBeGreaterThan(0)
    expect(screen.getByText('不兼容')).toBeInTheDocument()
    expect(screen.getByText('未被引用')).toBeInTheDocument()
    expect(screen.getByText('pinner')).toBeInTheDocument()
    // 2048 + 1024 bytes.
    expect(screen.getByText(/合计 3\.0 KB/)).toBeInTheDocument()
  }, 45000)

  it('uploads selected .whl files as one zip and refreshes the list', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.wheels)
      .mockReset()
      .mockResolvedValueOnce({ items: [] })
      .mockResolvedValue({ items: [wheelRow] })
    vi.mocked(adminApi.uploadWheels)
      .mockReset()
      .mockResolvedValue({ count: 1, filenames: [wheelRow.filename] })
    renderPage()
    clickTab('Python 包')
    await waitFor(() => expect(adminApi.wheels).toHaveBeenCalled())

    // The skills tab pane stays mounted (hidden); scope to the active pane.
    const input = document.querySelector('.ant-tabs-tabpane-active input[type="file"]')!
    fireEvent.change(input, {
      target: {
        files: [new File(['wheel-bytes'], wheelRow.filename, { type: 'application/octet-stream' })],
      },
    })
    fireEvent.click(await screen.findByRole('button', { name: /上\s*传/ }))

    await waitFor(() => expect(adminApi.uploadWheels).toHaveBeenCalled())
    const form = vi.mocked(adminApi.uploadWheels).mock.calls[0]![0]
    const archive = form.get('file')
    expect(archive).toBeInstanceOf(Blob)
    // The bytes are a real zip: local header, then central directory + EOCD.
    const bytes = await new Promise<Uint8Array>((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer))
      reader.onerror = () => reject(reader.error)
      reader.readAsArrayBuffer(archive as Blob)
    })
    const hex = Array.from(bytes.slice(0, 4)).map((byte) => byte.toString(16))
    expect(hex).toEqual(['50', '4b', '3', '4'])
    const text = new TextDecoder('latin1').decode(bytes)
    expect(text).toContain(wheelRow.filename)
    expect(text).toContain('PK\u0001\u0002')
    expect(text).toContain('PK\u0005\u0006')
    await waitFor(() => expect(adminApi.wheels).toHaveBeenCalledTimes(2))
    expect(await screen.findByText(wheelRow.filename)).toBeInTheDocument()
  }, 45000)

  it('deletes a wheel and reflects it without a reload', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.wheels)
      .mockReset()
      .mockResolvedValueOnce({ items: [wheelRow] })
      .mockResolvedValue({ items: [] })
    vi.mocked(adminApi.deleteWheel).mockReset().mockResolvedValue(undefined)
    renderPage()
    clickTab('Python 包')
    expect(await screen.findByText(wheelRow.filename)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))
    await waitFor(() => expect(adminApi.deleteWheel).toHaveBeenCalledWith(wheelRow.filename))
    await waitFor(() => expect(screen.queryByText(wheelRow.filename)).not.toBeInTheDocument())
  }, 45000)

  it('shows the 409 wheel_in_use refusal with the pinning skills', async () => {
    const { adminApi } = await import('./api')
    vi.mocked(adminApi.wheels)
      .mockReset()
      .mockResolvedValue({ items: [{ ...wheelRow, referenced_by: ['pinner'] }] })
    vi.mocked(adminApi.deleteWheel)
      .mockReset()
      .mockRejectedValue(
        new ApiError(409, 'wheel_in_use', 'wheel is in use', undefined, {
          skills: ['pinner'],
        }),
      )
    renderPage()
    clickTab('Python 包')
    expect(await screen.findByText(wheelRow.filename)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))
    expect(await screen.findAllByText('无法删除 wheel')).not.toHaveLength(0)
    expect(screen.getByText(/仍固定依赖该 wheel/)).toBeInTheDocument()
  }, 45000)
})
