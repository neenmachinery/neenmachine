import type { LoaderFunctionArgs } from 'react-router'
import { parseElement, type CanonicalElement } from '../boardScene'

type RecordValue = Record<string, unknown>
export type BoardSummary = { id: string; title: string; revision: number; updated_at: string }
export type TrashedBoard = { id: string; title: string; deleted_at: string; purge_at: string }
export type Actor = { kind: 'human' | 'agent'; name: string; login: string | null }
export type Presence = { presence_id: string; actor: Actor; connected: boolean; status: string; focus: string[]; target: { x: number; y: number } | null }
export type Scene = BoardSummary & { cursor: number; elements: { element: CanonicalElement; revision: number }[]; tombstones: { id: string; revision: number; position: number }[]; presence: Presence[] }
type MoveRef = { id: string; if_revision: number }
export type MoveIntent = { op: 'move'; id: string; if_revision: number; after: MoveRef | null; before: MoveRef | null }
export type Move = { id: string; after: string | null; before: string | null }
export type Operation = MoveIntent | { op: 'add'; element: CanonicalElement } | { op: 'update' | 'restore'; id: string; if_revision: number; element: CanonicalElement } | { op: 'delete'; id: string; if_revision: number }
export type Change = { id: string; expected_revision: number | null; current_revision: number | null }
export type HistoryItem = { operation_id: string; cursor: number; board_revision: number; actor: Actor; summary: string; occurred_at: string; touched_ids: string[]; can_undo: boolean }
export type Delta = { type: 'delta'; cursor: number; board_revision: number; operation_id: string; elements: Map<string, CanonicalElement | null>; revisions: Map<string, number>; created_ids: string[]; moves: Move[] }
export type WatchEvent = Delta | { type: 'snapshot'; cursor: number; title: string; presence: Presence[] } | { type: 'title'; title: string } | { type: 'presence'; remove: boolean; generation: number; presence: Presence }

const invalid = (): never => { throw new Error('board returned an invalid response') }
const obj = (v: unknown): RecordValue => v && typeof v === 'object' && !Array.isArray(v) ? v as RecordValue : invalid()
const str = (v: unknown): string => typeof v === 'string' && v.length ? v : invalid()
const integer = (v: unknown, min = 0): number => typeof v === 'number' && Number.isSafeInteger(v) && v >= min ? v : invalid()
const finite = (v: unknown): number => typeof v === 'number' && Number.isFinite(v) ? v : invalid()
const bool = (v: unknown): boolean => typeof v === 'boolean' ? v : invalid()
const nullable = <T>(v: unknown, read: (v: unknown) => T) => v === null ? null : read(v)
const array = <T>(v: unknown, read: (v: unknown) => T): T[] => Array.isArray(v) ? v.map(read) : invalid()
const id = (v: unknown): string => /^[A-Za-z0-9_-]{1,64}$/.test(str(v)) ? str(v) : invalid()
const unique = (ids: string[]) => new Set(ids).size === ids.length ? ids : invalid()
const ids = (v: unknown) => unique(array(v, id))
const revision = (v: unknown) => integer(v, 1)
const actor = (v: unknown): Actor => {
  const r = obj(v)
  const kind = r.kind
  if (kind !== 'human' && kind !== 'agent') return invalid()
  return { kind, name: str(r.name), login: nullable(r.login, str) }
}
function presence(v: unknown): Presence {
  const r = obj(v)
  return { presence_id: id(r.presence_id), actor: actor(r.actor), connected: bool(r.connected), status: str(r.status), focus: ids(r.focus), target: nullable(r.target, v => { const p = obj(v); return { x: finite(p.x), y: finite(p.y) } }) }
}
function peers(v: unknown) {
  const result = array(v, presence)
  unique(result.map(p => p.presence_id))
  return result
}
function summary(v: unknown): BoardSummary {
  const r = obj(v)
  return { id: id(r.id), title: str(r.title), revision: integer(r.revision), updated_at: str(r.updated_at) }
}
function trashed(v: unknown): TrashedBoard {
  const r = obj(v)
  return { id: id(r.id), title: str(r.title), deleted_at: str(r.deleted_at), purge_at: str(r.purge_at) }
}
export function parseScene(v: unknown, board: string): Scene {
  const r = obj(v)
  const head = summary(r)
  if (head.id !== board) return invalid()
  const elements = array(r.elements, v => { const row = obj(v); return { element: parseElement(row.element), revision: revision(row.revision) } })
  const tombstones = array(r.tombstones, v => { const row = obj(v); return { id: id(row.id), revision: revision(row.revision), position: integer(row.position) } })
  unique([...elements.map(e => e.element.id), ...tombstones.map(t => t.id)])
  if (new Set(tombstones.map(t => t.position)).size !== tombstones.length || tombstones.some(t => t.position >= elements.length + tombstones.length)) return invalid()
  return { ...head, cursor: integer(r.cursor), elements, tombstones, presence: peers(r.presence) }
}
export function parseWatchEvent(type: string, raw: unknown, rawId: string): WatchEvent {
  const r = obj(raw)
  if (type === 'snapshot') return { type, cursor: integer(r.cursor), title: str(r.title), presence: peers(r.presence) }
  if (type === 'title') return { type, title: str(r.title) }
  if (type === 'presence' && (r.kind === 'upsert' || r.kind === 'remove')) return { type, remove: r.kind === 'remove', generation: revision(r.generation), presence: presence(r.presence) }
  if (type !== 'delta' || !/^[1-9]\d*$/.test(rawId)) return invalid()
  const elements = new Map(Object.entries(obj(r.elements)).map(([key, value]) => [id(key), nullable(value, parseElement)]))
  const revisions = new Map(Object.entries(obj(r.element_revisions)).map(([key, rev]) => [id(key), revision(rev)]))
  const created_ids = ids(r.created_ids)
  const additions = [...elements].filter(([key, value]) => value && revisions.get(key) === 1)
  if (elements.size !== revisions.size || [...elements].some(([key, value]) => !revisions.has(key) || (value !== null && value.id !== key)) || additions.length !== created_ids.length || created_ids.some(key => revisions.get(key) !== 1 || !elements.get(key))) return invalid()
  const moves = array(r.moves, value => {
    const m = obj(value)
    const target = id(m.id), after = nullable(m.after, id), before = nullable(m.before, id)
    if (Object.keys(m).length !== 3 || !elements.get(target) || revisions.get(target) === 1) return invalid()
    unique([target, ...[after, before].filter(i => i !== null)])
    return { id: target, after, before }
  })
  unique(moves.map(m => m.id))
  actor(r.actor)
  str(r.summary)
  str(r.occurred_at)
  return { type, cursor: revision(Number(rawId)), board_revision: revision(r.board_revision), operation_id: id(r.operation_id), elements, revisions, created_ids, moves }
}

