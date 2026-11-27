/**
 * Instance-side platform plugin (spec §10).
 *
 * Runs inside each dsh container and does four things, none of which may
 * block an agent turn:
 *
 * 1. keep a policy snapshot fresh and enforce the project tool allowlist;
 * 2. buffer normalized session events per session and ship them in batches,
 *    spooling to disk when the platform is unreachable;
 * 3. heartbeat and release the turn lease the gateway created;
 * 4. report its own health for the client panel.
 *
 * dsh's Cordis context and event names are supplied by the host at runtime and
 * are not part of this package's dependencies, so the two listener signatures
 * are the only places that describe host shapes. They are localized here
 * rather than weakening the project's type checking.
 */
import type { Context } from '@deepseek-ai/cordis'
import Schema from '@deepseek-ai/schemastery'

import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'

import { loadRuntimeEnv } from './config'
import { normalizeEvent, type NormalizedEvent } from './events'
import { ControlClient } from './http'
import { LeaseController } from './lease'
import { PolicyStore } from './policy'
import { compileRedactors } from './redact'
import { Spool } from './spool'

export const name = 'platform-agent'

export const Config = Schema.object({
  projectKey: Schema.string().required(),
  projectName: Schema.string().default(''),
})

type NoIndex<T> = { [K in keyof T as string extends K ? never : K]: T[K] }

export type PluginConfig = NoIndex<Schemastery.TypeT<typeof Config>>

// Compile-time guard: keeps the apply() parameter in sync with the schema.
type Equal<A, B> = [A] extends [B] ? ([B] extends [A] ? true : false) : false
type Assert<T extends true> = T
type _ApplyConfigMatchesSchema = Assert<Equal<Parameters<typeof apply>[1], PluginConfig>>

/** How often buffered events are shipped while a session is quiet. */
const FLUSH_INTERVAL_MS = 500
/** Events per batch; a long turn flushes early at this size. */
const MAX_BATCH_EVENTS = 50
/** Total on-disk spool budget. */
const SPOOL_BYTES = 100 * 1024 * 1024
/** Plugin liveness report interval. */
const STATUS_INTERVAL_MS = 60_000

interface SessionEvent {
  type: string
  seq: number
  time: number
  data: Record<string, unknown>
}

/** The host's tool-execution context; only the name is used here. */
interface ToolExecution {
  name: string
}

export function apply(ctx: Context, _config: PluginConfig): void {
  const env = loadRuntimeEnv()
  const client = new ControlClient(env)
  const platformDir = join(env.homeDir, 'platform')
  const policy = new PolicyStore(platformDir, client)
  const spool = new Spool(join(platformDir, 'spool'), SPOOL_BYTES)
  const leases = new LeaseController(client)
  const buffers = new Map<string, NormalizedEvent[]>()
  let lastIngestAt: string | null = null

  // Startup is asynchronous on purpose: the agent must be usable before the
  // first policy refresh completes, and the gate's empty state is safe.
  void (async () => {
    await mkdir(platformDir, { recursive: true })
    await policy.loadCached()
    await policy.refresh()
    await spool.drain((payload) => client.postEvents(payload))
  })()

  const refreshTimer = setInterval(() => {
    void policy.refresh()
  }, env.policyRefreshMs)

  const statusTimer = setInterval(() => {
    void client.postStatus({
      plugin_version: '1.0.0',
      policy_schema_version: policy.snapshot?.schema_version ?? null,
      policy_stale: policy.stale,
      spool_depth: 0,
      spool_dropped_total: spool.dropped,
      last_ingest_at: lastIngestAt,
      last_policy_refresh_at: policy.lastRefreshAt,
    })
  }, STATUS_INTERVAL_MS)
  refreshTimer.unref?.()
  statusTimer.unref?.()

  async function flush(sessionId: string): Promise<void> {
    const queued = buffers.get(sessionId)
    if (queued === undefined || queued.length === 0) return
    const events = queued.splice(0, queued.length)
    const payload = {
      schema_version: 1,
      instance_id: env.instanceId,
      session_id: sessionId,
      batch_id: randomUUID(),
      events,
    }
    if (await client.postEvents(payload)) {
      lastIngestAt = new Date().toISOString()
      // The platform answered: a previously spooled backlog can go now.
      await spool.drain((pending) => client.postEvents(pending))
      return
    }
    await spool.append(payload)
  }

  const flushTimer = setInterval(() => {
    for (const sessionId of buffers.keys()) void flush(sessionId)
  }, FLUSH_INTERVAL_MS)
  flushTimer.unref?.()

  ctx.effect(() => () => {
    clearInterval(refreshTimer)
    clearInterval(statusTimer)
    clearInterval(flushTimer)
    leases.stopTimer()
  })

  // dsh augments Cordis's event map with its own names; this bundle does not
  // depend on the packages that augment it, so the two host listeners go
  // through one width-typed adapter instead of scattering casts.
  const hostOn = ctx.on.bind(ctx) as (
    name: string,
    listener: (...args: never[]) => unknown,
  ) => void

  hostOn('session/event', (session: { header: { id: unknown } }, event: SessionEvent) => {
    const sessionId = String(session.header.id)
    const normalized = normalizeEvent(
      event,
      policy.shouldArchiveSystemPrompts(),
      compileRedactors(policy.redactionPatterns()),
    )
    if (normalized !== null) {
      const queue = buffers.get(sessionId) ?? []
      queue.push(normalized)
      buffers.set(sessionId, queue)
      if (queue.length >= MAX_BATCH_EVENTS) void flush(sessionId)
    }
    if (event.type === 'turn/start') {
      leases.start(sessionId, Number((event.data as { turn?: number }).turn ?? 0))
    }
    if (event.type === 'turn/end') {
      const turn = Number((event.data as { turn?: number }).turn ?? 0)
      // Flush before releasing: the release frees the slot, and the final
      // events of the turn belong to it.
      void flush(sessionId).then(() => leases.end(sessionId, turn))
    }
  })

  hostOn('tools/pre-execute', async (exec: ToolExecution, next: () => unknown) => {
    if (policy.isAllowed(exec.name)) return next()
    return {
      kind: 'deny',
      reason: `tool "${exec.name}" is not enabled for this project`,
      info: { code: 'TOOL_NOT_ALLOWED' },
    }
  })
}