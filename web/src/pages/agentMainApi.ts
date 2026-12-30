import { isWriteRefusal, readJson, UnknownWrite } from '../api'
import { agentFrames } from './agentSse'
import type { ContextRef, Conversation, Message, ReasoningDetail, StepDetail, Tool } from './agentApi'

const api = '/agent/api'

export type Channel = 'web' | 'imessage' | 'host'
// `dispatching` is sent to zeta but not yet running; it can no longer be cancelled, only stopped.
export type QueueItem = {
  event_id: string; channel: Channel; state: 'queued' | 'dispatching' | 'running'; position: number | null
  preview: string; sent_at: string; abort_requested: boolean
}
// `ended` names the event that just left `active`: its terminal reason and who asked to stop it, if anyone.
export type Ended = { event_id: string; channel: Channel; reason: string; requested_by: Channel | null }
export type QueueState = { queue: QueueItem[]; active: QueueItem | null; ended?: Ended | null }
export type RunnerStatus = { state: 'ready' } | { state: 'blocked'; cause: string }
export type MainSnapshot = QueueState & {
  conversation_id: string; last_event_id: number; messages: Message[]; has_older: boolean
  status: RunnerStatus; stopped_from_web?: Ended
}
export type Receipt = { event_id: string; state: 'accepted'; position: number | null }
export type SearchHit = { message_id: string; role: Message['role']; snippet: { text: string; hit: boolean }[] }
export type SearchContext = { target_id: string; messages: Message[]; has_before: boolean; has_after: boolean }
export type LegacyRow = Conversation & { preview: string }
export type LegacySnapshot = Conversation & { messages: Message[] }

// A live reasoning block: `text` extends it, or replaces it when `replace`.
export type ReasoningFrame = { id: string; text: string; replace: boolean; provider_summary: boolean }
export type MainEvent = { type: 'message'; message: Message } | { type: 'delta'; key: string; text: string }
  | { type: 'tool'; tool: Tool } | { type: 'reasoning'; reasoning: ReasoningFrame } | ({ type: 'queue' } & QueueState)
  | { type: 'runner_status'; status: RunnerStatus }

// D7 groups the runner's block causes. An unknown cause is treated as configuration: the page cannot promise a retry.
const transport = ['stream_interrupted', 'socket_unavailable', 'engine_unavailable']
export type BlockKind = 'ready' | 'transport' | 'configuration'
export const blockKind = (status: RunnerStatus): BlockKind => status.state === 'ready' ? 'ready'
  : transport.includes(status.cause) ? 'transport' : 'configuration'

const text = (value: unknown): value is string => typeof value === 'string'
const nullableText = (value: unknown) => value === null || text(value)
const count = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
const list = <T,>(value: unknown, valid: (row: any) => boolean): value is T[] => Array.isArray(value) && value.every(valid)
const absentOr = (value: unknown, valid: (value: unknown) => boolean) => value == null || valid(value)
const flag = (value: unknown) => typeof value === 'boolean'
const isTool = (body: any): body is Tool => text(body?.call_id) && text(body.name)
  && ['running', 'done', 'error', 'canceled'].includes(body.status) && absentOr(body.args, text) && absentOr(body.result, text)
  && absentOr(body.exit_code, Number.isSafeInteger) && absentOr(body.started_at, text) && absentOr(body.duration_ms, count)
  && absentOr(body.detail, flag)
const isStepDetail = (body: any): body is StepDetail => text(body?.args?.text) && flag(body.args.truncated)
  && (body.result === undefined || (text(body.result?.text) && flag(body.result.truncated) && absentOr(body.result.exit_code, Number.isSafeInteger)
    && absentOr(body.result.stdout, text) && absentOr(body.result.stderr, text) && absentOr(body.result.cwd_after, text) && count(body.result.images)))
const isReasoningDetail = (body: any): body is ReasoningDetail => text(body?.text) && flag(body.provider_summary)
const isMessage = (body: any): body is Message => text(body?.id) && text(body.text)
  && ['user', 'assistant', 'tool', 'reasoning', 'notice'].includes(body.role) && (body.tool === null || isTool(body.tool))
  && absentOr(body.reasoning, (value: any) => flag(value?.provider_summary) && flag(value.clipped))
  && nullableText(body.delivery_id) && [null, 'sent', 'delivery_unknown'].includes(body.state)
  && (body.context == null || (text(body.context.kind) && text(body.context.id) && text(body.context.label)))
  && absentOr(body.attachment, (value: any) => text(value?.artifact_id) && text(value.name) && text(value.mime) && count(value.size))
const isItem = (body: any): body is QueueItem => text(body?.event_id) && ['web', 'imessage', 'host'].includes(body.channel)
  && ['queued', 'dispatching', 'running'].includes(body.state) && (body.position === null || count(body.position))
  && text(body.preview) && text(body.sent_at) && typeof body.abort_requested === 'boolean'
const isQueue = (body: any): body is QueueState => list(body?.queue, isItem) && (body.active === null || isItem(body.active))
  && (body.ended == null || (text(body.ended.event_id) && ['web', 'imessage', 'host'].includes(body.ended.channel) && text(body.ended.reason)
    && [null, 'web', 'imessage'].includes(body.ended.requested_by)))
const isStatus = (body: any): body is RunnerStatus => body?.state === 'ready'
  || (body?.state === 'blocked' && text(body.cause))
const isConversation = (body: any): boolean => text(body?.id) && text(body.title) && text(body.updated_at)
  && typeof body.running === 'boolean' && nullableText(body.archived_at)

export class MainRefusal extends Error {
  constructor(readonly status: number, readonly code: string, readonly retryable: boolean, detail: string) { super(detail) }
}

async function call<T>(path: string, init: RequestInit, ms: number, read: (response: Response) => Promise<T>) {
  const ctrl = new AbortController()
  const stop = () => ctrl.abort()
  init.signal?.addEventListener('abort', stop)
  const timer = setTimeout(stop, ms)
  try {
    if (init.signal?.aborted) throw new DOMException('aborted', 'AbortError')
    return await read(await fetch(api + path, { cache: 'no-store', ...init, signal: ctrl.signal }))
  } finally {
    clearTimeout(timer)
    init.signal?.removeEventListener('abort', stop)
  }
}

const get = <T,>(path: string, signal: AbortSignal, valid: (body: any) => boolean) =>
  call(path, { signal }, 10_000, (response) => readJson<T>(response, valid))

