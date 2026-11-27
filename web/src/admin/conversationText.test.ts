import { describe, expect, it } from 'vitest'

import { eventBody, eventKind, extractText, summarize, toolCall } from './conversationText'

describe('extractText', () => {
  it('reads a plain string payload', () => {
    expect(extractText({ content: 'hello' })).toBe('hello')
    expect(extractText({ value: 'wrapped scalar' })).toBe('wrapped scalar')
  })

  it('joins text blocks and ignores non-text ones', () => {
    expect(
      extractText({
        content: [
          { type: 'text', text: 'first' },
          { type: 'image', url: 'x' },
          { type: 'text', text: 'second' },
        ],
      }),
    ).toBe('first\nsecond')
  })

  it('returns nothing for a payload that carries no prose', () => {
    expect(extractText({ name: 'read_file', arguments: { path: 'a' } })).toBe('')
    expect(extractText(null)).toBe('')
  })
})

describe('eventBody', () => {
  it('keeps the prose out of the JSON view', () => {
    const body = eventBody({ content: 'hi', usage: { inputTokens: 3 } })
    expect(body.text).toBe('hi')
    expect(JSON.parse(body.json ?? '{}')).toEqual({ usage: { inputTokens: 3 } })
  })

  it('falls back to JSON when there is no text at all', () => {
    const body = eventBody({ name: 'read_file', arguments: { path: 'a' } })
    expect(body.text).toBe('')
    expect(body.json).toContain('read_file')
  })
})

describe('eventKind', () => {
  it('separates tool calls from prose even though they carry no role', () => {
    expect(eventKind({ type: 'tool/call', role: null })).toBe('tool')
    expect(eventKind({ type: 'user/message', role: null })).toBe('user')
    expect(eventKind({ type: 'assistant/message', role: 'assistant' })).toBe('assistant')
    expect(eventKind({ type: 'session/start', role: null })).toBe('other')
  })
})

describe('summarize', () => {
  it('collapses whitespace and truncates', () => {
    expect(summarize({ content: 'a\n\n  b' })).toBe('a b')
    expect(summarize({ content: 'x'.repeat(300) })).toHaveLength(161)
  })
})
describe('toolCall', () => {
  it('parses the JSON string dsh stores and prefers the caller description', () => {
    const call = toolCall({
      name: 'bash',
      arguments: JSON.stringify({ description: '列出技能文件', command: 'ls -la' }),
    })
    expect(call?.summary).toBe('列出技能文件')
    expect(call?.args).toEqual({ description: '列出技能文件', command: 'ls -la' })
  })

  it('falls back to the command, then to the raw string', () => {
    expect(toolCall({ arguments: JSON.stringify({ command: 'ls -la' }) })?.summary).toBe('ls -la')
    expect(toolCall({ arguments: 'not json' })?.summary).toBe('not json')
  })

  it('returns null when the payload carries no arguments', () => {
    expect(toolCall({ name: 'bash' })).toBeNull()
  })
})
