import { onlineManager, queryOptions, useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { isWriteRefusal, UnknownWrite } from '../api'
import { store, stored } from '../storage'
import { ArtifactRefusal } from './artifactCommands'
import { useArtifactsOnline } from './artifactsQuery'
import { deleteVersion, listPages, listVersions, publishPage, restoreVersion, revokePage, searchPages, setPageState, type PageHit, type PageSource, type PageStateChange, type PublishedPage } from './pagesApi'

const pages = queryOptions({
  queryKey: ['pages'],
  queryFn: ({ signal }) => listPages(signal),
  staleTime: 15_000,
  gcTime: 10 * 60_000,
  retry: false,
  refetchOnWindowFocus: 'always',
  refetchOnReconnect: 'always',
})

// The longest text search the server takes: `max_length` of `q` on GET /artifacts/api/pages (list_pages in the
// artifacts service app.py). Change both together.
export const maxTextQuery = 200

// The text search for the q the local filter shows now (the trimmed search box), from 2 characters. A request runs
// once the URL has that q (the box, 250 ms later); a saved answer for this q shows at once. Another q's answer never
// shows, so a click can never open it. Its own key root: the list's cancel and refresh must not reach it. A page write
// resets every saved answer (see pageWrites): its hits and snippets may no longer be in the page.
// `waiting`: no answer for this q yet. `offline`: none, and no connection to get one. `long`: q is longer than the
// server takes, so no request is sent.
// `length`: q's length in characters.
export type TextSearch = { state: SearchState; length: number; hits: PageHit[]; retry: () => Promise<unknown>; retrying: boolean }
type SearchState = 'off' | 'long' | 'waiting' | 'offline' | 'failed' | 'answer'
const searchRoot = ['pages-search']
// Characters as the server counts them (code points, Python `len`), not UTF-16 units: an emoji is one.
const textLength = (q: string) => [...q].length

function searchState(length: number, answered: boolean, failed: boolean, online: boolean): SearchState {
  if (length < 2) return 'off'
  if (length > maxTextQuery) return 'long'
  if (answered) return 'answer'
  if (failed) return 'failed'
  return online ? 'waiting' : 'offline'
}

export function useTextSearch(box: string, url: string): TextSearch {
  const q = box.trim()
  const length = textLength(q)
  const online = useArtifactsOnline()
  const [retried, setRetried] = useState<string>()
  const enabled = length >= 2 && length <= maxTextQuery && q === url.trim()
  const query = useQuery({
    queryKey: [...searchRoot, q], queryFn: ({ signal }) => searchPages(q, signal), enabled, staleTime: 15_000, gcTime: 10 * 60_000, retry: false,
  })
  // A failure shows only for this q's own request: a saved one is `waiting` until the URL has this q and its request
  // runs. A new fetch after a failure clears the error; a retry from the alert keeps it (the retry busy) until an
  // answer is in, any other fetch is `waiting`.
  const failed = enabled && (query.isError || (query.isFetching && retried === q))
  const state = searchState(length, !!query.data, failed, online)
  const retry = () => { setRetried(q); return query.refetch().finally(() => setRetried(undefined)) }
  return { state, length, hits: state === 'answer' ? query.data! : [], retry, retrying: query.isFetching }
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

// One page's version history, read each time it is shown: never kept, so it cannot show a stale list.
const versionsKey = (id: string) => ['page-versions', id]
export const useVersions = (id: string, enabled: boolean) => useQuery({
  queryKey: versionsKey(id), queryFn: ({ signal }) => listVersions(id, signal), enabled, staleTime: 0, gcTime: 0, retry: false,
})

// A restore is a write like a replace: the restored page goes to the top of the library with the server's new facts.
// Deleting a version changes only the history.
type Write = { source: PageSource; replace?: PublishedPage } | { revoke: PublishedPage } |
  { restore: PublishedPage; version: number; ifCurrent: number } | { deleteVersion: { id: string; version: number } }

async function refresh(client: QueryClient) {
  if (!onlineManager.isOnline()) return
  await client.cancelQueries(pages)
  await client.invalidateQueries({ queryKey: pages.queryKey, refetchType: 'none' })
  await client.fetchQuery(pages).catch(() => {})
}

// The page whose history a write changes (restore, undo, delete): one such write per page at a time in this tab.
const historyPage = (write: Write) => 'restore' in write ? write.restore.id : 'deleteVersion' in write ? write.deleteVersion.id : undefined
const changingHistory = new Set<string>()
// A history write for this page is on its way: do not send another (a double press, a second Enter). A hook checks
// before it calls mutate: a second mutate on one hook would drop the first one's callbacks (its notice and undo).
export const historyBusy = (id: string) => changingHistory.has(id)
// The history writes this tab made. The same one sent again (from a view not yet refreshed) is refused (a restore as
// `the page changed`, a delete as 404), but nothing changed that this tab did not do.
const doneHere = new Set<string>()
const doneKey = (write: Write) => 'restore' in write ? `restore ${write.restore.id} ${write.ifCurrent} ${write.version}`
  : 'deleteVersion' in write ? `delete ${write.deleteVersion.id} ${write.deleteVersion.version}` : undefined

// One small function per write kind: send it, and return the page the library shows for it now (null: none).
const revoke = async (page: PublishedPage) => { await revokePage(page); return null }
const removeVersion = async ({ id, version }: { id: string; version: number }) => { await deleteVersion(id, version); return null }
async function publish({ source, replace }: { source: PageSource; replace?: PublishedPage }) {
  const saved = await publishPage(source, replace)
  if (replace && (saved.id !== replace.id || saved.url !== replace.url)) throw new Error('stable link not confirmed.')
  return saved
}
const send = (write: Write): Promise<PublishedPage | null> => 'revoke' in write ? revoke(write.revoke)
  : 'deleteVersion' in write ? removeVersion(write.deleteVersion)
  : 'restore' in write ? restoreVersion(write.restore, write.version, write.ifCurrent) : publish(write)

async function failed(client: QueryClient, write: Write, error: unknown): Promise<never> {
  if (error instanceof ArtifactRefusal && isWriteRefusal(error.status)) {
    if (error.status === 409 && !('deleteVersion' in write)) await refresh(client)
    const repeat = 'restore' in write ? error.message === 'the page changed' : error.status === 404
    const key = doneKey(write)
    if (repeat && key && doneHere.has(key)) throw new AlreadyDone()
    throw error
  }
  // A read can show current content, but cannot attribute a change to this request.
  if (!('deleteVersion' in write)) await refresh(client)
  throw new UnknownWrite(error)
}

// The library shows the saved page at the top, or drops the revoked one, then reads the list again.
async function showInLibrary(client: QueryClient, write: Write, saved: PublishedPage | null) {
  await client.cancelQueries(pages)
  const id = 'revoke' in write ? write.revoke.id : saved!.id
  client.setQueryData(pages.queryKey, current => current && [
    ...(saved ? [saved] : []), ...current.filter(page => page.id !== id),
  ])
  void client.invalidateQueries({ queryKey: pages.queryKey })
}

export function pageWrites(client: QueryClient) {
  return {
    networkMode: 'always' as const,
    retry: false,
    mutationFn: async (write: Write) => {
      const history = historyPage(write)
      if (history && changingHistory.has(history)) throw new Error('another change to this page is still being saved.')
      if (!onlineManager.isOnline() || !navigator.onLine) throw new Error(pagesOffline)
      if (history) changingHistory.add(history)
      let saved: PublishedPage | null
      try {
        saved = await send(write)
        const key = doneKey(write)
        if (key) doneHere.add(key)
      } catch (error) {
        // Awaited, so the finally keeps the history lock through failed's refresh.
        return await failed(client, write, error)
      } finally {
        // Every write but a version delete can change the current text: no saved search answer may show its old hits.
        // Reset, not invalidated, since an invalidated answer still shows while it is read again: a shown search waits
        // for its new answer, and a saved one is read again when it shows. Also after a failure: the write may have
        // reached the server.
        if (!('deleteVersion' in write)) void client.resetQueries({ queryKey: searchRoot })
        if (history) {
          changingHistory.delete(history)
          void client.invalidateQueries({ queryKey: versionsKey(history) })
        }
      }
      // Deleting a version changes only the history.
      if (!('deleteVersion' in write)) await showInLibrary(client, write, saved)
      return saved
    },
  }
}

// This tab already made this restore or delete: the same one arrived again after it. Nothing to say; the first one
// said it.
export class AlreadyDone extends Error {
  constructor() { super('already done.') }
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
