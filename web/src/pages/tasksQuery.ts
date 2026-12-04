import { isWriteRefusal, UnknownWrite } from '../api'
import { focusManager, type InfiniteData, infiniteQueryOptions, mutationOptions, onlineManager, type Query, queryOptions, type QueryClient, useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { FieldPatches } from '../fieldPatches'
import { ApiError, type ChangePage, failure, get, isChangePage, isTicket, isTicketPage, request, type Status, type TaskChange, type Ticket, type TicketPage, type TicketSummary, ticketPath } from './tasksApi'

const root = ['tickets'] as const
const ledgers = new WeakMap<QueryClient, FieldPatches>()
function patches(client: QueryClient) {
  if (!ledgers.has(client)) ledgers.set(client, new FieldPatches())
  return ledgers.get(client)!
}

type Payload = { kind: 'list'; value: TicketPage | null } | { kind: 'ticket'; value: Ticket | null }
type Read<P = Payload> = { raw: P; shown: P; fence: number }
type ListRead = Read<Extract<Payload, { kind: 'list' }>>
// A list query caches its pages; a ticket query caches one read.
type Cached = Read | InfiniteData<ListRead, string | null>
const reads = (data: Cached | undefined): Read[] => !data ? [] : 'pages' in data ? data.pages : [data]
const remap = (data: Cached | undefined, change: (read: Read) => Read): Cached | undefined =>
  data && ('pages' in data ? { ...data, pages: data.pages.map((page) => change(page) as ListRead) } : change(data))
const oldest = (data: Cached | undefined) => data ? Math.min(...reads(data).map(({ fence }) => fence)) : -Infinity

function project<P extends Payload>(client: QueryClient, raw: P, fence: number): P {
  const ledger = patches(client)
  const apply = <T extends TicketSummary>(ticket: T) => ledger.overlay(ticket.id, ticket, fence)
  if (!raw.value) return raw
  if (raw.kind === 'ticket') return { ...raw, value: apply(raw.value) }
  return { ...raw, value: { ...raw.value, items: raw.value.items.map(apply) } }
}

// One query per list: a refetch walks its pages again from the first, taking each cursor from the
// fresh previous page, so a ticket inserted above a page boundary cannot push rows out of the list.
export function ticketListQuery(client: QueryClient, path: string) {
  return infiniteQueryOptions({
    queryKey: [...root, 'list', path] as const,
    initialPageParam: null as string | null,
    getNextPageParam: (last: ListRead) => last.raw.value?.next_cursor,
    queryFn: async ({ pageParam, signal }): Promise<ListRead> => {
      const fence = performance.now()
      const value = await get<TicketPage>(pageParam ? `${path}&cursor=${pageParam}` : path, isTicketPage, signal).catch((error) => {
        if (error instanceof ApiError && ['project_not_found', 'arc_not_found'].includes(error.code)) return null
        throw error
      })
      const raw = { kind: 'list', value } as const
      return { raw, fence, shown: project(client, raw, fence) }
    },
    select: (data) => data.pages.map((read) => read.shown.value),
    retry: false,
  })
}

export function ticketQuery(client: QueryClient, key: string) {
  return queryOptions({
    queryKey: [...root, 'ticket', key] as const,
    queryFn: async ({ signal }): Promise<Read<Extract<Payload, { kind: 'ticket' }>>> => {
      const fence = performance.now()
      const value = await get<Ticket>(ticketPath(key), isTicket, signal).catch((error) => {
        if (error instanceof ApiError && error.code === 'ticket_not_found') return null
        throw error
      })
      const raw = { kind: 'ticket', value } as const
      return { raw, fence, shown: project(client, raw, fence) }
    },
    select: (read) => read.shown.value,
    retry: false,
  })
}

export function useTicketPages(path: string) {
  const list = useInfiniteQuery(ticketListQuery(useQueryClient(), path))
  const pages = list.data ?? []
  return {
    items: [...new Map(pages.flatMap((page) => page?.items ?? []).map((ticket) => [ticket.id, ticket])).values()],
    // From the last settled page, so `show more` stays while the next page loads.
    hasMore: list.hasNextPage, missing: pages[0] === null, loading: list.isPending,
    error: list.data === undefined ? list.error : null,
    more: list.isFetchingNextPage ? 'loading' : list.isFetchNextPageError ? failure(list.error) : 'idle',
    loadMore: () => void list.fetchNextPage(),
  }
}

export const refreshTickets = (client: QueryClient) => client.invalidateQueries({ queryKey: root })

type Change = { ticket: Ticket; fields: { status: Status } & Partial<Pick<Ticket, 'title' | 'body' | 'priority' | 'labels' | 'links'> & { arc_id: string | null }>; signal?: AbortSignal }

export function ticketStatusChange(client: QueryClient) {
  const ledger = patches(client)
  const match = ({ ticket }: Change) => ({ queryKey: root, predicate: (query: { queryKey: readonly unknown[] }) => {
    const [, kind, key] = query.queryKey
    if (kind === 'ticket') return key === ticket.key
    // A status change may add a row to a filtered list in the same project that did not previously contain it.
    const project = new URLSearchParams(String(key).split('?')[1]).get('project')
    return !project || project === ticket.project.key
  } })

  return mutationOptions({
    networkMode: 'always',
    onMutate: async (change: Change) => {
      const canceled = client.cancelQueries(match(change), { silent: true, revert: true })
      const patch = ledger.begin(change.ticket.id, { status: { before: change.ticket.status, optimistic: change.fields.status } })
      client.setQueriesData<Cached>(match(change), (data) => remap(data, (read) => ({ ...read, shown: project(client, read.raw, read.fence) })))
      await canceled
      return { patch }
    },
    mutationFn: async ({ ticket, fields, signal }: Change) => {
      signal?.throwIfAborted()
      const timeout = AbortSignal.timeout(15_000)
      try {
        const saved = await request<Ticket>('PATCH', ticketPath(ticket.key), (body) => isTicket(body) && body.id === ticket.id,
          { ...fields, version: ticket.version }, signal ? AbortSignal.any([signal, timeout]) : timeout)
        if (!saved) throw new Error('the tasks service sent a response this page cannot read.')
        return saved
      } catch (error) {
        if (error instanceof ApiError && isWriteRefusal(error.status)) throw error
        throw new UnknownWrite(error)
      }
    },
    onSettled: async (_data, error, change, context) => {
      if (!context) return
      const { patch } = context
      const current = error instanceof ApiError && error.status === 409 && isTicket(error.current) && (error.current as Ticket).id === change.ticket.id
        ? error.current as Ticket : undefined
      if (!error || error instanceof UnknownWrite) ledger.confirm(patch)
      else ledger.reject(patch)
      const filter = match(change)
      await client.cancelQueries(filter, { silent: true, revert: true })
      client.setQueriesData<Cached>(filter, (data) => remap(data, (read) => {
        const { fence } = read
        let { raw } = read
        if (current && raw.value) {
          if (raw.kind === 'ticket' && current.version >= raw.value.version) raw = { ...raw, value: current }
          else if (raw.kind === 'list') raw = { ...raw, value: { ...raw.value, items: raw.value.items.map((row) =>
            row.id === current.id && current.version >= row.version ? current : row) } }
        }
        return { raw, fence, shown: project(client, raw, fence) }
      }))
      if (current && !client.getQueryData(ticketQuery(client, current.key).queryKey)) {
        const raw = { kind: 'ticket', value: current } as const
        client.setQueryData(ticketQuery(client, current.key).queryKey, { raw, shown: project(client, raw, -Infinity), fence: -Infinity })
      }
      const queries = client.getQueryCache().findAll(filter)
      const started = performance.now()
      await client.invalidateQueries({ ...filter, refetchType: 'all' })
      // A route can unsubscribe from an already-running reconciliation. Reissue
      // canceled reads independently of it; failed reads wait for focus/retry.
      await client.refetchQueries({ ...filter, predicate: (query) => filter.predicate(query) &&
        query.state.fetchStatus === 'idle' && query.state.status !== 'error' &&
        oldest(query.state.data as Cached | undefined) < started }, { cancelRefetch: false })
      const fence = Math.min(...queries.map((query) => oldest(query.state.data as Cached | undefined)))
      const authoritative = client.getQueryData(ticketQuery(client, change.ticket.key).queryKey)?.fence ?? -Infinity
      if (error instanceof UnknownWrite && authoritative >= started) error.refreshed()
      ledger.overlay(patch.entityKey, {}, Infinity, fence)
    },
  })
}

export function useTicketStatusChange() {
  return useMutation(ticketStatusChange(useQueryClient()))
}

// ---- the /tasks change feed: cursor polling merged through the overlay above ----

// The newest version the feed saw for a ticket whose detail it left alone because its draft is dirty.
const newer = new WeakMap<QueryClient, { versions: Map<string, number>; listeners: Set<() => void> }>()
function newerOf(client: QueryClient) {
  if (!newer.has(client)) newer.set(client, { versions: new Map(), listeners: new Set() })
  return newer.get(client)!
}
function markNewer(client: QueryClient, id: string, version: number) {
  const store = newerOf(client)
  if ((store.versions.get(id) ?? 0) >= version) return
  store.versions.set(id, version)
  for (const listener of store.listeners) listener()
}
export const serverVersion = (client: QueryClient, id: string) => newerOf(client).versions.get(id) ?? 0
export function useServerVersion(id: string) {
  const client = useQueryClient()
  return useSyncExternalStore((listener) => {
    const { listeners } = newerOf(client)
    listeners.add(listener)
    return () => void listeners.delete(listener)
  }, () => serverVersion(client, id))
}

const rowsOf = (read: Read): TicketSummary[] => !read.raw.value ? [] : read.raw.kind === 'ticket' ? [read.raw.value] : read.raw.value.items
const cachedTicket = (query: Query, id: string) => reads(query.state.data as Cached | undefined).flatMap(rowsOf).find((row) => row.id === id)
const isList = (query: Query) => query.queryKey[1] === 'list'
// Whether a list can hold a ticket of this project: unfiltered, or filtered to it (known from a loaded row).
function listsProject(query: Query, projectId: string) {
  if (!new URLSearchParams(String(query.queryKey[2]).split('?')[1]).get('project')) return true
  const row = reads(query.state.data as Cached | undefined).flatMap(rowsOf)[0]
  return !row || row.project.id === projectId
}
// Rewrite the server layer of every read in one query; the overlay is projected again over it.
function rewrite(client: QueryClient, query: Query, change: (raw: Payload) => Payload) {
  client.setQueryData<Cached>(query.queryKey, (data) => remap(data, (read) => {
    const raw = change(read.raw)
    return raw === read.raw ? read : { raw, fence: read.fence, shown: project(client, raw, read.fence) }
  }))
}
function remove(client: QueryClient, queries: Query[], id: string, dirty: (key: string) => boolean) {
  for (const query of queries) {
    if (!cachedTicket(query, id)) continue
    if (!isList(query) && dirty(String(query.queryKey[2]))) markNewer(client, id, Number.MAX_SAFE_INTEGER)
    else rewrite(client, query, (raw) => raw.kind === 'ticket' ? { ...raw, value: null }
      : raw.value ? { ...raw, value: { ...raw.value, items: raw.value.items.filter((row) => row.id !== id) } } : raw)
  }
}

// Merge one batch into the ticket caches. Returns how many changes would insert or move list rows: the
// caller shows those now or buffers them. Edits that keep a row in place, and deletes, apply at once.
export async function applyTaskChanges(client: QueryClient, changes: TaskChange[], dirty: (key: string) => boolean, signal?: AbortSignal) {
  const latest = new Map(changes.map((change) => [`${change.entity_type}:${change.entity_id}`, change]))
  let moves = 0
  for (const change of latest.values()) {
    const queries = client.getQueryCache().findAll({ queryKey: root })
    const lists = queries.filter(isList)
    if (change.entity_type !== 'ticket') {
      // Arc and project names show on ticket rows, and a deleted arc unassigns tickets without new versions.
      if (!(change.entity_type === 'arc' && change.op !== 'create') && !(change.entity_type === 'project' && change.op === 'update')) continue
      await client.invalidateQueries({ queryKey: [...root, 'ticket'], predicate: (query) =>
        reads(query.state.data as Cached | undefined).some((read) => rowsOf(read)[0]?.project.id === change.project_id) && !dirty(String(query.queryKey[2])) })
      if (lists.some((query) => listsProject(query, change.project_id))) moves++
      continue
    }
    if (change.op === 'delete') { remove(client, queries, change.entity_id, dirty); continue }
    const known = queries.map((query) => cachedTicket(query, change.entity_id)).filter((row) => !!row)
    if (known.some((row) => row.version >= change.version!)) continue
    if (!known.length) {
      if (lists.some((query) => listsProject(query, change.project_id))) moves++
      continue
    }
    const fresh = await get<Ticket>(ticketPath(known[0].key), isTicket, signal).catch((error) => {
      if (error instanceof ApiError && error.code === 'ticket_not_found') return null
      throw error
    })
    if (!fresh) { remove(client, queries, change.entity_id, dirty); continue }
    const { body: _body, links: _links, created_by: _by, updated_by: _updatedBy, ...summary } = fresh
    let moved = false
    for (const query of queries) {
      const row = cachedTicket(query, fresh.id)
      if (!row || row.version >= fresh.version) continue
      if (!isList(query)) {
        if (dirty(String(query.queryKey[2]))) markNewer(client, fresh.id, fresh.version)
        else rewrite(client, query, (raw) => raw.kind === 'ticket' ? { ...raw, value: fresh } : raw)
      } else if (row.status !== fresh.status || row.priority !== fresh.priority) moved = true
      else rewrite(client, query, (raw) => raw.kind === 'list' && raw.value
        ? { ...raw, value: { ...raw.value, items: raw.value.items.map((item) => item.id === fresh.id ? summary : item) } } : raw)
    }
    if (moved) moves++
  }
  return moves
}

export const changeInterval = 2_000
export const maxRetry = 30_000
type Schedule = (run: () => void, ms: number) => () => void
const timer: Schedule = (run, ms) => {
  const id = setTimeout(run, ms)
  return () => clearTimeout(id)
}
export type FeedState = { paused: boolean; updates: number }
type FeedOptions = { dirty: (key: string) => boolean; atTop: () => boolean; onState: (state: FeedState) => void; schedule?: Schedule }

// One tab's cursor over /tasks/api/changes. It polls only while the page is visible and online, drains
// `has_more` at once, retries with backoff, and stops for good on `stop()`. `start` is the cursor read
// before this tab's ticket queries; null reads the current one first.
export function taskChangeFeed(client: QueryClient, start: number | null, { dirty, atTop, onState, schedule = timer }: FeedOptions) {
  let cursor = start, failures = 0, updates = 0, stopped = false, running = false
  let cancel = () => {}
  const abort = new AbortController()
  const live = () => !stopped && focusManager.isFocused() && onlineManager.isOnline()
  const report = () => stopped || onState({ paused: failures > 0, updates })
  const reconcile = () => client.invalidateQueries({ queryKey: [...root, 'list'] })

  async function drain() {
    do {
      const page = await get<ChangePage>(`/changes${cursor === null ? '' : `?after=${cursor}`}`, isChangePage, abort.signal)
      if (page.reset_required) {
        // The changes since this tab's reads are gone: reread every active task query, then go on from the high water.
        updates = 0
        await client.invalidateQueries({ queryKey: root })
      } else if (cursor !== null) {
        const moves = await applyTaskChanges(client, page.items, dirty, abort.signal)
        if (moves && atTop()) {
          updates = 0
          await reconcile()
        } else updates += moves
      }
      cursor = page.next_cursor
      if (!page.has_more) return
    } while (live())
  }

  async function poll() {
    cancel()
    if (running || !live()) return
    running = true
    try {
      await drain()
      failures = 0
    } catch {
      failures++
    }
    running = false
    report()
    // Hidden or offline: no timer; focus, visibility or reconnecting polls again.
    if (live()) cancel = schedule(() => void poll(), failures ? Math.min(changeInterval * 2 ** failures, maxRetry) : changeInterval)
  }

  const unsubscribe = [focusManager, onlineManager].map((manager) => manager.subscribe((on: boolean) => { if (on) void poll() }))
  void poll()
  return {
    poll,
    async showUpdates() {
      updates = 0
      report()
      await reconcile()
    },
    stop() {
      stopped = true
      cancel()
      abort.abort()
      for (const off of unsubscribe) off()
    },
  }
}

export function useTaskChanges(start: number | null, dirty: (key: string) => boolean, atTop: () => boolean) {
  const client = useQueryClient()
  const [state, setState] = useState<FeedState>({ paused: false, updates: 0 })
  const feed = useRef<ReturnType<typeof taskChangeFeed>>(null)
  const latest = useRef({ dirty, atTop })
  latest.current = { dirty, atTop }
  useEffect(() => {
    const running = taskChangeFeed(client, start, { dirty: (key) => latest.current.dirty(key), atTop: () => latest.current.atTop(), onState: setState })
    feed.current = running
    return () => running.stop()
    // The first cursor only: later loader runs do not restart this tab's feed.
  }, [client])
  return { ...state, retry: () => void feed.current?.poll(), showUpdates: () => feed.current?.showUpdates() ?? Promise.resolve() }
}
