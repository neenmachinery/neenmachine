import { isWriteRefusal, readJson } from '../api'

import { agentFrames } from './agentSse'

const api = '/agent/api'
// Preview excerpts can end inside a Markdown span, so strip its delimiters even if unpaired.
export function plainPreview(text: string) {
  return text.replace(/^\s{0,3}(?:#{1,6}|>|[-+])(?=\s|$)\s*/gm, '')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1').replace(/[*`~]|(?<!\w)_+|_+(?!\w)/g, '')
}

export const defaultConversationTitle = 'New conversation'
export const conversationPath = (id: string) => `/conversations/${encodeURIComponent(id)}`
export type Engine = 'ready' | 'connecting' | 'unavailable'
export type EngineStatus = { engine: Engine; reason?: string }

export function connectionFailureMessage(step: 'status' | 'list' | 'snapshot' | 'stream', cause: unknown) {
  const message = cause instanceof SyntaxError ? 'invalid response JSON'
    : cause instanceof Error ? cause.message : 'unknown error'
  return `${step}: ${message}`
}

export function reportConnectionFailure(step: 'status' | 'list', cause: unknown) {
  console.error(`[agent] ${connectionFailureMessage(step, cause)}`)
}
export type Tool = { call_id: string; name: string; status: 'running' | 'done' | 'error'; summary: string; approval_id?: string | null }
const contextKinds = ['ticket', 'artifact', 'page', 'board', 'activity'] as const
export type ContextRef = { kind: typeof contextKinds[number]; id: string }
export type ContextLabel = ContextRef & { label: string }
export type Message = {
  id: string; role: 'user' | 'assistant' | 'tool' | 'notice'; text: string
  context?: ContextLabel | null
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
export type Delivery = { conversation_id: string | null; text: string; delivery_id: string; context?: ContextRef; new_conversation?: true }

const isEngine = (value: unknown): value is Engine => value === 'ready' || value === 'connecting' || value === 'unavailable'
const isTool = (body: any): body is Tool => body && typeof body.call_id === 'string' && typeof body.name === 'string'
  && ['running', 'done', 'error'].includes(body.status) && typeof body.summary === 'string'
const isMessage = (body: any): body is Message => body && typeof body.id === 'string' && typeof body.text === 'string'
  && ['user', 'assistant', 'tool', 'notice'].includes(body.role) && (body.tool === null || isTool(body.tool))
  && (body.context == null || (contextKinds.includes(body.context.kind) && text(body.context.id)
    && text(body.context.label) && body.context.label.length > 0 && [...body.context.label].length <= 80))
  && (body.delivery_id === null || typeof body.delivery_id === 'string') && [null, 'sent', 'delivery_unknown'].includes(body.state)
const isId = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
// Own the timeout and forward cancellation for as long as the response body is in use.
function deadline(ms: number, message: string, stop?: AbortSignal) {
  const ctrl = new AbortController()
  const abort = () => ctrl.abort()
  if (stop?.aborted) abort()
  else stop?.addEventListener('abort', abort)
  let timer: ReturnType<typeof setTimeout>
  let expired = false
  const renew = () => {
    clearTimeout(timer)
    timer = setTimeout(() => { expired = true; abort() }, ms)
  }
  renew()
  return {
    signal: ctrl.signal, renew,
    error: (cause: unknown) => expired && !(cause instanceof AgentRefusal) ? new Error(message) : cause,
    dispose() { clearTimeout(timer); stop?.removeEventListener('abort', abort); abort() },
  }
}

async function request<T>(path: string, init: RequestInit, ms: number, read: (response: Response) => Promise<T>) {
  const timeout = deadline(ms, 'request timed out', init.signal ?? undefined)
  try { return await read(await fetch(api + path, { ...init, signal: timeout.signal })) }
  catch (cause) { throw timeout.error(cause) }
  finally { timeout.dispose() }
}

function get<T>(path: string, signal: AbortSignal, valid: (body: any) => boolean) {
  return request(path, { cache: 'no-store', signal }, 10_000, (response) => readJson<T>(response, valid))
}

export type EngineDetails = {
  zeta_revision: string | null; protocol_version: string | null; last_reconnect_at: string | null; degraded_cause: string | null
  capabilities: string[]; login_callback: boolean
  resident: { controllers: number; controller_limit: number; sessions: number; session_limit: number }
  limits: { rate: { used: number; limit: number }; daily: { requests: number; request_limit: number; tokens: number; token_limit: number; reset_at: string; blocked: boolean } | null }
}

export async function readEngine(signal: AbortSignal) {
  const body = await get<Partial<EngineDetails> & { engine: Engine; reason?: unknown; host_context?: unknown }>('/status', signal, (body) => isEngine(body?.engine))
  return { details: body, engine: body.engine, reason: text(body.reason) ? body.reason : undefined, hostContext: body.host_context === true }
}

export async function listConversations(archived: boolean, q: string, signal: AbortSignal) {
  const query = `?archived=${archived}${q ? `&q=${encodeURIComponent(q)}` : ''}`
  const { conversations } = await get<{ conversations: ConversationRow[] }>(`/conversations${query}`, signal,
    (body) => Array.isArray(body?.conversations) && body.conversations.every(isRow))
  return conversations
}

export function readConversation(id: string, signal: AbortSignal) {
  return request(conversationPath(id), { cache: 'no-store', signal }, 10_000, (response) => {
    if (response.status === 404) throw new AgentRefusal('not_found', 'conversation not found.')
    return readJson<Snapshot>(response, (body) => body?.id === id
      && isId(body.last_event_id) && Array.isArray(body.messages) && body.messages.every(isMessage)
      && Array.isArray(body.approvals) && body.approvals.every((row: any) => isApproval(row) && row.conversation_id === id)
      && isConversation(body))
  })
}

export async function pendingApprovals(signal: AbortSignal) {
  const { approvals } = await get<{ approvals: Approval[] }>('/approvals?state=pending', signal,
    (body) => Array.isArray(body?.approvals) && body.approvals.every((row: any) => isApproval(row) && row.state === 'pending'))
  return approvals
}

export async function readAudit(id: string, signal: AbortSignal) {
  const { events } = await get<{ events: AuditEvent[] }>(`${conversationPath(id)}/audit`, signal,
    (body) => Array.isArray(body?.events) && body.events.every((row: any) => text(row?.id)
      && text(row.at) && text(row.type) && [row.tool, row.summary, row.approval_id, row.decision, row.result, row.delivery_id].every(nullableText)))
  return events
}

export class AgentRefusal extends Error {
  constructor(readonly code: string, detail: string, readonly limit?: string) { super(detail) }
}

function write<T>(path: string, status: number, read: (response: Response) => Promise<T>, body?: object, method = 'POST') {
  return request(path, {
    method, ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  }, 20_000, async (response) => {
    if (response.status !== status) {
      const error = await response.json().catch(() => null)
      if (isWriteRefusal(response.status) || (response.status === 503 && error?.error === 'engine_unavailable')) {
        throw new AgentRefusal(typeof error?.error === 'string' ? error.error : '',
          typeof error?.detail === 'string' ? error.detail : 'the agent refused the request.',
          path === '/messages' && response.status === 429 ? sendLimit(error) : undefined)
      }
      throw new Error('unconfirmed request')
    }
    return read(response)
  })
}

export const accountExhausted = 'This account reached its current limit. Choose another account, then send again.'

function sendLimit(body: any) {
  if (body?.error !== 'rate_limited' && body?.error !== 'daily_limit_reached') return
  const daily = body.error === 'daily_limit_reached'
  const tokens = body.limit_kind === 'daily_tokens'
  const ceiling = daily ? tokens ? body.daily?.token_limit : body.daily?.request_limit : 20
  const count = Number.isInteger(ceiling) ? ` (${ceiling.toLocaleString()} ${tokens ? 'tokens' : 'messages'})` : ''
  const reset = typeof body.resets_at === 'string' ? new Date(body.resets_at) : new Date(NaN)
  const when = Number.isNaN(+reset) ? 'after the limit resets' : `after ${reset.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })} local time`
  return `${daily ? 'daily' : 'rate'} limit reached${count}. send again ${when}.`
}

export type Provider = 'claude' | 'codex'
export type Account = {
  id: string; label: string; available: boolean; current: boolean; default: boolean
  usage: { freshness: string; error?: string | null; snapshot: { captured_at: string; windows: { kind: string; used_percent: number; window_minutes: number; resets_at: string | null }[] } | null }
}
export type Accounts = { resident_conversation_id: string | null; accounts: Account[]; providers: { id: Provider; credentials_present: boolean }[] }
const isProvider = (value: unknown): value is Provider => value === 'claude' || value === 'codex'
const isAccount = (row: any) => text(row?.id) && text(row.label) && typeof row.available === 'boolean'
  && typeof row.current === 'boolean' && typeof row.default === 'boolean' && text(row.usage?.freshness)
  && (row.usage.snapshot === null || text(row.usage.snapshot?.captured_at) && Array.isArray(row.usage.snapshot.windows)
    && row.usage.snapshot.windows.every((window: any) => text(window?.kind) && Number.isFinite(window.used_percent)
      && Number.isFinite(window.window_minutes) && (window.resets_at === null || text(window.resets_at))))

export function readAccounts(signal: AbortSignal) {
  return get<Accounts>('/accounts', signal, (body) => (body?.resident_conversation_id === null || text(body?.resident_conversation_id))
    && Array.isArray(body.accounts) && body.accounts.every(isAccount) && Array.isArray(body.providers)
    && body.providers.every((row: any) => isProvider(row?.id)))
}

export function changeAccount(conversation_id: string, action: 'switch' | 'logout' | 'usage/refresh', account?: string) {
  return write(`/accounts/${action}`, 200, (response) => readJson<{ accounts: Account[] }>(response,
    (body) => Array.isArray(body?.accounts) && body.accounts.every(isAccount)),
  { conversation_id, ...(account && { account, confirm: true }) })
}

export type LoginState = 'idle' | 'pending' | 'succeeded' | 'failed' | 'cancelled'
type LoginResult = { state: LoginState; error?: { code: string } }
const isLogin = (body: any) => ['idle', 'pending', 'succeeded', 'failed', 'cancelled'].includes(body?.state)
const loginPath = (provider: Provider) => `/accounts/login/${provider}`
export function readLogin(provider: Provider, signal: AbortSignal) {
  return get<LoginResult>(loginPath(provider), signal, isLogin)
}
export function startLogin(provider: Provider, account?: string) {
  return write(loginPath(provider), 202, (response) => readJson<LoginResult & { authorization_url?: string }>(response,
    (body) => isLogin(body) && (body.state !== 'pending' || text(body.authorization_url))), account ? { account } : {})
}
export function cancelLogin(provider: Provider) {
  return write(loginPath(provider), 200, (response) => readJson<LoginResult>(response, isLogin), undefined, 'DELETE')
}
export function submitLogin(provider: Provider, callback_url: string) {
  return write(`${loginPath(provider)}/callback`, 202, async () => {}, { callback_url })
}

export function sendDelivery(body: Delivery) {
  return write('/messages', 202, (response) => readJson<{ conversation_id: string; message: Message }>(response,
    (result) => typeof result?.conversation_id === 'string' && isMessage(result.message)
      && result.message.delivery_id === body.delivery_id), body)
}

export function abortTurn(id: string) {
  return write(`${conversationPath(id)}/abort`, 202, async () => {})
}

export function createConversation() {
  return write('/conversations', 201, (response) => readJson<Conversation>(response, isConversation), {})
}

export function updateConversation(id: string, change: { title: string } | { archived: boolean }) {
  return write(conversationPath(id), 200, (response) => readJson<Conversation>(response,
    (body) => body?.id === id && isConversation(body)), change, 'PATCH')
}

export function decideApproval(id: string, decision: Decision) {
  return write(`/approvals/${encodeURIComponent(id)}/${decision}`, 200, (response) => readJson<Approval>(response,
    (body) => isApproval(body) && body.id === id && body.state !== 'pending'))
}

export type AgentEvent = { type: 'delta'; key: string; text: string } | { type: 'message'; message: Message }
  | { type: 'title'; title: string } | { type: 'tool'; tool: Tool } | { type: 'turn'; running: boolean; error: string | null }
  | ({ type: 'status' } & EngineStatus) | { type: 'approval'; approval: Approval }

function decode(type: string, body: any): AgentEvent | undefined {
  if (type === 'delta' && typeof body?.message_key === 'string' && typeof body.text === 'string') {
    return { type, key: body.message_key, text: body.text }
  }
  if (type === 'title' && text(body?.title)) return { type, title: body.title }
  if (type === 'message' && isMessage(body)) return { type, message: body }
  if (type === 'tool' && isTool(body)) return { type, tool: body }
  if (type === 'turn' && (body?.state === 'running' || body?.state === 'idle')
    && (body.error === null || typeof body.error === 'string')) return { type, running: body.state === 'running', error: body.error }
  if (type === 'approval' && isApproval(body)) return { type, approval: body }
  if (type === 'status' && isEngine(body?.engine)) return { type, engine: body.engine, reason: text(body.reason) ? body.reason : undefined }
}

// EventSource cannot set the initial Last-Event-ID header from the history snapshot.
export async function watchEvents(id: string, after: number, stop: AbortSignal, open: () => void,
  receive: (id: number, event: AgentEvent) => void) {
  const timeout = deadline(35_000, 'event stream timed out', stop)
  try {
    const response = await fetch(`${api}${conversationPath(id)}/events`, {
      cache: 'no-store', signal: timeout.signal,
      headers: { Accept: 'text/event-stream', 'Last-Event-ID': String(after) },
    })
    if (!response.ok) throw new Error(`request failed (${response.status})`)
    if (!response.body || !response.headers.get('content-type')?.startsWith('text/event-stream')) {
      throw new Error('expected an event stream')
    }
    if (stop.aborted) return
    const reader = response.body.getReader()
    try {
      const decoder = new TextDecoder()
      const frames = agentFrames()
      open()
      while (!stop.aborted) {
        const { value, done } = await reader.read()
        if (stop.aborted) return
        if (done) throw new Error('event stream closed')
        timeout.renew()
        for (const frame of frames(decoder.decode(value, { stream: true }))) {
          if (frame.id <= after) continue
          let data: unknown
          try { data = JSON.parse(frame.data) } catch { throw new Error('invalid event JSON') }
          const event = decode(frame.type, data)
          if (event) receive(frame.id, event)
          after = frame.id
        }
      }
    } finally {
      reader.releaseLock()
    }
  } catch (cause) { throw timeout.error(cause) }
  finally { timeout.dispose() }
}
