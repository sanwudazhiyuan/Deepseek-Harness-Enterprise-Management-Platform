import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Navigate, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { UserView } from '../api/types'
import { AuthProvider, useAuth } from '../auth/AuthProvider'
import { AppShell } from './AppShell'

const { apiMock } = vi.hoisted(() => ({ apiMock: vi.fn() }))

vi.mock('../api/client', () => ({ api: apiMock, ApiError: class extends Error {} }))

const admin: UserView = {
  id: 'u1',
  username: 'admin',
  display_name: 'Admin',
  role: 'admin',
  must_change_password: false,
}

/** Mirrors the real route guards: a signed-out user is sent to /login. */
function Guarded() {
  const { user, loading } = useAuth()
  if (loading) return <div>loading</div>
  if (user === null) return <Navigate to="/login" replace />
  return <AppShell user={user}>portal</AppShell>
}

afterEach(() => {
  cleanup()
  apiMock.mockReset()
})

function renderSignedIn() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  // A mounted observer, exactly like the real app: AuthProvider stays mounted
  // for the whole session, so the identity query is never remounted on logout.
  client.setQueryData(['me'], { user: admin })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/']}>
        <AuthProvider>
          <Routes>
            <Route path="/" element={<Guarded />} />
            <Route path="/login" element={<div>login page</div>} />
          </Routes>
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('AppShell logout', () => {
  it('sends a signed-in user to the login page without a reload', async () => {
    apiMock.mockResolvedValueOnce(undefined)
    renderSignedIn()

    fireEvent.click(await screen.findByRole('button', { name: /退\s*出/ }))

    // The session is gone server-side, so the UI must leave the console by
    // itself rather than keep rendering the previous user's portal.
    expect(await screen.findByText('login page')).toBeInTheDocument()
  })
})