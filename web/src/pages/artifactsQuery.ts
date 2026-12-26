import { useEffect, useState, useSyncExternalStore } from 'react'
import { onlineManager, useQueries, notifyManager, replaceEqualDeep, mutationOptions, queryOptions, type QueryClient, MutationObserver, useIsMutating, useMutation, useQueryClient } from '@tanstack/react-query'
import { isWriteRefusal, readJson, UnknownWrite } from '../api'
import { FieldPatches } from '../fieldPatches'
import { notice } from '../notice'
import { api, type Artifact, type Crumb, type Folder, type Listing, type Restored, type TrashEntry, isArtifact, isRestored, isTrashEntry, list, pageSize, restoredUrl } from './artifactsApi'
import { ArtifactRefusal, failure, mutate, refusal } from './artifactCommands'

const root = ['artifacts'] as const
const listings = [...root, 'listing'] as const
type Move = { file: Artifact; folders: Set<string>; started: number; pending: Set<Promise<void>> }
export type FolderRenameDraft = { name: string; error?: string; attempt: number }
type Domain = {
  ledger: FieldPatches
  moves: Map<string, Move>
  renameDrafts: Map<string, FolderRenameDraft>
  renameNotices: Map<string, string>
  pendingRenameReopen: Crumb | null
  renameAttempt: number
}
const domains = new WeakMap<QueryClient, Domain>()
function domain(client: QueryClient): Domain {
  if (!domains.has(client)) domains.set(client, {
    ledger: new FieldPatches(), moves: new Map(), renameDrafts: new Map(),
    renameNotices: new Map(), pendingRenameReopen: null, renameAttempt: 0,
  })
  return domains.get(client)!
}

type Entity = { kind: 'folder'; id: string; name: string } | { kind: 'file'; file: Artifact }
type Change = {
  entity: Extract<Entity, { kind: 'folder' }>; name: string; signal?: AbortSignal; onAccepted?: () => void
} | {
  entity: Extract<Entity, { kind: 'file' }>; folder: string | null; path?: Crumb[]; signal?: AbortSignal
}
const entityId = (entity: Entity) => entity.kind === 'file' ? entity.file.id : entity.id

const keyOf = (kind: Entity['kind'], id: string) => `${kind}:${id}`
type ListingKey = readonly [...typeof listings, string, string, boolean, number, number | undefined]
type ListingPayload = { kind: 'listing'; value: Listing | null }
type Payload = ListingPayload | { kind: 'file'; value: Artifact | null }
type Read<P = Payload> = { raw: P; shown: P; fence: number }
type Page = [ListingKey, Read<ListingPayload>]

function projection(client: QueryClient) {
  const { ledger, moves } = domain(client)
  const crumb = <T extends Crumb>(value: T, fence: number) => ledger.overlay(keyOf('folder', value.id), value, fence)
  const folder = (value: Folder, fence: number) => {
    const row = crumb(value, fence)
    return row.folder_path ? { ...row, folder_path: row.folder_path.map((part) => crumb(part, fence)) } : row
  }
  const file = (value: Artifact, fence: number) => {
    const row = ledger.overlay(keyOf('file', value.id), value, fence)
    return row.folder_path ? { ...row, folder_path: row.folder_path.map((part) => crumb(part, fence)) } : row
  }
  return { crumb, folder, file, ledger, moves }
}

function matchesSearch(client: QueryClient, file: Artifact, q: string) {
  if (!q) return true
  if (q.includes('\0')) return false
  if ([...(file.name + q)].every((char) => char.charCodeAt(0) < 128)) return file.name.toLowerCase().includes(q.toLowerCase())
  // Only a server match proves inclusion when Python casefold can differ.
  return client.getQueriesData<Read<ListingPayload>>({ queryKey: listings, predicate: ({ queryKey }) => queryKey[3] === q })
    .some(([, read]) => read?.raw.value?.items.some((row) => row.id === file.id)) || undefined
}

