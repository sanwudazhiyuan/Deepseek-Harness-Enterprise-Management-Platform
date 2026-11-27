import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChangePasswordPage } from './ChangePasswordPage'

// vitest runs without globals, so Testing Library's auto-cleanup hook is not
// registered; unmount explicitly between tests.
afterEach(cleanup)
beforeEach(() => changePassword.mockClear())

const { changePassword } = vi.hoisted(() => ({ changePassword: vi.fn() }))

vi.mock('../api/hooks', () => ({
  useChangePassword: () => ({ mutate: changePassword, isPending: false, isError: false }),
}))

describe('ChangePasswordPage', () => {
  it('submits the current and new password', async () => {
    render(
      <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
        <MemoryRouter>
          <ChangePasswordPage />
        </MemoryRouter>
      </ConfigProvider>,
    )
    fireEvent.change(screen.getByLabelText('当前密码'), {
      target: { value: 'InitialPass123!' },
    })
    fireEvent.change(screen.getByLabelText('新密码'), {
      target: { value: 'BrandNewPass123!' },
    })
    fireEvent.change(screen.getByLabelText('确认新密码'), {
      target: { value: 'BrandNewPass123!' },
    })
    fireEvent.click(screen.getByRole('button', { name: /保存并进入/ }))
    await waitFor(() =>
      expect(changePassword).toHaveBeenCalledWith(
        { current_password: 'InitialPass123!', new_password: 'BrandNewPass123!' },
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      ),
    )
  })

  it('rejects a mismatched confirmation', async () => {
    render(
      <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}>
        <MemoryRouter>
          <ChangePasswordPage />
        </MemoryRouter>
      </ConfigProvider>,
    )
    fireEvent.change(screen.getByLabelText('当前密码'), {
      target: { value: 'InitialPass123!' },
    })
    fireEvent.change(screen.getByLabelText('新密码'), {
      target: { value: 'BrandNewPass123!' },
    })
    fireEvent.change(screen.getByLabelText('确认新密码'), {
      target: { value: 'DifferentPass123!' },
    })
    fireEvent.click(screen.getByRole('button', { name: /保存并进入/ }))
    await waitFor(() => expect(screen.getByText('两次输入不一致')).toBeInTheDocument())
    expect(changePassword).not.toHaveBeenCalled()
  })
})