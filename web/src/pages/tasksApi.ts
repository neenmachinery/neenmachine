// The /tasks/api interface as the page uses it: shapes, runtime checks of every success response, and
// errors that keep the API's code (stale_update, *_not_found) and the current resource of a conflict.

import { isWriteRefusal, UnknownWrite } from '../api'

export const api = '/tasks/api'
export const statuses = ['backlog', 'todo', 'in_progress', 'done', 'canceled'] as const
export const priorities = ['none', 'low', 'medium', 'high', 'urgent'] as const
export const arcStatuses = ['planned', 'active', 'done', 'canceled'] as const
export type Status = (typeof statuses)[number]
export type Priority = (typeof priorities)[number]
export type ArcStatus = (typeof arcStatuses)[number]

export type Author = { name: string; login: string | null }
export type Audit = { created_at: string; updated_at: string; created_by: Author; updated_by: Author }
export type Ref = { id: string; key: string; name: string }
export type Project = Audit & {
  id: string; key: string; name: string; description: string; archived: boolean; version: number
  ticket_count: number; open_ticket_count: number; doc_count: number; arc_count: number
}
export type ArcRef = { id: string; title: string; status: ArcStatus }
export type Progress = { done: number; total: number }
export type Arc = Audit & ArcRef & { description: string; version: number; progress: Progress; project: Ref }
export type TicketSummary = {
  id: string; key: string; number: number; title: string; status: Status; priority: Priority; labels: string[]
  comment_count: number; version: number; created_at: string; updated_at: string; project: Ref; arc: ArcRef | null
}
export type Link = { url: string; title: string }
export type Ticket = TicketSummary & Audit & { body: string; links: Link[] }
export type SavedView = Audit & { id: string; name: string; url: string; version: number }
export type Doc = Audit & { id: string; title: string; body: string; project: Ref }
export type Comment = { id: string; body: string; author: Author; created_at: string }
export type Page<T> = { items: T[]; total: number; limit: number; offset: number }
export type TicketPage = { items: TicketSummary[]; next_cursor: string | null; has_more: boolean }
// One row of the /changes cursor feed: what changed, not its new body. Delete, trash and purge carry no version, nor
// does a doc or comment change; a saved view belongs to no project, so its project_id is ''. Trash and purge remove the
// entity, restore brings it back.
export const changeTypes = ['project', 'arc', 'ticket', 'doc', 'comment', 'view'] as const
const changeOps = ['create', 'update', 'delete', 'trash', 'restore', 'purge'] as const
export type TaskChange = {
  id: number; entity_type: (typeof changeTypes)[number]; entity_id: string; project_id: string
  op: (typeof changeOps)[number]; version: number | null; occurred_at: string
}
export type ChangePage = { items: TaskChange[]; next_cursor: number; has_more: boolean; reset_required: boolean }

type TrashRoot =
  | { root_type: 'project' | 'ticket'; key: string }
  | { root_type: 'arc' | 'doc'; key: null }
export type RestoredTask = TrashRoot & { id: string; title: string; project: Ref }
export type TrashEntry = Omit<RestoredTask, 'id' | 'root_type' | 'key'> & TrashRoot & {
  id: string; root_id: string; deleted_at: string; deleted_by?: Author | null
  counts: { arcs: number; tickets: number; docs: number }
}

type Check = (body: any) => boolean
const text = (value: unknown) => typeof value === 'string'
const count = (value: unknown) => Number.isInteger(value) && (value as number) >= 0
const time = (value: unknown) => typeof value === 'string' && Number.isFinite(Date.parse(value))
const isAuthor: Check = (body) => text(body?.name) && (body.login === null || text(body.login))
const isAudit: Check = (body) => time(body?.created_at) && time(body?.updated_at) && isAuthor(body?.created_by) && isAuthor(body?.updated_by)
const id = (value: unknown) => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value)
const isRef: Check = (body) => id(body?.id) && text(body?.key) && text(body?.name)

