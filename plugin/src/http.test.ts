import { createHmac } from 'node:crypto'
import { describe, expect, it, vi } from 'vitest'

import type { RuntimeEnv } from './config'
import { ControlClient } from './http'

const env: RuntimeEnv = {
  controlUrl: 'http://platform-api:8001',
  leaseUrl: 'http://llm-gateway:8002',
  instanceId: 'i1',
  instanceToken: 'dshp_token',
  instanceSecret: 'secret',
  projectKey: 'p',
  policyRefreshMs: 60000,
  homeDir: '/tmp/dsh',
}

function client(fetchImpl: unknown): ControlClient {
  return new ControlClient(env, fetchImpl as typeof fetch)
}

describe('ControlClient', () => {
  it('signs the exact JSON body', async () => {
    const calls: RequestInit[] = []
    const fetchImpl = vi.fn(async (_url: string, init: RequestInit) => {
      calls.push(init)
      return new Response('{"ok":true}', { status: 200 })
    })
    const ok = await client(fetchImpl).postEvents({ schema_version: 1, events: [] })

    expect(ok).toBe(true)
    const body = calls[0].body as Uint8Array
    const expected = createHmac('sha256', 'secret').update(body).digest('hex')
    const headers = calls[0].headers as Record<string, string>
    expect(headers['X-Platform-Signature']).toBe(expected)
    expect(headers.Authorization).toBe('Bearer dshp_token')
  })

  it('returns false on a non-2xx response', async () => {
    const fetchImpl = vi.fn(async () => new Response('no', { status: 500 }))
    expect(await client(fetchImpl).postEvents({})).toBe(false)
  })

  it('returns false when the transport throws', async () => {
    const fetchImpl = vi.fn(async () => {
      throw new Error('offline')
    })
    expect(await client(fetchImpl).postEvents({})).toBe(false)
  })

  it('fetches policy with the bearer only', async () => {
    const fetchImpl = vi.fn(async () => new Response('{"schema_version":1}', { status: 200 }))
    const policy = await client(fetchImpl).getPolicy()

    expect(policy).toEqual({ schema_version: 1 })
    const init = (fetchImpl.mock.calls[0] as unknown[])[1] as RequestInit
    const headers = init.headers as Record<string, string>
    expect(headers.Authorization).toBe('Bearer dshp_token')
    expect(headers['X-Platform-Signature']).toBeUndefined()
  })

  it('rejects an unsupported policy schema', async () => {
    const fetchImpl = vi.fn(async () => new Response('{"schema_version":2}', { status: 200 }))
    await expect(client(fetchImpl).getPolicy()).rejects.toThrow(/unsupported policy schema/)
  })

  it('signs lease requests against the lease URL', async () => {
    const urls: string[] = []
    const fetchImpl = vi.fn(async (url: string) => {
      urls.push(url)
      return new Response('{"ok":true,"lease_state":"none"}', { status: 200 })
    })
    const result = await client(fetchImpl).heartbeat({ session_id: 's' })

    expect(result).toEqual({ ok: true, lease_state: 'none' })
    expect(urls[0]).toBe('http://llm-gateway:8002/internal/leases/heartbeat')
  })
})