// A 4xx (except 408), or a typed 503 when not strictRefusal, is the server's answer.
// Anything else (timeout, network drop, 5xx, 408, malformed success body) leaves the write unconfirmed and throws UnknownWrite.
async function post<T>(path: string, status: number, valid: (body: any) => boolean, body?: object,
  { method = 'POST', ms = 20_000, strictRefusal = false }: { method?: string; ms?: number; strictRefusal?: boolean } = {}): Promise<T> {
  try {
    return await call(path, { method, ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }) },
      ms, async (response) => {
        if (response.status === status) return readJson<T>(response, valid)
        const error = await response.json().catch(() => null)
        const code = text(error?.code) ? error.code : text(error?.error) ? error.error : ''
        if (isWriteRefusal(response.status) || (!strictRefusal && response.status === 503 && code)) {
          throw new MainRefusal(response.status, code, error?.retryable === true,
            text(error?.detail) ? error.detail : 'the agent refused the request.')
        }
        throw new UnknownWrite(new Error(`unconfirmed request (${response.status})`))
      })
  } catch (error) {
    if (error instanceof MainRefusal || error instanceof UnknownWrite) throw error
    throw new UnknownWrite(error)
  }
}

export const readMain = (signal: AbortSignal) => get<MainSnapshot>('/main', signal, (body) => text(body?.conversation_id)
  && count(body.last_event_id) && list(body.messages, isMessage) && typeof body.has_older === 'boolean'
  && isStatus(body.status) && isQueue(body))

export const sendMain = (body: { text: string; delivery_id: string; context?: ContextRef }) =>
  post<Receipt>('/main/messages', 202, (result) => text(result?.event_id) && result.state === 'accepted'
    && (result.position === null || count(result.position)), body)

const queueWrite = (id: string, action: 'cancel' | 'abort') =>
  post<unknown>(`/main/queue/${encodeURIComponent(id)}/${action}`, 202, () => true)
export const cancelQueued = (id: string) => queueWrite(id, 'cancel')
export const stopRunning = (id: string) => queueWrite(id, 'abort')

export async function searchMain(q: string, signal: AbortSignal) {
  const { results } = await get<{ results: SearchHit[] }>(`/main/search?q=${encodeURIComponent(q)}`, signal,
    (body) => list(body?.results, (row) => text(row?.message_id) && text(row.role)
      && list(row.snippet, (part) => text(part?.text) && typeof part.hit === 'boolean')))
  return results
}

export const readSearchContext = (id: string, signal: AbortSignal) =>
  get<SearchContext>(`/main/search/${encodeURIComponent(id)}/context`, signal,
    (body) => body?.target_id === id && list(body.messages, isMessage)
      && body.messages.some((message: Message) => message.id === id)
      && flag(body.has_before) && flag(body.has_after))

export const readStep = (id: string, signal: AbortSignal) => get<StepDetail>(`/main/steps/${encodeURIComponent(id)}`, signal, isStepDetail)
export const readReasoning = (id: string, signal: AbortSignal) =>
  get<ReasoningDetail>(`/main/steps/${encodeURIComponent(id)}`, signal, isReasoningDetail)

export const readHistory = (signal: AbortSignal) => get<{ conversations: LegacyRow[] }>('/history', signal,
  (body) => list(body?.conversations, (row) => isConversation(row) && text(row.preview))).then(({ conversations }) => conversations)
export const readLegacy = (id: string, signal: AbortSignal) => get<LegacySnapshot>(`/history/${encodeURIComponent(id)}`, signal,
  (body) => body?.id === id && isConversation(body) && list(body.messages, isMessage))

function decode(type: string, body: any): MainEvent | undefined {
  if (type === 'message' && isMessage(body)) return { type, message: body }
  if (type === 'delta' && text(body?.message_key) && text(body.text)) return { type, key: body.message_key, text: body.text }
  if (type === 'tool' && isTool(body)) return { type, tool: body }
  if (type === 'reasoning' && text(body?.id) && text(body.text) && flag(body.replace) && flag(body.provider_summary)) {
    return { type, reasoning: body }
  }
  if (type === 'queue' && isQueue(body)) return { type, queue: body.queue, active: body.active, ended: body.ended ?? null }
  if (type === 'runner_status' && isStatus(body)) return { type, status: body }
  // The engine `status` kind carries nothing this page shows; D7 state comes from `runner_status`.
}

export class StreamGone extends Error {}

// EventSource cannot set Last-Event-ID on the first request, so read the stream with fetch.
// `receive` gets every frame id, with its event when this page shows it, so the resume cursor is the last frame seen.
export async function watchMain(after: number, stop: AbortSignal, open: () => void, receive: (id: number, event?: MainEvent) => void) {
  const ctrl = new AbortController()
  const abort = () => ctrl.abort()
  stop.addEventListener('abort', abort)
  let timer = setTimeout(abort, 35_000)
  try {
    const response = await fetch(`${api}/main/events`, { cache: 'no-store', signal: ctrl.signal,
      headers: { Accept: 'text/event-stream', 'Last-Event-ID': String(after) } })
    // The cursor is gone (pruned, or another main thread): read a fresh snapshot.
    if (response.status === 409 || response.status === 410) throw new StreamGone('event cursor expired')
    if (!response.ok || !response.body || !response.headers.get('content-type')?.startsWith('text/event-stream')) {
      throw new Error(`event stream failed (${response.status})`)
    }
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    const frames = agentFrames()
    open()
    while (!stop.aborted) {
      const { value, done } = await reader.read()
      if (stop.aborted) return
      if (done) throw new Error('event stream closed')
      clearTimeout(timer)
      timer = setTimeout(abort, 35_000)
      for (const frame of frames(decoder.decode(value, { stream: true }))) {
        if (frame.id <= after) continue
        let data: unknown
        try { data = JSON.parse(frame.data) } catch { throw new Error('invalid event JSON') }
        receive(frame.id, decode(frame.type, data))
        after = frame.id
      }
    }
  } finally {
    clearTimeout(timer)
    stop.removeEventListener('abort', abort)
    ctrl.abort()
  }
}

// NM-260: the engine's MCP servers. Rows carry names and counts only; no command, URL, or value.
export type McpServer = {
  name: string; reserved: boolean; enabled: boolean; trusted: boolean; status: string; auth: 'none' | 'unauthorized'
  oauth: boolean; transport: 'stdio' | 'streamable-http' | null; tool_count: number; env: string[]; headers: string[]
}
export type McpRestart = { sessions: number; complete: boolean }
export type McpList = { revision: string; servers: McpServer[] }
export type McpWrite = McpList & { restart: McpRestart }
export type McpAdd = {
  name: string; command?: string; args?: string[]; url?: string; env?: Record<string, string>; headers?: Record<string, string>
  oauth: boolean; enabled: boolean
}

const names = (value: unknown) => list<string>(value, text)
const isServer = (row: any) => text(row?.name) && flag(row.reserved) && flag(row.enabled) && flag(row.trusted) && text(row.status)
  && ['none', 'unauthorized'].includes(row.auth) && flag(row.oauth) && (row.transport === null || ['stdio', 'streamable-http'].includes(row.transport))
  && count(row.tool_count) && names(row.env) && names(row.headers)
const isList = (body: any) => text(body?.revision) && list(body.servers, isServer)
const isWrite = (body: any) => isList(body) && count(body.restart?.sessions) && flag(body.restart.complete)
const server = (name: string, action: string) => `/mcp-servers/${encodeURIComponent(name)}/${action}`

