import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError, api } from './client'

const STATUS_TEXT: Record<number, string> = {
  200: 'OK',
  204: 'No Content',
  205: 'Reset Content',
  404: 'Not Found',
  502: 'Bad Gateway',
}

type FakeResponse = Response & {
  json: ReturnType<typeof vi.fn>
  text: ReturnType<typeof vi.fn>
}

type FakeOptions = {
  status?: number
  statusText?: string
  contentType?: string | null
  body?: string
  payload?: unknown
  jsonRejects?: boolean
}

function fakeResponse(options: FakeOptions = {}): FakeResponse {
  const status = options.status ?? 200
  const contentType = options.contentType === undefined ? 'application/json' : options.contentType
  const body = options.body ?? (options.payload === undefined ? '' : JSON.stringify(options.payload))
  const headers = new Headers()
  if (contentType !== null) headers.set('Content-Type', contentType)

  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: options.statusText ?? STATUS_TEXT[status] ?? 'Error',
    headers,
    json: vi.fn(() =>
      options.jsonRejects === true
        ? Promise.reject(new SyntaxError('Unexpected token < in JSON'))
        : Promise.resolve(options.payload),
    ),
    text: vi.fn(() => Promise.resolve(body)),
  } as unknown as FakeResponse
}

function bodylessResponse(status: number): FakeResponse {
  const fail = () => {
    throw new Error('body must not be read on a no-content response')
  }
  return {
    ok: true,
    status,
    statusText: STATUS_TEXT[status] ?? 'No Content',
    headers: new Headers({ 'Content-Type': 'application/json' }),
    json: vi.fn(fail),
    text: vi.fn(fail),
  } as unknown as FakeResponse
}

function stubFetch(response: Response): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn().mockResolvedValue(response)
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

function fetchInit(fetchMock: ReturnType<typeof vi.fn>): RequestInit {
  const call = fetchMock.mock.calls[0]
  if (call === undefined) throw new Error('fetch was not called')
  return (call[1] ?? {}) as RequestInit
}

function sentHeaders(fetchMock: ReturnType<typeof vi.fn>): Headers {
  return new Headers(fetchInit(fetchMock).headers)
}

function clearCookies() {
  document.cookie = 'dshp_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/'
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  clearCookies()
})

