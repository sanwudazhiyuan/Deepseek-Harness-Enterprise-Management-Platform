import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { Config, apply, name } from './index'

const POLICY = {
  schema_version: 1,
  instance_id: 'i1',
  project: {
    id: 'p1',
    key: 'p',
    name: 'Project',
    quota: {
      period_start: '2026-11-01',
      token_limit: 1000,
      token_used: 0,
      quota_tokens: 0,
      reset_at: '2026-12-01T00:00:00Z',
    },
  },
  tools: { mode: 'allowlist', allowed: ['bash'], denied: [] },
  approval: { mode: 'ask', policy: {} },
  redaction: { patterns: [] },
  archive: { system_prompts: false },
  queue: { state: 'none', position: null, lease_session_id: null },
  generated_at: '2026-11-10T00:00:00Z',
}

type Listener = (...args: any[]) => unknown

function fakeContext(): {
  listeners: Map<string, Listener>
  disposers: Array<() => void>
  ctx: never
} {
  const listeners = new Map<string, Listener>()
  const disposers: Array<() => void> = []
  const ctx = {
    on: (eventName: string, listener: Listener) => {
      listeners.set(eventName, listener)
    },
    effect: (factory: () => () => void) => {
      disposers.push(factory())
    },
  }
  return { listeners, disposers, ctx: ctx as never }
}

let home = ''

beforeEach(async () => {
  home = await mkdtemp(join(tmpdir(), 'plugin-home-'))
  process.env.DSH_PLATFORM_CONTROL_URL = 'http://platform-api:8001'
  process.env.DSH_PLATFORM_LEASE_URL = 'http://llm-gateway:8002'
  process.env.DSH_PLATFORM_INSTANCE_ID = 'i1'
  process.env.DSH_PLATFORM_INSTANCE_TOKEN = 'token'
  process.env.DSH_PLATFORM_INSTANCE_SECRET = 'secret'
  process.env.DSH_HOME = home
})

afterEach(async () => {
  vi.unstubAllGlobals()
  // The plugin's startup refresh and flush timers can still be writing when
  // the test ends; retry the removal instead of failing on ENOTEMPTY.
  await rm(home, { recursive: true, force: true, maxRetries: 10, retryDelay: 20 })
})

describe('plugin', () => {
  it('exports a stable name and schema', () => {
    expect(name).toBe('platform-agent')
    expect(Config({ projectKey: 'p', projectName: 'P' })).toEqual({
      projectKey: 'p',
      projectName: 'P',
    })
    expect(() => Config({})).toThrow(/projectKey/)
  })

  it('denies a tool outside the project allowlist and permits one inside it', async () => {
    const posted: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        posted.push(url)
        if (url.endsWith('/policy')) return new Response(JSON.stringify(POLICY), { status: 200 })
        return new Response('{"ok":true}', { status: 200 })
      }),
    )
    const { listeners, ctx } = fakeContext()
    apply(ctx, { projectKey: 'p', projectName: 'P' })
    await vi.waitFor(() => expect(listeners.has('tools/pre-execute')).toBe(true))
    // Give the startup refresh a turn to install the allowlist.
    await vi.waitFor(() => expect(posted.some((url) => url.endsWith('/policy'))).toBe(true))

    const gate = listeners.get('tools/pre-execute')!
    const next = vi.fn(() => 'executed')
    await expect(gate({ name: 'bash' }, next)).resolves.toBe('executed')
    await expect(gate({ name: 'browser_use' }, next)).resolves.toEqual({
      kind: 'deny',
      reason: 'tool "browser_use" is not enabled for this project',
      info: { code: 'TOOL_NOT_ALLOWED' },
    })
  })

  it('batches session events and ships them at turn end', async () => {
    const bodies: unknown[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/policy')) return new Response(JSON.stringify(POLICY), { status: 200 })
        if (url.endsWith('/internal/ingest/events') && init?.body !== undefined) {
          bodies.push(JSON.parse(String(init.body)))
          return new Response('{"ok":true}', { status: 200 })
        }
        return new Response('{"ok":true}', { status: 200 })
      }),
    )
    const { listeners, ctx } = fakeContext()
    apply(ctx, { projectKey: 'p', projectName: 'P' })
    await vi.waitFor(() => expect(listeners.has('session/event')).toBe(true))

    const session = { header: { id: 's-1' } }
    const emit = listeners.get('session/event')!
    emit(session, { type: 'turn/start', seq: 1, time: 0, data: { turn: 1 } })
    emit(session, {
      type: 'user/message',
      seq: 2,
      time: 0,
      data: { content: [{ type: 'text', text: 'hi' }] },
    })
    emit(session, { type: 'turn/end', seq: 3, time: 0, data: { turn: 1 } })

    await vi.waitFor(() => expect(bodies.length).toBeGreaterThan(0))
    const batch = bodies[0] as { session_id: string; events: Array<{ type: string }> }
    expect(batch.session_id).toBe('s-1')
    expect(batch.events.map((event) => event.type)).toEqual([
      'turn/start',
      'user/message',
      'turn/end',
    ])
  })
})