export const readMcp = (signal: AbortSignal) => get<McpList>('/mcp-servers', signal, isList)
export const addMcp = (revision: string, body: McpAdd) => post<McpWrite>('/mcp-servers', 200, isWrite, { revision, ...body })
export const enableMcp = (revision: string, name: string, enabled: boolean) =>
  post<McpWrite>(server(name, 'enabled'), 200, isWrite, { revision, enabled })
export const removeMcp = (revision: string, name: string) => post<McpWrite>(server(name, 'remove'), 200, isWrite, { revision })
export const logoutMcp = (revision: string, name: string) => post<McpList>(server(name, 'logout'), 200, isList, { revision })
export const testMcp = (revision: string, name: string) =>
  post<{ status: string; tool_count: number }>(server(name, 'test'), 200, (body) => text(body?.status) && count(body.tool_count), { revision }, { ms: 320_000 })

// NM-260 M3: OAuth sign-in for one server at a time. Only the start reply carries the provider URL; never keep it.
export type McpSignInState = 'idle' | 'starting' | 'pending' | 'succeeded' | 'failed' | 'cancelled' | 'expired' | 'ended'
export type McpSignIn = { name?: string; state: McpSignInState; submitted?: boolean }
export type McpSignInStart = McpSignIn & { provider: string; authorization_url: string; expires_in: number }
const signInStates = ['idle', 'starting', 'pending', 'succeeded', 'failed', 'cancelled', 'expired', 'ended']
const isSignIn = (body: any) => signInStates.includes(body?.state) && absentOr(body.name, text) && absentOr(body.submitted, flag)
export const readMcpSignIn = (signal: AbortSignal) => get<McpSignIn>('/mcp-servers/sign-in', signal, isSignIn)
// zeta discovers and registers before it replies (up to about 40 s).
export const startMcpSignIn = (revision: string, name: string) => post<McpSignInStart>(server(name, 'sign-in'), 202,
  (body) => body?.state === 'pending' && text(body.provider) && text(body.authorization_url), { revision }, { ms: 75_000 })
export const submitMcpSignIn = (name: string, callback_url: string) =>
  post<McpSignIn>(server(name, 'sign-in/callback'), 202, isSignIn, { callback_url })
export const cancelMcpSignIn = (name: string) => post<McpSignIn>(server(name, 'sign-in'), 200, isSignIn, undefined, { method: 'DELETE' })

// ---- watchers (NM-260): stored filters over the activity stream; a hit is handed to the agent as an event ----------
export type WatcherFilter = { source: string; kinds: string[]; match: Record<string, string>; exclude: Record<string, string> }
export type WatcherJudge = { question: string; threshold: number }
export type WatcherSpec = { name: string; filter: WatcherFilter; judge: WatcherJudge | null }
export type Watcher = WatcherSpec & {
  id: number; enabled: boolean; created_by: 'agent' | 'operator'; version: number; created_at: string; updated_at: string
}
export type WatcherRow = Watcher & { last_hit_at: string | null; hits_24h: number }
export const hitOutcomes = ['delivered', 'refused_admission', 'delivery_failed', 'judge_unavailable', 'judge_rejected', 'gap', 'suppressed_open', 'recovery_not_needed'] as const
// `messages`: what the agent texted in the turn of the hit's main-thread event, when the server reports it.
export type HitMessage = { id: string; created_at: string; acknowledged_at: string | null }
export type WatchHit = {
  id: number; watcher_id: number; watcher_version: number; activity_id: number; source: string; external_id: string
  outcome: typeof hitOutcomes[number]; judge: Record<string, unknown> | null; detail: string | null; main_event_id: string | null; created_at: string
  messages?: HitMessage[]
  // The event's kind and title; null on a gap and on hits recorded before they were kept.
  kind: string | null; title: string | null
}
export type DryRun = { checked: number; matched: { id: number; kind: string | null; title: string | null; occurred_at: string | null }[] }

const rules = (value: any) => !!value && typeof value === 'object' && !Array.isArray(value) && Object.values(value).every(text)
const isWatcher = (row: any): row is Watcher => count(row?.id) && text(row.name) && flag(row.enabled)
  && ['agent', 'operator'].includes(row.created_by) && count(row.version) && text(row.created_at) && text(row.updated_at)
  && text(row.filter?.source) && list(row.filter.kinds, text) && rules(row.filter.match) && rules(row.filter.exclude)
  && (row.judge === null || (text(row.judge?.question) && typeof row.judge.threshold === 'number'))
const isHit = (row: any): row is WatchHit => count(row?.id) && count(row.watcher_id) && count(row.watcher_version)
  && count(row.activity_id) && text(row.source) && text(row.external_id) && hitOutcomes.includes(row.outcome)
  && (row.judge === null || typeof row.judge === 'object') && nullableText(row.detail) && nullableText(row.main_event_id) && text(row.created_at)
  && nullableText(row.kind) && nullableText(row.title) && (row.messages === undefined || list(row.messages, (m) => text(m?.id) && text(m.created_at) && nullableText(m.acknowledged_at)))

export const readWatchers = (signal: AbortSignal) => get<{ watchers: WatcherRow[] }>('/watchers', signal,
  (body) => list(body?.watchers, (row) => nullableText(row?.last_hit_at) && count(row.hits_24h) && isWatcher(row))).then(({ watchers }) => watchers)
export const readWatcher = (id: number, signal: AbortSignal) => get<Watcher>(`/watchers/${id}`, signal, (body) => isWatcher(body) && body.id === id)
export const readWatchHits = (id: number, before: number | null, signal: AbortSignal, limit = 50) =>
  get<{ hits: WatchHit[]; next_before: number | null }>(`/watchers/${id}/hits?limit=${limit}${before ? `&before=${before}` : ''}`, signal,
    (body) => list(body?.hits, isHit) && (body.next_before === null || count(body.next_before)))
export const createWatcher = (spec: WatcherSpec) => post<Watcher>('/watchers', 201, isWatcher, spec)
export const replaceWatcher = (id: number, version: number, spec: WatcherSpec) =>
  post<Watcher>(`/watchers/${id}`, 200, isWatcher, { ...spec, version }, { method: 'PUT' })
export const pauseWatcher = (id: number, version: number, paused: boolean) =>
  post<Watcher>(`/watchers/${id}/pause`, 200, isWatcher, { version, paused })
export const deleteWatcher = (id: number, version: number) =>
  post<unknown>(`/watchers/${id}?version=${version}`, 200, (body) => body?.deleted === true, undefined, { method: 'DELETE' })
export const testWatcher = (filter: WatcherFilter) => post<DryRun>('/watchers/test', 200, (body) => count(body?.checked)
  && list(body.matched, (row) => count(row?.id) && nullableText(row.kind) && nullableText(row.title) && nullableText(row.occurred_at)), filter)

