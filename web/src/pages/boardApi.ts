import type { LayoutItem, SemanticDocument } from '../boardLayout'

export type Turn = { state: 'human' | 'agent_waiting' | 'agent_active'; turn_id: string | null; agent: string | null }
export type BoardSummary = { id: string; title: string; version: number; updated_at: string; turn: Turn }
export type BoardList = { items: BoardSummary[]; total: number; limit: number; offset: number }
export type BoardDocument = {
  id: string
  title: string
  version: number
  updated_at: string
  turn: Turn
  elements: Record<string, unknown>[]
  structure: SemanticDocument
  layout: {
    anchor?: { x: number; y: number } | null
    items: LayoutItem[]
    bounds: { min_x: number; min_y: number; max_x: number; max_y: number } | null
  }
  change_cursor: number
  image: { media_type: 'image/png'; url: string; warnings: unknown[] }
}
export type BoardEvent = { board_id: string; version: number; kind: string; turn: Turn; actor: { kind: string; name: string }; summary: string }
export type ResetEvent = { board_id: string; reason: 'cursor_pruned' | 'cursor_ahead'; current_cursor: number; current_version: number }
export type BoardFailure = Error & { status: number; code: string; body: Record<string, unknown> }
export type HistoryEvent = {
  id: number
  version: number
  kind: string
  turn_id: string | null
  actor_kind: 'human' | 'agent'
  actor_name: string
  summary: string
  occurred_at: string
}
export type ReviewChange = { id: string; status: 'added' | 'changed' | 'removed' }
export type BoardTurnHistory = {
  turn_id: string
  state: 'waiting' | 'active' | 'finished' | 'taken_back' | 'undone'
  agent: string | null
  base_version: number
  last_version: number
  finished_version: number | null
  summary: string
  created_at: string
  claimed_at: string | null
  finished_at: string | null
  undone_at: string | null
  can_take_back: boolean
  can_undo: boolean
  apply_count: number
  changes: ReviewChange[] | null
  undo_unavailable_reason: string | null
}
export type BoardHistory = { items: HistoryEvent[]; turns: BoardTurnHistory[]; next_before: number | null }

const object = (value: unknown): value is Record<string, unknown> => Boolean(value) && typeof value === 'object' && !Array.isArray(value)
const documentShape = (value: unknown): value is BoardDocument => object(value) && typeof value.id === 'string' && typeof value.title === 'string' && Number.isInteger(value.version) && Number.isInteger(value.change_cursor) && Array.isArray(value.elements) && object(value.turn) && object(value.structure) && Array.isArray(value.structure.items) && object(value.layout) && Array.isArray(value.layout.items)
const nullableString = (value: unknown) => value === null || typeof value === 'string'
const liveTurnShape = (value: unknown): value is Turn => object(value) && ['human', 'agent_waiting', 'agent_active'].includes(String(value.state)) && nullableString(value.turn_id) && nullableString(value.agent)
const summaryShape = (value: unknown): value is BoardSummary => object(value) && typeof value.id === 'string' && typeof value.title === 'string' && Number.isInteger(value.version) && typeof value.updated_at === 'string' && liveTurnShape(value.turn)
const listShape = (value: unknown): value is BoardList => object(value) && Array.isArray(value.items) && value.items.every(summaryShape) && Number.isInteger(value.total) && Number.isInteger(value.limit) && Number.isInteger(value.offset)
const historyEventShape = (value: unknown): value is HistoryEvent => object(value) && Number.isInteger(value.id) && Number.isInteger(value.version) && typeof value.kind === 'string' && nullableString(value.turn_id) && (value.actor_kind === 'human' || value.actor_kind === 'agent') && typeof value.actor_name === 'string' && typeof value.summary === 'string' && typeof value.occurred_at === 'string'
const changeShape = (value: unknown): value is ReviewChange => object(value) && typeof value.id === 'string' && (value.status === 'added' || value.status === 'changed' || value.status === 'removed')
const turnShape = (value: unknown): value is BoardTurnHistory => object(value) && typeof value.turn_id === 'string' && ['waiting', 'active', 'finished', 'taken_back', 'undone'].includes(String(value.state)) && nullableString(value.agent) && Number.isInteger(value.base_version) && Number.isInteger(value.last_version) && (value.finished_version === null || Number.isInteger(value.finished_version)) && typeof value.summary === 'string' && typeof value.created_at === 'string' && nullableString(value.claimed_at) && nullableString(value.finished_at) && nullableString(value.undone_at) && Number.isInteger(value.apply_count) && typeof value.can_take_back === 'boolean' && typeof value.can_undo === 'boolean' && (value.changes === null || (Array.isArray(value.changes) && value.changes.every(changeShape))) && nullableString(value.undo_unavailable_reason)
const historyShape = (value: unknown): value is BoardHistory => object(value) && Array.isArray(value.items) && value.items.every(historyEventShape) && Array.isArray(value.turns) && value.turns.every(turnShape) && (value.next_before === null || Number.isInteger(value.next_before))