function projectFamily(client: QueryClient, pages: Page[]): Page[] {
  const { crumb, folder: projectFolder, file, ledger, moves } = projection(client)
  const anchor = pages.reduce((a, b) => a[1].fence > b[1].fence ? a : b)[1]
  const [, , folder, q, everywhere] = pages[0][0]
  let total = anchor.raw.value?.total ?? 0
  const membership = new Map<string, Artifact | null>()
  if (!everywhere) for (const [id, move] of moves) {
    if (!move.folders.has(folder)) continue
    const after = ledger.overlay<Partial<Artifact>>(keyOf('file', id), {}, anchor.fence).folder_id
    // The anchor already includes this move, or an overlapping write makes
    // its before state uncertain. Use the server snapshot and refetch at settle.
    if (after === undefined || anchor.fence >= move.started) continue
    const before = (move.file.folder_id ?? '') === folder
    const inside = (after ?? '') === folder
    const matches = matchesSearch(client, move.file, q)
    if (!matches || before === inside) continue
    const inSnapshot = pages.some(([, read]) => read.raw.value?.items.some((row) => row.id === id))
    if ((!before && inSnapshot) || (before && !anchor.raw.value?.total)) continue
    total += inside ? 1 : -1
    membership.set(id, inside ? file(move.file, anchor.fence) : null)
  }
  // Limits give different page boundaries (e.g. the preview uses limit 1).
  // Share totals, but give each pagination stream its own stable-id owner.
  const seen = new Map<number, Set<string>>()
  return pages.sort(([a], [b]) => a[5] - b[5]).map(([key, read]) => {
    const { value } = read.raw
    if (!value) return [key, { ...read, shown: { ...read.raw } }]
    const [, , , , , offset, limit = pageSize] = key
    const ids = seen.get(limit) ?? new Set<string>()
    seen.set(limit, ids)
    const additions = offset === 0 ? [...membership.values()].filter((row): row is Artifact => !!row) : []
    const rows = value.items.filter(({ id }) => {
      if (membership.has(id)) return false
      const move = moves.get(id)
      // Once the family has an authoritative response, let its refetch place
      // moved ids instead of showing them from an older page snapshot.
      return everywhere || !move?.folders.has(folder) || read.fence >= move.started || anchor.fence < move.started
    })
    const items = [...additions, ...rows.map((row) => file(row, read.fence))].filter(({ id }) => {
      if (ids.has(id)) return false
      ids.add(id)
      return true
    })
    return [key, { ...read, shown: { kind: 'listing', value: { ...value, total, items,
      path: value.path.map((part) => crumb(part, read.fence)), folders: value.folders.map((part) => projectFolder(part, read.fence)) } } }]
  })
}

function reprojectFamily(client: QueryClient, key: ListingKey, incoming?: Read<ListingPayload>) {
  const pages = client.getQueriesData<Read<ListingPayload>>({ queryKey: key.slice(0, 5) })
    .flatMap(([sibling, read]): Page[] => read && (!incoming || sibling[5] !== key[5] || sibling[6] !== key[6])
      ? [[sibling as ListingKey, read]] : [])
  if (incoming) pages.push([key, incoming])
  if (!pages.length) return incoming
  let result = incoming
  notifyManager.batch(() => {
    for (const [page, read] of projectFamily(client, pages)) {
      if (incoming && page === key) { result = read; continue }
      const query = client.getQueryCache().find({ queryKey: page })!
      if (replaceEqualDeep(query.state.data, read) === query.state.data) continue
      const { dataUpdatedAt, isInvalidated } = query.state
      client.setQueryData(page, read, { updatedAt: dataUpdatedAt })
      if (isInvalidated) query.invalidate()
    }
  })
  return result
}

function pendingMoves(client: QueryClient, folder: string) {
  return [...domain(client).moves.values()].filter((move) => move.folders.has(folder)).flatMap((move) => [...move.pending])
}

async function waitForMoves(client: QueryClient, folder: string, signal: AbortSignal) {
  let pending = pendingMoves(client, folder)
  if (!pending.length) return
  // A pre-response GET could already include the write. Never use its count
  // as the basis for an optimistic membership delta.
  let abort!: () => void
  const canceled = new Promise<never>((_, reject) => { abort = () => reject(signal.reason) })
  signal.addEventListener('abort', abort, { once: true })
  try {
    while (pending.length) {
      signal.throwIfAborted()
      await Promise.race([Promise.all(pending), canceled])
      pending = pendingMoves(client, folder)
    }
  } finally { signal.removeEventListener('abort', abort) }
}

