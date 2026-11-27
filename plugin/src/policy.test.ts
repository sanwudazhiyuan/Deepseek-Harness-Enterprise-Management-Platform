import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { afterEach, describe, expect, it, vi } from 'vitest'

import type { PolicySnapshot } from './http'
import { CORE_TOOLS, PolicyStore } from './policy'

const snapshot: PolicySnapshot = {
  schema_version: 1,
  instance_id: 'i1',
  project: {
    id: 'p1',
    key: 'p',
    name: 'Project',
    quota: {
      period_start: '2026-11-01',
      token_limit: 1000,
      token_used: 100,
      quota_tokens: 100,
      reset_at: '2026-12-01T00:00:00Z',
    },
  },
  tools: { mode: 'allowlist', allowed: ['bash', 'read'], denied: [] },
  approval: { mode: 'ask', policy: {} },
  redaction: { patterns: [] },
  archive: { system_prompts: false },
  queue: { state: 'none', position: null, lease_session_id: null },
  generated_at: '2026-11-10T00:00:00Z',
}

let dir = ''

afterEach(async () => {
  if (dir) await rm(dir, { recursive: true, force: true })
  dir = ''
})

function clientFor(policy: PolicySnapshot | Error): never {
  return {
    getPolicy: vi.fn(async () => {
      if (policy instanceof Error) throw policy
      return policy
    }),
  } as never
}

async function store(policy: PolicySnapshot | Error, where?: string): Promise<PolicyStore> {
  dir = where ?? (await mkdtemp(join(tmpdir(), 'policy-')))
  return new PolicyStore(dir, clientFor(policy))
}

describe('PolicyStore', () => {
  it('allows only the allowlist once loaded', async () => {
    const policy = await store(snapshot)
    await policy.refresh()

    expect(policy.isAllowed('bash')).toBe(true)
    expect(policy.isAllowed('browser_use')).toBe(false)
    expect(policy.stale).toBe(false)
  })

  it('denies non-core tools before the first snapshot', async () => {
    const policy = await store(new Error('down'))
    await policy.refresh()

    expect(policy.isAllowed('bash')).toBe(false)
    expect(policy.isAllowed('read')).toBe(true)
    expect(policy.stale).toBe(true)
  })

  it('writes and reloads the last good snapshot', async () => {
    const policy = await store(snapshot)
    await policy.refresh()
    const cached = JSON.parse(await readFile(join(dir, 'policy.json'), 'utf8'))

    expect(cached.project.key).toBe('p')

    const reloaded = await store(new Error('down'), dir)
    await reloaded.loadCached()
    expect(reloaded.isAllowed('bash')).toBe(true)
  })

  it('keeps enforcing the cached policy when a refresh fails', async () => {
    const policy = await store(snapshot)
    await policy.refresh()
    ;(policy as unknown as { client: { getPolicy: () => Promise<never> } }).client.getPolicy =
      vi.fn(async () => {
        throw new Error('down')
      })

    await policy.refresh()

    expect(policy.stale).toBe(true)
    // Stale must not mean open: the last known allowlist still applies.
    expect(policy.isAllowed('bash')).toBe(true)
    expect(policy.isAllowed('browser_use')).toBe(false)
  })

  it('ignores a corrupt cache file', async () => {
    dir = await mkdtemp(join(tmpdir(), 'policy-'))
    await writeFile(join(dir, 'policy.json'), '{not json', 'utf8')
    const policy = new PolicyStore(dir, { getPolicy: vi.fn() } as never)

    await policy.loadCached()

    expect(policy.snapshot).toBeNull()
    expect(policy.isAllowed('bash')).toBe(false)
  })

  it('denylist mode allows unknown tools', async () => {
    const deny: PolicySnapshot = {
      ...snapshot,
      tools: { mode: 'denylist', allowed: [], denied: ['computer_use'] },
    }
    const policy = await store(deny)
    await policy.refresh()

    expect(policy.isAllowed('bash')).toBe(true)
    expect(policy.isAllowed('computer_use')).toBe(false)
  })

  it('exposes the redaction and archive switches', async () => {
    const configured: PolicySnapshot = {
      ...snapshot,
      redaction: { patterns: ['ghp_[A-Za-z0-9]+'] },
      archive: { system_prompts: true },
    }
    const policy = await store(configured)
    await policy.refresh()

    expect(policy.redactionPatterns()).toEqual(['ghp_[A-Za-z0-9]+'])
    expect(policy.shouldArchiveSystemPrompts()).toBe(true)
  })

  it('documents the core fallback set', () => {
    expect([...CORE_TOOLS].sort()).toEqual(['glob', 'grep', 'read', 'skill'])
  })
})