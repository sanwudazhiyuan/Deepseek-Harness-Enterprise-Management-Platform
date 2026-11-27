import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App } from './App'
import { AuthProvider } from './auth/AuthProvider'

vi.mock('./api/hooks', () => ({
  useMe: () => ({ data: undefined, isLoading: false }),
  useLogin: () => ({ mutate: vi.fn(), isError: false, isPending: false }),
  useLogout: () => ({ mutate: vi.fn() }),
  usePortalProjects: () => ({ data: { items: [] }, isLoading: false }),
}))

afterEach(cleanup)

function renderAt(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <AuthProvider>
          <App />
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('App', () => {
  it('renders the login page at /login', () => {
    renderAt('/login')
    expect(screen.getByRole('button', { name: /登\s*录/ })).toBeInTheDocument()
  })

  it('redirects an anonymous visitor to /login', async () => {
    renderAt('/')
    expect(await screen.findByLabelText('用户名')).toBeInTheDocument()
  })
})