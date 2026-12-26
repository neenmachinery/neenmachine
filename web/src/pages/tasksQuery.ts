import { isWriteRefusal, UnknownWrite } from '../api'
import { focusManager, type InfiniteData, infiniteQueryOptions, keepPreviousData, mutationOptions, onlineManager, type Query, type QueryFilters, queryOptions, type QueryClient, useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { FieldPatches } from '../fieldPatches'
import { data, type LoaderFunctionArgs } from 'react-router'
import { ApiError, type Arc, arcPath, type ChangePage, type Doc, failure, get, isArc, isChangePage, isDoc, isPage, isProject, isTicket, isTicketPage, type Page, type Project, projectPath, query, request, type Priority, type Status, type TaskChange, type Ticket, type TicketPage, type TicketSummary, ticketPath } from './tasksApi'
import { isTicketView, pageSize, readFilters, ticketListPath } from './tasksFilters'

import { refreshViews } from './tasksViews'

const root = ['tickets'] as const
const ledgers = new WeakMap<QueryClient, FieldPatches>()
function patches(client: QueryClient) {
  if (!ledgers.has(client)) ledgers.set(client, new FieldPatches())
  return ledgers.get(client)!
}

type QueueRow = TicketSummary & { queueStatus: Status }
type Payload = { kind: 'list'; value: TicketPage | null } | { kind: 'ticket'; value: Ticket | null }
type Read<P = Payload> = { raw: P; shown: P; fence: number }
type ListRead = Read<Extract<Payload, { kind: 'list' }>> & { queueStatus: Readonly<Record<string, Status>> }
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

type PreloadedList = {
  path: string
  fence: number
  abort: AbortController
  promise: Promise<TicketPage | null>
  detachLoader: () => void
}
let preloadedList: PreloadedList | null = null
const inFlightLists = new Map<string, number>()

function trackInFlight(path: string) {
  inFlightLists.set(path, (inFlightLists.get(path) ?? 0) + 1)
  return () => {
    const next = (inFlightLists.get(path) ?? 1) - 1
    if (next <= 0) inFlightLists.delete(path)
    else inFlightLists.set(path, next)
  }
}

function fetchTicketPage(path: string, signal?: AbortSignal): Promise<TicketPage | null> {
  return get<TicketPage>(path, isTicketPage, signal).catch((error) => {
    if (error instanceof ApiError && ['project_not_found', 'arc_not_found'].includes(error.code)) return null
    throw error
  })
}

// Start the first ticket page alongside independent loader reads so ticketListQuery can claim it
// on commit without a duplicate fetch. Preserves loader abort and query cancellation semantics.
export function preloadTicketList(path: string, signal: AbortSignal): { cancel: () => void } | null {
  if (signal.aborted || inFlightLists.has(path)) return null
  if (preloadedList) {
    preloadedList.detachLoader()
    preloadedList.abort.abort()
    preloadedList = null
  }
  const abort = new AbortController()
  const fence = performance.now()
  const onLoaderAbort = () => {
    if (preloadedList === entry) preloadedList = null
    abort.abort(signal.reason)
  }
  signal.addEventListener('abort', onLoaderAbort, { once: true })
  const detachLoader = () => signal.removeEventListener('abort', onLoaderAbort)
  const promise = fetchTicketPage(path, abort.signal)
  void promise.catch(() => {})
  const entry: PreloadedList = { path, fence, abort, promise, detachLoader }
  preloadedList = entry
  return {
    cancel() {
      detachLoader()
      if (preloadedList === entry) {
        preloadedList = null
        abort.abort()
      }
    },
  }
}

function dropPreloadedTicketList(path: string) {
  if (preloadedList?.path !== path) return
  preloadedList.detachLoader()
  preloadedList.abort.abort()
  preloadedList = null
}

function buildListRead(client: QueryClient, value: TicketPage | null, fence: number): ListRead {
  const raw = { kind: 'list', value } as const
  return {
    raw,
    fence,
    shown: project(client, raw, fence),
    queueStatus: Object.fromEntries(value?.items.map(({ id, status }) => [id, status]) ?? []),
  }
}

// One query per list: a refetch walks its pages again from the first, taking each cursor from the
// fresh previous page, so a ticket inserted above a page boundary cannot push rows out of the list.
export function ticketListQuery(client: QueryClient, path: string) {
  return infiniteQueryOptions({
    queryKey: [...root, 'list', path] as const,
    initialPageParam: null as string | null,
    getNextPageParam: (last: ListRead) => last.raw.value?.next_cursor,
    queryFn: async ({ pageParam, signal }): Promise<ListRead> => {
      if (!pageParam && preloadedList?.path === path) {
        const hit = preloadedList
        preloadedList = null
        hit.detachLoader()
        const onQueryAbort = () => hit.abort.abort(signal.reason)
        if (signal.aborted) onQueryAbort()
        else signal.addEventListener('abort', onQueryAbort, { once: true })
        const release = trackInFlight(path)
        try {
          return buildListRead(client, await hit.promise, hit.fence)
        } finally {
          signal.removeEventListener('abort', onQueryAbort)
          release()
        }
      }
      const fence = performance.now()
      const release = pageParam ? null : trackInFlight(path)
      try {
        return buildListRead(client, await fetchTicketPage(pageParam ? `${path}&cursor=${pageParam}` : path, signal), fence)
      } finally {
        release?.()
      }
    },
    select: (data) => data.pages.map(({ shown: { value }, queueStatus }) => value && ({ ...value,
      items: value.items.map((row): QueueRow => ({ ...row, queueStatus: queueStatus[row.id] ?? row.status })),
    })),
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
  const list = useInfiniteQuery({ ...ticketListQuery(useQueryClient(), path), placeholderData: keepPreviousData })
  useEffect(() => {
    dropPreloadedTicketList(path)
  })
  const pages = list.data
  const items = useMemo(() => [...new Map((pages ?? []).flatMap((page) => page?.items ?? []).map((ticket) => [ticket.id, ticket])).values()], [pages])
  return {
    items,
    // From the last settled page, so `show more` stays while the next page loads.
    hasMore: !list.isPlaceholderData && list.hasNextPage,
    missing: !list.isPlaceholderData && pages?.[0] === null,
    loading: list.isPending,
    stale: list.isPlaceholderData,
    error: list.data === undefined ? list.error : null,
    more: list.isFetchingNextPage ? 'loading' : list.isFetchNextPageError ? failure(list.error) : 'idle',
    loadMore: () => void list.fetchNextPage(),
  }
}

export const refreshTickets = (client: QueryClient) => client.invalidateQueries({ queryKey: root })

type Change = { ticket: Ticket; fields: Partial<Pick<Ticket, 'status' | 'title' | 'body' | 'priority' | 'labels' | 'links'> & { arc_id: string | null }>; signal?: AbortSignal }
type TicketSlot = { previous: Promise<void>; release: () => void }
type TicketLane = { active: number; tail: Promise<void>; chain: { base: number; version: number } | null }

const lanes = new WeakMap<QueryClient, Map<string, TicketLane>>()
const slots = new WeakMap<Change, TicketSlot[]>()

function laneFor(client: QueryClient, id: string) {
  let map = lanes.get(client)
  if (!map) lanes.set(client, (map = new Map()))
  let lane = map.get(id)
  if (!lane) map.set(id, (lane = { active: 0, tail: Promise.resolve(), chain: null }))
  return lane
}

function enqueue(lane: TicketLane): TicketSlot {
  lane.active++
  const previous = lane.tail
  let release!: () => void
  lane.tail = new Promise<void>((resolve) => { release = resolve })
  return { previous, release }
}

function releaseLane(client: QueryClient, id: string, lane: TicketLane) {
  if (--lane.active > 0) return
  const map = lanes.get(client)
  if (map?.get(id) === lane) map.delete(id)
}

function waitTurn(previous: Promise<void>, signal?: AbortSignal): Promise<void> {
  if (!signal) return previous
  if (signal.aborted) return Promise.reject(signal.reason)
  return new Promise<void>((resolve, reject) => {
    const onAbort = () => reject(signal.reason)
    signal.addEventListener('abort', onAbort, { once: true })
    void previous.then(() => {
      signal.removeEventListener('abort', onAbort)
      resolve()
    })
  })
}

async function sendTicketPatch(lane: TicketLane, change: Change): Promise<Ticket> {
  const { ticket, fields, signal } = change
  // Rebase only within this ticket's own contiguous chain of successful PATCHes;
  // external 409s clear the chain so genuine stale updates still report conflict.
  const version = lane.chain && ticket.version >= lane.chain.base && ticket.version < lane.chain.version
    ? lane.chain.version : ticket.version
  const timeout = AbortSignal.timeout(15_000)
  try {
    const saved = await request<Ticket>('PATCH', ticketPath(ticket.key), (body) => isTicket(body) && body.id === ticket.id,
      { ...fields, version }, signal ? AbortSignal.any([signal, timeout]) : timeout)
    if (!saved) throw new Error('the tasks service sent a response this page cannot read.')
    if (saved.version <= version) return saved
    const base = lane.chain?.version === version ? lane.chain.base : version
    lane.chain = { base, version: saved.version }
    return saved
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) lane.chain = null
    if (error instanceof ApiError && isWriteRefusal(error.status)) throw error
    throw new UnknownWrite(error)
  }
}

// Every ticket write from the detail: each sent field shows at once, writes for one ticket
// serialize and rebase onto its newest confirmed version, and refused writes roll back.
export function ticketChange(client: QueryClient) {
  const ledger = patches(client)
  const match = ({ ticket }: Change) => ({ queryKey: root, predicate: (query: { queryKey: readonly unknown[] }) => {
    const [, kind, key] = query.queryKey
    if (kind === 'ticket') return key === ticket.key
    // A change may add a row to a filtered list in the same project that did not previously contain it.
    const project = new URLSearchParams(String(key).split('?')[1]).get('project')
    return !project || project === ticket.project.key
  } })

  return mutationOptions({
    networkMode: 'always',
    onMutate: async (change: Change) => {
      // Reserve the ticket's queue slot synchronously so order matches the optimistic overlay order.
      const lane = laneFor(client, change.ticket.id)
      const slot = enqueue(lane)
      slots.set(change, [...(slots.get(change) ?? []), slot])
      const canceled = client.cancelQueries(match(change), { silent: true, revert: true })
      // arc_id is sent as an id but shown as an arc object, so it waits for the server read.
      const { arc_id: _, ...shown } = change.fields
      const patch = ledger.begin(change.ticket.id, Object.fromEntries(Object.entries(shown).map(([field, optimistic]) =>
        [field, { before: change.ticket[field as keyof typeof shown], optimistic }])))
      client.setQueriesData<Cached>(match(change), (data) => remap(data, (read) => ({ ...read, shown: project(client, read.raw, read.fence) })))
      await canceled
      return { patch, lane }
    },
    mutationFn: async (change: Change) => {
      const lane = laneFor(client, change.ticket.id)
      const queued = slots.get(change)
      const slot = queued?.shift()
      if (queued && !queued.length) slots.delete(change)
      let acquired = false
      try {
        if (slot) await waitTurn(slot.previous, change.signal)
        acquired = true
        change.signal?.throwIfAborted()
        return await sendTicketPatch(lane, change)
      } finally {
        if (slot) {
          if (acquired) slot.release()
          else void slot.previous.finally(slot.release)
        }
      }
    },
    onSettled: async (data, error, change, context) => {
      if (!context) return
      const { patch, lane } = context
      try {
        const current = error instanceof ApiError && error.status === 409 && isTicket(error.current) && (error.current as Ticket).id === change.ticket.id
          ? error.current as Ticket : undefined
        const fresh = !error && data ? data : current
        if (!error || error instanceof UnknownWrite) ledger.confirm(patch)
        else ledger.reject(patch)
        const filter = match(change)
        await client.cancelQueries(filter, { silent: true, revert: true })
        client.setQueriesData<Cached>(filter, (cached) => remap(cached, (read) => {
          const { fence } = read
          let { raw } = read
          if (fresh && raw.value) {
            if (raw.kind === 'ticket' && fresh.version >= raw.value.version) raw = { ...raw, value: fresh }
            else if (raw.kind === 'list') raw = { ...raw, value: { ...raw.value, items: raw.value.items.map((row) =>
              row.id === fresh.id && fresh.version >= row.version ? { ...row, ...fresh } : row) } }
          }
          return { ...read, raw, fence, shown: project(client, raw, fence) }
        }))
        if (fresh && !client.getQueryData(ticketQuery(client, fresh.key).queryKey)) {
          const raw = { kind: 'ticket', value: fresh } as const
          client.setQueryData(ticketQuery(client, fresh.key).queryKey, { raw, shown: project(client, raw, -Infinity), fence: -Infinity })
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
      } finally {
        releaseLane(client, change.ticket.id, lane)
      }
    },
  })
}

export function useTicketChange() {
  return useMutation(ticketChange(useQueryClient()))
}

export const bulkLimit = 200
export type BulkEdit = { status: Status } | { priority: Priority } | { arc: TicketSummary['arc'] } |
  { add_labels: string[] } | { remove_labels: string[] }
type BulkChange = { tickets: readonly TicketSummary[]; edit: BulkEdit; reload?: boolean; signal?: AbortSignal }

function bulkFields(ticket: TicketSummary, edit: BulkEdit): Partial<TicketSummary> {
  if ('add_labels' in edit) return { labels: [...new Set([...ticket.labels, ...edit.add_labels])].sort() }
  if ('remove_labels' in edit) return { labels: ticket.labels.filter((label) => !edit.remove_labels.includes(label)) }
  return edit
}

// Let the existing feed compare versions after the batch publishes. Its own events then
// disappear as already read, but a later external version still follows normal feed rules.
const bulkWrites = new WeakMap<QueryClient, Map<string, Promise<void>>>()

// Each ticket as the server has it now; null when it is gone or its key now names another ticket.
const readTickets = async (tickets: readonly TicketSummary[], signal: AbortSignal) => new Map(await Promise.all(tickets.map(async ({ id, key }) => {
  const ticket = await orGone(get<Ticket>(ticketPath(key), isTicket, signal), 'ticket_not_found')
  return [id, ticket?.id === id ? ticket : null] as const
})))

// The one atomic PATCH. A success must update every requested ticket exactly once, each to its next version.
async function patchTickets(targets: readonly TicketSummary[], edit: BulkEdit, signal: AbortSignal) {
  const versions = new Map(targets.map(({ id, version, key }) => [id, { version, key }]))
  const result = await request<{ items: { ticket: Ticket }[] }>('PATCH', '/tickets', (body) => {
    if (!Array.isArray(body?.items) || body.items.length !== versions.size) return false
    const seen = new Set<string>()
    return body.items.every((item: any) => {
      const row = item?.ticket, previous = versions.get(row?.id)
      return item?.outcome === 'updated' && isTicket(row) && previous && item.key === previous.key &&
        row.key === previous.key && row.version === previous.version + 1 && !seen.has(row.id) && !!seen.add(row.id)
    })
  }, { tickets: targets.map(({ key, version }) => ({ key, version })), changes: 'arc' in edit ? { arc_id: edit.arc?.id ?? null } : edit }, signal)
  if (!result) throw new Error('the tasks service sent a response this page cannot read.')
  return new Map(result.items.map(({ ticket }) => [ticket.id, ticket]))
}

const withTimeout = (signal?: AbortSignal) => signal ? AbortSignal.any([signal, AbortSignal.timeout(15_000)]) : AbortSignal.timeout(15_000)

// Every cached query that shows one of the batch's tickets.
const bulkFilter = (ids: ReadonlySet<string>, keys: ReadonlySet<string>): QueryFilters => ({ queryKey: root, predicate: (query: Query) =>
  rowsIn(query).some(({ id }) => ids.has(id)) || (query.queryKey[1] === 'ticket' && keys.has(String(query.queryKey[2]).toUpperCase())) })

// One cache publication per query, with every selected field already in the ledger. Fresh rows replace older ones; null drops a row.
function publishBulk(client: QueryClient, filter: QueryFilters, fresh?: Map<string, Ticket | null>) {
  for (const query of client.getQueryCache().findAll(filter)) rewrite(client, query, (raw) => {
    const merge = <T extends TicketSummary>(row: T): T | null => {
      const next = fresh?.get(row.id)
      if (next === null) return null
      if (!next || next.version < row.version) return row
      if (raw.kind === 'ticket') return next as unknown as T
      const { body: _body, links: _links, created_by: _by, updated_by: _updatedBy, ...summary } = next
      return { ...row, ...summary }
    }
    if (!raw.value) return raw
    return raw.kind === 'ticket' ? { ...raw, value: merge(raw.value) }
      : { ...raw, value: { ...raw.value, items: raw.value.items.map(merge).filter((row) => row !== null) } }
  })
}

// The PATCH, and after a write with no answer, an independent read of the batch.
async function sendBulk(targets: readonly TicketSummary[], edit: BulkEdit, signal?: AbortSignal): Promise<{ fresh?: Map<string, Ticket | null>; error?: unknown }> {
  try {
    return { fresh: await patchTickets(targets, edit, withTimeout(signal)) }
  } catch (error) {
    if (error instanceof ApiError && isWriteRefusal(error.status)) return { error }
    const unknown = new UnknownWrite(error)
    const fresh = await readTickets(targets, withTimeout()).catch(() => undefined)
    if (fresh) unknown.refreshed()
    return { fresh, error: unknown }
  }
}

// The batch's optimistic lifetime: claim its tickets, overlay and publish them once, send, then settle every overlay and publish once.
async function ownBulk(client: QueryClient, filter: QueryFilters, targets: readonly TicketSummary[], edit: BulkEdit, signal?: AbortSignal) {
  const ids = targets.map(({ id }) => id)
  const writes = bulkWrites.get(client) ?? new Map<string, Promise<void>>()
  bulkWrites.set(client, writes)
  if (ids.some((id) => writes.has(id))) throw new Error('a bulk edit is already in progress for these tickets.')
  let done!: () => void
  const published = new Promise<void>((resolve) => { done = resolve })
  for (const id of ids) writes.set(id, published)
  const ledger = patches(client)
  const cancel = () => client.cancelQueries(filter, { silent: true, revert: true })
  let owners: ReturnType<FieldPatches['begin']>[] = []
  let outcome: Awaited<ReturnType<typeof sendBulk>> = {}
  let answered = -Infinity
  try {
    await cancel()
    signal?.throwIfAborted()
    owners = targets.map((ticket) => ledger.begin(ticket.id, Object.fromEntries(
      Object.entries(bulkFields(ticket, edit)).map(([field, optimistic]) => [field, { before: ticket[field as keyof TicketSummary], optimistic }]),
    )))
    publishBulk(client, filter)
    signal?.throwIfAborted()
    outcome = await sendBulk(targets, edit, signal)
    answered = performance.now()
  } finally {
    if (owners.length) {
      // Cancel pre-publication reads before settling the overlays. No await between
      // settling ownership and publishing the whole batch under any newer owners.
      await cancel()
      // An unanswered write that could not be read back may have committed: its overlays stay until a later read.
      const unread = outcome.error instanceof UnknownWrite && !outcome.fresh
      for (const patch of owners) if (unread) ledger.confirm(patch); else ledger.reject(patch)
      // Fresh rows hold every write confirmed before the answer (a later commit would have refused the batch):
      // retire those overlays, so none shows an older value over them.
      if (outcome.fresh) for (const id of ids) ledger.overlay(id, {}, Infinity, answered)
      // No queue reload: successful edits change fields in place, not cursor order.
      publishBulk(client, filter, outcome.fresh)
      if (unread) void client.invalidateQueries(filter)
    }
    for (const id of ids) writes.delete(id)
    done()
  }
  if (outcome.error) throw outcome.error
}

export function ticketBulkChange(client: QueryClient) {
  return mutationOptions({
    networkMode: 'always',
    mutationFn: async ({ tickets, edit, reload, signal }: BulkChange) => {
      const ids = new Set(tickets.map(({ id }) => id))
      const keys = new Set(tickets.map(({ key }) => key.toUpperCase()))
      if (!ids.size || ids.size > bulkLimit || ids.size !== tickets.length || keys.size !== ids.size) {
        throw new Error(`choose 1–${bulkLimit} distinct tickets.`)
      }
      const filter = bulkFilter(ids, keys)
      signal?.throwIfAborted()
      if (!reload) return ownBulk(client, filter, tickets, edit, signal)
      const fresh = await readTickets(tickets, withTimeout(signal))
      signal?.throwIfAborted()
      const missing = tickets.filter(({ id }) => !fresh.get(id))
      if (missing.length) {
        publishBulk(client, filter, fresh)
        throw new Error(`${missing.map(({ key }) => key).join(', ')} no longer available; no ticket was changed.`)
      }
      return ownBulk(client, filter, tickets.map(({ id }) => fresh.get(id)!), edit, signal)
    },
  })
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
const rowsIn = (query: Query) => reads(query.state.data as Cached | undefined).flatMap(rowsOf)
const isList = (query: Query) => query.queryKey[1] === 'list'
const ticketQueries = (client: QueryClient) => client.getQueryCache().findAll({ queryKey: root })
const orGone = <T>(load: Promise<T>, ...codes: string[]) => load.catch((error) => {
  if (error instanceof ApiError && codes.includes(error.code)) return null
  throw error
})
// Rewrite the server layer of every read in one query; the overlay is projected again over it.
function rewrite(client: QueryClient, query: Query, change: (raw: Payload) => Payload) {
  client.setQueryData<Cached>(query.queryKey, (data) => remap(data, (read) => {
    const raw = change(read.raw)
    return raw === read.raw ? read : { ...read, raw, shown: project(client, raw, read.fence) }
  }))
}
// Change or drop (null) cached rows in every ticket query, in place: no row moves.
function mapRows(client: QueryClient, change: <T extends TicketSummary>(row: T) => T | null) {
  for (const query of ticketQueries(client)) rewrite(client, query, (raw) => {
    if (!raw.value) return raw
    if (raw.kind === 'ticket') {
      const value = change(raw.value)
      return value === raw.value ? raw : { ...raw, value }
    }
    const items = raw.value.items.map((row) => change(row))
    return items.every((row, n) => row === raw.value!.items[n]) ? raw
      : { ...raw, value: { ...raw.value, items: items.filter((row): row is TicketSummary => row !== null) } }
  })
}
const remove = (client: QueryClient, id: string) => mapRows(client, (row) => row.id === id ? null : row)

// Delete (from a rollback revision, which deletes hard), trash and purge all take the entity out of every list.
const gone = ({ op }: TaskChange) => op === 'delete' || op === 'trash' || op === 'purge'
export const isGoneChange = (change: Pick<TaskChange, 'op'>) => gone(change as TaskChange)

export type TaskChangeEvent =
  | { kind: 'changes'; changes: readonly TaskChange[] }
  | { kind: 'reset' }

const changeListeners = new WeakMap<QueryClient, Set<(event: TaskChangeEvent) => void>>()
function emitTaskChanges(client: QueryClient, event: TaskChangeEvent) {
  const listeners = changeListeners.get(client)
  if (!listeners) return
  for (const listener of listeners) listener(event)
}
export function subscribeTaskChanges(client: QueryClient, listener: (event: TaskChangeEvent) => void) {
  let listeners = changeListeners.get(client)
  if (!listeners) changeListeners.set(client, (listeners = new Set()))
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
    if (!listeners.size) changeListeners.delete(client)
  }
}
export function useTaskChangeListener(listener: (event: TaskChangeEvent) => void) {
  const client = useQueryClient()
  const current = useRef(listener)
  current.current = listener
  useEffect(() => subscribeTaskChanges(client, (event) => current.current(event)), [client])
}

type Batch = {
  client: QueryClient; dirty: (key: string) => boolean; signal?: AbortSignal
  // Tickets changed by this batch with their newest version; moved is the subset that changes an active list.
  changed: Map<string, number>; moved: Map<string, number>; goneArcs: Set<string>
}

// A project rename shows on its cached rows at once.
async function changeProject({ client, signal }: Batch, change: TaskChange) {
  const row = change.op === 'update' && ticketQueries(client).flatMap(rowsIn).find(({ project }) => project.id === change.project_id)
  if (!row) return
  const fresh = await orGone(get<Project>(projectPath(row.project.key), isProject, signal), 'project_not_found')
  if (fresh) mapRows(client, (row) => row.project.id === fresh.id && row.project.name !== fresh.name ? { ...row, project: { ...row.project, name: fresh.name } } : row)
}

// Which of `ids` the list at `route?search` holds from `cursor` on, asked 200 at a time: one page answers each ask.
async function holding(route: string, search: string, ids: string[], signal?: AbortSignal, cursor?: string | null) {
  const held = new Set<string>()
  for (let n = 0; n < ids.length; n += 200) {
    const params = new URLSearchParams(search)
    params.set('limit', '200')
    params.set('id', ids.slice(n, n + 200).join(','))
    if (cursor) params.set('cursor', cursor)
    const page = await orGone(get<TicketPage>(`${route}?${params}`, isTicketPage, signal), 'project_not_found', 'arc_not_found')
    for (const { id } of page?.items ?? []) held.add(id)
  }
  return held
}

// An arc change bumps no ticket version, so its tickets' rows are changed in place here, and every ticket that
// joins or leaves the arc is checked against the active lists (an arc=none or arc=ID filter moves it).
// A rename shows at once; a trashed, purged or deleted arc leaves its tickets unassigned; a restored arc labels
// the loaded unassigned tickets the server says belong to it.
async function changeArc({ client, signal, changed, goneArcs }: Batch, change: TaskChange) {
  const rows = ticketQueries(client).flatMap(rowsIn)
  const check = (moving: TicketSummary[]) => {
    for (const { id, version } of moving) changed.set(id, Math.max(changed.get(id) ?? 0, version))
  }
  if (gone(change)) {
    goneArcs.add(change.entity_id)
    check(rows.filter(({ arc }) => arc?.id === change.entity_id))
    mapRows(client, (row) => row.arc?.id === change.entity_id ? { ...row, arc: null } : row)
    // A list filtered to this trashed arc is now missing: empty it without issuing a 404 read.
    for (const query of ticketQueries(client).filter(isList)) {
      const [, search] = String(query.queryKey[2]).split('?')
      if (new URLSearchParams(search).get('arc') === change.entity_id) {
        rewrite(client, query, (raw) => raw.kind === 'list' ? { ...raw, value: null } : raw)
      }
    }
    // The server cannot name a trashed arc's tickets, so each unassigned list of its project reads its window once:
    // the rows it now holds but has not loaded joined it.
    for (const query of ticketQueries(client).filter((query) => isList(query) && query.isActive())) {
      const [route, search] = String(query.queryKey[2]).split('?')
      const params = new URLSearchParams(search)
      const loaded = rowsIn(query)
      if (params.get('arc') !== 'none' || (loaded.length && loaded[0].project.id !== change.project_id)) continue
      params.set('limit', '200')
      const page = await orGone(get<TicketPage>(`${route}?${params}`, isTicketPage, signal), 'project_not_found')
      const ids = new Set(loaded.map(({ id }) => id))
      check(page?.items.filter(({ id, project }) => project.id === change.project_id && !ids.has(id)) ?? [])
    }
    return
  }
  if (change.op === 'restore') {
    await client.invalidateQueries({
      queryKey: [...root, 'list'],
      predicate: (query) => new URLSearchParams(String(query.queryKey[2]).split('?')[1]).get('arc') === change.entity_id,
    })
    const unassigned = rows.filter(({ arc, project }) => !arc && project.id === change.project_id)
    if (!unassigned.length) return
    const fresh = await orGone(get<Arc>(arcPath(change.entity_id), isArc, signal), 'arc_not_found')
    if (!fresh) return
    const joined = await holding('/tickets', `project=${encodeURIComponent(fresh.project.key)}&arc=${fresh.id}`,
      [...new Set(unassigned.map(({ id }) => id))], signal)
    const arc = { id: fresh.id, title: fresh.title, status: fresh.status }
    mapRows(client, (row) => !row.arc && joined.has(row.id) ? { ...row, arc } : row)
    return check(unassigned.filter(({ id }) => joined.has(id)))
  }
  if (change.op !== 'update' || !ticketQueries(client).flatMap(rowsIn).some(({ arc }) => arc?.id === change.entity_id)) return
  const fresh = await orGone(get<Arc>(arcPath(change.entity_id), isArc, signal), 'arc_not_found')
  if (fresh) mapRows(client, (row) => row.arc?.id === fresh.id && (row.arc.title !== fresh.title || row.arc.status !== fresh.status)
    ? { ...row, arc: { id: fresh.id, title: fresh.title, status: fresh.status } } : row)
}

// A loaded ticket is read again: an edit that keeps its row in place applies at once, a status or priority change
// waits as a move of the active list, and a dirty detail keeps its draft. Every changed ticket is then checked
// against the active lists after the batch.
async function changeTicket(batch: Batch, change: TaskChange) {
  const { client, dirty, signal } = batch
  if (gone(change)) return remove(client, change.entity_id)
  await bulkWrites.get(client)?.get(change.entity_id)
  signal?.throwIfAborted()
  const version = change.version ?? 0
  const known = ticketQueries(client).flatMap(rowsIn).filter((row) => row.id === change.entity_id)
  // A trash emptied the detail query (null) and left only its key, so every empty detail reads again.
  if (change.op === 'restore') await client.invalidateQueries({ queryKey: [...root, 'ticket'],
    predicate: (query) => reads(query.state.data as Cached | undefined).some(({ raw }) => !raw.value) })
  // This tab already holds this version, for example its own write.
  if (known.some((row) => row.version >= version)) return
  batch.changed.set(change.entity_id, version)
  if (!known.length) return
  const fresh = await orGone(get<Ticket>(ticketPath(known[0].key), isTicket, signal), 'ticket_not_found')
  if (!fresh) return remove(client, change.entity_id)
  const { body: _body, links: _links, created_by: _by, updated_by: _updatedBy, ...summary } = fresh
  for (const query of ticketQueries(client)) {
    const row = rowsIn(query).find(({ id }) => id === fresh.id)
    if (!row || row.version >= fresh.version) continue
    if (!isList(query)) {
      if (dirty(String(query.queryKey[2]))) markNewer(client, fresh.id, fresh.version)
      else rewrite(client, query, (raw) => raw.kind === 'ticket' ? { ...raw, value: fresh } : raw)
    } else if (row.status === fresh.status && row.priority === fresh.priority) {
      rewrite(client, query, (raw) => raw.kind === 'list' && raw.value
        ? { ...raw, value: { ...raw.value, items: raw.value.items.map((item) => item.id === fresh.id ? { ...item, ...summary } : item) } } : raw)
    } else if (query.isActive()) batch.moved.set(fresh.id, fresh.version)
  }
}

// Each active list asks the server which changed tickets it holds within its loaded pages. A ticket in that range
// that the list has not loaded, or a loaded one that left it (another filter, past the last page), changes the list.
async function countMoves({ client, signal, changed, moved, goneArcs }: Batch) {
  if (!changed.size) return
  const ids = [...changed.keys()]
  for (const query of ticketQueries(client).filter((query) => isList(query) && query.isActive())) {
    const [route, search] = String(query.queryKey[2]).split('?')
    const arc = new URLSearchParams(search).get('arc')
    if (arc && goneArcs.has(arc)) continue
    const held = await holding(route, search, ids, signal)
    const next = (query.state.data as InfiniteData<ListRead> | undefined)?.pages.at(-1)?.raw.value?.next_cursor
    const beyond = held.size && next ? await holding(route, search, [...held], signal, next) : new Set<string>()
    const loaded = new Set(rowsIn(query).map(({ id }) => id))
    for (const [id, version] of changed) if ((held.has(id) && !beyond.has(id)) !== loaded.has(id)) moved.set(id, version)
  }
}

const handlers: Partial<Record<TaskChange['entity_type'], (batch: Batch, change: TaskChange) => Promise<void> | void>> = {
  project: changeProject, arc: changeArc, ticket: changeTicket,
}

// Merge one batch into the ticket caches. Returns the tickets (with their versions) whose change would insert, move or
// remove a row of the active list: the caller shows those now or buffers them. Everything else applies at once.
export async function applyTaskChanges(client: QueryClient, changes: TaskChange[], dirty: (key: string) => boolean, signal?: AbortSignal) {
  const batch: Batch = { client, dirty, signal, changed: new Map(), moved: new Map(), goneArcs: new Set() }
  const latest = new Map(changes.map((change) => [`${change.entity_type}:${change.entity_id}`, change]))
  for (const change of latest.values()) await handlers[change.entity_type]?.(batch, change)
  if (changes.some(({ entity_type }) => entity_type === 'view')) await refreshViews(client)
  await countMoves(batch)
  if (latest.size) emitTaskChanges(client, { kind: 'changes', changes: [...latest.values()] })
  return batch.moved
}

export const changeInterval = 2_000
export const maxRetry = 30_000
type Schedule = (run: () => void, ms: number) => () => void
const timer: Schedule = (run, ms) => {
  const id = setTimeout(run, ms)
  return () => clearTimeout(id)
}
export type FeedState = { paused: 'offline' | 'failed' | null; updates: number }
type FeedOptions = { dirty: (key: string) => boolean; atTop: () => boolean; onState: (state: FeedState) => void; schedule?: Schedule }

let feeds = 0
// Whether a page's feed already owns its cursor, so the page loader need not read another.
export const feedRunning = () => feeds > 0

// One tab's cursor over /tasks/api/changes. It polls only while the page is visible and online, drains
// `has_more` at once, retries with backoff, and stops for good on `stop()`. `start` is the cursor read
// before this tab's ticket queries; null reads the current one first.
export function taskChangeFeed(client: QueryClient, start: number | null, { dirty, atTop, onState, schedule = timer }: FeedOptions) {
  let cursor = start, failures = 0, stopped = false, running = false, shown = ''
  // Buffered tickets, once each: the version that changes the active list and when the feed saw it.
  const pending = new Map<string, { version: number; at: number }>()
  let cancel = () => {}
  const abort = new AbortController()
  const live = () => !stopped && focusManager.isFocused() && onlineManager.isOnline()
  const report = () => {
    const state: FeedState = { paused: !onlineManager.isOnline() ? 'offline' : failures ? 'failed' : null, updates: pending.size }
    if (stopped || JSON.stringify(state) === shown) return
    shown = JSON.stringify(state)
    onState(state)
  }
  const reconcile = (skipArcs?: ReadonlySet<string>) => client.invalidateQueries({
    queryKey: [...root, 'list'],
    predicate: skipArcs?.size ? (query) => !skipArcs.has(new URLSearchParams(String(query.queryKey[2]).split('?')[1]).get('arc') ?? '') : undefined,
  })

  async function drain() {
    do {
      const page = await get<ChangePage>(`/changes${cursor === null ? '' : `?after=${cursor}`}`, isChangePage, abort.signal)
      if (page.reset_required) {
        // The changes since this tab's reads are gone: reread every active task query, then go on from the high water.
        pending.clear()
        await Promise.all([client.invalidateQueries({ queryKey: root }), refreshViews(client)])
        emitTaskChanges(client, { kind: 'reset' })
      } else if (cursor !== null) {
        const moved = await applyTaskChanges(client, page.items, dirty, abort.signal)
        const goneArcs = new Set<string>()
        for (const change of page.items) {
          if (change.entity_type === 'arc') {
            if (gone(change)) goneArcs.add(change.entity_id)
            else goneArcs.delete(change.entity_id)
          }
          if (change.entity_type === 'ticket' && gone(change)) pending.delete(change.entity_id)
        }
        if (moved.size && atTop()) {
          pending.clear()
          await reconcile(goneArcs)
        } else for (const [id, version] of moved) pending.set(id, { version, at: performance.now() })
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

  // A list read that started after a buffered change, or that holds its version, has applied it.
  const unwatch = client.getQueryCache().subscribe((event) => {
    if (event.type !== 'updated' || event.action.type !== 'success' || event.action.manual || !isList(event.query) || !event.query.isActive()) return
    const fence = oldest(event.query.state.data as Cached), rows = rowsIn(event.query)
    for (const [id, { version, at }] of pending) if (at < fence || rows.some((row) => row.id === id && row.version >= version)) pending.delete(id)
    report()
  })
  const unsubscribe = [focusManager, onlineManager].map((manager) => manager.subscribe((on: boolean) => {
    report()
    if (on) void poll()
  }))
  feeds++
  void poll()
  return {
    poll,
    async showUpdates() {
      pending.clear()
      report()
      await reconcile()
    },
    stop() {
      if (stopped) return
      stopped = true
      feeds--
      cancel()
      abort.abort()
      unwatch()
      for (const off of unsubscribe) off()
    },
  }
}

export function useTaskChanges(start: number | null, dirty: (key: string) => boolean, atTop: () => boolean) {
  const client = useQueryClient()
  const [state, setState] = useState<FeedState>({ paused: null, updates: 0 })
  const feed = useRef<ReturnType<typeof taskChangeFeed>>(null)
  const latest = useRef({ dirty, atTop })
  latest.current = { dirty, atTop }
  useEffect(() => {
    const running = taskChangeFeed(client, start, { dirty: (key) => latest.current.dirty(key), atTop: () => latest.current.atTop(), onState: setState })
    feed.current = running
    return () => running.stop()
    // The first cursor only: later loader runs do not restart this tab's feed.
  }, [client])
  return { ...state, retry: () => feed.current?.poll() ?? Promise.resolve(), showUpdates: () => feed.current?.showUpdates() ?? Promise.resolve() }
}

// A list that cannot exist (docs without a project) or whose project is gone is null.
async function orMissing<T>(load: Promise<T>, codes = ['project_not_found']): Promise<T | null> {
  try {
    return await load
  } catch (error) {
    if (error instanceof ApiError && codes.includes(error.code)) return null
    throw error
  }
}

// The /tasks route loader. main.tsx runs it beside the page chunk.
export async function loadTasks(args: LoaderFunctionArgs) {
  const filters = readFilters(new URL(args.request.url).searchParams)
  try {
    return await readTasks(args.request.signal, filters)
  } catch (error) {
    if (args.request.signal.aborted) throw error
    // Keep service outages in the route's data region, not in the app error boundary.
    if (error instanceof TypeError || (error instanceof ApiError && error.status >= 500)) return { filters, unavailable: true as const }
    if (error instanceof ApiError) throw data(error.message, { status: error.status })
    throw data('the tasks service sent a response this page cannot read.', { status: 500 })
  }
}

async function readTasks(signal: AbortSignal, filters: ReturnType<typeof readFilters>) {
  const { view, project, q } = filters
  if (view === 'trash') return { filters, trash: true as const }
  // The change feed's first cursor, read beside the loader's reads and before any ticket query of this page,
  // once per page mount (a running feed keeps its own). The feed reads it itself if this fails.
  const reading = feedRunning() ? null : get<ChangePage>('/changes', isChangePage, signal).then(({ next_cursor }) => next_cursor, () => null)
  if (view === 'projects') {
    const path = `/projects?${query({ q, archived: filters.archived ? 'all' : undefined, limit: String(pageSize) })}`
    const list = await get<Page<Project>>(path, isPage(isProject), signal)
    return { filters, trash: false as const, path, cursor: await reading, projects: [] as Project[], arcs: undefined as Arc[] | undefined, list }
  }
  const tickets = isTicketView(view)
  const path = tickets
    ? ticketListPath(filters)
    : `${projectPath(project)}/docs?${query({ q, limit: String(pageSize) })}`
  // Start the ticket page as soon as the initial change cursor is established (or at once when a feed
  // already owns the cursor), in parallel with independent project and arc reads.
  let cancelled = false
  let cancelPreload: (() => void) | undefined
  const startTickets = () => {
    if (!cancelled && !signal.aborted) cancelPreload = preloadTicketList(path, signal)?.cancel
  }
  if (tickets) {
    if (reading) void reading.then(startTickets)
    else startTickets()
  }
  // shortcut: the project pickers load the first 500 projects; page them when there are more.
  try {
    const [projects, rows, arcs] = await Promise.all([
      get<Page<Project>>('/projects?archived=all&limit=500', isPage(isProject), signal),
      tickets || !project ? null : orMissing(get<Page<Doc>>(path, isPage(isDoc), signal)),
      tickets && project ? orMissing(get<Page<Arc>>(`${projectPath(project)}/arcs?limit=${pageSize}`, isPage(isArc), signal)) : null,
    ])
    return { filters, trash: false as const, path, cursor: await reading, projects: projects.items, arcs: arcs?.items, list: rows }
  } catch (error) {
    cancelled = true
    cancelPreload?.()
    throw error
  }
}
