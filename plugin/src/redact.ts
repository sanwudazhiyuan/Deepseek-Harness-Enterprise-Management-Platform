/**
 * Redaction for outbound session events (spec §10.6).
 *
 * Patterns come from the project's policy snapshot, which an administrator
 * controls, so an invalid expression must not disable reporting: it is
 * skipped and the rest still apply. Redaction walks strings, arrays, and
 * plain objects; it never mutates the input, because the same event object is
 * still in use by the agent's own session.
 */
const REDACTED = '***'

export function compileRedactors(patterns: string[]): RegExp[] {
  return patterns.flatMap((pattern) => {
    try {
      // `g` so every occurrence in a string is replaced; `u` so patterns
      // written for Unicode behave as authored.
      return [new RegExp(pattern, 'gu')]
    } catch {
      return []
    }
  })
}

export function redactValue(value: unknown, redactors: RegExp[]): unknown {
  if (typeof value === 'string') {
    return redactors.reduce((text, pattern) => text.replace(pattern, REDACTED), value)
  }
  if (Array.isArray(value)) return value.map((item) => redactValue(item, redactors))
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>).map(([key, item]) => [
        key,
        redactValue(item, redactors),
      ]),
    )
  }
  return value
}