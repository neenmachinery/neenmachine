import { isWriteRefusal, readJson, UnknownWrite } from '../api'
import type { Message } from './relayConversations'

export type Page<T> = { items: T[]; next_cursor: string | null }
export type Machine = { id: string; slug: string; created_at: string; revoked_at: string | null }
export type Token = { id: string; created_at: string; expires_at: string }
export type Join = { id: string; machine_id: string; address: string; session_id: string; lease_expires_at: string; state: 'active' | 'stale' }
export type NewToken = Token & { token: string }

const api = '/relay/api/admin'
export const slugPattern = /^[a-z0-9]+(-[a-z0-9]+)*$/
const text = (value: unknown) => typeof value === 'string'
const when = (value: unknown) => text(value) && Number.isFinite(Date.parse(value as string))
const id = (value: unknown) => text(value) && /^[0-9a-f]{32}$/.test(value as string)
const validMachine = (m: any) => id(m?.id) && text(m.slug) && when(m.created_at) && (m.revoked_at === null || when(m.revoked_at))
const validToken = (t: any) => id(t?.id) && when(t.created_at) && when(t.expires_at)
const validJoin = (j: any) => id(j?.id) && text(j.address) && text(j.session_id) && when(j.lease_expires_at) && ['active', 'stale'].includes(j.state)
const address = (value: unknown) => typeof value === 'string' && /^[a-z0-9-]+\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_-]+$/.test(value)
const validMessage = (m: any) => id(m?.id) && address(m.from) && address(m.to) && id(m.from_session_id) && id(m.to_session_id) && text(m.kind) && text(m.title) && text(m.body) &&
  (m.in_reply_to === null || text(m.in_reply_to)) && when(m.created_at) && when(m.expires_at) &&
  ['pending import', 'acknowledged'].includes(m.delivery_state) && (m.acknowledged_at === null || when(m.acknowledged_at))
const decimal = (value: unknown): value is string => typeof value === 'string' && /^[0-9]{1,19}$/.test(value) && BigInt(value) <= 9223372036854775807n
export const denied = (error: unknown) => error instanceof Refusal && (error.status === 401 || error.status === 403)
export class Refusal extends Error {
  constructor(readonly status: number) {
    super(status === 401 || status === 403 ? 'not authorized.' : status === 409 ? 'relay reported a conflict. check the refreshed state.' : `relay refused the request (${status}).`)
  }
}

async function call<T>(path: string, valid: (body: any) => boolean, init: RequestInit) {
  const response = await fetch(`${api}/${path}`, { cache: 'no-store', mode: 'same-origin', redirect: 'error', ...init })
  if (!response.ok) throw new Refusal(response.status)
  return readJson<T>(response, valid)
}

const validators = { messages: validMessage, joins: validJoin, machines: validMachine, 'enrollment-tokens': validToken }
export type Collections = { messages: Message; joins: Join; machines: Machine; 'enrollment-tokens': Token }
export type Collection = keyof Collections

export async function readPage<K extends Collection>(name: K, cursor: string | null, signal: AbortSignal) {
  if (cursor !== null && !decimal(cursor)) throw new Error('invalid relay cursor')
  const page = await call<Page<Collections[K]>>(`${name}${cursor === null ? '' : `?cursor=${encodeURIComponent(cursor)}`}`, body =>
    Array.isArray(body?.items) && body.items.every(validators[name]) && (body.next_cursor === null ||
      (body.items.length > 0 && decimal(body.next_cursor) && (cursor === null || BigInt(body.next_cursor) < BigInt(cursor)))), { signal })
  // Select fields explicitly for credential metadata: never let an unexpected secret enter a query.
  if (name === 'enrollment-tokens') page.items = (page.items as Token[]).map(({ id, created_at, expires_at }) => ({ id, created_at, expires_at })) as Collections[K][]
  return page
}

async function write<T>(path: string, valid: (body: any) => boolean, method: 'POST' | 'DELETE') {
  try {
    // WebKit sends Origin: null with the app's no-referrer default. Send only the origin.
    return await call<T>(path, valid, { method, referrerPolicy: 'origin' })
  } catch (error) {
    if (error instanceof Refusal && isWriteRefusal(error.status)) throw error
    // Neither a broken response nor a server error proves rejection. Never retry automatically.
    throw new UnknownWrite(undefined)
  }
}

export const issueToken = () => write<NewToken>('enrollment-tokens', body => validToken(body) &&
  typeof body.token === 'string' && /^[A-Za-z0-9_-]{43}$/.test(body.token), 'POST')

export function revokeCredential(collection: 'machines' | 'enrollment-tokens', credential: string) {
  if (!id(credential)) throw new Error('invalid credential id')
  return write(`${collection}/${encodeURIComponent(credential)}`, body => body?.ok === true, 'DELETE')
}
