import { useEffect, useRef } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { isWriteRefusal, readJson, UnknownWrite } from '../api'

export type Access = 'read' | 'write'
export type Grants = Record<string, Access>
// `definition`: the server definition this server comes from. A definition with several connected accounts (Linear workspaces)
// gives one server per account (`linear_acme`); grants name the definition, which covers all of them.
export type Server = { valid: boolean; state: string; tools: number; built_at?: string | null; definition?: string
  // `broker`: its credential is an account connected in /accounts; `none`: it takes no credential.
  // `account`: the label of the connected account a broker-backed server uses.
  credential?: 'broker' | 'none'; account?: string }
export type Client = {
  id: string; name: string; loopback: boolean; enrolled: boolean; grants: Grants
  created_at: string; enrolled_at: string | null; last_used_at: string | null
}
// `unknown`: a call to a tool the catalog does not hold (a typo, a stale name, a server without its credential).
export type Call = { id: number; at: string; client_id: string; server: string; tool: string; class: Access | 'unknown'; outcome: string; ms: number }
// `skipped`: rows the page could not read. The rest still show.
export type Calls = { calls: Call[]; skipped: number }
// A one-time enrollment code. It lives only in page state: never in the query cache, storage, or a log.
export type Code = { client: string; name: string; loopback: boolean; code: string; expires_at: string }

const api = '/mcp/api/admin'
export const clientName = /^[a-z0-9][a-z0-9-]{0,31}$/
export const ALL = '*'
const text = (value: unknown) => typeof value === 'string'
const when = (value: unknown) => text(value) && Number.isFinite(Date.parse(value as string))
const maybeWhen = (value: unknown) => value === null || value === undefined || when(value)
const id = (value: unknown) => text(value) && /^[0-9a-f]{32}$/.test(value as string)
const access = (value: unknown) => value === 'read' || value === 'write'
const validGrants = (g: unknown) => !!g && typeof g === 'object' && Object.values(g).every(access)
const validServer = (s: any) => typeof s?.valid === 'boolean' && text(s.state) && Number.isInteger(s.tools) && maybeWhen(s.built_at) &&
  (s.definition === undefined || text(s.definition)) && (s.account === undefined || text(s.account))
const validClient = (c: any) => id(c?.id) && text(c.name) && typeof c.loopback === 'boolean' && typeof c.enrolled === 'boolean' &&
  validGrants(c.grants) && when(c.created_at) && maybeWhen(c.enrolled_at) && maybeWhen(c.last_used_at)
const validCall = (c: any) => Number.isInteger(c?.id) && when(c.at) && text(c.client_id) && text(c.server) && text(c.tool) &&
  (access(c.class) || c.class === 'unknown') && text(c.outcome) && Number.isFinite(c.ms)
const validServers = (body: any) => !!body?.servers && typeof body.servers === 'object' && Object.values(body.servers).every(validServer)
const validCode = (body: any) => text(body?.code) && when(body.code_expires_at)

const reason = (status: number, code?: string) => `(${code ? code.replaceAll('_', ' ') : status})`

// A 4xx is the gateway's answer; a 5xx means it did not answer (busy, down, or broken). 403: the Serve login is not NM_ADMIN_LOGIN.
export class Refusal extends Error {
  readonly reason: string
  constructor(readonly status: number, readonly code?: string) {
    super(status === 403 ? 'not the admin login.' : code === 'client_name_in_use' ? 'a client with that name already exists.'
      : code === 'client_not_found' ? 'that client is gone. the list is refreshed.'
      : status >= 500 ? `the gateway did not answer ${reason(status, code)}.` : `the gateway rejected the request ${reason(status, code)}.`)
    this.reason = reason(status, code)
  }
}
export const forbidden = (error: unknown) => error instanceof Refusal && error.status === 403
// A read that failed for a reason a retry can fix: no answer or a 5xx.
export const transient = (error: unknown) => !(error instanceof Refusal) || error.status >= 500

