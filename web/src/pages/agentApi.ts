import { isWriteRefusal, readJson } from '../api'

const api = '/agent/api'
export const conversationPath = (id: string) => `/conversations/${encodeURIComponent(id)}`
export type Engine = 'ready' | 'connecting' | 'unavailable'
export type Tool = { call_id: string; name: string; status: 'running' | 'done' | 'error'; summary: string }
export type Message = {
  id: string; role: 'user' | 'assistant' | 'tool' | 'notice'; text: string
  delivery_id: string | null; state: 'sent' | 'delivery_unknown' | null; tool: Tool | null
}
export type Conversation = { id: string; title: string; running: boolean; last_event_id: number; messages: Message[] }
export type Delivery = { conversation_id: string | null; text: string; delivery_id: string }

const isEngine = (value: unknown): value is Engine => value === 'ready' || value === 'connecting' || value === 'unavailable'
const isTool = (body: any): body is Tool => body && typeof body.call_id === 'string' && typeof body.name === 'string'
  && ['running', 'done', 'error'].includes(body.status) && typeof body.summary === 'string'
const isMessage = (body: any): body is Message => body && typeof body.id === 'string' && typeof body.text === 'string'
  && ['user', 'assistant', 'tool', 'notice'].includes(body.role) && (body.tool === null || isTool(body.tool))
  && (body.delivery_id === null || typeof body.delivery_id === 'string') && [null, 'sent', 'delivery_unknown'].includes(body.state)
const isId = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const get = (path: string, signal: AbortSignal) => fetch(api + path, {
  cache: 'no-store', signal: AbortSignal.any([signal, AbortSignal.timeout(10_000)]),
})

export async function readEngine(signal: AbortSignal) {
  return (await readJson<{ engine: Engine }>(await get('/status', signal), (body) => isEngine(body?.engine))).engine
}

export async function latestConversation(signal: AbortSignal) {
  const { conversations } = await readJson<{ conversations: { id: string }[] }>(await get('/conversations', signal),
    (body) => Array.isArray(body?.conversations) && body.conversations.every((row: any) => typeof row?.id === 'string'))
  return conversations[0]?.id ?? null
}

export async function readConversation(id: string, signal: AbortSignal) {
  return readJson<Conversation>(await get(conversationPath(id), signal), (body) => body?.id === id
    && typeof body.title === 'string' && typeof body.running === 'boolean' && isId(body.last_event_id)
    && Array.isArray(body.messages) && body.messages.every(isMessage))
}

export class AgentRefusal extends Error {
  constructor(readonly code: string, detail: string) { super(detail) }
}

async function post(path: string, body?: Delivery) {
  const response = await fetch(api + path, {
    method: 'POST', signal: AbortSignal.timeout(20_000),
    ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  if (response.status !== 202) {
    const error = await response.json().catch(() => null)
    if (isWriteRefusal(response.status) || (response.status === 503 && error?.error === 'engine_unavailable')) {
      throw new AgentRefusal(typeof error?.error === 'string' ? error.error : '',
        typeof error?.detail === 'string' ? error.detail : 'the agent refused the request.')
    }
    throw new Error('unconfirmed request')
  }
  return response
}

export async function sendDelivery(body: Delivery) {
  return readJson<{ conversation_id: string; message: Message }>(await post('/messages', body),
    (result) => typeof result?.conversation_id === 'string' && isMessage(result.message)
      && result.message.delivery_id === body.delivery_id)
}

export async function abortTurn(id: string) {
  await post(`${conversationPath(id)}/abort`)
}

type AgentEvent = { type: 'delta'; key: string; text: string } | { type: 'message'; message: Message }
  | { type: 'tool'; tool: Tool } | { type: 'turn'; running: boolean; error: string | null }
  | { type: 'status'; engine: Engine }

function decode(type: string, body: any): AgentEvent | undefined {
  if (type === 'delta' && typeof body?.message_key === 'string' && typeof body.text === 'string') {
    return { type, key: body.message_key, text: body.text }
  }
  if (type === 'message' && isMessage(body)) return { type, message: body }
  if (type === 'tool' && isTool(body)) return { type, tool: body }
  if (type === 'turn' && (body?.state === 'running' || body?.state === 'idle')
    && (body.error === null || typeof body.error === 'string')) return { type, running: body.state === 'running', error: body.error }
  if (type === 'status' && isEngine(body?.engine)) return { type, engine: body.engine }
}

// EventSource cannot set the initial Last-Event-ID header from the history snapshot.
export async function watchEvents(id: string, after: number, stop: AbortSignal, open: () => void,
  receive: (id: number, event: AgentEvent) => void) {
  const stalled = new AbortController()
  let timer: ReturnType<typeof setTimeout>
  const heartbeat = () => {
    clearTimeout(timer)
    timer = setTimeout(() => stalled.abort(), 35_000)
  }
  heartbeat()
  try {
    const response = await fetch(`${api}${conversationPath(id)}/events`, {
      cache: 'no-store', signal: AbortSignal.any([stop, stalled.signal]),
      headers: { Accept: 'text/event-stream', 'Last-Event-ID': String(after) },
    })
    if (!response.ok || !response.body || !response.headers.get('content-type')?.startsWith('text/event-stream')) {
      throw new Error('event stream unavailable')
    }
    open()
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
    try {
      let buffer = ''
      while (true) {
        const { value, done } = await reader.read()
        if (done) break
        heartbeat()
        buffer += value
        // The API emits LF or CRLF-delimited frames. Keep a split frame until its blank line arrives.
        const frames = buffer.split(/\r?\n\r?\n/)
        buffer = frames.pop()!
        for (const frame of frames) {
          let type = '', rawId = ''
          const data: string[] = []
          for (const line of frame.split(/\r?\n/)) {
            if (line.startsWith('event:')) type = line.slice(6).trimStart()
            if (line.startsWith('id:')) rawId = line.slice(3).trim()
            if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''))
          }
          const eventId = Number(rawId)
          if (!rawId || !isId(eventId) || eventId <= after || !data.length) continue
          const event = decode(type, JSON.parse(data.join('\n')))
          if (event) receive(eventId, event)
          after = eventId
        }
      }
    } finally {
      reader.releaseLock()
    }
  } finally {
    stalled.abort()
    clearTimeout(timer!)
  }
}