export function listingQuery(client: QueryClient, folder: string, q = '', everywhere = false, offset = 0, limit?: number) {
  const queryKey: ListingKey = [...listings, folder, q, everywhere, offset, limit]
  return queryOptions({
    queryKey,
    queryFn: async ({ signal }): Promise<Read<ListingPayload>> => {
      if (!everywhere && pendingMoves(client, folder).length) await waitForMoves(client, folder, signal)
      signal.throwIfAborted()
      const fence = performance.now()
      const raw = { kind: 'listing', value: await list(folder, q, everywhere, offset, limit, signal) } as const
      signal.throwIfAborted()
      return { fence, raw, shown: raw }
    },
    structuralSharing: (previous, next) => {
      const read = next as Read<ListingPayload> | null
      // Commit with siblings: concurrent fetches can finish before either
      // result is visible in the cache. Already projected data passes through.
      return replaceEqualDeep(previous, read?.raw && read.shown === read.raw ? reprojectFamily(client, queryKey, read) : next)
    },
    select: (read) => read.shown.value,
    retry: false,
  })
}

export function artifactQuery(client: QueryClient, id: string) {
  return queryOptions({
    queryKey: [...root, 'file', id] as const,
    queryFn: async ({ signal }): Promise<Read<Extract<Payload, { kind: 'file' }>>> => {
      const fence = performance.now()
      const response = await fetch(`${api}/files/${encodeURIComponent(id)}`, { signal, cache: 'no-store' })
      const value = response.status === 404 ? null : await readJson<Artifact>(response, (body) => isArtifact(body) && body.id === id)
      const raw = { kind: 'file', value } as const
      return { fence, raw, shown: { ...raw, value: value && projection(client).file(value, fence) } }
    },
    select: (read) => read.shown.value,
    staleTime: 15_000,
    refetchOnWindowFocus: 'always',
    retry: false,
  })
}

export const refreshArtifacts = (client: QueryClient) => client.invalidateQueries({ queryKey: root })
// A file found missing refreshes the lists that still show it, not its own known-missing detail.
export const refreshListings = (client: QueryClient) => client.invalidateQueries({ queryKey: listings })

function affects(change: Change, move: Move | undefined, key: readonly unknown[], raw?: Payload): boolean {
  const { entity } = change
  if (entity.kind === 'file') {
    if (key[1] === 'file') return key[2] === entity.file.id
    return (typeof key[2] === 'string' && !!move?.folders.has(key[2])) || key[4] === true ||
      (raw?.kind === 'listing' && !!raw.value?.items.some((file) => file.id === entity.file.id))
  }
  const contains = (rows?: Crumb[]) => rows?.some(({ id }) => id === entity.id)
  if (key[1] === 'file') return raw?.kind === 'file' && !!contains(raw.value?.folder_path)
  // A listing still loading can show the folder, so its read restarts after the change.
  return !raw || (raw.kind === 'listing' && (contains(raw.value?.path) || contains(raw.value?.folders) ||
    !!raw.value?.folders.some((item) => contains(item.folder_path)) ||
    !!raw.value?.items.some((file) => contains(file.folder_path))))
}

