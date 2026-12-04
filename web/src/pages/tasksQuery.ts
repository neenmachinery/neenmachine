import { isWriteRefusal, UnknownWrite } from '../api'
import { type InfiniteData, infiniteQueryOptions, mutationOptions, queryOptions, type QueryClient, useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { FieldPatches } from '../fieldPatches'
import { ApiError, failure, get, isTicket, isTicketPage, request, type Status, type Ticket, type TicketPage, type TicketSummary, ticketPath } from './tasksApi'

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
