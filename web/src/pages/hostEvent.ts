// A host event's stored user row is `host event <kind>: <canonical JSON of {kind, payload}>` (main_thread._enqueue_host).
// The transcript shows one short human line for it and keeps the payload behind its details; anything that does not
// parse exactly is ordinary text.
export type HostEvent = { kind: string; line: string; payload: string }

const shape = /^host event ([a-z][a-z0-9_]{0,63}): (\{[\s\S]*\})$/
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
  return { kind: match[1], line: lineOf(match[1], body.payload), payload: JSON.stringify(body.payload, null, 2) }
}