export function artifactChange(client: QueryClient) {
  const { ledger, moves } = domain(client)
  // Only listing and file reads hold a Read; limits and trash share the root but not the shape.
  const match = (change: Change) => ({ queryKey: root, predicate: (query: { queryKey: readonly unknown[]; state: { data: unknown } }) =>
    (query.queryKey[1] === 'listing' || query.queryKey[1] === 'file') &&
    affects(change, moves.get(entityId(change.entity)), query.queryKey, (query.state.data as Read | undefined)?.raw) })

  const reproject = (change: Change) => {
    const families = new Set<string>()
    for (const [key, read] of client.getQueriesData<Read>(match(change))) {
      if (key[1] === 'listing') {
        const family = JSON.stringify(key.slice(0, 5))
        if (families.has(family)) continue
        families.add(family)
        reprojectFamily(client, key as ListingKey)
      } else if (read?.raw.kind === 'file' && read.raw.value) {
        client.setQueryData(key, { ...read, shown: { ...read.raw, value: projection(client).file(read.raw.value, read.fence) } })
      }
    }
  }

  return mutationOptions({
    networkMode: 'always',
    onMutate: async (change: Change) => {
      let release: (() => void) | undefined
      if ('folder' in change) {
        const { file } = change.entity
        const move = moves.get(file.id) ?? { file, folders: new Set<string>(), started: performance.now(), pending: new Set<Promise<void>>() }
        let resolve!: () => void
        const promise = new Promise<void>((done) => { resolve = done })
        move.pending.add(promise)
        release = () => { move.pending.delete(promise); resolve() }
        move.folders.add(file.folder_id ?? '')
        move.folders.add(change.folder ?? '')
        moves.set(file.id, move)
      }
      const canceled = client.cancelQueries(match(change), { silent: true, revert: true })
      const patch = 'folder' in change ? ledger.begin(keyOf('file', change.entity.file.id), {
        folder_id: { before: change.entity.file.folder_id, optimistic: change.folder },
        folder_path: { before: change.entity.file.folder_path, optimistic: change.path },
      }) : ledger.begin(keyOf('folder', change.entity.id), { name: { before: change.entity.name, optimistic: change.name } })
      reproject(change)
      if ('folder' in change) void client.invalidateQueries({ ...match(change), refetchType: 'none' })
      else change.onAccepted?.()
      await canceled
      return { patch, release }
    },
    mutationFn: async (change) => {
      const { entity } = change
      change.signal?.throwIfAborted()
      if (globalThis.navigator?.onLine === false) throw new Error('offline. changes are unavailable.')
      const timeout = AbortSignal.timeout(15_000)
      const signal = change.signal ? AbortSignal.any([change.signal, timeout]) : timeout
      const id = entityId(entity)
      const path = `/${entity.kind === 'file' ? 'files' : 'folders'}/${encodeURIComponent(id)}`
      try {
        const value = await mutate('PATCH', path, 'folder' in change ? { folder_id: change.folder } : { name: change.name }, { signal })
        if (value?.id !== id || (entity.kind === 'file' ? !isArtifact(value) || value.folder_id !== ('folder' in change && change.folder) : typeof (value as Folder).name !== 'string')) {
          throw new Error('the artifacts service sent a response this page cannot read.')
        }
        return value as Artifact | Folder
      } catch (error) {
        if (error instanceof ArtifactRefusal && isWriteRefusal(error.status)) throw error
        throw new UnknownWrite(error)
      }
    },
    onSettled: async (_data, error, change, context) => {
      if (!context) return
      const { patch } = context
      if (!error || error instanceof UnknownWrite) ledger.confirm(patch)
      else ledger.reject(patch)
      context.release?.()
      reproject(change)
      const affected = match(change)
      const filter = { ...affected, predicate: (query: Parameters<typeof affected.predicate>[0]) =>
        affected.predicate(query) && (query.queryKey[1] !== 'listing' || query.queryKey[4] === true ||
          !pendingMoves(client, String(query.queryKey[2])).length) }
      void client.invalidateQueries({ ...affected, refetchType: 'none' })
      // A drag can move a row without ever opening its detail.
      const detail = 'folder' in change ? artifactQuery(client, change.entity.file.id) : undefined
      const queries = client.getQueryCache().findAll(filter)
      await client.cancelQueries(filter, { silent: true, revert: true })
      const started = performance.now()
      await Promise.all([client.invalidateQueries({ ...filter, refetchType: 'all' }),
        detail && !queries.some((query) => query.queryKey[1] === 'file') ? client.fetchQuery(detail).catch(() => {}) : undefined])
      // A route can unsubscribe from an already-running reconciliation. Reissue
      // canceled reads independently of it; failed reads wait for focus/retry.
      await client.refetchQueries({ ...filter, predicate: (query) => filter.predicate(query) &&
        query.state.fetchStatus === 'idle' && query.state.status !== 'error' &&
        ((query.state.data as Read | undefined)?.fence ?? -Infinity) < started }, { cancelRefetch: false })
      const fence = Math.min(...client.getQueryCache().findAll(affected).map((query) => (query.state.data as Read | undefined)?.fence ?? -Infinity))
      const authoritative = detail ? client.getQueryData(detail.queryKey)?.fence ?? -Infinity : fence
      if (error instanceof UnknownWrite && authoritative >= started) error.refreshed()
      if ('folder' in change) {
        // The last write to a shared folder also refreshes any pages an older
        // reconciliation had to skip while this write was pending.
        for (const [id, move] of moves) {
          if (move.pending.size) continue
          const keys = match({ entity: { kind: 'file', file: move.file }, folder: null })
          const through = Math.min(...client.getQueriesData<Read>(keys).map(([, read]) => read?.fence ?? -Infinity))
          const entityKey = keyOf('file', id)
          ledger.overlay(entityKey, {}, Infinity, through)
          if (!('folder_id' in ledger.overlay(entityKey, {}, -Infinity))) moves.delete(id)
        }
      } else ledger.overlay(patch.entityKey, {}, Infinity, fence)
    },
  })
}

