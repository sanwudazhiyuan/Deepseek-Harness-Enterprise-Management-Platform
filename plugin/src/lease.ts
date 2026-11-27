/**
 * Turn lease heartbeat and release (spec §9.3, §10.5).
 *
 * A lease is created by the gateway on the first model request of a session;
 * the plugin only keeps it alive while the turn runs and gives it back at the
 * end. Both calls are advisory in one direction only: a failed heartbeat is
 * harmless (the gateway expires the lease after its window), but the release
 * is still attempted because it frees the slot immediately instead of after
 * the window.
 *
 * A turn that makes no model call produces no lease, so `heartbeat` returning
 * `lease_state: "none"` is a normal answer, not an error.
 */
import type { ControlClient } from './http'

/** Heartbeat interval; the gateway's expiry window is three times this. */
export const HEARTBEAT_MS = 30_000

export class LeaseController {
  private timer: ReturnType<typeof setInterval> | null = null
  private sessionId: string | null = null
  private turn = 0

  constructor(
    private readonly client: Pick<ControlClient, 'heartbeat' | 'release'>,
  ) {}

  start(sessionId: string, turn: number): void {
    this.stopTimer()
    this.sessionId = sessionId
    this.turn = turn
    void this.beat()
    this.timer = setInterval(() => void this.beat(), HEARTBEAT_MS)
    // Never keep the process alive just to send heartbeats.
    this.timer.unref?.()
  }

  private async beat(): Promise<void> {
    const sessionId = this.sessionId
    if (sessionId === null) return
    try {
      await this.client.heartbeat({ session_id: sessionId, turn: this.turn, state: 'running' })
    } catch {
      // Advisory: the gateway expires a silence after its heartbeat window.
    }
  }

  stopTimer(): void {
    if (this.timer !== null) clearInterval(this.timer)
    this.timer = null
  }

  async end(sessionId: string, turn: number): Promise<void> {
    this.stopTimer()
    this.sessionId = null
    try {
      await this.client.release({ session_id: sessionId, turn, reason: 'turn_end' })
    } catch {
      // The gateway expires the lease if this never arrives.
    }
  }
}