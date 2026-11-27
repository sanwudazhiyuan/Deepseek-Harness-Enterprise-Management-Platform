export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
    public readonly requestId?: string,
    /**
     * Optional structured context from the server. A delete conflict carries
     * the per-table reference counts / pinning skills here so the UI can
     * explain exactly why the action was refused.
     */
    public readonly detail?: Record<string, unknown>,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

type ErrorEnvelope = {
  error?: {
    code?: string
    message?: string
    request_id?: string
    detail?: Record<string, unknown>
  }
}

const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS'])
const NO_CONTENT_STATUSES = new Set([204, 205])
const JSON_CONTENT_TYPE = /^application\/(?:[a-z0-9.+-]+\+)?json\b/i

function csrfToken(): string | undefined {
  return document.cookie
    .split('; ')
    .find((row) => row.startsWith('dshp_csrf='))
    ?.split('=')[1]
}

function isJsonContentType(value: string | null): boolean {
  return value !== null && JSON_CONTENT_TYPE.test(value)
}

function parseJsonBody<T>(response: Response, text: string): T {
  try {
    return JSON.parse(text) as T
  } catch {
    throw new ApiError(
      response.status,
      'invalid_response',
      `Response body is not valid JSON (HTTP ${response.status})`,
    )
  }
}

/**
 * Browser-side wrapper around the control-plane HTTP API.
 *
 * The backend answers non-2xx responses with an error envelope
 * (`{"error": {"code", "message", "request_id"}}`) and successful
 * responses with JSON, except `204`/`205 No Content` and `HEAD`
 * responses, which have no body.
 */
export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  headers.set('Accept', 'application/json')
  if (typeof init.body === 'string' && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  const method = (init.method ?? 'GET').toUpperCase()
  if (!SAFE_METHODS.has(method)) {
    const token = csrfToken()
    if (token !== undefined) headers.set('X-CSRF-Token', token)
  }

  let response: Response
  try {
    response = await fetch(path, { ...init, headers, credentials: 'same-origin' })
  } catch (cause) {
    throw new ApiError(
      0,
      'network_error',
      cause instanceof Error ? cause.message : 'Network request failed',
    )
  }

  if (!response.ok) {
    const body = (await response.json().catch(() => ({}))) as ErrorEnvelope | null
    const err = body?.error ?? {}
    throw new ApiError(
      response.status,
      err.code ?? 'unknown',
      err.message ?? response.statusText,
      err.request_id,
      err.detail,
    )
  }

  if (NO_CONTENT_STATUSES.has(response.status) || method === 'HEAD') {
    return undefined as T
  }

  const contentType = response.headers.get('Content-Type')
  if (!isJsonContentType(contentType)) {
    throw new ApiError(
      response.status,
      'invalid_response',
      `Expected a JSON response, got content-type ${contentType ?? '(missing)'} (HTTP ${response.status})`,
    )
  }

  const text = await response.text()
  return parseJsonBody<T>(response, text)
}