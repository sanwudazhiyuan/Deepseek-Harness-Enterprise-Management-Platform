/**
 * Cached project policy and the tool gate (spec §10.4, §13).
 *
 * The cache has three states, and the gate treats them differently on purpose:
 *
 * * **fresh** — the last successful snapshot; allowlist/denylist semantics as
 *   written.
 * * **stale** — a refresh failed but a good snapshot is still on hand. Keeps
 *   enforcing the last known policy rather than silently opening up.
 * * **empty** — nothing has ever loaded. Only the core read-only tools stay
 *   available so the agent can still look around; everything else is denied
 *   until a snapshot arrives (spec §16 failure table).
 *
 * The snapshot is written atomically next to a persistent home directory so a
 * restart starts from the last known policy instead of the empty state.
 */
import { mkdir, readFile, rename, writeFile } from 'node:fs/promises'
import { join } from 'node:path'

import type { ControlClient, PolicySnapshot } from './http'

/** Tools that stay usable before any policy has loaded: read-only, no shell. */
export const CORE_TOOLS: ReadonlySet<string> = new Set(['read', 'glob', 'grep', 'skill'])

export class PolicyStore {
  snapshot: PolicySnapshot | null = null
  stale = false
  lastRefreshAt: string | null = null

  constructor(
    private readonly dir: string,
    private readonly client: Pick<ControlClient, 'getPolicy'>,
  ) {}

  private get path(): string {
    return join(this.dir, 'policy.json')
  }

  /** Load the last good snapshot from disk; a corrupt file is ignored. */
  async loadCached(): Promise<void> {
    try {
      const payload = JSON.parse(await readFile(this.path, 'utf8')) as PolicySnapshot
      if (payload.schema_version === 1) this.snapshot = payload
    } catch {
      this.snapshot = null
    }
  }

  async refresh(): Promise<void> {
    try {
      const payload = await this.client.getPolicy()
      this.snapshot = payload
      this.stale = false
      this.lastRefreshAt = new Date().toISOString()
      await mkdir(this.dir, { recursive: true })
      // Write-then-rename: a crash mid-write must not leave half a snapshot
      // that the next boot would happily parse.
      const tmp = `${this.path}.tmp`
      await writeFile(tmp, JSON.stringify(payload), 'utf8')
      await rename(tmp, this.path)
    } catch {
      if (this.snapshot === null) await this.loadCached()
      this.stale = true
    }
  }

  isAllowed(tool: string): boolean {
    if (this.snapshot === null) return CORE_TOOLS.has(tool)
    const tools = this.snapshot.tools
    if (tools.mode === 'allowlist') return tools.allowed.includes(tool)
    return !tools.denied.includes(tool)
  }

  shouldArchiveSystemPrompts(): boolean {
    return this.snapshot?.archive.system_prompts === true
  }

  redactionPatterns(): string[] {
    return this.snapshot?.redaction.patterns ?? []
  }
}