// ---- memory review (NM-260 R12): what the hosted agent remembers --------------------------------------------------
export type MemoryEntry = {
  id: string; kind?: string; summary: string; automatic: boolean; accepted: boolean
  source_session_id: string | null; created_at: string | null; updated_at: string | null
}
export type MemoryKind = { key: string; name: string; description: string; entries: MemoryEntry[] }
export type MemoryOverview = { project_id: string; revision: string; profile: string | null; automatic?: boolean | null; kinds: MemoryKind[]; other: MemoryEntry[] }
export type MemorySource = { session_id: string; seq_start: number; seq_end: number; observed_at: string | null }
export type MemoryOperation = { type: string; automatic: boolean; reason: string; entry_ids: string[] }
export type MemoryVersion = { version: string; created_at: string | null; kind: string; operations: MemoryOperation[] }
export type MemoryEntryDetail = MemoryEntry & { body: string; truncated: boolean; sources: MemorySource[]; versions: MemoryVersion[] }
export type MemoryVersionDetail = MemoryVersion & { diff: string; diff_truncated: boolean; sources: MemorySource[] }
export type MemoryPrompt = { session_id: string; block: string | null; bytes: number | null; cap: number; last_resume_at: string | null }
export type MemoryCompaction = {
  id: number; session_id: string; started_at: string | null; ended_at: string
  token_count: number | null; turn: number | null
  // zeta session_compact_v1; null on older rows and in-turn runs of older engines
  cause?: 'idle' | 'request' | null; outcome?: 'committed' | 'floor_above_target' | 'cancelled' | 'stale' | null
  request_tokens?: number | null
}
export type MemoryCompactions = { items: MemoryCompaction[]; total_90d: number }
export type MemoryChange =
  | { op: 'accept' | 'resolve' | 'undo'; revision: string; target: string }
  | { op: 'update'; revision: string; target: string; content: string }
  | { op: 'add'; revision: string; kind: string; content: string }
export type MemoryChangeResult = { revision: string; entry_id?: string | null }

const isMemoryEntry = (row: any): boolean => text(row?.id) && absentOr(row.kind, text) && text(row.summary) && flag(row.automatic)
  && flag(row.accepted) && nullableText(row.source_session_id) && nullableText(row.created_at) && nullableText(row.updated_at)
const isSource = (row: any) => text(row?.session_id) && count(row.seq_start) && count(row.seq_end) && nullableText(row.observed_at)
const isVersion = (row: any): boolean => text(row?.version) && nullableText(row.created_at) && text(row.kind)
  && list(row.operations, (op) => text(op?.type) && flag(op.automatic) && text(op.reason) && list(op.entry_ids, text))
const isCompaction = (row: any): boolean => count(row?.id) && text(row.session_id)
  && nullableText(row.started_at) && text(row.ended_at)
  && (row.token_count === null || count(row.token_count))
  && (row.turn === null || count(row.turn))
  && absentOr(row.cause, text) && absentOr(row.outcome, text) && absentOr(row.request_tokens, count)

// A refused read carries its code (`turn_running`, `memory_unsupported`, `requests_unsupported`, ...) like a refused write.
const typedRead = <T,>(prefix: string, path: string, signal: AbortSignal, valid: (body: any) => boolean) =>
  call(`${prefix}${path}`, { signal }, 20_000, async (response) => {
    if (response.ok) return readJson<T>(response, valid)
    const error = await response.json().catch(() => null)
    throw new MainRefusal(response.status, text(error?.code) ? error.code : '', error?.retryable === true,
      text(error?.detail) ? error.detail : `request failed (${response.status})`)
  })
const memoryRead = <T,>(path: string, signal: AbortSignal, valid: (body: any) => boolean) => typedRead<T>('/memory', path, signal, valid)
const requestsRead = <T,>(path: string, signal: AbortSignal, valid: (body: any) => boolean) => typedRead<T>('/requests', path, signal, valid)

export const readMemory = (signal: AbortSignal) => memoryRead<MemoryOverview>('', signal, (body) => text(body?.revision)
  && absentOr(body.automatic, flag)
  && list(body.kinds, (kind) => text(kind?.key) && text(kind.name) && text(kind.description) && list(kind.entries, isMemoryEntry))
  && list(body.other, isMemoryEntry))
export const readMemoryEntry = (id: string, signal: AbortSignal) => memoryRead<MemoryEntryDetail>(`/entries/${encodeURIComponent(id)}`, signal,
  (body) => isMemoryEntry(body) && text(body.body) && flag(body.truncated) && list(body.sources, isSource) && list(body.versions, isVersion))
export const readMemoryLog = (signal: AbortSignal) => memoryRead<{ versions: MemoryVersion[] }>('/log', signal,
  (body) => list(body?.versions, isVersion)).then(({ versions }) => versions)
export const readMemoryVersion = (id: string, signal: AbortSignal) => memoryRead<MemoryVersionDetail>(`/log/${encodeURIComponent(id)}`, signal,
  (body) => isVersion(body) && text(body.diff) && flag(body.diff_truncated) && list(body.sources, isSource))
export const readMemoryPrompt = (signal: AbortSignal) => memoryRead<MemoryPrompt>('/prompt', signal, (body) => text(body?.session_id)
  && nullableText(body.block) && (body.bytes === null || count(body.bytes)) && count(body.cap) && nullableText(body.last_resume_at))
export const readMemoryCompactions = (signal: AbortSignal, limit = 50) =>
  memoryRead<MemoryCompactions>(`/compactions?limit=${limit}`, signal,
    (body) => list(body?.items, isCompaction) && count(body.total_90d))
export const changeMemory = (body: MemoryChange) =>
  post<MemoryChangeResult>('/memory/changes', 200, (result) => text(result?.revision) && absentOr(result.entry_id, nullableText), body)

// ---- requests (NM-260 E2): relay inbox items and open attention items (read-only) ----------------------------------
export const inboxKinds = ['bug_report', 'change_request', 'question', 'info', 'reply'] as const
export const inboxStatuses = ['new', 'claimed', 'done'] as const
export const inboxAuthorities = ['information', 'trusted_assignment'] as const
export const attentionKinds = ['decision', 'deferred', 'answer', 'decided'] as const
export type InboxKind = typeof inboxKinds[number]
export type InboxStatus = typeof inboxStatuses[number]
export type InboxAuthority = typeof inboxAuthorities[number]
export type AttentionKind = typeof attentionKinds[number]
export type RequestInboxItem = {
  id: string; origin: 'relay'; sender: string; kind: InboxKind; title: string
  created_at: string | null; updated_at: string | null; status: InboxStatus
  authority: InboxAuthority; has_body: boolean
}
export type RequestInboxDetail = RequestInboxItem & { body: string; truncated: boolean }
export type RequestAttentionItem = {
  id: string; kind: AttentionKind; title: string; requires_action: boolean
  session_id: string | null; created_at: string | null; updated_at: string | null
}
export type RequestsOverview = {
  project_id: string; inbox: RequestInboxItem[]; attention: RequestAttentionItem[]
}