// What went wrong with a gateway request, as a sentence: its refusal, an unreadable reply, or no answer at all.
export const said = (error: unknown) => error instanceof Refusal ? error.message
  : error instanceof Error && !(error instanceof TypeError) ? 'the gateway sent a reply the page cannot read.' : 'the gateway did not answer.'
// The same, short enough for a note beside data that loaded earlier.
export const short = (error: unknown) => error instanceof Refusal ? error.reason
  : error instanceof Error && !(error instanceof TypeError) ? '(unreadable reply)' : '(no answer)'

// A write with no answer may have applied. The page says so and how to check; the dialog blocks a second try (useUnknownResult).
class UnknownChange extends UnknownWrite {
  constructor(cause: unknown) {
    super(cause)
    this.message = `${said(cause)} the change may or may not have applied: reload the page to check, then try again.`
  }
}

async function call<T>(path: string, valid: (body: any) => boolean, init: RequestInit = {}) {
  // no-store: admin replies never enter the HTTP cache (the service also sends no-store).
  const response = await fetch(`${api}/${path}`, { cache: 'no-store', mode: 'same-origin', redirect: 'error', ...init })
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Refusal(response.status, typeof body?.code === 'string' ? body.code : undefined)
  }
  return readJson<T>(response, valid)
}

// A POST that is safe to repeat (a catalog refresh, a new code that replaces the last one): its errors pass through as they are.
const post = <T>(path: string, valid: (body: any) => boolean) => call<T>(path, valid, { method: 'POST', referrerPolicy: 'origin' })

async function write<T>(path: string, valid: (body: any) => boolean, method: 'POST' | 'PUT' | 'DELETE', body?: object) {
  try {
    // WebKit sends Origin: null with the app's no-referrer default. Send only the origin.
    return await call<T>(path, valid, { method, referrerPolicy: 'origin', ...(body && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }) })
  } catch (error) {
    if (error instanceof Refusal && isWriteRefusal(error.status)) throw error
    // Neither a broken response nor a server error proves rejection. Never retry automatically.
    throw new UnknownChange(error)
  }
}

const keys = { servers: ['mcp', 'servers'], clients: ['mcp', 'clients'], calls: ['mcp', 'calls'] } as const
const read = <T>(key: readonly string[], path: string, valid: (body: any) => boolean, pick: (body: any) => T) => ({
  queryKey: key,
  queryFn: async ({ signal }: { signal: AbortSignal }) => pick(await call(path, valid, { signal })),
  retry: (count: number, error: unknown) => !(error instanceof Refusal) && count < 2,
})