export function useArtifactChange() {
  return useMutation(artifactChange(useQueryClient()))
}

function isFolderRenameVariables(variables: unknown, folderId?: string): boolean {
  if (!variables || typeof variables !== 'object' || !('name' in variables) || !('entity' in variables)) return false
  const { entity } = variables as Extract<Change, { name: string }>
  return entity.kind === 'folder' && (folderId === undefined || entity.id === folderId)
}

export function isFolderRenaming(client: QueryClient, folderId: string): boolean {
  return client.isMutating({ predicate: (mutation) => isFolderRenameVariables(mutation.state.variables, folderId) }) > 0
}

export function useIsFolderRenaming(folderId: string): boolean {
  return useIsMutating({ predicate: (mutation) => isFolderRenameVariables(mutation.state.variables, folderId) }) > 0
}

export function currentFolder(client: QueryClient, fallback: Crumb): Crumb {
  for (const [, read] of client.getQueriesData<Read<ListingPayload>>({ queryKey: listings })) {
    const value = read?.shown.value
    if (!value) continue
    const hit = value.path.find(({ id }) => id === fallback.id) ?? value.folders.find(({ id }) => id === fallback.id)
    if (hit) return { id: hit.id, name: hit.name }
  }
  return fallback
}

export function getRenameDraft(client: QueryClient, folderId: string): FolderRenameDraft | undefined {
  return domain(client).renameDrafts.get(folderId)
}

export function setRenameDraft(client: QueryClient, folderId: string, name: string) {
  const state = domain(client)
  state.renameDrafts.set(folderId, { name, attempt: ++state.renameAttempt })
}

function dismissRenameNotice(state: Domain, folderId: string, expectedId?: string) {
  const id = state.renameNotices.get(folderId)
  if (!id || (expectedId !== undefined && id !== expectedId)) return
  notice.dismiss(id)
  state.renameNotices.delete(folderId)
}

export function clearRenameDraft(client: QueryClient, folderId: string) {
  const state = domain(client)
  state.renameDrafts.delete(folderId)
  dismissRenameNotice(state, folderId)
}

export function requestRenameReopen(client: QueryClient, folder: Crumb) {
  domain(client).pendingRenameReopen = folder
}

export function takePendingRenameReopen(client: QueryClient): Crumb | null {
  const state = domain(client)
  const pending = state.pendingRenameReopen
  state.pendingRenameReopen = null
  return pending
}