const isRequestInbox = (row: any): boolean => text(row?.id) && row.origin === 'relay'
  && text(row.sender) && inboxKinds.includes(row.kind) && text(row.title)
  && nullableText(row.created_at) && nullableText(row.updated_at) && inboxStatuses.includes(row.status)
  && inboxAuthorities.includes(row.authority) && flag(row.has_body)
const isRequestAttention = (row: any): boolean => text(row?.id) && attentionKinds.includes(row.kind)
  && text(row.title) && flag(row.requires_action) && nullableText(row.session_id)
  && nullableText(row.created_at) && nullableText(row.updated_at)

export const readRequests = (signal: AbortSignal) => requestsRead<RequestsOverview>('', signal, (body) => text(body?.project_id)
  && list(body.inbox, isRequestInbox) && list(body.attention, isRequestAttention))
export const readRequestInboxDetail = (id: string, signal: AbortSignal) =>
  requestsRead<RequestInboxDetail>(`/inbox/${encodeURIComponent(id)}`, signal,
    (body) => isRequestInbox(body) && body.id === id && text(body.body) && flag(body.truncated))

// ---- improvements (NM-265 S2): read-only review of corrections, inert proposals, batches, and transitions --------
export const improvementTargetKinds = ['memory', 'skill', 'role', 'prompt', 'code'] as const
export const improvementProposalStates = [
  'pending', 'needs_revision', 'blocked', 'blocked_engine_feature',
  'approved', 'review_ready', 'applied', 'failed', 'rolled_back', 'dismissed',
] as const
export const improvementFilterStates = ['pending', 'applied', 'failed', 'rolled_back', 'dismissed'] as const
export const improvementCorrectionStates = ['pending', 'linked', 'resolved', 'dismissed'] as const
export const improvementCorrectionSources = ['operator_correction', 'self_observed'] as const
export const improvementAreas = ['memory', 'skill', 'role', 'prompt', 'code', 'workflow'] as const
export const improvementSeverities = ['low', 'medium', 'high', 'critical'] as const
export const improvementRisks = ['low', 'medium', 'high'] as const
export const improvementPrivacyChecks = ['passed', 'warn', 'failed', 'unchecked'] as const
export const improvementBatchTriggers = ['scheduled', 'on_demand', 'urgent'] as const
export const improvementBatchDeliveries = ['pending', 'sent', 'silent', 'failed', 'skipped'] as const
export const improvementTransitionActors = ['operator', 'agent', 'system'] as const
export const improvementTransitionResults = ['done', 'failed', 'stale', 'unknown', 'refused'] as const

export type ImprovementTargetKind = typeof improvementTargetKinds[number]
export type ImprovementProposalState = typeof improvementProposalStates[number]
export type ImprovementFilterState = typeof improvementFilterStates[number]
export type ImprovementCorrectionState = typeof improvementCorrectionStates[number]
export type ImprovementCorrectionSource = typeof improvementCorrectionSources[number]
export type ImprovementArea = typeof improvementAreas[number]
export type ImprovementSeverity = typeof improvementSeverities[number]
export type ImprovementRisk = typeof improvementRisks[number]
export type ImprovementPrivacyCheck = typeof improvementPrivacyChecks[number]
export type ImprovementBatchTrigger = typeof improvementBatchTriggers[number]
export type ImprovementBatchDelivery = typeof improvementBatchDeliveries[number]
export type ImprovementTransitionActor = typeof improvementTransitionActors[number]
export type ImprovementTransitionResult = typeof improvementTransitionResults[number]

export type ImprovementCorrection = {
  id: string; seq: number; source: ImprovementCorrectionSource; confirmed: boolean
  event_id: string; channel: string; event_at: string; actor: string
  area: ImprovementArea; severity: ImprovementSeverity; class_key: string
  summary: string; expected: string; state: ImprovementCorrectionState
  linked_proposals: string[]; created_at: string; terminal_at: string | null
}
export type ImprovementProposalCounts = {
  all: number; pending: number; applied: number; failed: number; rolled_back: number; dismissed: number
}
export type ImprovementProposalSummary = {
  id: string; seq: number; revision: number; state: ImprovementProposalState
  target_kind: ImprovementTargetKind; target_name: string; title: string; rationale: string
  risk: ImprovementRisk; privacy_check: ImprovementPrivacyCheck; evidence_count: number
  approval_command: string | null; batch_id: string | null; created_at: string; updated_at: string
}
export type ImprovementProposalBatchRef = {
  id: string; seq: number; slot: string; trigger_kind: ImprovementBatchTrigger
  activity_event_id: number | null; watch_hit_id: number | null; main_event_id: string | null
  delivery_state: ImprovementBatchDelivery; proposal_revision: number; created_at: string
}
export type ImprovementPrFacts = {
  number: number | null; url: string | null; head_sha: string | null
  review_verdict: string | null; ci_state: string | null; head_changed_after_review: boolean
}
export type ImprovementCodeChild = {
  state: string; attempt: number; head_sha: string | null; child_status: string | null
  report_status: string | null; report_head_sha: string | null; verdict: string | null; error_code: string | null
}
// The PR's recorded end: merged (with its merge commit when GitHub gave one) or closed without merge.
export type ImprovementCodeGithub = { outcome: 'merged' | 'closed'; merge_sha: string | null }
// NM-265 S7: an approved code proposal's worker, reviewer, blocked reason, and PR end.
// merge_policy is the server's one no-merge note.
export type ImprovementCodeFacts = {
  branch: string; base_sha: string | null; worker: ImprovementCodeChild; reviewer: ImprovementCodeChild | null
  blocked_reason: string | null; github: ImprovementCodeGithub | null; merge_policy: string
}
export type ImprovementMemoryFacts = { entry_id: string; revision: string | null }
export type ImprovementLibraryFacts = {
  installed_revision: string | null; activation_scope: string | null; rollback_command: string | null
  // prompt only: whether the resident session loaded the latest change
  activation: 'pending' | 'active' | 'failed' | null
}
export type ImprovementTransition = {
  id: number; proposal_revision: number; actor: ImprovementTransitionActor
  operator_event_id: string | null; from_state: string | null; to_state: string
  target_revision_before: string | null; target_revision_after: string | null
  memory_id: string | null; memory_revision: string | null
  pr_number: number | null; pr_url: string | null; pr_head_sha: string | null
  review_verdict: string | null; ci_state: string | null; head_changed_after_review: boolean
  activation_scope: string | null; audit_id: string | null; result: ImprovementTransitionResult
  detail: string; rollback_of_id: number | null; created_at: string
}
export type ImprovementProposalDetail = Omit<ImprovementProposalSummary, 'evidence_count' | 'batch_id'> & {
  expected_benefit: string
  before_document: string | null; before_truncated: boolean
  after_document: string | null; after_truncated: boolean
  diff: string | null; diff_truncated: boolean
  base_revision: string | null; content_hash: string
  risk_notes: string; checks: string[]; rollback_plan: string
  evidence: ImprovementCorrection[]; evidence_truncated: boolean
  batch: ImprovementProposalBatchRef | null
  pr: ImprovementPrFacts | null
  memory: ImprovementMemoryFacts | null
  library: ImprovementLibraryFacts | null
  code: ImprovementCodeFacts | null
  // The live approval gate of a code proposal (engine spawn features and the GitHub token); null for other kinds.
  code_flow_ready: boolean | null
  transitions: ImprovementTransition[]
  transitions_truncated: boolean
  transitions_next_before: number | null
}
export type ImprovementBatchItem = {
  position: number; proposal_id: string; proposal_revision: number; title: string
  target_kind: ImprovementTargetKind; target_name: string; state: ImprovementProposalState
  risk: ImprovementRisk; approval_command: string | null
}
export type ImprovementBatch = {
  id: string; seq: number; slot: string; trigger_kind: ImprovementBatchTrigger
  activity_event_id: number | null; watch_hit_id: number | null; main_event_id: string | null
  delivery_state: ImprovementBatchDelivery; delivery_message_id: string | null
  summary: string; created_at: string; items: ImprovementBatchItem[]
}
export type ImprovementProposalsPage = {
  proposals: ImprovementProposalSummary[]; counts: ImprovementProposalCounts; next_before: number | null
}
export type ImprovementBatchesPage = { batches: ImprovementBatch[]; next_before: number | null }
export type ImprovementCorrectionsPage = { corrections: ImprovementCorrection[]; next_before: number | null }

