import { type QueryClient, type QueryFunctionContext, queryOptions } from '@tanstack/react-query'
import { type LoaderFunctionArgs, replace } from 'react-router'
import { listPages, pageLink } from './pagesApi'

// The library list read and the route loader that starts it. No page code: main.tsx loads this module beside the
// /pages chunk, so the read starts before the page arrives; the library and the palette read the same query.

// One pending or failed open attempt per page, scoped to the query client and independent of mutation-cache lifetime.
type UnsavedOpen = { readonly at: string; readonly status: 'pending' | 'failed' }
export type UnsavedOpens = ReadonlyMap<string, UnsavedOpen>
const openStores = new WeakMap<QueryClient, ReturnType<typeof createOpenStore>>()

function createOpenStore() {
  let markers: UnsavedOpens = new Map()
  const listeners = new Set<() => void>()
  const update = (next: UnsavedOpens) => {
    markers = next
    for (const notify of listeners) notify()
  }
  return {
    snapshot: () => markers,
    subscribe: (notify: () => void) => { listeners.add(notify); return () => { listeners.delete(notify) } },
    start: (id: string, at: string) => {
      const attempt: UnsavedOpen = { at, status: 'pending' }
      update(new Map(markers).set(id, attempt))
      return attempt
    },
    fail: (id: string, attempt: UnsavedOpen) => {
      if (markers.get(id) !== attempt) return
      update(new Map(markers).set(id, { at: attempt.at, status: 'failed' }))
    },
    saved: (id: string, attempt: UnsavedOpen) => {
      if (markers.get(id) !== attempt) return
      const next = new Map(markers)
      next.delete(id)
      update(next)
    },
    reconcile: (settled: UnsavedOpens) => {
      const next = new Map(markers)
      for (const [id, attempt] of settled) {
        if (attempt.status === 'failed' && markers.get(id) === attempt) next.delete(id)
      }
      if (next.size !== markers.size) update(next)
    },
  }
}

export function unsavedOpens(client: QueryClient) {
  let store = openStores.get(client)
  if (!store) { store = createOpenStore(); openStores.set(client, store) }
  return store
}

export async function readPageLibrary({ client, signal }: QueryFunctionContext) {
  const opens = unsavedOpens(client)
  // This response cannot reconcile a failure that settled after the request began.
  const settled = opens.snapshot()
  const library = await listPages(signal)
  signal.throwIfAborted()
  opens.reconcile(settled)
  return library
}

export const libraryQuery = queryOptions({
  queryKey: ['pages'],
  queryFn: readPageLibrary,
  staleTime: 15_000,
  gcTime: 10 * 60_000,
  retry: false,
  refetchOnWindowFocus: 'always',
  refetchOnReconnect: 'always',
})

// The /pages route loader; main.tsx runs it beside the page chunk. Old links opened a page in a side panel with `?id=`;
// the reader at /pages/:id is the only way to open one now. The old entry is replaced, so back from the reader does not
// land on it and redirect again. Otherwise it starts the library's first read: a list that is cached, or that a page
// already watches, keeps the library's own refetch rules. The route data says whether it started the read, so the
// page's first observer takes that read as its own and does not read again when it failed before the page mounted.
export type LibraryRead = { readonly started: boolean }
export function loadLibrary({ request }: LoaderFunctionArgs, client: QueryClient): Response | LibraryRead {
  const id = new URL(request.url).searchParams.get('id')
  if (id) return replace(pageLink(id))
  const library = client.getQueryCache().find({ queryKey: libraryQuery.queryKey, exact: true })
  const started = !library || (library.state.data === undefined && library.getObserversCount() === 0)
  if (started) void client.prefetchQuery(libraryQuery)
  return { started }
}
