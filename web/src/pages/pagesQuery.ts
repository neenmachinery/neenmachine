import { MutationObserver, onlineManager, queryOptions, useMutation, useMutationState, useQuery, useQueryClient, type QueryClient, type QueryFunctionContext } from '@tanstack/react-query'
import { useMemo, useState, useSyncExternalStore } from 'react'
import { type LoaderFunctionArgs, replace } from 'react-router'
import { isWriteRefusal, UnknownWrite } from '../api'
import { store, stored } from '../storage'
import { ArtifactRefusal } from './artifactCommands'
import { useArtifactsOnline } from './artifactsQuery'
import { addNote, deleteNote, deleteVersion, listNotes, listPages, listVersions, pageLink, publishPage, resolveNote, restoreVersion, revokePage, searchPages, setPageState, type NoteAnchor, type PageHit, type PageNote, type PageSource, type PageStateChange, type PublishedPage } from './pagesApi'

// One pending or failed open attempt per page, scoped to the query client and independent of mutation-cache lifetime.
type UnsavedOpen = { readonly at: string; readonly status: 'pending' | 'failed' }
type UnsavedOpens = ReadonlyMap<string, UnsavedOpen>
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

function unsavedOpens(client: QueryClient) {
  let store = openStores.get(client)
  if (!store) { store = createOpenStore(); openStores.set(client, store) }
  return store
}