export class BoardFailure extends Error {
  readonly code: string
  readonly changes: Change[]
  constructor(readonly status: number, body: unknown) {
    const r = body && typeof body === 'object' ? body as RecordValue : {}
    super(typeof r.detail === 'string' ? r.detail : `request failed (${status})`)
    this.code = typeof r.code === 'string' ? r.code : 'request_failed'
    this.changes = array(r.conflicts ?? r.changed ?? [], v => {
      const row = obj(v)
      return { id: id(row.id), expected_revision: nullable(row.expected_revision, revision), current_revision: nullable(row.current_revision, revision) }
    })
  }
}
async function checked(response: Response) {
  if (!response.ok) throw new BoardFailure(response.status, await response.json().catch(() => null))
  return response
}
async function json<T>(url: string, signal: AbortSignal | undefined, project: (value: unknown) => T, body?: unknown, method = 'POST'): Promise<T> {
  const response = await checked(await fetch(url, { signal, ...(body === undefined ? {} : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }) }))
  return project(await response.json())
}
const root = '/board/api/boards'
const boardUrl = (board: string) => `${root}/${encodeURIComponent(board)}`
const presenceUrl = (board: string, p: string) => `${boardUrl(board)}/presence/${encodeURIComponent(p)}`
export const listBoards = (limit = 50, offset = 0, signal?: AbortSignal) => json(`${root}?limit=${limit}&offset=${offset}`, signal, v => { const r = obj(v); return { items: array(r.items, summary), total: integer(r.total), limit: revision(r.limit), offset: integer(r.offset) } })
export const createBoard = (title: string, signal?: AbortSignal) => json(root, signal, summary, { title })
const trashUrl = (board: string) => `/board/api/trash/${encodeURIComponent(board)}`
const send = (url: string, method: 'POST' | 'DELETE') => fetch(url, { method }).then(checked)
export const trashBoard = (board: string) => send(boardUrl(board), 'DELETE').then(r => r.json()).then(trashed)
export const restoreBoard = (board: string) => send(`${trashUrl(board)}/restore`, 'POST').then(r => r.json()).then(summary)
export const purgeBoard = (board: string) => send(trashUrl(board), 'DELETE')
export const listTrash = (limit = 50, offset = 0, signal?: AbortSignal) => json(`/board/api/trash?limit=${limit}&offset=${offset}`, signal, v => { const r = obj(v); return { items: array(r.items, trashed), total: integer(r.total), offset: integer(r.offset) } })

