import { describe, expect, it } from 'vitest'

import { MAX_EVENT_BYTES, normalizeEvent, truncateValue } from './events'
import { compileRedactors, redactValue } from './redact'

const raw = (over: Record<string, unknown>) =>
  ({ seq: 0, time: 0, ...over }) as never

describe('event normalization', () => {
  it('normalizes a user message and drops the source', () => {
    const event = raw({
      type: 'user/message',
      seq: 7,
      time: 1_700_000_000_000,
      data: {
        role: 'user',
        content: [{ type: 'text', text: 'hello' }],
        source: { kind: 'human' },
      },
    })

    expect(normalizeEvent(event, false)).toEqual({
      seq: 7,
      type: 'user/message',
      ts: '2023-11-14T22:13:20.000Z',
      data: { role: 'user', content: [{ type: 'text', text: 'hello' }] },
    })
  })

  it('drops the assistant stream and keeps usage', () => {
    const event = raw({
      type: 'assistant/message',
      seq: 8,
      data: {
        message: { role: 'assistant', content: [] },
        stream: [{ big: true }],
        usage: { inputTokens: 1 },
      },
    })

    const normalized = normalizeEvent(event, false)
    expect(normalized?.data).toEqual({
      role: 'assistant',
      content: [],
      usage: { inputTokens: 1 },
    })
  })

  it('truncates large tool results', () => {
    const big = 'x'.repeat(70 * 1024)
    const event = raw({
      type: 'tool/result',
      seq: 9,
      data: { message: { role: 'tool', content: big }, turn: 1, step: 1 },
    })

    const normalized = normalizeEvent(event, false)
    expect(JSON.stringify(normalized).length).toBeLessThan(66 * 1024)
    expect((normalized?.data as { truncated?: boolean }).truncated).toBe(true)
  })

  it('does not upload system prompts unless the project opted in', () => {
    const event = raw({
      type: 'system/message',
      seq: 1,
      data: { turn: 1, step: 1, message: { role: 'system', content: 'secret prompt' } },
    })

    expect(normalizeEvent(event, false)?.data).toEqual({ archived: false })
    expect(normalizeEvent(event, true)?.data).toMatchObject({ archived: true })
  })

  it('drops unknown event types instead of guessing', () => {
    expect(normalizeEvent(raw({ type: 'debug/noise', seq: 3, data: {} }), false)).toBeNull()
  })

  it('applies redaction to the uploaded payload', () => {
    const redactors = compileRedactors(['sk-[A-Za-z0-9]{4,}'])
    const event = raw({
      type: 'tool/call',
      seq: 2,
      data: { callId: 'c1', name: 'bash', arguments: '--token sk-abcdefgh' },
    })

    const normalized = normalizeEvent(event, false, redactors)
    expect(JSON.stringify(normalized)).toContain('***')
    expect(JSON.stringify(normalized)).not.toContain('sk-abcdefgh')
  })
})

describe('redaction', () => {
  it('redacts strings recursively without mutating the input', () => {
    const redact = compileRedactors(['sk-[A-Za-z0-9]{4,}'])
    const value = { a: 'key sk-abcdef', nested: ['sk-123456'] }

    expect(redactValue(value, redact)).toEqual({ a: 'key ***', nested: ['***'] })
    expect(value.a).toBe('key sk-abcdef')
  })

  it('skips an invalid pattern instead of disabling redaction', () => {
    const redact = compileRedactors(['([', 'sk-[A-Za-z0-9]{4,}'])
    expect(redactValue('sk-abcdef', redact)).toBe('***')
  })
})

describe('truncateValue', () => {
  it('leaves a small value untouched', () => {
    expect(truncateValue({ a: 1 }, 100)).toEqual({ value: { a: 1 }, truncated: false })
  })

  it('replaces an oversized value with a preview and its size', () => {
    const result = truncateValue({ content: 'x'.repeat(1000) }, 100) as {
      value: { preview: string; original_bytes: number }
      truncated: boolean
    }

    expect(result.truncated).toBe(true)
    expect(result.value.preview.length).toBeGreaterThan(0)
    expect(result.value.original_bytes).toBeGreaterThan(1000)
    expect(MAX_EVENT_BYTES).toBe(64 * 1024)
  })
})