describe('api', () => {
  it('returns parsed JSON and sends the expected request metadata', async () => {
    const fetchMock = stubFetch(fakeResponse({ payload: { hello: 'world' } }))

    await expect(api<{ hello: string }>('/api/things')).resolves.toEqual({ hello: 'world' })

    expect(fetchMock.mock.calls[0]![0]).toBe('/api/things')
    expect(sentHeaders(fetchMock).get('Accept')).toBe('application/json')
    expect(fetchInit(fetchMock).credentials).toBe('same-origin')
  })

  it.each([204, 205])('resolves to undefined for %i without reading the body', async (status) => {
    const response = bodylessResponse(status)
    stubFetch(response)

    await expect(api('/api/things/1', { method: 'DELETE' })).resolves.toBeUndefined()

    expect(response.text).not.toHaveBeenCalled()
    expect(response.json).not.toHaveBeenCalled()
  })

  it('resolves to undefined for a successful HEAD without reading the body', async () => {
    const response = bodylessResponse(200)
    stubFetch(response)

    await expect(api('/api/things/1', { method: 'HEAD' })).resolves.toBeUndefined()

    expect(response.text).not.toHaveBeenCalled()
    expect(response.json).not.toHaveBeenCalled()
  })

  it('throws ApiError mapped from the error envelope', async () => {
    stubFetch(
      fakeResponse(
        { status: 404, payload: { error: { code: 'not_found', message: 'missing', request_id: 'req-1' } } },
      ),
    )

    const error = (await api('/api/things/404').catch((e: unknown) => e)) as ApiError

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(404)
    expect(error.code).toBe('not_found')
    expect(error.message).toBe('missing')
    expect(error.requestId).toBe('req-1')
  })

  it('falls back to the status text for a non-JSON error body', async () => {
    stubFetch(fakeResponse({ status: 502, jsonRejects: true }))

    const error = (await api('/api/broken').catch((e: unknown) => e)) as ApiError

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(502)
    expect(error.code).toBe('unknown')
    expect(error.message).toBe('Bad Gateway')
    expect(error.requestId).toBeUndefined()
  })

  it('throws ApiError invalid_response for an empty 200 body', async () => {
    stubFetch(fakeResponse({ status: 200, body: '' }))

    const error = (await api('/api/things').catch((e: unknown) => e)) as ApiError

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(200)
    expect(error.code).toBe('invalid_response')
  })

  it('throws ApiError invalid_response for a non-JSON 200 response', async () => {
    stubFetch(fakeResponse({ status: 200, contentType: 'text/html', body: '<html></html>' }))

    const error = (await api('/api/things').catch((e: unknown) => e)) as ApiError

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(200)
    expect(error.code).toBe('invalid_response')
    expect(error.message).toContain('text/html')
  })

  it('throws ApiError invalid_response when the success Content-Type is missing', async () => {
    stubFetch(fakeResponse({ status: 200, contentType: null, body: '{"ok":true}' }))

    const error = (await api('/api/things').catch((e: unknown) => e)) as ApiError

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(200)
    expect(error.code).toBe('invalid_response')
    expect(error.message).toContain('(missing)')
  })

  it('wraps network failures in ApiError with status 0', async () => {
    const fetchMock = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'))
    vi.stubGlobal('fetch', fetchMock)

    const error = (await api('/api/things').catch((e: unknown) => e)) as ApiError

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(0)
    expect(error.code).toBe('network_error')
    expect(error.message).toBe('Failed to fetch')
  })

  it('sends the CSRF header on a POST when the cookie is present', async () => {
    document.cookie = 'dshp_csrf=abc123; path=/'
    const setSpy = vi.spyOn(Headers.prototype, 'set')
    const fetchMock = stubFetch(fakeResponse({ payload: { ok: true } }))

    await api('/api/things', { method: 'POST', body: JSON.stringify({ a: 1 }) })

    expect(sentHeaders(fetchMock).get('X-CSRF-Token')).toBe('abc123')
    expect(setSpy.mock.calls).toContainEqual(['X-CSRF-Token', 'abc123'])
  })

  it('does not send the CSRF header on a GET', async () => {
    document.cookie = 'dshp_csrf=abc123; path=/'
    const fetchMock = stubFetch(fakeResponse({ payload: { ok: true } }))

    await api('/api/things', { method: 'GET' })

    expect(sentHeaders(fetchMock).get('X-CSRF-Token')).toBeNull()
  })

  it('does not send the CSRF header when the cookie is absent', async () => {
    const fetchMock = stubFetch(fakeResponse({ payload: { ok: true } }))

    await api('/api/things', { method: 'POST', body: JSON.stringify({ a: 1 }) })

    expect(sentHeaders(fetchMock).get('X-CSRF-Token')).toBeNull()
  })

  it('sets Content-Type: application/json for a string body only', async () => {
    const postMock = stubFetch(fakeResponse({ payload: { ok: true } }))
    await api('/api/things', { method: 'POST', body: JSON.stringify({ a: 1 }) })
    expect(sentHeaders(postMock).get('Content-Type')).toBe('application/json')

    const getMock = stubFetch(fakeResponse({ payload: { ok: true } }))
    await api('/api/things', { method: 'GET' })
    expect(sentHeaders(getMock).get('Content-Type')).toBeNull()
  })

  it('leaves Content-Type to the browser for FormData bodies', async () => {
    const form = new FormData()
    form.append('name', 'value')
    const fetchMock = stubFetch(fakeResponse({ payload: { ok: true } }))

    await api('/api/upload', { method: 'POST', body: form })

    expect(sentHeaders(fetchMock).get('Content-Type')).toBeNull()
  })

  it('preserves a caller-supplied Content-Type', async () => {
    const fetchMock = stubFetch(fakeResponse({ payload: { ok: true } }))

    await api('/api/token', {
      method: 'POST',
      body: 'a=1&b=2',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    })

    expect(sentHeaders(fetchMock).get('Content-Type')).toBe('application/x-www-form-urlencoded')
  })
})