// The page size of the board list and the trash, and their route loaders (main.tsx runs them beside the page chunk).
export const PAGE_SIZE = 50
export const loadBoards = ({ request }: LoaderFunctionArgs) => listBoards(PAGE_SIZE, 0, request.signal)
export const loadTrash = ({ request }: LoaderFunctionArgs) => listTrash(PAGE_SIZE, 0, request.signal)
// A board moved to trash answers every per-board route with this code.
export const isTrashed = (e: unknown) => e instanceof BoardFailure && e.code === 'board_trashed'
export const renameBoard = (board: string, title: string) => json(boardUrl(board), undefined, summary, { title }, 'PATCH')
export const getScene = (board: string, signal: AbortSignal) => json(`${boardUrl(board)}/scene`, signal, v => parseScene(v, board))
export const createPresence = (board: string, signal: AbortSignal) => json(`${boardUrl(board)}/presence`, signal, v => { const r = obj(v); const session = presence(r.presence); if (id(r.presence_id) !== session.presence_id) return invalid(); return { session, cursor: integer(r.cursor) } }, { status: 'editing' })
export const updatePresence = (board: string, p: string, focus: string[], target: Presence['target'], signal: AbortSignal) => json(presenceUrl(board, p), signal, presence, { status: 'editing', focus, target }, 'PATCH')
export const done = (board: string, p: string) => fetch(presenceUrl(board, p), { method: 'DELETE', keepalive: true }).then(checked)
function accepted(v: unknown) {
  const r = obj(v)
  for (const [key, value] of Object.entries(obj(r.element_revisions))) { id(key); revision(value) }
  ids(r.created_ids)
  return { operation_id: id(r.operation_id), board_revision: revision(r.board_revision), cursor: revision(r.cursor) }
}
export const apply = (board: string, operations: Operation[], signal: AbortSignal) => json(`${boardUrl(board)}/apply`, signal, accepted, { summary: 'edit board', operations })
export const undo = (board: string, operation: string, signal: AbortSignal) => json(`${boardUrl(board)}/operations/${encodeURIComponent(operation)}/undo`, signal, accepted, {})
export const history = (board: string, before: number | null, signal: AbortSignal) => json(`${boardUrl(board)}/history?limit=20${before === null ? '' : `&before=${before}`}`, signal, v => {
  const r = obj(v)
  const items: HistoryItem[] = array(r.items, value => {
    const item = obj(value)
    return { operation_id: id(item.operation_id), cursor: revision(item.cursor), board_revision: revision(item.board_revision), actor: actor(item.actor), summary: str(item.summary), occurred_at: str(item.occurred_at), touched_ids: ids(item.touched_ids), can_undo: bool(item.can_undo) }
  })
  return { items, next_before: nullable(r.next_before, revision) }
})

const watchIdleMs = 35_000 // Two 15s service heartbeats plus delivery margin.
export async function watch(board: string, p: string, after: number, link: AbortController, event: (frame: WatchEvent) => void) {
  const query = new URLSearchParams({ after: String(after), presence_id: p })
  const { signal } = link
  let idle = setTimeout(() => link.abort(), watchIdleMs)
  const renew = () => { clearTimeout(idle); idle = setTimeout(() => link.abort(), watchIdleMs) }
  try {
    const response = await checked(await fetch(`${boardUrl(board)}/watch?${query}`, { signal }))
    signal.throwIfAborted()
    if (!response.body || !response.headers.get('Content-Type')?.startsWith('text/event-stream')) return invalid()
    const reader = response.body.pipeThrough(new TextDecoderStream('utf-8', { fatal: true })).getReader()
    // WebKit can leave the decoded read pending after the upstream socket closes.
    const cancel = () => { void reader.cancel().catch(() => {}) }
    signal.addEventListener('abort', cancel, { once: true })
    let buffer = ''
    try {
      for (;;) {
        const { done, value } = await reader.read()
        signal.throwIfAborted()
        if (done) break
        buffer += value
        let end: number
        while ((end = buffer.indexOf('\n\n')) >= 0) {
          const frame = buffer.slice(0, end)
          buffer = buffer.slice(end + 2)
          if (frame !== ': heartbeat') {
            const match = /^(?:id: (\d+)\n)?event: ([a-z]+)\ndata: (.+)$/.exec(frame)
            if (!match || (match[2] === 'delta') !== (match[1] !== undefined)) return invalid()
            // The service ends a stream with an error frame, for example when the board moves to trash.
            if (match[2] === 'error') { const body = obj(JSON.parse(match[3])); throw new BoardFailure(integer(body.status, 400), body) }
            event(parseWatchEvent(match[2], JSON.parse(match[3]), match[1] ?? ''))
            signal.throwIfAborted()
          }
          renew()
        }
        if (buffer.length > 4 * 1024 * 1024) return invalid()
      }
      if (buffer) return invalid()
    } finally {
      signal.removeEventListener('abort', cancel)
      if (!signal.aborted) cancel()
    }
  } finally { clearTimeout(idle) }
}
export async function renderPng(board: string, revision: number, signal: AbortSignal) {
  const response = await checked(await fetch(`${boardUrl(board)}/render.png?revision=${revision}`, { signal }))
  const match = /^"board-revision-(\d+)-png-v1"$/.exec(response.headers.get('ETag') ?? '')
  const board_revision = match ? integer(Number(match[1])) : invalid()
  if (board_revision !== revision || response.headers.get('Content-Type') !== 'image/png') throw new Error('board image is stale')
  return { board_revision, blob: await response.blob() }
}
