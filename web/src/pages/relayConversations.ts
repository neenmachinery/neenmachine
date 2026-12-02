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

export function conversations(items: Message[]): Conversation[] {
  const pairs = new Map<string, Conversation>()
  const seen = new Set<string>()
  // Keep cursor order for ties (reverse insertion order from the server).
  const ordered = [...items].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
  for (const message of ordered) {
    if (seen.has(message.id)) continue
    seen.add(message.id)
    const from = endpoint(message.from)
    const [left, right] = [from, endpoint(message.to)].sort()
    const key = `${left}\n${right}`
    let pair = pairs.get(key)
    if (!pair) {
      pair = { id: linkKey(key), label: `${label(left)} ↔ ${label(right)}`, latest: message, bubbles: [] }
      pairs.set(key, pair)
    }
    pair.bubbles.push({ message, sender: label(from), side: from === left ? 'left' : 'right' })
  }
  return [...pairs.values()].map(pair => ({ ...pair, bubbles: pair.bubbles.reverse() }))
}
