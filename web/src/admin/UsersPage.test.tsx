import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api/client'
import { UsersPage } from './UsersPage'

const { adminApi } = vi.hoisted(() => ({
  adminApi: {
    users: vi.fn(),
    groups: vi.fn(),
    createUser: vi.fn(),
    patchUser: vi.fn(),
    deleteUser: vi.fn(),
    reauth: vi.fn(),
    resetPassword: vi.fn(),
    unlockUser: vi.fn(),
  },
}))

const alice = {
  id: 'u1',
  username: 'alice',
  display_name: 'Alice',
  role: 'user' as const,
  status: 'active' as const,
  must_change_password: false,
  max_active_turns: null,
}

vi.mock('./api', () => ({ adminApi }))

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <UsersPage />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('UsersPage', () => {
  it('renders the create action', () => {
    adminApi.users.mockResolvedValue({ items: [] })
    adminApi.groups.mockResolvedValue({ items: [] })
    renderPage()
    expect(screen.getByRole('button', { name: /创\s*建\s*用\s*户/ })).toBeInTheDocument()
  })

  it('offers edit, reset password, unlock and groups per row', async () => {
    adminApi.users.mockResolvedValue({
      items: [
        {
          id: 'u1',
          username: 'alice',
          display_name: 'Alice',
          role: 'user',
          status: 'active',
          must_change_password: false,
          max_active_turns: null,
        },
      ],
    })
    adminApi.groups.mockResolvedValue({
      items: [{ id: 'g1', name: 'Team', description: '', max_active_turns: null, member_ids: ['u1'] }],
    })
    renderPage()
    await waitFor(() => expect(screen.getByText('alice')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: /编\s*辑/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /重置密码/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /解\s*锁/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /停\s*用/ })).toBeInTheDocument()
    // Group membership is visible from the user's side without a second UI.
    expect(screen.getByText('Team')).toBeInTheDocument()
  })

  it('reauthenticates and retries when the server requires a fresh password', async () => {
    adminApi.users.mockResolvedValue({
      items: [
        {
          id: 'u1',
          username: 'alice',
          display_name: 'Alice',
          role: 'user',
          status: 'active',
          must_change_password: false,
          max_active_turns: null,
        },
      ],
    })
    adminApi.groups.mockResolvedValue({ items: [] })
    adminApi.patchUser
      .mockRejectedValueOnce(new ApiError(403, 'reauth_required', 'reauth required'))
      .mockResolvedValueOnce({})
    adminApi.reauth.mockResolvedValue(undefined)
    renderPage()
    await waitFor(() => expect(screen.getByText('alice')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /停\s*用/ }))
    const password = await screen.findByLabelText('管理员密码')
    fireEvent.change(password, { target: { value: 'AdminNewPassword123!' } })
    fireEvent.click(screen.getByRole('button', { name: /确\s*定/ }))
    await waitFor(() => expect(adminApi.reauth).toHaveBeenCalledWith('AdminNewPassword123!'))
    await waitFor(() => expect(adminApi.patchUser).toHaveBeenCalledTimes(2))
    expect(adminApi.patchUser).toHaveBeenLastCalledWith('u1', { status: 'disabled' })
  }, 15000)

  it('enables a disabled user with the status action', async () => {
    adminApi.users.mockResolvedValue({ items: [{ ...alice, status: 'disabled' }] })
    adminApi.groups.mockResolvedValue({ items: [] })
    adminApi.patchUser.mockResolvedValue({ ...alice, status: 'active' })
    renderPage()
    await waitFor(() => expect(screen.getByText('alice')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /启\s*用/ }))
    await waitFor(() =>
      expect(adminApi.patchUser).toHaveBeenCalledWith('u1', { status: 'active' }),
    )
  }, 15000)

  it('hard-deletes after confirmation and reflects it without a reload', async () => {
    adminApi.users.mockReset()
    adminApi.users
      .mockResolvedValueOnce({ items: [alice] })
      .mockResolvedValue({ items: [] })
    adminApi.groups.mockResolvedValue({ items: [] })
    adminApi.deleteUser.mockReset().mockResolvedValue(undefined)
    renderPage()
    await waitFor(() => expect(screen.getByText('alice')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))

    await waitFor(() => expect(adminApi.deleteUser).toHaveBeenCalledWith('u1'))
    // The invalidation refetches the list; the row disappears with no reload.
    await waitFor(() => expect(adminApi.users).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByText('alice')).not.toBeInTheDocument())
  }, 15000)

  it('explains a 409 user_in_use with the reference breakdown', async () => {
    adminApi.users.mockResolvedValue({ items: [alice] })
    adminApi.groups.mockResolvedValue({ items: [] })
    adminApi.deleteUser
      .mockReset()
      .mockRejectedValue(
        new ApiError(409, 'user_in_use', 'user is in use', undefined, { conversations: 2 }),
      )
    renderPage()
    await waitFor(() => expect(screen.getByText('alice')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }))
    fireEvent.click(await screen.findByRole('button', { name: /确\s*定/ }))

    // antd renders the confirm title twice (accessible modal title + confirm
    // title), so assert presence rather than uniqueness.
    expect(await screen.findAllByText('无法删除用户')).not.toHaveLength(0)
    expect(screen.getByText('会话：2')).toBeInTheDocument()
    expect(screen.getByText(/请改用“停用”/)).toBeInTheDocument()
  }, 15000)
})