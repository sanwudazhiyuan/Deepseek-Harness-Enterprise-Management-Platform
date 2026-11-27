/**
 * Same-origin status reader for the client panel (spec §10.5).
 *
 * The browser never holds an instance token: it asks the platform API for the
 * running instance's status through the normal session cookie, exactly like
 * the portal does. The mount path is the only thing that identifies which
 * instance the page belongs to.
 */
export interface StatusPayload {
  public_id: string
  project: { id: string; key: string; name: string }
  quota: {
    period_start: string
    token_limit: number | null
    token_used: number
    reset_at: string
  }
  queue: { state: string; position: number | null }
  instance: {
    state: string
    started_at: string | null
    error: { code: string; detail: string } | null
  }
  links: { portal: string; open: string }
}

/** Extract the instance public id from a `/dsh/<public_id>/...` path. */
export function parsePublicId(pathname: string): string | null {
  const match = /^\/dsh\/([^/]+)(?:\/|$)/.exec(pathname)
  return match?.[1] ?? null
}

/** Cookie-backed CSRF token, mirroring the SPA's api client. */
function csrfToken(): string | undefined {
  const cookie = typeof document === 'undefined' ? '' : document.cookie
  return cookie
    .split('; ')
    .find((row) => row.startsWith('dshp_csrf='))
    ?.split('=')[1]
}

/**
 * Stop the mounted instance, as the owner.
 *
 * The same-origin stop endpoint is owner-scoped; the browser authenticates
 * with the platform session cookie and the double-submit CSRF token, exactly
 * like the portal does. Used by the "return to portal" action.
 */
export async function stopInstance(publicId: string): Promise<void> {
  const headers: Record<string, string> = { Accept: 'application/json' }
  const token = csrfToken()
  if (token !== undefined) headers['X-CSRF-Token'] = token
  const response = await fetch(`/api/portal/instances/${publicId}/stop`, {
    method: 'POST',
    credentials: 'same-origin',
    headers,
  })
  if (!response.ok) {
    throw new Error(`停止实例失败（HTTP ${response.status}）`)
  }
}

export async function fetchStatus(): Promise<StatusPayload | null> {
  const publicId = parsePublicId(window.location.pathname)
  if (publicId === null) return null
  try {
    const response = await fetch(`/api/portal/instances/${publicId}/status`, {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    })
    if (!response.ok) return null
    return (await response.json()) as StatusPayload
  } catch {
    // The panel is decoration; a failed read shows "loading" rather than an
    // error dialog in the middle of the user's session.
    return null
  }
}