const isTrashRoot: Check = (body) => isRef(body?.project) && text(body.title) && (
  body.root_type === 'project' ? body.key === body.project.key && !!body.key
    : body.root_type === 'ticket' ? text(body.key) && !!body.key
      : (body.root_type === 'arc' || body.root_type === 'doc') && body.key === null
)
export const isRestoredTask: Check = (body) => id(body?.id) && isTrashRoot(body)
export const isTrashEntry: Check = (body) => id(body?.id) && id(body.root_id) && isTrashRoot(body) && time(body.deleted_at) &&
  (body.deleted_by == null || isAuthor(body.deleted_by)) &&
  count(body.counts?.arcs) && count(body.counts?.tickets) && count(body.counts?.docs)

export const isArcRef: Check = (body) => id(body?.id) && text(body?.title) && arcStatuses.includes(body?.status)
export const isArc: Check = (body) => isArcRef(body) && text(body.description) && count(body.version) && isRef(body.project) &&
  count(body?.progress?.done) && count(body?.progress?.total) && body.progress.done <= body.progress.total && isAudit(body)
export const isProject: Check = (body) => isRef(body) && text(body.description) && typeof body.archived === 'boolean' &&
  count(body.version) && count(body.ticket_count) && count(body.open_ticket_count) && count(body.doc_count) && count(body.arc_count) && isAudit(body)
export const isTicketSummary: Check = (body) => id(body?.id) && text(body?.key) && count(body?.number) && text(body?.title) &&
  statuses.includes(body?.status) && priorities.includes(body?.priority) && Array.isArray(body?.labels) && body.labels.every(text) &&
  count(body?.comment_count) && count(body?.version) && time(body?.created_at) && time(body?.updated_at) && isRef(body?.project) &&
  (body.arc === null || isArcRef(body.arc))
export const isTicket: Check = (body) => isTicketSummary(body) && text(body.body) && isAudit(body) &&
  Array.isArray(body.links) && body.links.every((link: any) => text(link?.url) && text(link?.title))
export const isSavedView = (body: any): body is SavedView => id(body?.id) && text(body?.name) &&
  typeof body?.url === 'string' && body.url.startsWith('/tasks?') && count(body.version) && isAudit(body)
export const isDoc: Check = (body) => text(body?.id) && text(body?.title) && text(body?.body) && isRef(body?.project) && isAudit(body)
export const isComment: Check = (body) => text(body?.id) && text(body?.body) && isAuthor(body?.author) && time(body?.created_at)
export const isCommentAdded: Check = (body) => isComment(body?.comment) && count(body?.ticket_version)
export const isPage = (item: Check): Check => (body) =>
  Array.isArray(body?.items) && body.items.every(item) && count(body?.total) && count(body?.limit) && count(body?.offset)
export const isTicketPage: Check = (body) => Array.isArray(body?.items) && body.items.every(isTicketSummary) &&
  typeof body?.has_more === 'boolean' && (body.has_more ? text(body.next_cursor) && body.next_cursor !== '' : body.next_cursor === null)
const isChange: Check = (body) => count(body?.id) && changeTypes.includes(body?.entity_type) &&
  text(body?.entity_id) && text(body?.project_id) && changeOps.includes(body?.op) &&
  (body?.version === null || count(body?.version)) && time(body?.occurred_at)
export const isChangePage: Check = (body) => Array.isArray(body?.items) && body.items.every(isChange) && count(body?.next_cursor) &&
  typeof body?.has_more === 'boolean' && typeof body?.reset_required === 'boolean'

// A refused request. `code` is the API's stable code; `current` is the resource now stored (409 only).
export class ApiError extends Error {
  constructor(readonly status: number, readonly code: string, message: string, readonly current: unknown = null) {
    super(message)
  }
}

export const unreachable = 'cannot reach the tasks service. check the connection and try again.'
// The text to show for a failed request: fetch throws TypeError when the network fails.
export const failure = (error: unknown) => (error instanceof TypeError ? unreachable : (error as Error).message)

const safeTaskDetail = (message: string) =>
  /\btasks\b/i.test(message) && !/[<>]/.test(message) && !/^request failed\b/i.test(message)
const cleanSentence = (message: string) => `${message.replace(/[\s.!?…]+$/, '')}.`

function refusalReason(error: ApiError) {
  const unsafe = /[<>]/.test(error.message) || /^request failed\s*\(\d+\)$/i.test(error.message)
  return unsafe ? `the tasks service rejected the request (${error.status}).` : cleanSentence(error.message)
}