const nullableCount = (value: unknown) => value === null || count(value)
const isImprovementCorrection = (row: any): row is ImprovementCorrection => text(row?.id) && count(row.seq)
  && improvementCorrectionSources.includes(row.source) && flag(row.confirmed)
  && text(row.event_id) && text(row.channel) && text(row.event_at) && text(row.actor)
  && improvementAreas.includes(row.area) && improvementSeverities.includes(row.severity)
  && text(row.class_key) && text(row.summary) && text(row.expected)
  && improvementCorrectionStates.includes(row.state) && list(row.linked_proposals, text)
  && text(row.created_at) && nullableText(row.terminal_at)
const isProposalCounts = (body: any): body is ImprovementProposalCounts => !!body && count(body.all)
  && count(body.pending) && count(body.applied) && count(body.failed)
  && count(body.rolled_back) && count(body.dismissed)
const isProposalBase = (row: any) => text(row?.id) && count(row.seq) && count(row.revision) && row.revision >= 1
  && improvementProposalStates.includes(row.state) && improvementTargetKinds.includes(row.target_kind)
  && text(row.target_name) && text(row.title) && text(row.rationale)
  && improvementRisks.includes(row.risk) && improvementPrivacyChecks.includes(row.privacy_check)
  && nullableText(row.approval_command) && text(row.created_at) && text(row.updated_at)
const isProposalSummary = (row: any): row is ImprovementProposalSummary => isProposalBase(row)
  && count(row.evidence_count) && nullableText(row.batch_id)
const isBatchRef = (row: any): row is ImprovementProposalBatchRef => text(row?.id) && count(row.seq) && text(row.slot)
  && improvementBatchTriggers.includes(row.trigger_kind) && nullableCount(row.activity_event_id)
  && nullableCount(row.watch_hit_id) && nullableText(row.main_event_id)
  && improvementBatchDeliveries.includes(row.delivery_state) && count(row.proposal_revision) && text(row.created_at)
const isPrFacts = (row: any): row is ImprovementPrFacts => !!row && nullableCount(row.number) && nullableText(row.url)
  && nullableText(row.head_sha) && nullableText(row.review_verdict) && nullableText(row.ci_state)
  && flag(row.head_changed_after_review)
const isCodeChild = (row: any): row is ImprovementCodeChild => text(row?.state) && count(row.attempt)
  && nullableText(row.head_sha) && nullableText(row.child_status) && nullableText(row.report_status)
  && nullableText(row.report_head_sha) && nullableText(row.verdict) && nullableText(row.error_code)
const isCodeFacts = (row: any): row is ImprovementCodeFacts => text(row?.branch) && nullableText(row.base_sha)
  && isCodeChild(row.worker) && (row.reviewer === null || isCodeChild(row.reviewer))
  && nullableText(row.blocked_reason) && text(row.merge_policy)
  && (row.github === null || ((row.github?.outcome === 'merged' || row.github?.outcome === 'closed')
    && nullableText(row.github.merge_sha)))
const isMemoryFacts = (row: any): row is ImprovementMemoryFacts => text(row?.entry_id) && nullableText(row.revision)
const isLibraryFacts = (row: any): row is ImprovementLibraryFacts => !!row && nullableText(row.installed_revision)
  && nullableText(row.activation_scope) && nullableText(row.rollback_command)
  && (row.activation === null || ['pending', 'active', 'failed'].includes(row.activation))
const isTransition = (row: any): row is ImprovementTransition => count(row?.id) && count(row.proposal_revision)
  && improvementTransitionActors.includes(row.actor) && nullableText(row.operator_event_id)
  && nullableText(row.from_state) && text(row.to_state)
  && nullableText(row.target_revision_before) && nullableText(row.target_revision_after)
  && nullableText(row.memory_id) && nullableText(row.memory_revision)
  && nullableCount(row.pr_number) && nullableText(row.pr_url) && nullableText(row.pr_head_sha)
  && nullableText(row.review_verdict) && nullableText(row.ci_state) && flag(row.head_changed_after_review)
  && nullableText(row.activation_scope) && nullableText(row.audit_id)
  && improvementTransitionResults.includes(row.result) && text(row.detail)
  && nullableCount(row.rollback_of_id) && text(row.created_at)
const isProposalDetail = (body: any, id: string): body is ImprovementProposalDetail => isProposalBase(body) && body.id === id
  && text(body.expected_benefit)
  && nullableText(body.before_document) && flag(body.before_truncated)
  && nullableText(body.after_document) && flag(body.after_truncated)
  && nullableText(body.diff) && flag(body.diff_truncated)
  && nullableText(body.base_revision) && text(body.content_hash)
  && text(body.risk_notes) && list(body.checks, text) && text(body.rollback_plan)
  && list(body.evidence, isImprovementCorrection) && flag(body.evidence_truncated)
  && (body.batch === null || isBatchRef(body.batch))
  && (body.pr === null || isPrFacts(body.pr))
  && (body.memory === null || isMemoryFacts(body.memory))
  && (body.library === null || isLibraryFacts(body.library))
  && (body.code === null || isCodeFacts(body.code))
  && (body.code_flow_ready === null || flag(body.code_flow_ready))
  && list(body.transitions, isTransition) && flag(body.transitions_truncated)
  && nullableCount(body.transitions_next_before)
