/**
 * Normalization of dsh session events for upload (spec §10.6).
 *
 * The platform stores a compact, protocol-stable view of a conversation: the
 * event type, its sequence number, a timestamp, and a payload. Anything that
 * cannot be replayed usefully is dropped here rather than filtered on the
 * server: the assistant's raw stream (the final message already carries it),
 * the event source, and system prompts unless the project opted into
 * archiving them.
 *
 * Every payload is redacted with the project's patterns, then bounded: a single
 * tool result can be megabytes, and an unbounded upload is both a cost and a
 * denial-of-service surface for the ingest endpoint.
 */
import { redactValue } from './redact'

/** Per-event payload ceiling after redaction. */
export const MAX_EVENT_BYTES = 64 * 1024

export interface NormalizedEvent {
  seq: number
  type: string
  ts: string
  data: unknown
}

export interface Truncated {
  value: unknown
  truncated: boolean
}

/**
 * Bound a payload by its serialized size.
 *
 * Over the limit the payload becomes a string preview plus a marker, so the
 * platform still sees that something happened and roughly how large it was,
 * without storing it.
 */
export function truncateValue(value: unknown, maxBytes = MAX_EVENT_BYTES): Truncated {
  const text = JSON.stringify(value) ?? 'null'
  const buffer = Buffer.from(text, 'utf8')
  if (buffer.byteLength <= maxBytes) return { value: JSON.parse(text), truncated: false }
  return {
    value: {
      // A UTF-8 cut can split a code point; the replacement character at the
      // boundary is preferable to losing the whole preview.
      preview: buffer.subarray(0, maxBytes).toString('utf8'),
      original_bytes: buffer.byteLength,
      truncated: true,
    },
    truncated: true,
  }
}

interface RawEvent {
  type: string
  seq: number
  time: number
  data: Record<string, unknown>
}

function timestamp(event: RawEvent): string {
  return new Date(event.time ?? Date.now()).toISOString()
}

export function normalizeEvent(
  event: RawEvent,
  archiveSystemPrompts: boolean,
  redactors: RegExp[] = [],
): NormalizedEvent | null {
  const base = { seq: event.seq, type: event.type, ts: timestamp(event) }
  switch (event.type) {
    case 'turn/start':
    case 'turn/end':
    case 'step/start':
    case 'step/end':
      return { ...base, data: redactValue(event.data, redactors) }

    case 'user/message':
      // The source (human/subagent/tool) is intentionally not uploaded: it is
      // orchestrator detail, and the role already tells the reader what this is.
      return {
        ...base,
        data: redactValue({ role: 'user', content: event.data.content }, redactors),
      }

    case 'assistant/message': {
      const data = event.data as { message?: { content?: unknown }; usage?: unknown }
      return {
        ...base,
        data: redactValue(
          { role: 'assistant', content: data.message?.content, usage: data.usage },
          redactors,
        ),
      }
    }

    case 'tool/call': {
      const data = event.data as { callId?: string; name?: string; arguments?: unknown }
      const args = truncateValue(redactValue(data.arguments ?? '', redactors))
      return {
        ...base,
        data: {
          callId: data.callId,
          name: data.name,
          arguments: args.value,
          truncated: args.truncated,
        },
      }
    }

    case 'tool/result': {
      const data = event.data as { message?: unknown; error?: unknown; meta?: unknown }
      const result = truncateValue(redactValue(data.message, redactors))
      return {
        ...base,
        data: {
          message: result.value,
          truncated: result.truncated,
          error: redactValue(data.error, redactors),
          meta: truncateValue(redactValue(data.meta, redactors)).value,
        },
      }
    }

    case 'system/message':
      return {
        ...base,
        data: archiveSystemPrompts
          ? redactValue(
              { archived: true, message: (event.data as { message?: unknown }).message },
              redactors,
            )
          : // Not archived: record only that a system message happened, so the
            // timeline has no gap that looks like a dropped event.
            { archived: false },
      }

    default:
      return null
  }
}