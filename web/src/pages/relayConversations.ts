import { replaceEqualDeep } from '@tanstack/react-query'

export type Message = {
  id: string; from: string; from_session_id: string; to: string; to_session_id: string; kind: string; title: string; body: string
  in_reply_to: string | null; created_at: string; expires_at: string; delivery_state: 'pending import' | 'acknowledged'; acknowledged_at: string | null
}

export type Bubble = { message: Message; sender: string; side: 'left' | 'right' }
export type Conversation = { id: string; label: string; latest: Message; bubbles: Bubble[] }

function endpoint(address: string) {
  const [machine, , agent] = address.split('/')
  return `${machine}/${agent || machine}`
}

function label(identity: string) {
  const [machine, agent] = identity.split('/')
  if (!machine) return agent || 'unknown'
  return agent === machine ? machine : `${agent} (${machine})`
}

// FNV-1a: a stable link key without putting the underlying project addresses in the URL.
function linkKey(pair: string) {
  let hash = 0xcbf29ce484222325n
  for (const char of pair) hash = BigInt.asUintN(64, (hash ^ BigInt(char.charCodeAt(0))) * 0x100000001b3n)
  return `chat-${hash.toString(16)}`
}

export type Threads = {
  pairs: Conversation[]
  index: ReadonlyMap<string, { pair: string; bubble: Bubble }>
}

export function mergeMessages(loaded: Threads | undefined, incoming: Message[], complete: boolean, now = Date.now()): Threads {
  const before = loaded?.index ?? new Map<string, { pair: string; bubble: Bubble }>()
  const changes = new Map<string, Map<string, Bubble | null>>()
  const index = new Map(before)
  const changed = (pair: string, id: string, bubble: Bubble | null) => {
    if (!changes.has(pair)) changes.set(pair, new Map())
    changes.get(pair)!.set(id, bubble)
  }
  const seen = new Set<string>()
  for (const message of incoming) {
    if (seen.has(message.id)) continue
    seen.add(message.id)
    if (Date.parse(message.expires_at) <= now) continue
    const existing = before.get(message.id)
    if (existing) {
      const old = existing.bubble.message
      // Acknowledgment is irreversible, even if pages overlap or arrive in a different order.
      const next = replaceEqualDeep(old, old.acknowledged_at && !message.acknowledged_at
        ? { ...message, acknowledged_at: old.acknowledged_at, delivery_state: old.delivery_state } : message)
      if (next !== old) {
        const bubble = { ...existing.bubble, message: next }
        index.set(message.id, { pair: existing.pair, bubble })
        changed(existing.pair, message.id, bubble)
      }
    } else {
      const from = endpoint(message.from)
      const [left, right] = [from, endpoint(message.to)].sort()
      const pair = linkKey(`${left}\n${right}`)
      const bubble: Bubble = { message, sender: label(from), side: from === left ? 'left' : 'right' }
      index.set(message.id, { pair, bubble })
      changed(pair, message.id, bubble)
    }
  }
  for (const [id, entry] of before) {
    if ((complete && !seen.has(id)) || Date.parse(entry.bubble.message.expires_at) <= now) {
      index.delete(id)
      changed(entry.pair, id, null)
    }
  }
  if (!changes.size && loaded) return loaded
  const pairs = new Map(loaded?.pairs.map(pair => [pair.id, pair]))
  for (const [id, delta] of changes) {
    const previous = pairs.get(id)
    const bubbles = [...(previous?.bubbles.filter(({ message }) => !delta.has(message.id)) ?? []),
      ...[...delta.values()].filter(bubble => bubble !== null)].sort((a, b) => compare(a.message, b.message))
    const latest = bubbles.at(-1)?.message
    if (!latest) pairs.delete(id)
    else {
      const [left, right] = [endpoint(latest.from), endpoint(latest.to)].sort()
      pairs.set(id, { id, label: `${label(left)} ↔ ${label(right)}`, latest, bubbles })
    }
  }
  return { index, pairs: [...pairs.values()].sort((a, b) => compare(b.latest, a.latest)) }
}

const compare = (a: Message, b: Message) => Date.parse(a.created_at) - Date.parse(b.created_at) ||
  a.created_at.localeCompare(b.created_at) || a.id.localeCompare(b.id)