export function useMcp() {
  const client = useQueryClient()
  const servers = useQuery(read(keys.servers, 'servers', validServers, body => body.servers as Record<string, Server>))
  // Clients and calls load beside the servers; a 403 on servers stops them (the same login gets 403 everywhere).
  const admin = !forbidden(servers.error)
  const clients = useQuery({ ...read(keys.clients, 'clients', body => Array.isArray(body?.clients) && body.clients.every(validClient),
    body => body.clients as Client[]), enabled: admin })
  // Each audit row stands alone: one row the page cannot read never hides the others.
  const calls = useQuery({ ...read(keys.calls, 'calls?limit=100', body => Array.isArray(body?.calls), (body): Calls => {
    const rows = (body.calls as unknown[]).filter(validCall) as Call[]
    return { calls: rows, skipped: body.calls.length - rows.length }
  }), enabled: admin })
  const settle = () => { void client.invalidateQueries({ queryKey: ['mcp'] }) }
  // Retry every load at once: after a page-level failure all three failed together.
  const reload = {
    error: servers.error ?? clients.error ?? calls.error,
    isFetching: servers.isFetching || clients.isFetching || calls.isFetching,
    refetch: async () => {
      await client.invalidateQueries({ queryKey: ['mcp'] })
      return { error: [keys.servers, keys.clients, keys.calls].map(key => client.getQueryState(key)?.error).find(Boolean) ?? null }
    },
  }

  const failedAt = useRef(0)
  const refresh = useMutation({
    mutationFn: () => post<{ servers: Record<string, Server> }>('refresh', validServers),
    onSuccess: body => { client.setQueryData(keys.servers, body.servers); settle() },
    onError: () => { failedAt.current = Date.now() },
  })
  // A servers load that works after a failed refresh shows the gateway answers again: the refresh error goes.
  const { isError: refreshFailed, reset } = refresh
  useEffect(() => { if (refreshFailed && servers.dataUpdatedAt > failedAt.current) reset() }, [refreshFailed, servers.dataUpdatedAt, reset])
  const create = useMutation({
    mutationFn: async ({ name, loopback }: { name: string; loopback: boolean }): Promise<Code> => {
      const body = await write<Client & { code: string; code_expires_at: string }>('clients', b => validClient(b) && validCode(b), 'POST', { name, loopback })
      // Select fields explicitly: only the code leaves this call, and only into page state.
      return { client: body.id, name: body.name, loopback: body.loopback, code: body.code, expires_at: body.code_expires_at }
    },
    onSettled: settle,
  })
  const code = useMutation({
    mutationFn: async (target: Client): Promise<Code> => {
      const body = await post<{ code: string; code_expires_at: string }>(`clients/${target.id}/code`, validCode)
      return { client: target.id, name: target.name, loopback: target.loopback, code: body.code, expires_at: body.code_expires_at }
    },
    onSettled: settle,
  })
  const revoke = useMutation({
    mutationFn: (target: Client) => write(`clients/${target.id}`, body => body?.ok === true, 'DELETE'),
    onSettled: settle,
  })
  const grant = useMutation({
    mutationFn: ({ target, grants }: { target: Client; grants: Grants }) => write<Client>(`clients/${target.id}/grants`, validClient, 'PUT', { grants }),
    onSettled: settle,
  })
  return { servers, clients, calls, admin, reload, refresh, create, code, revoke, grant }
}

// What a grant can name besides `*`: each valid server's definition, once. The gateway refuses any other name (422).
export const definitions = (servers: Record<string, Server>) =>
  [...new Set(Object.values(servers).flatMap(server => server.valid && server.definition ? [server.definition] : []))].sort()

// A grant with only names the gateway still takes. `dropped`: the names it refuses, such as a server definition that is gone.
export function grantable(grants: Grants, names: string[]) {
  const kept: Grants = {}
  const dropped: string[] = []
  for (const [name, value] of Object.entries(grants)) {
    if (name === ALL || names.includes(name)) kept[name] = value
    else dropped.push(name)
  }
  return { kept, dropped: dropped.sort() }
}

const level = (value: Access) => value === 'write' ? 'read+write' : 'read only'

// Every named server shows, even one at the base level: it keeps that level when the base changes later.
// `names`: the current server definitions, when known. A saved name outside them does nothing and shows as such.
export function grantSummary(grants: Grants, names?: string[]) {
  const base = grants[ALL]
  const live = (server: string) => !names || names.includes(server)
  const named = Object.entries(grants).filter(([server]) => server !== ALL).sort(([a], [b]) => a.localeCompare(b))
  const parts = named.filter(([server]) => live(server)).map(([server, value]) => `${server} ${level(value)}${value === base ? ', pinned' : ''}`)
  const dead = named.filter(([server]) => !live(server)).map(([server]) => `${server}: no server now`)
  if (base) return [`all servers, ${level(base)}`, ...parts, ...dead].join(' · ')
  return [parts.length ? `only ${parts.join(' · ')}` : 'no servers', ...dead].join(' · ')
}

// "all servers, read+write" is the default a new client gets; less than that on a current server is a narrowed grant.
export const isDefault = (grants: Grants, names?: string[]) => grants[ALL] === 'write' &&
  Object.entries(grants).every(([server, value]) => value === 'write' || (server !== ALL && !!names && !names.includes(server)))
