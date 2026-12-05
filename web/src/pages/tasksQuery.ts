import { isWriteRefusal, UnknownWrite } from '../api'
import { focusManager, type InfiniteData, infiniteQueryOptions, keepPreviousData, mutationOptions, onlineManager, type Query, queryOptions, type QueryClient, useInfiniteQuery, useMutation, useMutationState, useQueryClient } from '@tanstack/react-query'
import { useRevalidator } from 'react-router'
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { FieldPatches } from '../fieldPatches'
import { ApiError, type Arc, arcPath, type ChangePage, type Comment, type Doc, docPath, failure, get, isArc, isChangePage, isComment, isCommentAdded, isDoc, isPage, isProject, isTicket, isTicketPage, type Page, type Project, projectPath, request, type TaskChange, taskReadFence, type Ticket, type TicketPage, type TicketSummary, ticketPath } from './tasksApi'

const root = ['tickets'] as const
const stores = new WeakMap<QueryClient, ReturnType<typeof makeWriteStore>>()
function makeWriteStore() {
  const listeners = new Set<() => void>()
  return {
    ledger: new FieldPatches(), local: new Map<string, { value: Local; fence: number }>(), revision: 0,
    subscribe(listener: () => void) { listeners.add(listener); return () => void listeners.delete(listener) },
    publish() { this.revision++; for (const listener of listeners) listener() },
  }
}
function writeStore(client: QueryClient) {
  if (!stores.has(client)) stores.set(client, makeWriteStore())
  return stores.get(client)!
}
const patches = (client: QueryClient) => writeStore(client).ledger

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

type TicketFields = Partial<Pick<Ticket, 'status' | 'title' | 'body' | 'priority' | 'labels' | 'links'>> & { arc_id?: string | null }
type Entities = { ticket: Ticket; project: Project; arc: Arc; doc: Doc }
type Fields = { ticket: TicketFields; project: Partial<Pick<Project, 'name' | 'description' | 'archived'>>;
  arc: Partial<Pick<Arc, 'title' | 'description' | 'status'>>; doc: Pick<Doc, 'title' | 'body'> }
type Kind = keyof Entities
type AddedComment = { comment: Comment; ticket_version: number }
type TaskWrites = { [K in Kind]: { kind: K; entity: Entities[K]; fields: Fields[K]; arcs?: Arc[] } |
  { kind: K; project: string; fields: Fields[K] & { key?: string } } } & { comment: { kind: 'comment'; ticket: Ticket; fields: { body: string } } }
type Write<K extends keyof TaskWrites> = TaskWrites[K] & { signal?: AbortSignal }
type Saved<K extends keyof TaskWrites> = (Entities & { comment: AddedComment })[K]
type Local = Project | Arc | Doc
const check = { ticket: isTicket, project: isProject, arc: isArc, doc: isDoc, comment: isCommentAdded }
const detailPath = (item: Entities[Kind]) => 'number' in item ? ticketPath(item.key) : 'key' in item ? projectPath(item.key)
  : 'progress' in item ? arcPath(item.id) : docPath(item.id)
const commentKey = (key: string) => ['task-write', 'comments', key] as const
const commentsPath = (key: string) => `${ticketPath(key)}/comments`
// shortcut: read the first 500 comments, oldest first; page them when a ticket has more.
const commentPage = async (key: string, signal?: AbortSignal) => {
  const page = await get<Page<Comment>>(`${commentsPath(key)}?limit=500`, isPage(isComment), signal)
  return { page, fence: taskReadFence(page) }
}
const sameResource = (value: Local | Ticket, base: Local | Ticket) => value.id === base.id
const atLeast = (value: Local | TicketSummary, base: Local | TicketSummary) => 'version' in value && 'version' in base
  ? value.version >= base.version : value.updated_at >= base.updated_at

function installLocal(client: QueryClient, value: Local, fence: number) {
  const reads = writeStore(client).local
  const current = reads.get(value.id)
  if (!current || atLeast(value, current.value) && (fence >= current.fence || !atLeast(current.value, value))) reads.set(value.id, { value, fence })
}

