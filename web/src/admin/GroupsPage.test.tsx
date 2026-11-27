import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { describe, expect, it, vi } from 'vitest'
import { GroupsPage } from './GroupsPage'

const { adminApi } = vi.hoisted(() => ({
  adminApi: {
    groups: vi.fn(),
    users: vi.fn(),
    createGroup: vi.fn(),
    editGroup: vi.fn(),
    deleteGroup: vi.fn(),
    replaceMembers: vi.fn(),
  },
}))

vi.mock('./api', () => ({ adminApi }))

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
      <QueryClientProvider client={client}>
        <GroupsPage />
      </QueryClientProvider>
    </ConfigProvider>,
  )
}

const group = {
  id: 'g1',
  name: 'Team',
  description: '',
  max_active_turns: 3,
  member_ids: ['u1'],
}

describe('GroupsPage', () => {
  it('offers edit, members and delete actions per row', async () => {
    adminApi.groups.mockResolvedValue({ items: [group] })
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
    renderPage()
    await waitFor(() => expect(screen.getByText('Team')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: /编\s*辑/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /成\s*员/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /删\s*除/ })).toBeInTheDocument()
    // Member usernames resolve from the user list, not raw ids.
    expect(screen.getByText('alice')).toBeInTheDocument()
  }, 15000)

  it('saves group membership with the current member ids', async () => {
    adminApi.groups.mockResolvedValue({ items: [group] })
    adminApi.users.mockResolvedValue({ items: [] })
    adminApi.replaceMembers.mockResolvedValue(group)
    renderPage()
    await waitFor(() => expect(screen.getByText('Team')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /成\s*员/ }))
    const save = await screen.findByRole('button', { name: /保\s*存\s*成\s*员/ })
    fireEvent.click(save)
    await waitFor(() => expect(adminApi.replaceMembers).toHaveBeenCalledWith('g1', ['u1']))
  }, 15000)
})