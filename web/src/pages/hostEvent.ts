// A host event's stored user row is `host event <kind>: <canonical JSON of {kind, payload}>` (main_thread._enqueue_host).
// Every view shows one short human line for it (`hostLine`); the transcript keeps the payload behind its details. Anything
// that does not parse exactly is ordinary text.
export type HostEvent = { line: string; payload: string }

const shape = /^host event ([a-z][a-z0-9_]{0,63}): (\{[\s\S]*\})$/
const prefix = /^host event ([a-z][a-z0-9_]{0,63}): \{/
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value)
const short = (value: unknown, max = 120) => typeof value === 'string' && value.trim() ? value.trim().replace(/\s+/g, ' ').slice(0, max) : ''

function lineOf(kind: string, payload: Record<string, unknown>) {
  if (kind === 'watch_hit') {
    const watcher = record(payload.watcher) ? short(payload.watcher.name, 64) : ''
    const title = record(payload.event) ? short(payload.event.title) : ''
    return `${watcher ? `watcher ${watcher}` : 'watcher'}${title ? `: ${title}` : ''}`
  }
  if (kind === 'host_notice') return 'reminder: the last text turn sent no message'
  return kind.replaceAll('_', ' ')
}

export function hostEvent(text: string): HostEvent | null {
  const match = shape.exec(text)
  if (!match) return null
  let body: unknown
  try { body = JSON.parse(match[2]) } catch { return null }
  if (!record(body) || body.kind !== match[1] || !record(body.payload)) return null
  return { line: lineOf(match[1], body.payload), payload: JSON.stringify(body.payload, null, 2) }
}

// The one safe line for a host event's stored text, whole or cut short (a queue preview keeps 120 characters): its parsed
// line, else its kind's line, never its JSON. Null for text that is not a host event.
export function hostLine(text: string): string | null {
  const kind = prefix.exec(text)?.[1]
  return kind === undefined ? null : hostEvent(text)?.line ?? lineOf(kind, {})
}