export function taskEntity<T extends Local>(client: QueryClient, raw: T): T {
  const latest = writeStore(client).local.get(raw.id)
  const fence = taskReadFence(raw)
  const useLatest = latest && atLeast(latest.value, raw) && (latest.fence >= fence || !atLeast(raw, latest.value))
  const source = useLatest ? latest.value as T : raw
  const readAt = useLatest ? latest.fence : fence
  return patches(client).overlay(raw.id, source, readAt)
}

// Local panels and loader lists keep their reads. Subscribe only to changes from the write owner.
export function useTaskWriteRevision() {
  const client = useQueryClient()
  const store = writeStore(client)
  useSyncExternalStore(store.subscribe, () => store.revision)
  return client
}

export function taskCommentsQuery(key: string, version: number) {
  return queryOptions({ queryKey: [...commentKey(key), version], queryFn: ({ signal }) => commentPage(key, signal), select: ({ page }) => page, placeholderData: keepPreviousData, retry: false })
}

export function pendingTaskComments(client: QueryClient, key: string) {
  return Object.entries(patches(client).overlay<Record<string, string>>(`comments:${key}`, {}, -Infinity))
}

export function taskWrite<K extends keyof TaskWrites>(client: QueryClient, kind: K) {
  const store = writeStore(client)
  const ledger = store.ledger
  const describe = (change: Write<K>) => {
    const entity = 'entity' in change ? change.entity : undefined
    const ticket = change.kind === 'comment' ? change.ticket : change.kind === 'ticket' && 'entity' in change ? change.entity : undefined
    const project = ticket?.project.key ?? ('project' in change ? change.project : entity && ('project' in entity ? entity.project.key : entity.key))
    const projectKey = change.kind === 'project' && 'project' in change ? change.fields.key : undefined
    const path = entity ? detailPath(entity) : change.kind === 'comment' ? commentsPath(change.ticket.key)
      : change.kind === 'project' ? '/projects' : `${projectPath(project!)}/${change.kind}s`
    return { entity, ticket, project, projectKey, path }
  }
  const match = (ticket: Ticket | undefined, project: string | undefined) => ({ queryKey: root, predicate: (query: { queryKey: readonly unknown[] }) => {
    const [, kind, key] = query.queryKey
    if (kind === 'ticket') return key === ticket?.key
    const scope = new URLSearchParams(String(key).split('?')[1]).get('project')
    return !scope || !project || scope === project
  } })
  const redraw = (filter: ReturnType<typeof match>) => client.setQueriesData<Cached>(filter, (data) => remap(data, (read) =>
    ({ ...read, shown: project(client, read.raw, read.fence) })))

  return mutationOptions({
    mutationKey: ['task-write', kind],
    networkMode: 'always',
    onMutate: async (change: Write<K>) => {
      const { entity, ticket, project } = describe(change)
      const filter = match(ticket, project)
      const canceled = change.kind === 'ticket' && entity ? client.cancelQueries(filter, { silent: true, revert: true }) : undefined
      const fields = { ...change.fields } as Record<string, unknown>
      if (change.kind === 'ticket' && 'entity' in change && 'arc_id' in fields) {
        fields.arc = fields.arc_id === null ? null : change.arcs?.find(({ id }) => id === fields.arc_id) ?? ticket?.arc
        delete fields.arc_id
      }
      const patch = entity ? ledger.begin(entity.id, Object.fromEntries(Object.entries(fields).map(([name, optimistic]) =>
        [name, { before: entity[name as keyof typeof entity], optimistic }])))
        : change.kind === 'comment' ? ledger.begin(`comments:${change.ticket.key}`, { [crypto.randomUUID()]: { before: undefined, optimistic: change.fields.body } }) : undefined
      if (entity && change.kind === 'ticket') redraw(filter)
      store.publish()
      await canceled
      return { patch, reconciled: false }
    },
    mutationFn: async (change: Write<K>) => {
      const { entity, path, project, projectKey } = describe(change)
      change.signal?.throwIfAborted()
      try {
        const timeout = AbortSignal.timeout(15_000)
        const signal = change.signal ? AbortSignal.any([change.signal, timeout]) : timeout
        const saved = await request<Saved<K>>(entity ? 'PATCH' : 'POST', path, (value) => check[kind](value) &&
          (!entity || sameResource(value, entity)) &&
          (change.kind === 'comment' || (change.kind === 'project' ? !!entity || value.key === projectKey : value.project.key === project)),
        { ...change.fields, ...(entity && ('version' in entity ? { version: entity.version } : { updated_at: entity.updated_at })) }, signal)
        signal.throwIfAborted()
        if (!saved) throw new Error('the tasks service sent a response this page cannot read.')
        return saved
      } catch (error) {
        if (error instanceof ApiError && isWriteRefusal(error.status)) throw error
        throw new UnknownWrite(error)
      }
    },
    onSettled: async (saved, error, change, context) => {
      if (!context || context.reconciled) return
      context.reconciled = true
      const { patch } = context
      const { entity, ticket, project, projectKey } = describe(change)
      let refreshed = false
      const uncertain = error instanceof UnknownWrite
      const refused = !!error && !uncertain
      const current = entity && error instanceof ApiError && error.status === 409 && check[kind](error.current) &&
        sameResource(error.current as Entities[Kind], entity) ? error.current as Entities[Kind] : undefined
      if (patch && change.kind !== 'comment') {
        if (refused) ledger.reject(patch)
        else ledger.confirm(patch)
      }
      const filter = match(ticket ?? (change.kind === 'ticket' && saved ? saved as Ticket : undefined), project)
      const started = performance.now()
      if (current && change.kind !== 'ticket') installLocal(client, current as Local, started)
      if (entity && change.kind === 'ticket') {
        await client.cancelQueries(filter, { silent: true, revert: true })
        if (current && 'number' in current) mapRows(client, (row) => row.id === current.id && atLeast(current, row) ? { ...row, ...current } : row)
        redraw(filter)
      }
      if (change.kind === 'comment' && refused && patch) ledger.reject(patch)
      store.publish()

      if (change.kind === 'comment') {
        const key = change.ticket.key
        // The POST allocates the id. The pending row and draft are separate from the server page.
        await client.cancelQueries({ queryKey: commentKey(key) })
        const read = await commentPage(key, AbortSignal.timeout(15_000)).catch(() => undefined)
        if (read) {
          client.setQueriesData<Awaited<ReturnType<typeof commentPage>>>({ queryKey: commentKey(key) }, (old) =>
            old && old.fence > read.fence ? old : read)
          refreshed = true
        } else if (saved) {
          const { comment } = saved as AddedComment
          client.setQueriesData<Awaited<ReturnType<typeof commentPage>>>({ queryKey: commentKey(key) }, (old) => {
            const page = old?.page
            return page && !page.items.some(({ id }) => id === comment.id)
              ? { fence: Math.max(started, old.fence), page: { ...page, total: page.total + 1, items: [...page.items, comment] } } : old
          })
        }
        if (patch) ledger.reject(patch)
        store.publish()
      } else if (change.kind !== 'ticket') {
        const base = entity ?? saved as Local | undefined
        const target = base ? detailPath(base) : projectKey ? projectPath(projectKey) : undefined
        if (saved) installLocal(client, saved as Local, -Infinity)
        if (target) {
          const fresh = await get<Local>(target, check[kind], AbortSignal.timeout(15_000)).catch(() => undefined)
          if (fresh && (base ? sameResource(fresh, base) : (fresh as Project).key === projectKey)) {
            installLocal(client, fresh, taskReadFence(fresh))
            if (patch) ledger.overlay(patch.entityKey, {}, Infinity, taskReadFence(fresh))
            refreshed = true
          }
        }
        store.publish()
      }

      if (change.kind !== 'doc') {
        await client.invalidateQueries({ ...filter, refetchType: 'all' }, { cancelRefetch: false })
        // Reissue reads canceled by route unmount, without interrupting another write's read.
        await client.refetchQueries({ ...filter, predicate: (query) => filter.predicate(query) &&
          query.state.fetchStatus === 'idle' && query.state.status !== 'error' &&
          oldest(query.state.data as Cached | undefined) < started }, { cancelRefetch: false })
        if (ticket && change.kind === 'ticket') refreshed = (client.getQueryData(ticketQuery(client, ticket.key).queryKey)?.fence ?? -Infinity) >= started
        if (patch && change.kind === 'ticket') {
          const fence = Math.min(...client.getQueryCache().findAll(filter).map((query) => oldest(query.state.data as Cached | undefined)))
          ledger.overlay(patch.entityKey, {}, Infinity, fence)
        }
      }
      if (uncertain && refreshed) error.refreshed()
      // Canceling the write does not cancel the independent authoritative read.
      if (!error && change.signal?.aborted) {
        const canceled = new UnknownWrite(change.signal.reason)
        if (refreshed) canceled.refreshed()
        throw canceled
      }
    },
  })
}

