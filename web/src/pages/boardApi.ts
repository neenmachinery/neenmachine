import type { LayoutItem, SemanticDocument } from '../boardLayout'

export type Turn = { state: 'human' | 'agent_waiting' | 'agent_active'; turn_id: string | null; agent: string | null }
export type BoardDocument = {
  id: string
  title: string
  version: number
  updated_at: string
  turn: Turn
  elements: Record<string, unknown>[]
  structure: SemanticDocument
  layout: { items: LayoutItem[]; bounds: { min_x: number; min_y: number; max_x: number; max_y: number } | null }
  change_cursor: number
  image: { media_type: 'image/png'; url: string; warnings: unknown[] }
}
export type BoardEvent = { board_id: string; version: number; kind: string; turn: Turn; actor: { kind: string; name: string }; summary: string }
export type ResetEvent = { board_id: string; reason: 'cursor_pruned' | 'cursor_ahead'; current_cursor: number; current_version: number }
export type BoardFailure = Error & { status: number; code: string; body: Record<string, unknown> }

const object = (value: unknown): value is Record<string, unknown> => Boolean(value) && typeof value === 'object' && !Array.isArray(value)
const documentShape = (value: unknown): value is BoardDocument => object(value) && typeof value.id === 'string' && typeof value.title === 'string' && Number.isInteger(value.version) && Number.isInteger(value.change_cursor) && Array.isArray(value.elements) && object(value.turn) && object(value.structure) && Array.isArray(value.structure.items) && object(value.layout) && Array.isArray(value.layout.items)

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

export const getBoard = (id: string, signal?: AbortSignal) => request(`/board/api/boards/${encodeURIComponent(id)}/document`, undefined, documentShape, signal)
export const saveBoard = (id: string, version: number, elements: Record<string, unknown>[], signal?: AbortSignal) => request(`/board/api/boards/${encodeURIComponent(id)}/human`, { method: 'PUT', body: JSON.stringify({ version, elements }) }, documentShape, signal)
export const handoffBoard = (id: string, version: number, signal?: AbortSignal) => request(`/board/api/boards/${encodeURIComponent(id)}/handoff`, { method: 'POST', body: JSON.stringify({ version }) }, documentShape, signal)

export function isBoardEvent(value: unknown): value is BoardEvent {
  return object(value) && typeof value.board_id === 'string' && Number.isInteger(value.version) && typeof value.kind === 'string' && object(value.turn)
}
export function isResetEvent(value: unknown): value is ResetEvent {
  return object(value) && typeof value.board_id === 'string' && (value.reason === 'cursor_pruned' || value.reason === 'cursor_ahead') && Number.isInteger(value.current_cursor) && Number.isInteger(value.current_version)
}
