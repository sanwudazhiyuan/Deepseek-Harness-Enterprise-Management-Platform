import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { describe, expect, it, vi } from 'vitest'
import { ProjectKeysDrawer } from './ProjectKeysDrawer'

const { project, existingKey, issuedKey } = vi.hoisted(() => ({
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
  existingKey: {
    id: 'k1',
    label: 'ci',
    key_prefix: 'pkp_existing1234',
    status: 'active',
    created_by: null,
    created_at: '2026-11-20T00:00:00Z',
    revoked_at: null,
    last_used_at: null,
  },
  issuedKey: {
    id: 'k2',
    label: 'new',
    key_prefix: 'pkp_newsecret123',
    status: 'active',
    created_by: null,
    created_at: '2026-11-20T00:00:00Z',
    revoked_at: null,
    last_used_at: null,
  },
}))

vi.mock('./api', () => ({
  adminApi: {
    projectApiKeys: vi.fn().mockResolvedValue({ items: [existingKey] }),
    createProjectApiKey: vi
      .fn()
      .mockResolvedValue({ key: 'pkp_newsecret123_STILL_SECRET', item: issuedKey }),
    revokeProjectApiKey: vi.fn().mockResolvedValue({ item: { ...existingKey, status: 'revoked' } }),
  },
}))

function renderDrawer() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <ProjectKeysDrawer project={project as never} onClose={() => undefined} />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

describe('ProjectKeysDrawer', () => {
  it('shows the plaintext once on creation and never in the list', async () => {
    const { adminApi } = await import('./api')
    renderDrawer()
    await waitFor(() => expect(screen.getByText('pkp_existing1234')).toBeInTheDocument())

    fireEvent.change(screen.getByPlaceholderText('例如 ci-pipeline'), {
      target: { value: 'new' },
    })
    fireEvent.click(screen.getByRole('button', { name: /签发密钥/ }))

    await waitFor(() =>
      expect(adminApi.createProjectApiKey).toHaveBeenCalledWith('p1', 'new'),
    )
    const secret = await screen.findByTestId('issued-key', {}, { timeout: 10000 })
    expect(secret).toHaveTextContent('pkp_newsecret123_STILL_SECRET')
    expect(screen.getByText(/只显示一次/)).toBeInTheDocument()

    // Closing the modal drops the plaintext from the document; the list never
    // showed it in the first place.
    fireEvent.click(screen.getByRole('button', { name: /我已保存/ }))
    await waitFor(() => expect(screen.queryByTestId('issued-key')).not.toBeInTheDocument())
    expect(screen.queryByText('pkp_newsecret123_STILL_SECRET')).not.toBeInTheDocument()
  }, 20000)

  it('requires the prefix before revoking', async () => {
    const { adminApi } = await import('./api')
    renderDrawer()
    await waitFor(() => expect(screen.getByText('pkp_existing1234')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /吊\s*销/ }))
    const confirm = await screen.findByRole('button', { name: '确认吊销' })
    expect(confirm).toBeDisabled()

    fireEvent.change(screen.getByLabelText('确认密钥前缀'), {
      target: { value: 'pkp_existing1234' },
    })
    await waitFor(() => expect(confirm).not.toBeDisabled())
    fireEvent.click(confirm)

    await waitFor(() => expect(adminApi.revokeProjectApiKey).toHaveBeenCalledWith('p1', 'k1'))
  }, 20000)
})