export function useTaskWrite<K extends keyof TaskWrites>(kind: K) {
  const revalidator = useRevalidator()
  return useMutation({ ...taskWrite(useQueryClient(), kind), onError: (error, change) => {
    if (error instanceof UnknownWrite && 'project' in change) void revalidator.revalidate()
  } })
}

export function usePendingTaskCreates(kind: Kind, project?: string) {
  return useMutationState({ filters: { mutationKey: ['task-write', kind], status: 'pending' }, select: ({ state, mutationId }) => {
    const change = state.variables as Write<Kind>
    if (!('project' in change) || (project && change.project !== project)) return null
    return { id: mutationId, title: 'name' in change.fields ? change.fields.name : 'title' in change.fields ? change.fields.title : '' }
  } }).filter((item) => item !== null)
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
    return raw === read.raw ? read : { raw, fence: read.fence, shown: project(client, raw, read.fence) }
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

// Delete, trash and purge all take the entity out of every list.
const gone = ({ op }: TaskChange) => op === 'delete' || op === 'trash' || op === 'purge'

type Batch = {
  client: QueryClient; dirty: (key: string) => boolean; signal?: AbortSignal
  // Tickets changed by this batch with their newest version; moved is the subset that changes an active list.
  changed: Map<string, number>; moved: Map<string, number>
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
async function changeArc({ client, signal, changed }: Batch, change: TaskChange) {
  const rows = ticketQueries(client).flatMap(rowsIn)
  const check = (moving: TicketSummary[]) => {
    for (const { id, version } of moving) changed.set(id, Math.max(changed.get(id) ?? 0, version))
  }
  if (gone(change)) {
    check(rows.filter(({ arc }) => arc?.id === change.entity_id))
    mapRows(client, (row) => row.arc?.id === change.entity_id ? { ...row, arc: null } : row)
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
        ? { ...raw, value: { ...raw.value, items: raw.value.items.map((item) => item.id === fresh.id ? summary : item) } } : raw)
    } else if (query.isActive()) batch.moved.set(fresh.id, fresh.version)
  }
}

