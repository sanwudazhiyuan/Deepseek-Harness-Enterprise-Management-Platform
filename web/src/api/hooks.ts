import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { api } from './client'
import type { PortalProject, UserView } from './types'

export function useMe() {
  return useQuery({
    queryKey: ['me'],
    queryFn: () => api<{ user: UserView }>('/api/auth/me'),
    retry: false,
    staleTime: 30_000,
  })
}

export function useLogin() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: { username: string; password: string }) =>
      api<{ user: UserView; csrf_token: string; must_change_password: boolean }>(
        '/api/auth/login',
        { method: 'POST', body: JSON.stringify(body) },
      ),
    onSuccess: (data) => {
      // Seed the identity cache before navigating: the pre-login query is in
      // an error state, and the route guard would otherwise bounce a freshly
      // authenticated user back to the login page.
      client.setQueryData(['me'], { user: data.user })
      void client.invalidateQueries({ queryKey: ['me'] })
    },
  })
}

export function useLogout() {
  const client = useQueryClient()
  const navigate = useNavigate()
  return useMutation({
    mutationFn: () => api<void>('/api/auth/logout', { method: 'POST' }),
    onSuccess: () => {
      // AuthProvider stays mounted for the whole session, so the identity
      // observer never remounts on logout: clearing the cache (or removing
      // just ['me']) detaches the query but leaves the previous user rendered,
      // and setQueryData(['me'], undefined) is a no-op in v5. Navigation is
      // therefore explicit; clear() only wipes the previous user's pages so
      // none of them can be shown to the next session.
      client.clear()
      navigate('/login', { replace: true })
    },
  })
}

export function useChangePassword() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (body: { current_password: string; new_password: string }) =>
      api<void>('/api/auth/change-password', { method: 'POST', body: JSON.stringify(body) }),
    onSuccess: () => {
      // The route guard reads the cached identity immediately after the
      // redirect; invalidating alone leaves the stale must_change_password
      // flag in place and bounces the user back to this page (reported as
      // "have to change the password twice"). Patch the cache first.
      client.setQueryData<{ user: UserView } | undefined>(['me'], (old) =>
        old === undefined ? old : { user: { ...old.user, must_change_password: false } },
      )
      void client.invalidateQueries({ queryKey: ['me'] })
    },
  })
}

export function usePortalProjects() {
  return useQuery({
    queryKey: ['portal', 'projects'],
    queryFn: () => api<{ items: PortalProject[] }>('/api/portal/projects'),
  })
}

export interface OpenProjectResult {
  public_id: string
  state: string
  // 202 (fresh provisioning) carries a poll URL; 200 (already running)
  // carries the instance URL and a null status_url.
  status_url: string | null
  url?: string
}

export function useOpenProject() {
  const client = useQueryClient()
  return useMutation({
    mutationFn: (projectId: string) =>
      api<OpenProjectResult>(`/api/portal/projects/${projectId}/open`, { method: 'POST' }),
    onSuccess: () => void client.invalidateQueries({ queryKey: ['portal', 'projects'] }),
  })
}

/**
 * Poll the portal status endpoint until the instance is running.
 *
 * Provisioning is asynchronous (202 + status_url); the caller navigates to
 * the instance only once the container is up, so the dsh UI load never races
 * startup. The status payload nests the instance under ``instance``.
 */
export async function waitForInstance(statusUrl: string, timeoutMs = 120_000): Promise<string> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const status = await api<{
      public_id: string
      instance: { state: string; error: { detail: string | null } | null }
    }>(statusUrl)
    if (status.instance.state === 'running') return status.public_id
    if (status.instance.state === 'error') {
      throw new Error(status.instance.error?.detail || '实例启动失败，请稍后重试')
    }
    await new Promise((resolve) => setTimeout(resolve, 2000))
  }
  throw new Error('实例启动超时')
}

/**
 * Wait until the edge actually serves the dsh UI at the instance URL.
 *
 * The instance flips to "running" before Traefik has applied the freshly
 * written route. Navigating immediately then hits the SPA fallback, which
 * bounces the browser back to the portal — so the caller probes the edge
 * until it returns the dsh shell instead of the platform's index.html.
 */
export async function waitForEdge(openUrl: string, timeoutMs = 60_000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const response = await fetch(openUrl, {
        credentials: 'same-origin',
        headers: { Accept: 'text/html' },
        // A cached SPA index would keep answering after the route is live.
        cache: 'no-store',
      })
      if (response.ok) {
        const text = await response.text()
        if (text.includes('DeepSeek Harness')) return
      }
    } catch {
      // Edge not reachable yet; retry until the deadline.
    }
    await new Promise((resolve) => setTimeout(resolve, 1000))
  }
  throw new Error('实例已启动，但平台入口尚未就绪，请稍后重试')
}