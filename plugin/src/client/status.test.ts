import { describe, expect, it, vi, afterEach } from 'vitest'

import { fetchStatus, parsePublicId, stopInstance } from './status'

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('parsePublicId', () => {
  it('extracts the public id under the mount', () => {
    expect(parsePublicId('/dsh/0199abc/session/42')).toBe('0199abc')
    expect(parsePublicId('/dsh/0199abc/')).toBe('0199abc')
    expect(parsePublicId('/dsh/0199abc')).toBe('0199abc')
  })

  it('returns null off the mount', () => {
    expect(parsePublicId('/admin/users')).toBeNull()
    expect(parsePublicId('/dsh/')).toBeNull()
    expect(parsePublicId('/')).toBeNull()
  })
})

describe('fetchStatus', () => {
  it('reads the same-origin status endpoint for the mounted instance', async () => {
    vi.stubGlobal('window', { location: { pathname: '/dsh/0199abc/session/42' } })
    const calls: string[] = []
    vi.stubGlobal('fetch', async (url: string) => {
      calls.push(url)
      return new Response('{"public_id":"0199abc","queue":{"state":"none","position":null}}', {
        status: 200,
      })
    })

    const status = await fetchStatus()

    expect(calls).toEqual(['/api/portal/instances/0199abc/status'])
    expect(status?.public_id).toBe('0199abc')
  })

  it('returns null when the page is not under the mount', async () => {
    vi.stubGlobal('window', { location: { pathname: '/admin/users' } })
    expect(await fetchStatus()).toBeNull()
  })

  it('returns null when the platform answers with an error', async () => {
    vi.stubGlobal('window', { location: { pathname: '/dsh/0199abc/' } })
    vi.stubGlobal('fetch', async () => new Response('nope', { status: 503 }))
    expect(await fetchStatus()).toBeNull()
  })
})
describe('stopInstance', () => {
  it('posts the owner stop with the CSRF token', async () => {
    vi.stubGlobal('document', { cookie: 'dshp_session=x; dshp_csrf=token123' })
    const calls: Array<{ url: string; init: RequestInit | undefined }> = []
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      return new Response(null, { status: 202 })
    })

    await stopInstance('0199abc')

    expect(calls[0].url).toBe('/api/portal/instances/0199abc/stop')
    expect(calls[0].init?.method).toBe('POST')
    expect((calls[0].init?.headers as Record<string, string>)['X-CSRF-Token']).toBe('token123')
  })

  it('raises on a non-2xx answer so the UI can stay put', async () => {
    vi.stubGlobal('document', { cookie: '' })
    vi.stubGlobal('fetch', async () => new Response(null, { status: 403 }))
    await expect(stopInstance('0199abc')).rejects.toThrow('403')
  })
})