async function request<T>(url: string, init: RequestInit | undefined, valid: (value: unknown) => value is T, signal?: AbortSignal): Promise<T> {
  const response = await fetch(url, { ...init, signal, headers: init?.body ? { 'Content-Type': 'application/json', ...init.headers } : init?.headers })
  const body: unknown = await response.json().catch(() => ({}))
  if (!response.ok) {
    const failure = new Error(object(body) && typeof body.detail === 'string' ? body.detail : `request failed (${response.status})`) as BoardFailure
    failure.status = response.status
    failure.code = object(body) && typeof body.code === 'string' ? body.code : 'request_failed'
    failure.body = object(body) ? body : {}
    throw failure
  }
  if (!valid(body)) throw new Error('board returned an unexpected response')
  return body
}

const boardUrl = (id: string) => `/board/api/boards/${encodeURIComponent(id)}`
export const listBoards = (limit = 50, offset = 0, signal?: AbortSignal) => request(`/board/api/boards?${new URLSearchParams({ limit: String(limit), offset: String(offset) })}`, undefined, listShape, signal)
export const createBoard = (title: string, signal?: AbortSignal) => request('/board/api/boards', { method: 'POST', body: JSON.stringify({ title }) }, documentShape, signal)
export const getBoard = (id: string, signal?: AbortSignal) => request(`${boardUrl(id)}/document`, undefined, documentShape, signal)
export const saveBoard = (id: string, version: number, elements: Record<string, unknown>[], signal?: AbortSignal) => request(`${boardUrl(id)}/human`, { method: 'PUT', body: JSON.stringify({ version, elements }) }, documentShape, signal)
export const handoffBoard = (id: string, version: number, signal?: AbortSignal) => request(`${boardUrl(id)}/handoff`, { method: 'POST', body: JSON.stringify({ version }) }, documentShape, signal)
export const getBoardHistory = (id: string, limit = 50, before?: number, signal?: AbortSignal) => {
  const query = new URLSearchParams({ limit: String(limit) })
  if (before !== undefined) query.set('before', String(before))
  return request(`${boardUrl(id)}/history?${query}`, undefined, historyShape, signal)
}
export const takeBackBoard = (id: string, turnId: string, version: number, signal?: AbortSignal) => request(`${boardUrl(id)}/turns/${encodeURIComponent(turnId)}/take-back`, { method: 'POST', body: JSON.stringify({ version }) }, documentShape, signal)
export const undoBoard = (id: string, turnId: string, version: number, signal?: AbortSignal) => request(`${boardUrl(id)}/turns/${encodeURIComponent(turnId)}/undo`, { method: 'POST', body: JSON.stringify({ version }) }, documentShape, signal)

export function isBoardEvent(value: unknown): value is BoardEvent {
  return object(value) && typeof value.board_id === 'string' && Number.isInteger(value.version) && typeof value.kind === 'string' && object(value.turn)
}
export function isResetEvent(value: unknown): value is ResetEvent {
  return object(value) && typeof value.board_id === 'string' && (value.reason === 'cursor_pruned' || value.reason === 'cursor_ahead') && Number.isInteger(value.current_cursor) && Number.isInteger(value.current_version)
}
