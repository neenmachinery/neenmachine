import { isWriteRefusal, readJson } from '../api'


const api = '/agent/api'
// Preview excerpts can end inside a Markdown span, so strip its delimiters even if unpaired.
export function plainPreview(text: string) {
  return text.replace(/^\s{0,3}(?:#{1,6}|>|[-+])(?=\s|$)\s*/gm, '')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1').replace(/[*`~]|(?<!\w)_+|_+(?!\w)/g, '')
}

export type Engine = 'ready' | 'connecting' | 'unavailable'
export type EngineStatus = { engine: Engine; reason?: string }

export type ToolStatus = 'running' | 'done' | 'error' | 'canceled'
// One tool call. A row from before NM-254 has only `call_id`, `name`, and `status`: it shows its stored name, no args.
export type Tool = {
  call_id: string; name: string; status: ToolStatus
  args?: string | null; result?: string | null; exit_code?: number | null
  started_at?: string | null; duration_ms?: number | null; detail?: boolean
}
// GET /agent/api/main/steps/{id}: the redacted full text of one step; `result` is absent while it runs.
export type StepDetail = {
  args: { text: string; truncated: boolean }
  result?: { text: string; truncated: boolean; exit_code: number | null; stdout: string | null; stderr: string | null; cwd_after: string | null; images: number }
}
const contextKinds = ['ticket', 'artifact', 'page', 'board', 'activity'] as const
export type ContextRef = { kind: typeof contextKinds[number]; id: string }
export type ContextLabel = ContextRef & { label: string }
// A reasoning row's fields. Codex reasoning is the provider's summary of hidden reasoning; `clipped`: the row text is a
// preview, and the full text comes from the steps endpoint.
export type ReasoningFields = { provider_summary: boolean; clipped: boolean }
// GET /agent/api/main/steps/{id} of a reasoning row: the redacted full text.
export type ReasoningDetail = { text: string; provider_summary: boolean }
export type Message = {
  id: string; role: 'user' | 'assistant' | 'tool' | 'reasoning' | 'notice'; text: string
  // When the row was stored (absent on a streaming reply).
  created_at?: string
  context?: ContextLabel | null
  // state 'sent' on a main-thread assistant row: texted to the operator with message().
  delivery_id: string | null; state: 'sent' | 'delivery_unknown' | null; tool: Tool | null
  reasoning?: ReasoningFields | null
  // A message() attachment row: the artifact the agent texted.
  attachment?: Attachment
  // A main-thread row's engine turn (its event, or a wake's turn); absent on older rows and host notes.
  turn?: string | null
}
export type Attachment = { artifact_id: string; name: string; mime: string; size: number }
// One step of a turn's activity: a tool call, or a reasoning block. Its id is its row id, the same live and committed.
// A live reasoning block holds all of its text so far; a committed one holds its preview.
export type Reasoning = { id: string; text: string; summary: boolean; clipped: boolean; live: boolean }
export type Step = { kind: 'tool'; id: string; tool: Tool } | { kind: 'reasoning'; id: string; reasoning: Reasoning }
export type Conversation = {
  id: string; title: string; running: boolean; updated_at: string; archived_at: string | null
}

const text = (value: unknown): value is string => typeof value === 'string'
const isEngine = (value: unknown): value is Engine => value === 'ready' || value === 'connecting' || value === 'unavailable'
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
  capabilities: string[]
  resident: { controllers: number; controller_limit: number; sessions: number; session_limit: number }
}

export async function readEngine(signal: AbortSignal) {
  const body = await get<Partial<EngineDetails> & { engine: Engine; reason?: unknown; host_context?: unknown }>('/status', signal, (body) => isEngine(body?.engine))
  return { details: body, engine: body.engine, reason: text(body.reason) ? body.reason : undefined, hostContext: body.host_context === true }
}

export class AgentRefusal extends Error {
  constructor(readonly code: string, detail: string, ) { super(detail) }
}

function write<T>(path: string, status: number, read: (response: Response) => Promise<T>, body?: object, method = 'POST') {
  return request(path, {
    method, ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  }, 20_000, async (response) => {
    if (response.status !== status) {
      const error = await response.json().catch(() => null)
      if (isWriteRefusal(response.status) || (response.status === 503 && error?.code === 'engine_unavailable')) {
        throw new AgentRefusal(typeof error?.code === 'string' ? error.code : '',
          typeof error?.detail === 'string' ? error.detail : 'the agent refused the request.')
      }
      throw new Error('unconfirmed request')
    }
    return read(response)
  })
}

export type Provider = 'claude' | 'codex'
export type Account = {
  id: string; label: string; available: boolean; current: boolean; default: boolean
  usage: { freshness: string; error?: string | null; snapshot: { captured_at: string; windows: UsageWindow[]; model_windows: UsageWindow[] } | null }
}
type UsageWindow = { kind: string; used_percent: number; window_minutes: number; resets_at: string | null }
const isWindow = (window: any) => text(window?.kind) && Number.isFinite(window.used_percent)
  && Number.isFinite(window.window_minutes) && (window.resets_at === null || text(window.resets_at))
export type Accounts = { login_callback?: boolean; resident_conversation_id: string | null; accounts: Account[]; providers: { id: Provider; credentials_present: boolean }[] }
const isProvider = (value: unknown): value is Provider => value === 'claude' || value === 'codex'
const isAccount = (row: any) => text(row?.id) && text(row.label) && typeof row.available === 'boolean'
  && typeof row.current === 'boolean' && typeof row.default === 'boolean' && text(row.usage?.freshness)
  && (row.usage.snapshot === null || text(row.usage.snapshot?.captured_at)
    && [row.usage.snapshot.windows, row.usage.snapshot.model_windows].every((rows) => Array.isArray(rows) && rows.every(isWindow)))

export function readAccounts(signal: AbortSignal) {
  return get<Accounts>('/accounts', signal, (body) => (body?.resident_conversation_id === null || text(body?.resident_conversation_id))
    && Array.isArray(body.accounts) && body.accounts.every(isAccount) && Array.isArray(body.providers)
    && body.providers.every((row: any) => isProvider(row?.id)))
}

// The /agent loader starts the first accounts read beside the page chunk; the account control that mounts next takes it
// instead of reading again. None starts while a control is mounted (it reads for itself). A newer navigation replaces
// an unclaimed read, and an aborted one drops its read, so a held read is never older than the navigation that shows it.
type Preloaded = { promise: Promise<Accounts>; abort: AbortController }
let preloaded: Preloaded | undefined
let holders = 0
export function preloadAccounts(signal: AbortSignal) {
  if (holders || signal.aborted) return
  preloaded?.abort.abort()
  const abort = new AbortController()
  const entry: Preloaded = { promise: readAccounts(abort.signal), abort }
  entry.promise.catch(() => {})
  preloaded = entry
  signal.addEventListener('abort', () => {
    if (preloaded !== entry) return
    preloaded = undefined
    abort.abort()
  }, { once: true })
}
// A mounted account control's reads. The first one takes the loader's read when it settled for `conversation`; a failed
// read, one for another conversation, and every later read read fresh.
export function holdAccounts() {
  holders++
  let held = preloaded
  preloaded = undefined
  return {
    read(conversation: string | null, signal: AbortSignal) {
      const hit = held
      held = undefined
      const fresh = () => readAccounts(signal)
      if (!hit) return fresh()
      signal.addEventListener('abort', () => hit.abort.abort(), { once: true })
      return hit.promise.then((value) => value.resident_conversation_id === conversation ? value : fresh(), fresh)
    },
    release() {
      holders--
      held?.abort.abort()
      held = undefined
    },
  }
}

export function changeAccount(action: 'switch' | 'logout' | 'usage/refresh', account?: string) {
  return write(`/accounts/${action}`, 200, (response) => readJson<{ accounts: Account[] }>(response,
    (body) => Array.isArray(body?.accounts) && body.accounts.every(isAccount)),
  account ? { account, confirm: true } : undefined)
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