// Reuses the existing artifactChange mutation owner so perceived completion follows local optimistic acceptance,
// while keeping the draft keyed by folder until server acknowledgement and offering draft recovery on failure.
export function renameFolder(
  client: QueryClient,
  folder: Crumb,
  name: string,
  options: {
    mutateAsync?: (change: Change) => Promise<Artifact | Folder>
    onAccepted?: () => void
    onReopen?: (folder: Crumb) => void
  } = {},
): Promise<Folder | null> {
  if (globalThis.navigator?.onLine === false) return Promise.resolve(null)
  if (isFolderRenaming(client, folder.id)) return Promise.resolve(null)
  const state = domain(client)
  dismissRenameNotice(state, folder.id)
  if (name === folder.name) {
    state.renameDrafts.delete(folder.id)
    options.onAccepted?.()
    return Promise.resolve(null)
  }
  const attempt = ++state.renameAttempt
  state.renameDrafts.set(folder.id, { name, attempt })
  const change: Change = { entity: { kind: 'folder', ...folder }, name, onAccepted: options.onAccepted }
  const run = options.mutateAsync
    ? options.mutateAsync(change)
    : new MutationObserver(client, artifactChange(client)).mutate(change)
  return run.then((result) => {
    if (state.renameDrafts.get(folder.id)?.attempt === attempt) state.renameDrafts.delete(folder.id)
    return result as Folder
  }, (error) => {
    const reason = failure(error)
    const draft = state.renameDrafts.get(folder.id)
    if (!draft || draft.attempt === attempt) state.renameDrafts.set(folder.id, { name, error: reason, attempt })
    const latest = currentFolder(client, folder)
    const id = `artifact-rename:${folder.id}:${attempt}`
    state.renameNotices.set(folder.id, id)
    notice.error(`could not rename ${latest.name}. ${reason}`, {
      id,
      action: options.onReopen ? {
        label: 'retry',
        run: () => {
          // Leave the toast before opening the dialog so Sonner's blur/unmount restore cannot pull focus out of the dialog.
          const active = globalThis.document?.activeElement
          if (typeof HTMLElement !== 'undefined' && active instanceof HTMLElement && active.closest('[data-sonner-toaster]')) active.blur()
          dismissRenameNotice(state, folder.id, id)
          options.onReopen!(currentFolder(client, latest))
        },
      } : undefined,
    })
    throw error
  })
}

// Offset streams use the existing family of page keys so projections cover
// browsing, detail lookups, and search without an independent list cache.
export function useArtifactBrowser(folder: string, search: string, all: boolean, selected: string | null, enabled = true) {
  const client = useQueryClient()
  const q = search.slice(0, 4096)
  const everywhere = !!q && all
  const family = JSON.stringify([folder, q, everywhere])
  const [paging, setPaging] = useState({ family, count: 1 })
  const count = paging.family === family ? paging.count : 1
  if (paging.family !== family) setPaging({ family, count })
  const pages = useQueries({ queries: Array.from({ length: count }, (_, i) => ({
    ...listingQuery(client, folder, q, everywhere, i * pageSize), staleTime: 15_000, refetchOnWindowFocus: 'always' as const, enabled,
  })) })
  const first = pages[0]
  const failed = pages.find((page) => page.isError)
  const fetching = pages.some((page) => page.isFetching || page.isPaused)
  const hasNext = !!first.data && count * pageSize < Math.max(first.data.total, q ? first.data.folder_total : 0)
  const online = useArtifactsOnline()
  const [edge, setEdge] = useState<HTMLElement | null>(null)
  useEffect(() => {
    if (!enabled || !edge || !online || fetching || failed || !hasNext) return
    const scroller = edge.closest('.list-column, .finder-rows')
    const observer = new IntersectionObserver(([entry]) => {
      if (!entry.isIntersecting) return
      observer.disconnect()
      setPaging((previous) => previous.family === family && previous.count === count ? { family, count: count + 1 } : previous)
    }, { root: scroller, rootMargin: `0px 0px ${scroller?.clientHeight ?? 0}px 0px` })
    observer.observe(edge)
    return () => observer.disconnect()
  }, [enabled, edge, online, fetching, failed?.isError, hasNext, family, count])
  // A page shows once every page above it has loaded, so its rows only append below the reader.
  const end = pages.findIndex(({ data }) => !data)
  const loaded = (end < 0 ? pages : pages.slice(0, end)).map(({ data }) => data!)
  // Each search page carries its own folders; every page of a folder listing repeats all of them.
  const folders = q ? loaded.flatMap((page) => page.folders) : first.data?.folders ?? []
  const folderTotal = q ? first.data?.folder_total ?? 0 : 0
  // Search rows list folders before files, so files wait until every matching folder (or the last page) is loaded.
  const filesShown = !q || folders.length >= folderTotal || (end < 0 && !hasNext)
  // A deep link or reload can name a row below the loaded folders (any file while files wait): load every folder
  // page at once, so the row is in place, current, and in view as in a folder listing, before the reader moves.
  const folderPages = Math.ceil(folderTotal / pageSize)
  if (selected && !filesShown && count < folderPages && !folders.some(({ id }) => `folder-${id}` === selected))
    setPaging({ family, count: folderPages })
  return { listing: first.data, folders, items: filesShown ? loaded.flatMap((page) => page.items) : [], pending: first.isPending,
    error: failed?.error, retry: () => { for (const page of pages) if (page.isError) void page.refetch() }, edge: setEdge,
    loadingMore: count > 1 && pages.at(-1)!.isPending, online }
}