const isBatchItem = (row: any): row is ImprovementBatchItem => count(row?.position) && text(row.proposal_id)
  && count(row.proposal_revision) && text(row.title) && improvementTargetKinds.includes(row.target_kind)
  && text(row.target_name) && improvementProposalStates.includes(row.state)
  && improvementRisks.includes(row.risk) && nullableText(row.approval_command)
const isBatch = (row: any): row is ImprovementBatch => text(row?.id) && count(row.seq) && text(row.slot)
  && improvementBatchTriggers.includes(row.trigger_kind) && nullableCount(row.activity_event_id)
  && nullableCount(row.watch_hit_id) && nullableText(row.main_event_id)
  && improvementBatchDeliveries.includes(row.delivery_state) && nullableText(row.delivery_message_id)
  && text(row.summary) && text(row.created_at) && list(row.items, isBatchItem)

const improvementsRead = <T,>(path: string, signal: AbortSignal, valid: (body: any) => boolean) =>
  typedRead<T>('/improvements', path, signal, valid)

function queryString(params: Record<string, string | number | null | undefined>) {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') search.set(key, String(value))
  }
  const encoded = search.toString()
  return encoded ? `?${encoded}` : ''
}

export const readImprovementProposals = (
  options: { state?: ImprovementProposalState; target_kind?: ImprovementTargetKind; limit?: number; before?: number | null },
  signal: AbortSignal,
) => improvementsRead<ImprovementProposalsPage>(
  queryString({ state: options.state, target_kind: options.target_kind, limit: options.limit ?? 20, before: options.before }),
  signal,
  (body) => list(body?.proposals, isProposalSummary) && isProposalCounts(body.counts) && nullableCount(body.next_before),
)

export const readImprovementProposal = (
  id: string,
  signal: AbortSignal,
  options: { transitions_before?: number | null } = {},
) => improvementsRead<ImprovementProposalDetail>(
  `/proposals/${encodeURIComponent(id)}${queryString({ transitions_before: options.transitions_before })}`,
  signal,
  (body) => isProposalDetail(body, id),
)

// The operator's confirmed rollback of an applied skill or role proposal revision.
export const rollbackImprovement = (id: string, revision: number) =>
  post<{ state: string; already_rolled_back?: boolean }>(`/improvements/proposals/${encodeURIComponent(id)}/rollback`, 200,
    (body) => body?.state === 'rolled_back', { revision, confirm: true }, { ms: 60_000 })

export const readImprovementBatches = (
  options: { limit?: number; before?: number | null },
  signal: AbortSignal,
) => improvementsRead<ImprovementBatchesPage>(
  `/batches${queryString({ limit: options.limit ?? 20, before: options.before })}`,
  signal,
  (body) => list(body?.batches, isBatch) && nullableCount(body.next_before),
)

export const readImprovementBatch = (id: string, signal: AbortSignal) =>
  improvementsRead<ImprovementBatch>(`/batches/${encodeURIComponent(id)}`, signal, isBatch)

export const readImprovementCorrections = (
  options: { state?: ImprovementCorrectionState; source?: ImprovementCorrectionSource; area?: ImprovementArea; limit?: number; before?: number | null },
  signal: AbortSignal,
) => improvementsRead<ImprovementCorrectionsPage>(
  `/corrections${queryString({ state: options.state, source: options.source, area: options.area, limit: options.limit ?? 20, before: options.before })}`,
  signal,
  (body) => list(body?.corrections, isImprovementCorrection) && nullableCount(body.next_before),
)

// ---- personal manager (NM-267): structured people and commitments in agent.db ------------------------------------
export const personalSourceChannels = ['web', 'imessage', 'email', 'operator'] as const
export const commitmentDirections = ['operator_to_person', 'person_to_operator'] as const
export const commitmentStatuses = ['active', 'completed', 'canceled'] as const
export type PersonalSourceChannel = typeof personalSourceChannels[number]
export type CommitmentDirection = typeof commitmentDirections[number]
export type CommitmentStatus = typeof commitmentStatuses[number]

export type PersonRecord = {
  id: string
  display_name: string
  aliases: string[]
  birthday_month: number | null
  birthday_day: number | null
  birthday_year: number | null
  last_contact_at: string | null
  last_contact_date: string | null
  last_contact_source: PersonalSourceChannel | null
  contact_interval_days: number | null
  active_commitments: number
  created_at: string
  updated_at: string
  version: number
}

export type CommitmentRecord = {
  id: string
  person_id: string
  person_name: string
  direction: CommitmentDirection
  summary: string
  due_at: string | null
  due_date: string | null
  due_time: string | null
  review_on: string | null
  status: CommitmentStatus
  source_channel: PersonalSourceChannel
  source_event_id?: string | null
  completed_at?: string | null
  created_at?: string
  updated_at: string
  version: number
}

export type PersonDetail = PersonRecord & {
  commitments: CommitmentRecord[]
  commitments_truncated: boolean
  today: string
}

export type PeoplePage = {
  people: PersonRecord[]
  total: number
  limit: number
  offset: number
  next_offset: number | null
  today: string
}

export type CommitmentsPage = {
  commitments: CommitmentRecord[]
  total: number
  limit: number
  offset: number
  next_offset: number | null
  today: string
}

export type DueSoonPersonAlert = {
  kind: 'birthday' | 'cadence'
  days_until: number
  person_id: string
  display_name: string
  alias: string | null
  birthday_month: number | null
  birthday_day: number | null
}

export type PeopleDue = {
  today: string
  total_people: number
  total_active_commitments: number
  people_alerts: DueSoonPersonAlert[]
  commitments: CommitmentRecord[]
}

export type PersonCreateInput = {
  display_name: string
  aliases?: string[]
  birthday_month?: number | null
  birthday_day?: number | null
  birthday_year?: number | null
  last_contact_at?: string | null
  last_contact_date?: string | null
  contact_interval_days?: number | null
}

export type PersonUpdatePatch = {
  display_name?: string
  aliases?: string[]
  birthday_month?: number | null
  birthday_day?: number | null
  birthday_year?: number | null
  last_contact_at?: string | null
  last_contact_date?: string | null
  contact_interval_days?: number | null
}

export type CommitmentCreateInput = {
  person_id: string
  direction: CommitmentDirection
  summary: string
  due_at?: string | null
  due_date?: string | null
  due_time?: string | null
  review_on?: string | null
}

export type CommitmentUpdatePatch = {
  summary?: string
  direction?: CommitmentDirection
  due_at?: string | null
  due_date?: string | null
  due_time?: string | null
  review_on?: string | null
  snooze_days?: number
  status?: 'canceled'
}

export type PersonDeleteResult = {
  deleted: true
  id: string
  deleted_commitments: number
  retained_stores: string[]
  retention_note: string
}

export type CommitmentDeleteResult = {
  deleted: true
  id: string
  retained_stores: string[]
  retention_note: string
}

const nullableRange = (value: unknown, lo: number, hi: number) =>
  value === null || (count(value) && value >= lo && value <= hi)
const isSourceChannel = (value: unknown): value is PersonalSourceChannel =>
  text(value) && (personalSourceChannels as readonly string[]).includes(value)
