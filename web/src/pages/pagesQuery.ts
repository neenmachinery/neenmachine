import { onlineManager, queryOptions, useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { isWriteRefusal, UnknownWrite } from '../api'
import { store, stored } from '../storage'
import { ArtifactRefusal } from './artifactCommands'
import { useArtifactsOnline } from './artifactsQuery'
import { listPages, publishPage, searchPages, revokePage, setPageState, type PageHit, type PageSource, type PageStateChange, type PublishedPage } from './pagesApi'

const pages = queryOptions({
  queryKey: ['pages'],
  queryFn: ({ signal }) => listPages(signal),
  staleTime: 15_000,
  gcTime: 10 * 60_000,
  retry: false,
  refetchOnWindowFocus: 'always',
  refetchOnReconnect: 'always',
})

// The text search for the q the local filter shows now (the trimmed search box), from 2 characters. A request runs
// once the URL has that q (the box, 250 ms later); a saved answer for this q shows at once. Another q's answer never
// shows, so a click can never open it. Its own key root: the list's cancel and refresh must not reach it.
// `waiting`: no answer for this q yet. `offline`: none, and no connection to get one.
export type TextSearch = { state: 'off' | 'waiting' | 'offline' | 'failed' | 'answer'; hits: PageHit[]; retry: () => Promise<unknown>; retrying: boolean }
export function useTextSearch(box: string, url: string): TextSearch {
  const q = box.trim()
  const online = useArtifactsOnline()
  const query = useQuery({
    queryKey: ['pages-search', q], queryFn: ({ signal }) => searchPages(q, signal), enabled: q.length >= 2 && q === url.trim(),
    staleTime: 15_000, gcTime: 10 * 60_000, retry: false,
  })
  // A new fetch after a failure clears the error: it stays `failed` (the retry busy) until an answer is in.
  const failed = query.isError || (query.isFetching && query.errorUpdatedAt > query.dataUpdatedAt)
  const state = q.length < 2 ? 'off' : query.data ? 'answer' : failed ? 'failed' : online ? 'waiting' : 'offline'
  return { state, hits: state === 'answer' ? query.data! : [], retry: query.refetch, retrying: query.isFetching }
}

export const pagesOffline = 'offline. reconnect to publish, replace, or revoke a page.'

export function usePages(enabled = true) {
  const query = useQuery({ ...pages, enabled })
  const online = useArtifactsOnline()
  return { query, online }
}

// Navigation state between the library and the reader: the reader returns to the library entry it came from
// (with its search), and the library focuses the row of the page that was open.
// `entry`: that library entry's Navigation API key, so the reader goes back to it instead of adding a new entry.
export type ReaderState = { library: string; entry?: string }
export type LibraryState = { focus: string }

// A series step replaces the reader's entry, and no entry but the current one can take new state: this tab keeps the
// part being read for the library entry, so back to it (the reader's or the browser's) focuses that part's row.
const steppedKey = 'nm:pages:stepped'
const currentEntry = () => 'navigation' in window ? navigation.currentEntry?.key : undefined
export const recordStep = (reader: ReaderState | null, to: string) => { if (reader?.entry) store(steppedKey, `${reader.entry} ${to}`, true) }
// The row to focus on this library entry: the part a series step reached, else the page that was opened from here.
export const libraryFocus = (state: LibraryState | null) => {
  const [entry, id] = stored(steppedKey, true)?.split(' ') ?? []
  return entry && entry === currentEntry() ? id : state?.focus
}

// Call on the library entry, just before opening the reader from it.
export const readerState = (library: string): ReaderState => {
  store(steppedKey, null, true)
  return { library, entry: currentEntry() }
}

type Write = { source: PageSource; replace?: PublishedPage } | { revoke: PublishedPage }

async function refresh(client: QueryClient) {
  if (!onlineManager.isOnline()) return
  await client.cancelQueries(pages)
  await client.invalidateQueries({ queryKey: pages.queryKey, refetchType: 'none' })
  await client.fetchQuery(pages).catch(() => {})
}

export function pageWrites(client: QueryClient) {
  return {
    networkMode: 'always' as const,
    retry: false,
    mutationFn: async (write: Write) => {
      if (!onlineManager.isOnline() || !navigator.onLine) throw new Error(pagesOffline)
      let saved: PublishedPage | null
      try {
        if ('revoke' in write) {
          await revokePage(write.revoke)
          saved = null
        } else {
          saved = await publishPage(write.source, write.replace)
          if (write.replace && (saved.id !== write.replace.id || saved.url !== write.replace.url)) throw new Error('stable link not confirmed.')
        }
      } catch (error) {
        if (error instanceof ArtifactRefusal && isWriteRefusal(error.status)) {
          if (error.status === 409) await refresh(client)
          throw error
        }
        // A read can show current content, but cannot attribute a change to this request.
        await refresh(client)
        throw new UnknownWrite(error)
      }
      await client.cancelQueries(pages)
      const id = 'revoke' in write ? write.revoke.id : saved!.id
      client.setQueryData(pages.queryKey, current => current && [
        ...(saved ? [saved] : []), ...current.filter(page => page.id !== id),
      ])
      void client.invalidateQueries({ queryKey: pages.queryKey })
      return saved
    },
  }
}

export const usePageWrite = () => useMutation(pageWrites(useQueryClient()))

const setPage = (client: QueryClient, id: string, update: (page: PublishedPage) => PublishedPage) =>
  client.setQueryData(pages.queryKey, current => current?.map(page => page.id === id ? update(page) : page))

// Every reading-state write (open, done, and any later field) shares one scope, so they reach the server one after
// another in the order they were made, and their replies land in that order.
const pageStateScope = 'page-state'
// Another state write for this page still waits or runs: its reply is newer, so this one must not overwrite the row.
const laterState = (client: QueryClient, id: string) => client.getMutationCache().findAll({
  status: 'pending', predicate: mutation => mutation.options.scope?.id === pageStateScope
    && (mutation.state.variables as { page: PublishedPage } | undefined)?.page.id === id,
}).length > 1

// Reading state, shown at once. It keeps the page's place in the library (updated_at does not change). A failed write
// puts the page back as it was, then reads the list again in case the server took it.
// Progress is the exception: the bridge holds its newest value until the server has it, so a progress write shows
// nothing early, rolls nothing back, and does not cancel a library read; the bridge sends a failed one again.
export function usePageState() {
  const client = useQueryClient()
  return useMutation({
    networkMode: 'always',
    retry: false,
    scope: { id: pageStateScope },
    mutationFn: ({ page, change }: { page: PublishedPage; change: PageStateChange }) => setPageState(page, change),
    onMutate: async ({ page, change }) => {
      if ('progress' in change) return
      await client.cancelQueries(pages)
      const before = client.getQueryData(pages.queryKey)?.find(row => row.id === page.id)
      const now = new Date().toISOString()
      setPage(client, page.id, row => ({ ...row, ...('opened' in change ? { last_opened_at: now } : { done_at: change.done ? now : null }) }))
      return before
    },
    onSuccess: saved => { if (!laterState(client, saved.id)) setPage(client, saved.id, () => saved) },
    onError: (_error, { page, change }, before) => {
      if ('progress' in change || laterState(client, page.id)) return
      if (before) setPage(client, page.id, () => before)
      void refresh(client)
    },
  })
}
