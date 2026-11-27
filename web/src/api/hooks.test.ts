import { describe, expect, it, vi } from 'vitest'

const { apiMock } = vi.hoisted(() => ({ apiMock: vi.fn() }))

vi.mock('./client', () => ({ api: apiMock, ApiError: class extends Error {} }))

import { useChangePassword, waitForEdge, waitForInstance } from './hooks'

describe('waitForInstance', () => {
  it('reads the nested instance state and resolves once running', async () => {
    apiMock
      .mockResolvedValueOnce({ public_id: 'p1', instance: { state: 'provisioning', error: null } })
      .mockResolvedValueOnce({ public_id: 'p1', instance: { state: 'running', error: null } })
    await expect(waitForInstance('/api/status', 10_000)).resolves.toBe('p1')
    expect(apiMock).toHaveBeenCalledTimes(2)
  }, 15000)

  it('surfaces the instance error detail', async () => {
    apiMock.mockResolvedValueOnce({
      public_id: 'p1',
      instance: { state: 'error', error: { detail: 'boom' } },
    })
    await expect(waitForInstance('/api/status', 10_000)).rejects.toThrow('boom')
  }, 15000)
})
describe('waitForEdge', () => {
  it('resolves once the edge serves the dsh shell', async () => {
    vi.stubGlobal('fetch', async () => new Response('<title>DeepSeek Harness</title>'))
    await expect(waitForEdge('/dsh/x/', 5000)).resolves.toBeUndefined()
    vi.unstubAllGlobals()
  })

  it('rejects when the edge keeps serving the SPA fallback', async () => {
    vi.stubGlobal('fetch', async () => new Response('<title>DSH Platform</title>'))
    await expect(waitForEdge('/dsh/x/', 300)).rejects.toThrow('入口尚未就绪')
    vi.unstubAllGlobals()
  })
})

describe('useChangePassword', () => {
  it('clears the forced-change flag in the identity cache before navigation', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
    const { renderHook, act } = await import('@testing-library/react')
    const { createElement } = await import('react')
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    client.setQueryData(['me'], {
      user: { id: 'u', username: 'u', display_name: '', role: 'user', must_change_password: true },
    })
    apiMock.mockResolvedValueOnce(undefined)
    const wrapper = ({ children }: { children: unknown }) =>
      createElement(QueryClientProvider, { client }, children as never)
    const { result } = renderHook(() => useChangePassword(), { wrapper })
    await act(async () => {
      await result.current.mutateAsync({ current_password: 'OldPassword123', new_password: 'NewPassword123' })
    })
    expect(client.getQueryData(['me'])).toMatchObject({ user: { must_change_password: false } })
  })
})
