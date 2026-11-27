/**
 * Signed HTTP client for the platform's internal endpoints.
 *
 * Two credentials are always presented: the instance bearer identifies the
 * container, and an HMAC-SHA256 over the exact body bytes proves the request
 * came from that instance (spec §10.5). The signature is computed over the
 * *compressed* body when gzip is used, so the server verifies what it receives.
 *
 * `fetch` is injected so the plugin can be tested without a network and so a
 * deployment can supply its own transport (proxy, agent keep-alive).
 */
import { createHmac } from 'node:crypto'
import { gzipSync } from 'node:zlib'

import type { RuntimeEnv } from './config'

export interface PolicySnapshot {
  schema_version: number
  instance_id: string
  project: {
    id: string
    key: string
    name: string
    quota: {
      period_start: string
      token_limit: number | null
      token_used: number
      quota_tokens: number
      reset_at: string
    }
  }
  tools: { mode: 'allowlist' | 'denylist'; allowed: string[]; denied: string[] }
  approval: { mode: string; policy: Record<string, unknown> }
  redaction: { patterns: string[] }
  archive: { system_prompts: boolean }
  queue: { state: string; position: number | null; lease_session_id: string | null }
  generated_at: string
}

export type FetchLike = typeof fetch

/** Bodies above this size are gzipped; below it the copy costs more than it saves. */
const GZIP_THRESHOLD = 64 * 1024

export class ControlClient {
  constructor(
    private readonly env: RuntimeEnv,
    private readonly fetchImpl: FetchLike = fetch,
  ) {}

  private sign(body: Uint8Array): string {
    return createHmac('sha256', this.env.instanceSecret).update(body).digest('hex')
  }

  private signedRequest(path: string, payload: unknown): Promise<Response> {
    const raw = Buffer.from(JSON.stringify(payload))
    const compressed = raw.length > GZIP_THRESHOLD ? gzipSync(raw) : raw
    return this.fetchImpl(`${this.env.controlUrl}${path}`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${this.env.instanceToken}`,
        'X-Platform-Signature': this.sign(compressed),
        'Content-Type': 'application/json',
        ...(compressed === raw ? {} : { 'Content-Encoding': 'gzip' }),
      },
      body: compressed,
    })
  }

  /** Fire-and-forget ingest: a failure is reported, never thrown. */
  async postEvents(payload: unknown): Promise<boolean> {
    try {
      const response = await this.signedRequest('/internal/ingest/events', payload)
      return response.ok
    } catch {
      return false
    }
  }

  async postStatus(payload: unknown): Promise<boolean> {
    try {
      const response = await this.signedRequest(
        `/internal/instances/${this.env.instanceId}/status`,
        payload,
      )
      return response.ok
    } catch {
      return false
    }
  }

  /** The policy snapshot is read-only and carries no signature (a GET). */
  async getPolicy(): Promise<PolicySnapshot> {
    const response = await this.fetchImpl(
      `${this.env.controlUrl}/internal/instances/${this.env.instanceId}/policy`,
      { headers: { Authorization: `Bearer ${this.env.instanceToken}` } },
    )
    if (!response.ok) throw new Error(`policy fetch failed: ${response.status}`)
    const payload = (await response.json()) as PolicySnapshot
    if (payload.schema_version !== 1) throw new Error('unsupported policy schema')
    return payload
  }

  private async leaseRequest(path: string, payload: unknown): Promise<Response> {
    const body = Buffer.from(JSON.stringify(payload))
    return this.fetchImpl(`${this.env.leaseUrl}${path}`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${this.env.instanceToken}`,
        'X-Platform-Signature': this.sign(body),
        'Content-Type': 'application/json',
      },
      body,
    })
  }

  async heartbeat(payload: unknown): Promise<unknown> {
    const response = await this.leaseRequest('/internal/leases/heartbeat', payload)
    if (!response.ok) throw new Error(`heartbeat failed: ${response.status}`)
    return response.json()
  }

  /** Release is best effort: the lease expires on its own if this fails. */
  async release(payload: unknown): Promise<void> {
    await this.leaseRequest('/internal/leases/release', payload)
  }
}