const isYmd = (value: unknown): value is string => text(value) && /^\d{4}-\d{2}-\d{2}$/.test(value)
const isHm = (value: unknown): value is string => text(value) && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value)
const isSignedInt = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value)

const isPerson = (row: any): boolean => text(row?.id) && text(row.display_name)
  && list(row.aliases, text)
  && nullableRange(row.birthday_month, 1, 12)
  && nullableRange(row.birthday_day, 1, 31)
  && nullableRange(row.birthday_year, 1900, 2100)
  && (row.last_contact_at === null ? row.last_contact_date === null : (text(row.last_contact_at) && isYmd(row.last_contact_date)))
  && (row.last_contact_source === null || isSourceChannel(row.last_contact_source))
  && nullableRange(row.contact_interval_days, 7, 730)
  && count(row.active_commitments)
  && text(row.created_at) && text(row.updated_at) && count(row.version) && row.version >= 1

const isCommitmentFields = (row: any): boolean => text(row?.id) && text(row.person_id)
  && text(row.person_name)
  && text(row.direction) && (commitmentDirections as readonly string[]).includes(row.direction)
  && text(row.summary)
  && (row.due_at === null ? (row.due_date === null && row.due_time === null) : (text(row.due_at) && isYmd(row.due_date) && isHm(row.due_time)))
  && (row.review_on === null || isYmd(row.review_on))
  && text(row.status) && (commitmentStatuses as readonly string[]).includes(row.status)
  && isSourceChannel(row.source_channel)
  && text(row.updated_at) && count(row.version) && row.version >= 1

const isCommitment = (row: any): boolean => isCommitmentFields(row)
  && nullableText(row.source_event_id) && nullableText(row.completed_at) && text(row.created_at)

const isDuePersonAlert = (row: any): boolean => (row?.kind === 'birthday' || row?.kind === 'cadence')
  && isSignedInt(row.days_until) && text(row.person_id) && text(row.display_name) && nullableText(row.alias)
  && nullableRange(row.birthday_month, 1, 12)
  && nullableRange(row.birthday_day, 1, 31)

const isPersonDetail = (body: any, id: string): boolean =>
  isPerson(body) && body.id === id && list(body.commitments, isCommitment)
  && flag(body.commitments_truncated) && isYmd(body.today)

const peopleRead = <T,>(path: string, signal: AbortSignal, valid: (body: any) => boolean) =>
  typedRead<T>('/people', path, signal, valid)
const commitmentsRead = <T,>(path: string, signal: AbortSignal, valid: (body: any) => boolean) =>
  typedRead<T>('/commitments', path, signal, valid)
const personalWrite = <T,>(path: string, status: number, valid: (body: any) => boolean, body?: object, method = 'POST') =>
  post<T>(path, status, valid, body, { method, strictRefusal: true })

export const readPeople = (
  options: { q?: string; limit?: number; offset?: number } = {},
  signal: AbortSignal,
) => peopleRead<PeoplePage>(
  queryString({ q: options.q, limit: options.limit ?? 100, offset: options.offset }),
  signal,
  (body) => list(body?.people, isPerson) && count(body.total) && count(body.limit) && count(body.offset)
    && (body.next_offset === null || (count(body.next_offset) && body.next_offset > body.offset))
    && isYmd(body.today),
)

export const readPeopleDue = (signal: AbortSignal) =>
  peopleRead<PeopleDue>(
    '/due',
    signal,
    (body) => isYmd(body?.today) && count(body.total_people) && count(body.total_active_commitments)
      && list(body.people_alerts, isDuePersonAlert)
      && list(body.commitments, (row) => isCommitmentFields(row) && row.status === 'active'),
  )

export const readPerson = (id: string, signal: AbortSignal) =>
  peopleRead<PersonDetail>(`/${encodeURIComponent(id)}`, signal, (body) => isPersonDetail(body, id))

export const createPerson = (id: string, input: PersonCreateInput) =>
  personalWrite<PersonRecord>('/people', 201, (body) => isPerson(body) && body.id === id, { ...input, create_id: id })

export const updatePerson = (id: string, expectedVersion: number, patch: PersonUpdatePatch) =>
  personalWrite<PersonRecord>(`/people/${encodeURIComponent(id)}`, 200, (body) => isPerson(body) && body.id === id,
    { expected_version: expectedVersion, ...patch }, 'PATCH')

export const deletePerson = (id: string, expectedVersion: number) =>
  personalWrite<PersonDeleteResult>(`/people/${encodeURIComponent(id)}?expected_version=${encodeURIComponent(String(expectedVersion))}`, 200,
    (body) => body?.deleted === true && body.id === id && count(body.deleted_commitments)
      && list(body.retained_stores, text) && text(body.retention_note),
    undefined, 'DELETE')

export const readCommitments = (
  options: {
    person_id?: string
    status?: CommitmentStatus | 'all'
    direction?: CommitmentDirection
    due_before?: string
    review_before?: string
    limit?: number
    offset?: number
  } = {},
  signal: AbortSignal,
) => commitmentsRead<CommitmentsPage>(
  queryString({
    person_id: options.person_id,
    status: options.status,
    direction: options.direction,
    due_before: options.due_before,
    review_before: options.review_before,
    limit: options.limit ?? 100,
    offset: options.offset,
  }),
  signal,
  (body) => list(body?.commitments, isCommitment) && count(body.total) && count(body.limit) && count(body.offset)
    && (body.next_offset === null || (count(body.next_offset) && body.next_offset > body.offset))
    && isYmd(body.today),
)

export const readCommitment = (id: string, signal: AbortSignal) =>
  commitmentsRead<CommitmentRecord>(`/${encodeURIComponent(id)}`, signal, (body) => isCommitment(body) && body.id === id)

export const createCommitment = (id: string, input: CommitmentCreateInput) =>
  personalWrite<CommitmentRecord>('/commitments', 201, (body) => isCommitment(body) && body.id === id, { ...input, create_id: id })

export const updateCommitment = (id: string, expectedVersion: number, patch: CommitmentUpdatePatch) =>
  personalWrite<CommitmentRecord>(`/commitments/${encodeURIComponent(id)}`, 200, (body) => isCommitment(body) && body.id === id,
    { expected_version: expectedVersion, ...patch }, 'PATCH')

export const completeCommitment = (id: string, expectedVersion: number) =>
  personalWrite<CommitmentRecord>(`/commitments/${encodeURIComponent(id)}/complete`, 200,
    (body) => isCommitment(body) && body.id === id, { expected_version: expectedVersion })

export const deleteCommitment = (id: string, expectedVersion: number) =>
  personalWrite<CommitmentDeleteResult>(`/commitments/${encodeURIComponent(id)}?expected_version=${encodeURIComponent(String(expectedVersion))}`, 200,
    (body) => body?.deleted === true && body.id === id
      && list(body.retained_stores, text) && text(body.retention_note),
    undefined, 'DELETE')
