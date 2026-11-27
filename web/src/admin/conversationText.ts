/**
 * Turn a stored conversation event payload into something a person can read.
 *
 * The ingest service stores the dsh event `data` verbatim as JSONB: user and
 * assistant events carry text under `content` (a string or an array of
 * `{type, text}` blocks), tool calls carry `name` plus an argument object.
 * Rendering `JSON.stringify` is accurate but useless in an audit, so this
 * module keeps the text and hands the caller the raw payload for the parts
 * that are genuinely structured.
 */

export type EventKind = 'user' | 'assistant' | 'tool' | 'other'

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** The prose inside an event payload, or '' when it carries none. */
export function extractText(content: unknown): string {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content
      .map((block) => (isRecord(block) && typeof block.text === 'string' ? block.text : ''))
      .filter((text) => text.length > 0)
      .join('\n')
  }
  if (isRecord(content)) {
    if (typeof content.text === 'string') return content.text
    for (const key of ['content', 'value', 'message'] as const) {
      if (key in content) {
        const nested = extractText(content[key])
        if (nested) return nested
      }
    }
  }
  return ''
}

/** A short one-line preview for a collapsed row (list, collapsed tool call). */
export function summarize(content: unknown, limit = 160): string {
  const text = extractText(content).replace(/\s+/g, ' ').trim()
  if (text) return text.length > limit ? `${text.slice(0, limit)}…` : text
  const compact = JSON.stringify(content)
  if (compact === undefined) return ''
  return compact.length > limit ? `${compact.slice(0, limit)}…` : compact
}

/**
 * Classify one row for rendering.
 *
 * `type` wins over `role` because a tool call carries no role but is the thing
 * an auditor most wants to tell apart from prose.
 */
export function eventKind(event: { type: string; role: string | null }): EventKind {
  if (event.type.startsWith('tool/') || event.role === 'tool') return 'tool'
  if (event.role === 'user' || event.type.startsWith('user/') || event.type.endsWith('/user')) {
    return 'user'
  }
  if (
    event.role === 'assistant' ||
    event.type.startsWith('assistant/') ||
    event.type.endsWith('/assistant')
  ) {
    return 'assistant'
  }
  return 'other'
}

/**
 * A tool call's arguments, parsed and split for display.
 *
 * dsh stores `arguments` as a JSON *string* inside the event, so a raw dump
 * shows an escaped blob. Parsing it lets the transcript show the caller's own
 * one-line description and keep the full arguments behind a disclosure.
 */
export function toolCall(content: unknown): { summary: string; args: unknown } | null {
  if (!isRecord(content) || !('arguments' in content)) return null
  const raw = content.arguments
  let args: unknown = raw
  if (typeof raw === 'string') {
    try {
      args = JSON.parse(raw) as unknown
    } catch {
      return { summary: raw, args: raw }
    }
  }
  if (isRecord(args)) {
    const candidates = [args.description, args.command, args.path, args.query]
    const summary = candidates.find((value): value is string => typeof value === 'string')
    return { summary: (summary ?? '').trim(), args }
  }
  return { summary: typeof args === 'string' ? args : '', args }
}

/** The payload with the text pulled out, for a readable body plus a JSON view. */
export function eventBody(content: unknown): { text: string; json: string | null } {
  const text = extractText(content)
  let json: string | null = null
  if (isRecord(content)) {
    // Drop the prose key that is already rendered above; anything left is the
    // structured part (usage, tool arguments) worth showing on demand.
    const rest: Record<string, unknown> = {}
    for (const [key, value] of Object.entries(content)) {
      if (key === 'content' || key === 'text' || key === 'value') continue
      rest[key] = value
    }
    if (Object.keys(rest).length > 0) json = JSON.stringify(rest, null, 2)
  }
  if (json === null && text === '') {
    json = content === null || content === undefined ? null : JSON.stringify(content, null, 2)
  }
  return { text, json }
}