function unknownWriteReason(cause: unknown): string {
  if (cause instanceof TypeError) return 'cannot reach the tasks service.'
  if (cause instanceof SyntaxError) return 'the tasks service sent a response this page cannot read.'
  if (cause instanceof DOMException && cause.name === 'TimeoutError') return 'the tasks service did not respond in time.'
  if (cause instanceof ApiError) {
    return safeTaskDetail(cause.message) ? cleanSentence(cause.message) : `the tasks service returned an error (${cause.status}).`
  }
  if (cause instanceof Error && safeTaskDetail(cause.message)) return cleanSentence(cause.message)
  return 'the tasks service did not confirm the request.'
}

// A failed write's message, ending in one full stop. A refusal (4xx) did not write: "could not save NM-1: <reason>.".
// Any other failure (5xx, no response, an answer the page cannot read) may have written, so the result is unknown;
// preserve the tasks-service cause without leaking generic "request failed" or raw HTML.
export function writeFailure(doing: string, error: unknown) {
  if (error instanceof ApiError && isWriteRefusal(error.status)) {
    return `could not ${doing}: ${refusalReason(error)}`
  }
  const unknown = error instanceof UnknownWrite ? error : new UnknownWrite(error)
  const tail = unknown.message.endsWith('write not confirmed. current state refreshed.')
    ? 'write not confirmed. current state refreshed.'
    : 'status unknown. refresh before retrying.'
  return `tried to ${doing}: ${unknownWriteReason(unknown.cause)} ${tail}`
}

async function refused(response: Response): Promise<ApiError> {
  let body: any = null
  try {
    body = await response.json()
  } catch {}
  const detail = typeof body?.detail === 'string' && body.detail ? body.detail : `request failed (${response.status})`
  return new ApiError(response.status, typeof body?.code === 'string' ? body.code : '', (/^[A-Z][A-Z0-9]*-\d+\b/.test(detail) ? detail : detail.charAt(0).toLowerCase() + detail.slice(1)), body?.current ?? null)
}

// One request. A refusal throws ApiError; a success must be the shape `valid` accepts (204 gives null).
export async function request<T>(method: string, path: string, valid: Check | null, body?: object, signal?: AbortSignal, headers?: Record<string, string>): Promise<T> {
  const requestHeaders = body || headers ? { ...(body && { 'Content-Type': 'application/json' }), ...headers } : undefined
  const response = await fetch(`${api}${path}`, {
    method, signal, cache: 'no-store', ...(requestHeaders && { headers: requestHeaders }), ...(body && { body: JSON.stringify(body) }),
  })
  if (!response.ok) throw await refused(response)
  if (response.status === 204 || !valid) return null as T
  const json = await response.json()
  if (!valid(json)) throw new Error('the tasks service sent a response this page cannot read.')
  return json
}

export const get = <T>(path: string, valid: Check, signal?: AbortSignal) => request<T>('GET', path, valid, undefined, signal)
export const query = (params: Record<string, string | undefined>) =>
  new URLSearchParams(Object.entries(params).filter((entry): entry is [string, string] => !!entry[1])).toString()

export const ticketPath = (key: string) => `/tickets/${encodeURIComponent(key)}`
export const projectPath = (key: string) => `/projects/${encodeURIComponent(key)}`
export const arcPath = (id: string) => `/arcs/${encodeURIComponent(id)}`
export const docPath = (id: string) => `/docs/${encodeURIComponent(id)}`

// The form field a 422 detail names first ("title: ...", "links.0.url: ..."), so the page can focus it.
export function invalidField(error: unknown) {
  return error instanceof ApiError && error.status === 422 ? /^([a-z_]+)[.:]/.exec(error.message)?.[1] ?? null : null
}

// Labels as typed: commas or spaces between them, case folded, repeats dropped.
export const parseLabels = (value: string) => [...new Set(value.toLowerCase().split(/[\s,]+/).filter(Boolean))]

// Links as typed: one per line, the URL first, then an optional title.
export function parseLinks(value: string): Link[] {
  return value.split('\n').map((line) => line.trim()).filter(Boolean).map((line) => {
    const [url, ...title] = line.split(/\s+/)
    return { url, title: title.join(' ') }
  })
}
export const formatLinks = (links: Link[]) => links.map(({ url, title }) => (title ? `${url} ${title}` : url)).join('\n')
