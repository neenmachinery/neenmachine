import { isWriteRefusal, readJson } from '../api'

import { agentFrames } from './agentSse'

const api = '/agent/api'
export const conversationPath = (id: string) => `/conversations/${encodeURIComponent(id)}`
export type Engine = 'ready' | 'connecting' | 'unavailable'
export type Tool = { call_id: string; name: string; status: 'running' | 'done' | 'error'; summary: string; approval_id?: string | null }
export type Message = {
  id: string; role: 'user' | 'assistant' | 'tool' | 'notice'; text: string
  delivery_id: string | null; state: 'sent' | 'delivery_unknown' | null; tool: Tool | null
}
export type Conversation = {
  id: string; title: string; running: boolean; updated_at: string; archived_at: string | null
}
export type ConversationRow = Conversation & {
  preview: string; pending_approvals: number; match?: { message_id: string; snippet: { text: string; hit: boolean }[] }
}
export type Snapshot = Conversation & { last_event_id: number; messages: Message[]; approvals: Approval[] }
const approvalStates = ['pending', 'approved', 'denied', 'expired', 'engine_restarted', 'stale'] as const
export type Approval = {
  id: string; conversation_id: string; call_id: string; action: string
  target: { kind: string; id: string; label: string }
  changes: { field: string; before: string | null; after: string }[] | null
  body: string | null; reversible: boolean; undo: string | null; state: typeof approvalStates[number]
}
export type Decision = 'approve' | 'deny'
export type AuditEvent = { id: string; at: string; type: string; tool: string | null; summary: string | null; approval_id: string | null; decision: string | null; result: string | null; delivery_id: string | null }

const text = (value: unknown): value is string => typeof value === 'string'
const nullableText = (value: unknown) => value === null || text(value)
const isApproval = (body: any): body is Approval => body && [body.id, body.conversation_id, body.call_id, body.action,
  body.target?.kind, body.target?.id, body.target?.label].every(text) && approvalStates.includes(body.state)
  && nullableText(body.body) && typeof body.reversible === 'boolean' && nullableText(body.undo)
  && (body.changes === null || (Array.isArray(body.changes) && body.changes.every((change: any) =>
    text(change?.field) && nullableText(change.before) && text(change.after))))
const isConversation = (row: any): row is Conversation => text(row?.id) && text(row.title) && text(row.updated_at)
  && typeof row.running === 'boolean' && nullableText(row.archived_at)
const isRow = (row: any) => text(row?.preview) && isId(row.pending_approvals)
  && (row.match == null || (Array.isArray(row.match.snippet) && row.match.snippet.every((part: any) =>
    text(part?.text) && typeof part.hit === 'boolean'))) && isConversation(row)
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

export async function listConversations(archived: boolean, q: string, signal: AbortSignal) {
  const query = `?archived=${archived}${q ? `&q=${encodeURIComponent(q)}` : ''}`
  const { conversations } = await readJson<{ conversations: ConversationRow[] }>(await get(`/conversations${query}`, signal),
    (body) => Array.isArray(body?.conversations) && body.conversations.every(isRow))
  return conversations
}

export async function readConversation(id: string, signal: AbortSignal) {
  const response = await get(conversationPath(id), signal)
  if (response.status === 404) throw new AgentRefusal('not_found', 'conversation not found.')
  return readJson<Snapshot>(response, (body) => body?.id === id
    && isId(body.last_event_id) && Array.isArray(body.messages) && body.messages.every(isMessage)
    && Array.isArray(body.approvals) && body.approvals.every((row: any) => isApproval(row) && row.conversation_id === id)
    && isConversation(body))
}

export async function pendingApprovals(signal: AbortSignal) {
  const { approvals } = await readJson<{ approvals: Approval[] }>(await get('/approvals?state=pending', signal),
    (body) => Array.isArray(body?.approvals) && body.approvals.every((row: any) => isApproval(row) && row.state === 'pending'))
  return approvals
}

export async function readAudit(id: string, signal: AbortSignal) {
  const { events } = await readJson<{ events: AuditEvent[] }>(await get(`${conversationPath(id)}/audit`, signal),
    (body) => Array.isArray(body?.events) && body.events.every((row: any) => text(row?.id)
      && text(row.at) && text(row.type) && [row.tool, row.summary, row.approval_id, row.decision, row.result, row.delivery_id].every(nullableText)))
  return events
}

export class AgentRefusal extends Error {
  constructor(readonly code: string, detail: string) { super(detail) }
}

async function write(path: string, status: number, body?: object, method = 'POST') {
  const response = await fetch(api + path, {
    method, signal: AbortSignal.timeout(20_000),
    ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  if (response.status !== status) {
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
  return readJson<{ conversation_id: string; message: Message }>(await write('/messages', 202, body),
    (result) => typeof result?.conversation_id === 'string' && isMessage(result.message)
      && result.message.delivery_id === body.delivery_id)
}

export async function abortTurn(id: string) {
  await write(`${conversationPath(id)}/abort`, 202)
}

export async function createConversation() {
  return readJson<Conversation>(await write('/conversations', 201, {}), isConversation)
}

export async function updateConversation(id: string, change: { title: string } | { archived: boolean }) {
  return readJson<Conversation>(await write(conversationPath(id), 200, change, 'PATCH'),
    (body) => body?.id === id && isConversation(body))
}

export async function decideApproval(id: string, decision: Decision) {
  return readJson<Approval>(await write(`/approvals/${encodeURIComponent(id)}/${decision}`, 200),
    (body) => isApproval(body) && body.id === id && body.state !== 'pending')
}

export type AgentEvent = { type: 'delta'; key: string; text: string } | { type: 'message'; message: Message }
  | { type: 'tool'; tool: Tool } | { type: 'turn'; running: boolean; error: string | null }
  | { type: 'status'; engine: Engine } | { type: 'approval'; approval: Approval }

function decode(type: string, body: any): AgentEvent | undefined {
  if (type === 'delta' && typeof body?.message_key === 'string' && typeof body.text === 'string') {
    return { type, key: body.message_key, text: body.text }
  }
  if (type === 'message' && isMessage(body)) return { type, message: body }
  if (type === 'tool' && isTool(body)) return { type, tool: body }
  if (type === 'turn' && (body?.state === 'running' || body?.state === 'idle')
    && (body.error === null || typeof body.error === 'string')) return { type, running: body.state === 'running', error: body.error }
  if (type === 'approval' && isApproval(body)) return { type, approval: body }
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
      const frames = agentFrames()
      while (!stop.aborted) {
        const { value, done } = await reader.read()
        if (done || stop.aborted) break
        heartbeat()
        for (const frame of frames(value)) {
          if (frame.id <= after) continue
          const event = decode(frame.type, JSON.parse(frame.data))
          if (event) receive(frame.id, event)
          after = frame.id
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