export function useUnsavedOpens(): UnsavedOpens {
  const { subscribe, snapshot } = unsavedOpens(useQueryClient())
  return useSyncExternalStore(subscribe, snapshot)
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

const pages = queryOptions({
  queryKey: ['pages'],
  queryFn: readPageLibrary,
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
// resets saved answers (see pageWrites). A tab return refreshes the active answer without clearing its shown hits.
// `waiting`: no answer for this q yet. `offline`: none, and no connection to get one. `long`: q is longer than the
// server takes, so no request is sent.
// `length`: q's length in characters.
export type TextSearch = { state: SearchState; length: number; hits: PageHit[]; matchesPublished: (id: string) => Promise<boolean>; retry: () => Promise<unknown>; retrying: boolean }
type SearchState = 'off' | 'long' | 'waiting' | 'offline' | 'failed' | 'answer'
const searchRoot = ['pages-search']
// Characters as the server counts them (code points, Python `len`), not UTF-16 units: an emoji is one.
const textLength = (q: string) => [...q].length
// Reset, not invalidated, since an invalidated answer still shows while it is read again: a shown search waits for its
// new answer, and a saved one is read again when it shows.
const resetSearches = (client: QueryClient) => void client.resetQueries({ queryKey: searchRoot })
const textSearch = (q: string) => queryOptions({
  queryKey: [...searchRoot, q], queryFn: ({ signal }) => searchPages(q, AbortSignal.any([signal, AbortSignal.timeout(5000)])),
  staleTime: 15_000, gcTime: 10 * 60_000, retry: false, refetchOnWindowFocus: 'always',
})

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
  const client = useQueryClient()
  const [retried, setRetried] = useState<string>()
  const enabled = length >= 2 && length <= maxTextQuery && q === url.trim()
  const options = textSearch(q)
  const query = useQuery({ ...options, enabled })
  // A publish resets the old answer. Use that same fresh request before deciding what Back should show.
  const matchesPublished = async (id: string) => length >= 2 && length <= maxTextQuery && onlineManager.isOnline()
    && client.fetchQuery({ ...options, networkMode: 'always' }).then(hits => hits.some(hit => hit.id === id), () => false)
  // A failure shows only for this q's own request: a saved one is `waiting` until the URL has this q and its request
  // runs. A new fetch after a failure clears the error; a retry from the alert keeps it (the retry busy) until an
  // answer is in, any other fetch is `waiting`.
  const failed = enabled && (query.isError || (query.isFetching && retried === q))
  const state = searchState(length, !!query.data, failed, online)
  const retry = () => { setRetried(q); return query.refetch().finally(() => setRetried(undefined)) }
  return { state, length, hits: state === 'answer' ? query.data! : [], matchesPublished, retry, retrying: query.isFetching }
}

// The /pages route loader; main.tsx runs it beside the page chunk. Old links opened a page in a side panel with `?id=`;
// the reader at /pages/:id is the only way to open one now. The old entry is replaced, so back from the reader does not
// land on it and redirect again. Otherwise it starts the library's first read: a list that is cached, or that a page
// already watches, keeps the library's own refetch rules.
export function loadLibrary({ request }: LoaderFunctionArgs, client: QueryClient) {
  const id = new URL(request.url).searchParams.get('id')
  if (id) return replace(pageLink(id))
  const library = client.getQueryCache().find({ queryKey: pages.queryKey, exact: true })
  if (!library || (library.state.data === undefined && library.getObserversCount() === 0)) void client.prefetchQuery(pages)
  return null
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
  // A revoked page's notes went with it.
  if ('revoke' in write) client.removeQueries({ queryKey: notesKey(id) })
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
        // Also after a failure: the write may have reached the server.
        if (!('deleteVersion' in write)) resetSearches(client)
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

// Done state is optimistic and rolls back on failure. Open timestamps in the library are confirmed server values;
// a pending or failed open stays on Continue via its separate marker. The bridge owns retrying failed progress writes.
export function usePageState() {
  const client = useQueryClient()
  const mutation = useMutation({
    networkMode: 'always',
    retry: false,
    scope: { id: pageStateScope },
    mutationFn: ({ page, change }: { page: PublishedPage; change: PageStateChange }) => setPageState(page, change),
    onMutate: async ({ page, change }) => {
      if ('progress' in change) return
      const at = new Date().toISOString()
      if ('opened' in change) {
        const attempt = unsavedOpens(client).start(page.id, at)
        await client.cancelQueries(pages)
        return { attempt }
      }
      await client.cancelQueries(pages)
      const before = client.getQueryData(pages.queryKey)?.find(row => row.id === page.id)
      setPage(client, page.id, row => ({ ...row, done_at: change.done ? at : null }))
      return { before }
    },
    onSuccess: (saved, { change }, optimistic) => {
      if (!laterState(client, saved.id)) setPage(client, saved.id, () => saved)
      else if ('opened' in change) setPage(client, saved.id, row => ({ ...row, last_opened_at: saved.last_opened_at }))
      if ('opened' in change && optimistic?.attempt) unsavedOpens(client).saved(saved.id, optimistic.attempt)
    },
    onError: (_error, { page, change }, optimistic) => {
      if ('opened' in change) {
        if (optimistic?.attempt) unsavedOpens(client).fail(page.id, optimistic.attempt)
        return
      }
      if ('progress' in change || laterState(client, page.id)) return
      const before = optimistic?.before
      if (before) setPage(client, page.id, row => ({ ...row, done_at: before.done_at }))
      void refresh(client)
    },
  })
  const recordOpen = (page: PublishedPage, step = false) => {
    // A series step or an unsaved attempt is never covered by an earlier saved open.
    if (!step && !unsavedOpens(client).snapshot().has(page.id) && page.last_opened_at
      && Date.now() - Date.parse(page.last_opened_at) < 60_000) return
    return mutation.mutateAsync({ page, change: { opened: true } })
  }
  return { ...mutation, recordOpen }
}

// Reader notes: one page's notes, newest first. A note being added shows at once (`pending`, with a negative id) until
// the server has it.
export type ShownNote = PageNote & { pending?: true }
export type NoteFilter = 'open' | 'all'

// The notes the list shows, in their order: all of them under `all`; under `open`, the open ones and those resolved in
// this panel (`kept`), which stay in their place until the notes close or the filter changes. A row that left at once
// would put the next note's resolve under a still pointer, and the second press of a slow double press would resolve it too.
export const shownNotes = (notes: ShownNote[], filter: NoteFilter, kept: ReadonlySet<number>) =>
  filter === 'all' ? notes : notes.filter(note => note.status === 'open' || kept.has(note.id))
const notesKey = (page: string) => ['page-notes', page]
export const usePageNotes = (page: string) => useQuery({
  queryKey: notesKey(page), queryFn: ({ signal }): Promise<ShownNote[]> => listNotes(page, signal), staleTime: 15_000, gcTime: 10 * 60_000,
  retry: false, refetchOnWindowFocus: 'always', refetchOnReconnect: 'always',
})

export const notesOffline = 'offline. reconnect to add, resolve, or delete notes.'

// The unsent note per page, for this tab: it stays when the notes close, the reader is left, or a save fails (the
// failed text comes back, with the reason in `error`).
type NoteDraft = { text: string; error: string }
const noDraft: NoteDraft = { text: '', error: '' }
const drafts = new Map<string, NoteDraft>()
const draftListeners = new Set<() => void>()
export const noteDraft = (page: string) => drafts.get(page) ?? noDraft
export function setNoteDraft(page: string, draft: NoteDraft) {
  if (draft.text || draft.error) drafts.set(page, draft)
  else drafts.delete(page)
  for (const listener of draftListeners) listener()
}
const onDrafts = (listener: () => void) => { draftListeners.add(listener); return () => { draftListeners.delete(listener) } }
export const useNoteDraft = (page: string) => useSyncExternalStore(onDrafts, () => noteDraft(page))

// `version`: the page's current version, shown on the note until the server's copy replaces it.
export type NoteWrite = { add: { body: string; anchor: NoteAnchor; version: number } } | { resolve: PageNote; resolved: boolean } | { remove: PageNote }
type Undo = { temp: number } | { before: PageNote } | undefined

const sentence = (text: string) => /[.!?]$/.test(text) ? text : `${text}.`
let lastTemp = 0
const newestFirst = (a: PageNote, b: PageNote) => b.id - a.id

// What went wrong, in the panel's words. A refusal means the server did not take it; anything else may have reached it.
function noteFailure(write: NoteWrite, error: unknown) {
  if (!(error instanceof ArtifactRefusal)) return error instanceof Error && error.message === notesOffline ? notesOffline
    : 'the connection failed. the list is read again: check it before you try again.'
  if (error.status === 404) return 'add' in write ? 'this page is no longer published.' : 'this note was deleted meanwhile.'
  // The gateway's answer when the service is down or did not answer in time.
  if (error.status >= 500) return 'the server did not answer. try again.'
  return sentence(error.message)
}

// The notes of one page. An add and a resolve or reopen show at once and are put back as they were when the server
// refuses or cannot be reached; a delete waits for the server, so a failed one keeps its row with the reason. A failed
// add puts its text back into the draft, also when the notes are closed by then.
export function noteWrites(client: QueryClient, page: string) {
  const key = notesKey(page)
  const update = (change: (notes: ShownNote[]) => ShownNote[]) => client.setQueryData<ShownNote[]>(key, notes => notes && change(notes))
  const put = (note: PageNote) => update(notes => [...notes.filter(row => row.id !== note.id), note].sort(newestFirst))
  const drop = (id: number) => update(notes => notes.filter(note => note.id !== id))
  return {
    mutationKey: key,
    networkMode: 'always' as const,
    retry: false,
    mutationFn: async (write: NoteWrite): Promise<PageNote | null> => {
      if (!onlineManager.isOnline() || !navigator.onLine) throw new Error(notesOffline)
      if ('add' in write) return addNote(page, write.add.body, write.add.anchor)
      if ('resolve' in write) return resolveNote(write.resolve, write.resolved)
      try {
        await deleteNote(write.remove)
      } catch (error) {
        // Deleted meanwhile: gone all the same.
        if (!(error instanceof ArtifactRefusal && error.status === 404)) throw error
      }
      return null
    },
    onMutate: async (write: NoteWrite): Promise<Undo> => {
      if ('remove' in write) return
      await client.cancelQueries({ queryKey: key })
      if ('add' in write) {
        const { body, anchor, version } = write.add
        const temp = --lastTemp
        setNoteDraft(page, noDraft)
        update(notes => [{
          id: temp, page_id: page, version, section: anchor.section, media: anchor.media?.id ?? null, at: anchor.media?.t ?? null, body,
          author: null, created_at: new Date().toISOString(), status: 'open', resolved_at: null, resolved_by: null, resolved_version: null, pending: true,
        }, ...notes])
        return { temp }
      }
      const { resolve: before, resolved } = write
      update(notes => notes.map(note => note.id !== before.id ? note : resolved
        ? { ...note, status: 'resolved', resolved_at: note.resolved_at ?? new Date().toISOString() }
        : { ...note, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null }))
      return { before }
    },
    onSuccess: (saved: PageNote | null, write: NoteWrite, undo: Undo) => {
      if ('remove' in write) return drop(write.remove.id)
      if (undo && 'temp' in undo) drop(undo.temp)
      if (saved) put(saved)
    },
    onError: (error: Error, write: NoteWrite, undo: Undo) => {
      if ('add' in write) {
        if (undo && 'temp' in undo) drop(undo.temp)
        // Text typed meanwhile stays, after the note that failed.
        const typed = noteDraft(page).text
        setNoteDraft(page, { text: typed ? `${write.add.body}\n\n${typed}` : write.add.body, error: `not saved: ${noteFailure(write, error)}` })
      } else if (undo && 'before' in undo) {
        // A note deleted meanwhile leaves the list; any other failure puts it back as it was.
        if (error instanceof ArtifactRefusal && error.status === 404) drop(undo.before.id)
        else put(undo.before)
      }
    },
    onSettled: () => {
      // The last write of this page's notes reads the list again; an earlier one would overwrite the later ones' rows.
      if (client.isMutating({ mutationKey: key }) <= 1) void client.invalidateQueries({ queryKey: key })
    },
  }
}

// The note a resolve, reopen, or delete writes.
const target = (write?: NoteWrite) => !write || 'add' in write ? undefined : 'resolve' in write ? write.resolve : write.remove

// Writes a page's notes. A resolve, reopen, or delete of a note whose write is still on its way does nothing: a second
// press of a button that stays in place (resolve, then reopen) or comes back (a failed delete) is not a second write.
export function noteWriter(client: QueryClient, page: string) {
  const options = noteWrites(client, page)
  return (write: NoteWrite) => {
    const id = target(write)?.id
    if (id !== undefined && client.getMutationCache().findAll({ mutationKey: options.mutationKey, status: 'pending' })
      .some(mutation => target(mutation.state.variables as NoteWrite | undefined)?.id === id)) return
    // Reset once settled, so the mutation is no longer observed and leaves the cache after its gcTime.
    const observer = new MutationObserver(client, options)
    observer.mutate(write).catch(() => {}).finally(() => observer.reset())
  }
}

// One write hook for a page's notes, and each note's newest resolve, reopen, or delete: whether it is on its way, and
// why it failed. Kept in the mutation cache, so a row that unmounts (a layout switch) and comes back still shows the
// reason.
export function useNoteWrites(page: string) {
  const client = useQueryClient()
  const mutate = useMemo(() => noteWriter(client, page), [client, page])
  const states = useMutationState({ filters: { mutationKey: notesKey(page) }, select: mutation => mutation.state })
  const state = (id: number) => {
    const latest = states.filter(state => target(state.variables as NoteWrite | undefined)?.id === id).at(-1)
    return { pending: latest?.status === 'pending', failure: latest?.status === 'error' ? noteFailure(latest.variables as NoteWrite, latest.error) : undefined }
  }
  return { mutate, state }
}
