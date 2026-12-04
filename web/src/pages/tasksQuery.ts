import { isWriteRefusal, UnknownWrite } from '../api'
import { mutationOptions, queryOptions, type QueryClient, useMutation, useQueries, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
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

function project<P extends Payload>(client: QueryClient, raw: P, fence: number): P {
  const ledger = patches(client)
  const apply = <T extends TicketSummary>(ticket: T) => ledger.overlay(ticket.id, ticket, fence)
  if (!raw.value) return raw
  if (raw.kind === 'ticket') return { ...raw, value: apply(raw.value) }
  return { ...raw, value: { ...raw.value, items: raw.value.items.map(apply) } }
}

// `cursor` is the previous page's next_cursor; the first page has none.
export function ticketListQuery(client: QueryClient, path: string, cursor: string | null = null) {
  return queryOptions({
    queryKey: [...root, 'list', path, cursor] as const,
    queryFn: async ({ signal }): Promise<Read<Extract<Payload, { kind: 'list' }>>> => {
      const fence = performance.now()
      const value = await get<TicketPage>(cursor ? `${path}&cursor=${cursor}` : path, isTicketPage, signal).catch((error) => {
        if (error instanceof ApiError && ['project_not_found', 'arc_not_found'].includes(error.code)) return null
        throw error
      })
      const raw = { kind: 'list', value } as const
      return { raw, fence, shown: project(client, raw, fence) }
    },
    select: (read) => read.shown.value,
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
  const client = useQueryClient()
  const [paging, setPaging] = useState({ path, cursors: [null] as (string | null)[] })
  if (paging.path !== path) setPaging({ path, cursors: [null] })
  const pages = useQueries({ queries: (paging.path === path ? paging.cursors : [null]).map((cursor) => ticketListQuery(client, path, cursor)) })
  const first = pages[0]
  const last = pages.at(-1)!
  const next = last.data?.next_cursor ?? null
  return {
    items: [...new Map(pages.flatMap(({ data }) => data?.items ?? []).map((ticket) => [ticket.id, ticket])).values()],
    hasMore: next !== null || (pages.length > 1 && last.isError), missing: first.data === null, loading: first.isPending,
    error: first.data === undefined ? first.error : null,
    more: last.isFetching ? 'loading' : last.isError ? failure(last.error) : 'idle',
    loadMore: () => last.isError ? void last.refetch() : next && setPaging({ path, cursors: [...paging.cursors, next] }),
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
      client.setQueriesData<Read>(match(change), (read) => read && ({ ...read, shown: project(client, read.raw, read.fence) }))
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
      client.setQueriesData<Read>(filter, (read) => {
        if (!read) return read
        const { fence } = read
        let { raw } = read
        if (current && raw.value) {
          if (raw.kind === 'ticket' && current.version >= raw.value.version) raw = { ...raw, value: current }
          else if (raw.kind === 'list') raw = { ...raw, value: { ...raw.value, items: raw.value.items.map((row) =>
            row.id === current.id && current.version >= row.version ? current : row) } }
        }
        return { raw, fence, shown: project(client, raw, fence) }
      })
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
        ((query.state.data as Read | undefined)?.fence ?? -Infinity) < started }, { cancelRefetch: false })
      const fence = Math.min(...queries.map((query) => (query.state.data as Read | undefined)?.fence ?? -Infinity))
      const authoritative = client.getQueryData(ticketQuery(client, change.ticket.key).queryKey)?.fence ?? -Infinity
      if (error instanceof UnknownWrite && authoritative >= started) error.refreshed()
      ledger.overlay(patch.entityKey, {}, Infinity, fence)
    },
  })
}

export function useTicketStatusChange() {
  return useMutation(ticketStatusChange(useQueryClient()))
}
