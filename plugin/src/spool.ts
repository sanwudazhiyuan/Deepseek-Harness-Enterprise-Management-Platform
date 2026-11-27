/**
 * Bounded on-disk spool for outbound event batches (spec §10.6).
 *
 * Ingest is fire-and-forget: when the platform is unreachable the batch is
 * written here and retried later, so an agent turn never waits on the control
 * plane and never loses its history to a restart.
 *
 * The spool is capped by total bytes. Over the cap the *oldest* batches are
 * dropped first: recent history is what an operator is usually looking for,
 * and a spool that stops writing when full would silently stop reporting new
 * turns. `dropped` counts the loss so the client panel can show it.
 *
 * Files are ordered by name. Names carry a zero-padded epoch millisecond plus
 * a per-process sequence number, so two batches written in the same
 * millisecond keep their order.
 */
import { mkdir, readdir, readFile, rm, stat, writeFile } from 'node:fs/promises'
import { join } from 'node:path'

export class Spool {
  dropped = 0
  corrupt = 0

  private sequence = 0

  constructor(
    private readonly dir: string,
    private readonly maxBytes: number,
  ) {}

  private async ensure(): Promise<void> {
    await mkdir(this.dir, { recursive: true })
  }

  private async files(): Promise<string[]> {
    await this.ensure()
    const names = (await readdir(this.dir)).filter((name) => name.endsWith('.json')).sort()
    return names.map((name) => join(this.dir, name))
  }

  private nextName(): string {
    this.sequence += 1
    const stamp = String(Date.now()).padStart(13, '0')
    const seq = String(this.sequence).padStart(6, '0')
    return `${stamp}-${seq}.json`
  }

  async depth(): Promise<number> {
    return (await this.files()).length
  }

  async append(payload: unknown): Promise<void> {
    await this.ensure()
    await writeFile(join(this.dir, this.nextName()), JSON.stringify(payload), 'utf8')
    await this.enforceCap()
  }

  private async enforceCap(): Promise<void> {
    const files = await this.files()
    const sizes = await Promise.all(files.map(async (file) => (await stat(file)).size))
    let total = sizes.reduce((sum, size) => sum + size, 0)
    for (let index = 0; index < files.length && total > this.maxBytes; index += 1) {
      await rm(files[index])
      total -= sizes[index]
      this.dropped += 1
    }
  }

  /**
   * Send every queued batch in order until one fails.
   *
   * A batch the sender rejects stays on disk for the next attempt, and later
   * batches stay behind it: sending out of order would interleave a
   * conversation with itself.
   */
  async drain(send: (payload: unknown) => Promise<boolean>): Promise<void> {
    for (const file of await this.files()) {
      let payload: unknown
      try {
        payload = JSON.parse(await readFile(file, 'utf8')) as unknown
      } catch {
        // Unparseable: drop it, or every later batch waits behind it forever.
        this.corrupt += 1
        await rm(file)
        continue
      }
      if (!(await send(payload))) return
      await rm(file)
    }
  }
}