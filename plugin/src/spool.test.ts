import { mkdtemp, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { afterEach, describe, expect, it, vi } from 'vitest'

import { HEARTBEAT_MS, LeaseController } from './lease'
import { Spool } from './spool'

let dir = ''

afterEach(async () => {
  if (dir) await rm(dir, { recursive: true, force: true })
  dir = ''
})

async function spool(maxBytes = 1024 * 1024): Promise<Spool> {
  dir = await mkdtemp(join(tmpdir(), 'spool-'))
  return new Spool(dir, maxBytes)
}

describe('Spool', () => {
  it('appends and drains batches in order', async () => {
    const queue = await spool()
    await queue.append({ batch: 1 })
    await queue.append({ batch: 2 })
    expect(await queue.depth()).toBe(2)

    const sent: unknown[] = []
    await queue.drain(async (payload) => {
      sent.push(payload)
      return true
    })

    expect(sent).toEqual([{ batch: 1 }, { batch: 2 }])
    expect(await queue.depth()).toBe(0)
  })

  it('keeps a batch when the send fails and stops there', async () => {
    const queue = await spool()
    await queue.append({ batch: 1 })
    await queue.append({ batch: 2 })

    const attempted: unknown[] = []
    await queue.drain(async (payload) => {
      attempted.push(payload)
      return false
    })

    expect(attempted).toEqual([{ batch: 1 }])
    expect(await queue.depth()).toBe(2)
  })

  it('drops the oldest file when over the cap', async () => {
    const queue = await spool(200)
    await queue.append({ payload: 'x'.repeat(150) })
    await queue.append({ payload: 'y'.repeat(150) })

    const files = await readdir(dir)
    expect(files.length).toBe(1)
    expect(queue.dropped).toBe(1)
  })

  it('drops an unparseable batch instead of blocking the queue', async () => {
    const queue = await spool()
    await writeFile(join(dir, '0000000000001-000001.json'), '{broken', 'utf8')
    await queue.append({ batch: 'after' })

    const sent: unknown[] = []
    await queue.drain(async (payload) => {
      sent.push(payload)
      return true
    })

    expect(queue.corrupt).toBe(1)
    expect(sent).toEqual([{ batch: 'after' }])
  })
})

describe('LeaseController', () => {
  it('heartbeats on start and releases on end', async () => {
    vi.useFakeTimers()
    try {
      const client = {
        heartbeat: vi.fn(async () => ({ lease_state: 'running' })),
        release: vi.fn(async () => undefined),
      }
      const lease = new LeaseController(client)

      lease.start('s-1', 1)
      await vi.advanceTimersByTimeAsync(0)
      expect(client.heartbeat).toHaveBeenCalledWith({
        session_id: 's-1',
        turn: 1,
        state: 'running',
      })

      await vi.advanceTimersByTimeAsync(HEARTBEAT_MS)
      expect(client.heartbeat).toHaveBeenCalledTimes(2)

      await lease.end('s-1', 1)
      expect(client.release).toHaveBeenCalledWith({
        session_id: 's-1',
        turn: 1,
        reason: 'turn_end',
      })

      await vi.advanceTimersByTimeAsync(HEARTBEAT_MS * 3)
      expect(client.heartbeat).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('survives a failing heartbeat', async () => {
    vi.useFakeTimers()
    try {
      const client = {
        heartbeat: vi.fn(async () => {
          throw new Error('gateway down')
        }),
        release: vi.fn(async () => undefined),
      }
      const lease = new LeaseController(client)

      lease.start('s-2', 1)
      await vi.advanceTimersByTimeAsync(HEARTBEAT_MS)
      expect(client.heartbeat).toHaveBeenCalledTimes(2)
      await lease.end('s-2', 1)
    } finally {
      vi.useRealTimers()
    }
  })
})