export function useArtifactsOnline() {
  return useSyncExternalStore(onlineManager.subscribe, () => onlineManager.isOnline() && navigator.onLine)
}

export function uploadLimits() {
  return queryOptions({ queryKey: [...root, 'limits'] as const, staleTime: 15_000, retry: false,
    queryFn: async ({ signal }) => readJson<{ max_bytes: number }>(await fetch(`${api}/limits`, { signal, cache: 'no-store' }),
      (body) => Number.isSafeInteger(body?.max_bytes) && body.max_bytes > 0) })
}

// Non-field writes use explicit refusal vs. unknown outcome too. Refresh the
// same family even when the response was lost; never imply the write reverted.
export async function artifactWrite(client: QueryClient, method: string, path: string, body?: object, refreshOnSuccess = true) {
  if (globalThis.navigator?.onLine === false) throw new Error('offline. changes are unavailable.')
  try {
    const value = await mutate(method, path, body, { signal: AbortSignal.timeout(15_000) })
    if (refreshOnSuccess) void refreshArtifacts(client)
    return value
  } catch (error) {
    if (error instanceof ArtifactRefusal && isWriteRefusal(error.status)) throw error
    void refreshArtifacts(client)
    throw new UnknownWrite(error)
  }
}

// Trash is small and searched by name, so one page of the newest 200 entries is the view.
export const trashLimit = 200
export function trashQuery(q: string) {
  return queryOptions({ queryKey: [...root, 'trash', q] as const, staleTime: 15_000, retry: false,
    queryFn: async ({ signal }) => {
      const response = await fetch(`${api}/trash?${new URLSearchParams({ q, limit: String(trashLimit) })}`, { signal, cache: 'no-store' })
      if (!response.ok) throw await refusal(response)
      return readJson<{ items: TrashEntry[]; total: number }>(response,
        (body) => Array.isArray(body?.items) && body.items.every(isTrashEntry) && Number.isSafeInteger(body.total))
    } })
}

async function confirmed<T>(write: Promise<unknown>, valid: (body: unknown) => body is T) {
  const value = await write
  if (!valid(value)) throw new UnknownWrite(new Error('the artifacts service sent a response this page cannot read.'))
  return value
}

// Server-first: the notice acknowledges at once, then offers undo through the same restore as the Trash view.
// One move to Trash per item at a time: a second caller (⌘⌫, then the preview's menu) joins the first and sees its result.
const trashing = new Map<string, Promise<void>>()

export function moveToTrash(client: QueryClient, kind: 'file' | 'folder', item: { id: string; name: string },
  show: (url: string) => void, onTrashed: () => void): Promise<void> {
  const id = `artifact-trash:${item.id}`
  let run = trashing.get(id)
  if (!run) {
    run = moveOnce(client, kind, item, id, show, onTrashed).finally(() => trashing.delete(id))
    trashing.set(id, run)
  }
  return run
}