// Each active list asks the server which changed tickets it holds within its loaded pages. A ticket in that range
// that the list has not loaded, or a loaded one that left it (another filter, past the last page), changes the list.
async function countMoves({ client, signal, changed, moved }: Batch) {
  if (!changed.size) return
  const ids = [...changed.keys()]
  for (const query of ticketQueries(client).filter((query) => isList(query) && query.isActive())) {
    const [route, search] = String(query.queryKey[2]).split('?')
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
  const batch: Batch = { client, dirty, signal, changed: new Map(), moved: new Map() }
  const latest = new Map(changes.map((change) => [`${change.entity_type}:${change.entity_id}`, change]))
  for (const change of latest.values()) await handlers[change.entity_type]?.(batch, change)
  await countMoves(batch)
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
  const reconcile = () => client.invalidateQueries({ queryKey: [...root, 'list'] })

  async function drain() {
    do {
      const page = await get<ChangePage>(`/changes${cursor === null ? '' : `?after=${cursor}`}`, isChangePage, abort.signal)
      if (page.reset_required) {
        // The changes since this tab's reads are gone: reread every active task query, then go on from the high water.
        pending.clear()
        await client.invalidateQueries({ queryKey: root })
      } else if (cursor !== null) {
        const moved = await applyTaskChanges(client, page.items, dirty, abort.signal)
        for (const change of page.items) if (change.entity_type === 'ticket' && gone(change)) pending.delete(change.entity_id)
        if (moved.size && atTop()) {
          pending.clear()
          await reconcile()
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