export function unknownWriteReason(error: UnknownWrite) {
  if (error.cause instanceof ArtifactRefusal) return `the artifacts service failed (${error.cause.status}).`
  if (error.cause instanceof Error && !(error.cause instanceof TypeError) && error.cause.name !== 'TimeoutError' && error.cause.name !== 'AbortError') {
    return error.cause.message
  }
  return 'the artifacts service did not answer.'
}

async function moveOnce(client: QueryClient, kind: 'file' | 'folder', item: { id: string; name: string }, id: string,
  show: (url: string) => void, onTrashed: () => void) {
  notice.loading(`moving ${item.name} to trash…`, { id })
  let entry: TrashEntry
  try {
    entry = await confirmed(artifactWrite(client, 'DELETE', `/${kind}s/${encodeURIComponent(item.id)}`, undefined, false), isTrashEntry)
  } catch (error) {
    notice.error(error instanceof UnknownWrite ? `move of ${item.name} to trash not confirmed. ${unknownWriteReason(error)}` : failure(error), { id })
    throw error
  }
  onTrashed()
  // The file is known gone: a hover prefetch from a stale row must not ask again. Restore refreshes it.
  if (kind === 'file') client.setQueryData(artifactQuery(client, item.id).queryKey, { fence: performance.now(), raw: { kind: 'file', value: null }, shown: { kind: 'file', value: null } })
  void client.invalidateQueries({ queryKey: root, predicate: ({ queryKey }) => queryKey[1] !== (kind === 'file' ? 'file' : 'listing') || queryKey[2] !== item.id })
  notice.undo(`moved ${item.name} to trash.`, { id, duration: 6000, undo: () => void restoreFromTrash(client, entry, show).catch(() => {}) })
}

// One restore per Trash entry at a time: a second undo click, or the Trash view during an undo, joins the first.
const restoring = new Map<string, Promise<Restored>>()

export function restoreFromTrash(client: QueryClient, entry: Pick<TrashEntry, 'id' | 'name' | 'path'>, show: (url: string) => void): Promise<Restored> {
  let run = restoring.get(entry.id)
  if (!run) {
    run = restoreOnce(client, entry, show).finally(() => restoring.delete(entry.id))
    restoring.set(entry.id, run)
  }
  return run
}

// A 404 means another tab or click already handled the entry: say so and refresh, with no retry that can only fail.
export const goneFromTrash = (error: unknown) => error instanceof ArtifactRefusal && error.status === 404

async function restoreOnce(client: QueryClient, entry: Pick<TrashEntry, 'id' | 'name' | 'path'>, show: (url: string) => void): Promise<Restored> {
  // A fresh id per attempt: Sonner drops a new toast that reuses a just-dismissed id (undo, retry).
  const id = `artifact-restore:${crypto.randomUUID()}`
  notice.loading(`restoring ${entry.name}…`, { id })
  try {
    const result = await confirmed(artifactWrite(client, 'POST', `/trash/${encodeURIComponent(entry.id)}/restore`), isRestored)
    notice.success(restoredText(result, entry.path), { id, duration: 6000, action: { label: 'show', run: () => show(restoredUrl(result)) } })
    return result
  } catch (error) {
    if (goneFromTrash(error)) {
      void refreshArtifacts(client)
      notice.error(`${entry.name} was ${failure(error)}`, { id })
    } else if (error instanceof UnknownWrite) {
      // The lists were refreshed; a retry is safe because a done restore answers 404.
      notice.error(`restore of ${entry.name} not confirmed. ${unknownWriteReason(error)}`, { id, action: { label: 'retry', run: () => void restoreFromTrash(client, entry, show).catch(() => {}) } })
    } else notice.error(failure(error), { id })
    throw error
  }
}

// Where the restore went, and why when it is not where the item was.
export function restoredText({ name, renamed_from, path }: Restored, was?: Crumb[]) {
  const place = path.at(-1)?.name ?? 'artifacts'
  const moved = was?.length && !path.length ? ` to artifacts, because ${was.at(-1)!.name} is in trash` : ''
  if (renamed_from) return `restored${moved} as ${name}${moved ? '' : `, because ${renamed_from} was taken in ${place}`}.`
  return `restored ${name}${moved}.`
}
