import { mutationOptions, queryOptions, type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query'
import { isWriteRefusal, readJson, UnknownWrite } from '../api'
import { FieldPatches } from '../fieldPatches'
import { api, type Artifact, type Crumb, type Folder, type Listing, isArtifact, list } from './artifactsApi'
import { ArtifactRefusal, mutate } from './artifactCommands'

const root = ['artifacts'] as const
type Move = { file: Artifact; folders: Set<string> }
const domains = new WeakMap<QueryClient, { ledger: FieldPatches; moves: Map<string, Move> }>()
function domain(client: QueryClient) {
  if (!domains.has(client)) domains.set(client, { ledger: new FieldPatches(), moves: new Map() })
  return domains.get(client)!
}

type Entity = { kind: 'folder'; id: string; name: string } | { kind: 'file'; file: Artifact }
type Change = {
  entity: Extract<Entity, { kind: 'folder' }>; name: string; signal?: AbortSignal
} | {
  entity: Extract<Entity, { kind: 'file' }>; folder: string | null; path?: Crumb[]; signal?: AbortSignal
}
const entityId = (entity: Entity) => entity.kind === 'file' ? entity.file.id : entity.id

type Scope = { folder: string; q: string; everywhere: boolean; offset: number }

const keyOf = (kind: Entity['kind'], id: string) => `${kind}:${id}`
type Payload = { kind: 'listing'; value: Listing | null; scope: Scope } | { kind: 'file'; value: Artifact | null }
type Read<P = Payload> = { raw: P; shown: P; fence: number }

function project<P extends Payload>(client: QueryClient, raw: P, fence: number): P {
  const { ledger, moves } = domain(client)
  const crumb = <T extends Crumb>(value: T) => ledger.overlay(keyOf('folder', value.id), value, fence)
  const file = (value: Artifact) => {
    const row = ledger.overlay(keyOf('file', value.id), value, fence)
    return row.folder_path ? { ...row, folder_path: row.folder_path.map(crumb) } : row
  }
  if (!raw.value) return raw
  if (raw.kind === 'file') return { ...raw, value: file(raw.value) }
  const { scope, value } = raw
  const items = value.items.map(file)
  // A move changes folder membership, never which names match a global search.
  const shown = scope.everywhere ? items : items.filter((row) => (row.folder_id ?? '') === scope.folder)
  const additions: Artifact[] = []
  if (!scope.everywhere && scope.offset === 0) {
    for (const [id, { file: seed }] of moves) {
      if (shown.some((row) => row.id === id)) continue
      const move = ledger.overlay<Partial<Artifact>>(keyOf('file', id), {}, fence)
      if (move.folder_id === undefined || (move.folder_id ?? '') !== scope.folder || !matchesSearch(client, seed, scope.q)) continue
      additions.push(file(seed))
    }
  }
  return { ...raw, value: { ...value, path: value.path.map(crumb), folders: value.folders.map(crumb),
    items: [...additions, ...shown], total: value.total + additions.length + shown.length - items.length } }
}

function matchesSearch(client: QueryClient, file: Artifact, q: string) {
  if (!q || (!q.includes('\0') && file.name.includes(q))) return true
  if (!q.includes('\0') && file.name.toLowerCase().includes(q.toLowerCase())) return true
  // Python casefold differs from JS lowercasing. For non-ASCII folded matches,
  // trust the server's prior inclusion, not an approximate client search.
  return client.getQueriesData<Read>({ queryKey: [...root, 'listing'], predicate: ({ queryKey }) => queryKey[3] === q })
    .some(([, read]) => read?.raw.kind === 'listing' && read.raw.value?.items.some((row) => row.id === file.id))
}

export function listingQuery(client: QueryClient, folder: string, q = '', everywhere = false, offset = 0, limit?: number) {
  return queryOptions({
    queryKey: [...root, 'listing', folder, q, everywhere, offset, limit] as const,
    queryFn: async ({ signal }): Promise<Read<Extract<Payload, { kind: 'listing' }>>> => {
      const fence = performance.now()
      const raw = { kind: 'listing', scope: { folder, q, everywhere, offset },
        value: await list(folder, q, everywhere, offset, limit, signal) } as const
      return { fence, raw, shown: project(client, raw, fence) }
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
      return { fence, raw, shown: project(client, raw, fence) }
    },
    select: (read) => read.shown.value,
    retry: false,
  })
}

export const refreshArtifacts = (client: QueryClient) => client.invalidateQueries({ queryKey: root })

function affects(change: Change, move: Move | undefined, key: readonly unknown[], raw?: Payload): boolean {
  const { entity } = change
  if (entity.kind === 'file') {
    if (key[1] === 'file') return key[2] === entity.file.id
    return (typeof key[2] === 'string' && !!move?.folders.has(key[2])) || key[4] === true ||
      (raw?.kind === 'listing' && !!raw.value?.items.some((file) => file.id === entity.file.id))
  }
  const contains = (rows?: Crumb[]) => rows?.some(({ id }) => id === entity.id)
  if (key[1] === 'file') return raw?.kind === 'file' && !!contains(raw.value?.folder_path)
  return !raw || (raw.kind === 'listing' && (contains(raw.value?.path) || contains(raw.value?.folders) ||
    !!raw.value?.items.some((file) => contains(file.folder_path))))
}

export function artifactChange(client: QueryClient) {
  const { ledger, moves } = domain(client)
  const reproject = (change: Change) => client.setQueriesData<Read>(match(change), (read) => read && ({ ...read, shown: project(client, read.raw, read.fence) }))
  const match = (change: Change) => ({ queryKey: root, predicate: (query: { queryKey: readonly unknown[]; state: { data: unknown } }) =>
    affects(change, moves.get(entityId(change.entity)), query.queryKey, (query.state.data as Read | undefined)?.raw) })

  return mutationOptions({
    networkMode: 'always',
    onMutate: async (change: Change) => {
      if ('folder' in change) {
        const { file } = change.entity
        const move = moves.get(file.id) ?? { file, folders: new Set<string>() }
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
      await canceled
      return { patch }
    },
    mutationFn: async (change) => {
      const { entity } = change
      change.signal?.throwIfAborted()
      const timeout = AbortSignal.timeout(15_000)
      const signal = change.signal ? AbortSignal.any([change.signal, timeout]) : timeout
      const id = entityId(entity)
      const path = `/${entity.kind === 'file' ? 'files' : 'folders'}/${encodeURIComponent(id)}`
      try {
        const value = await mutate('PATCH', path, 'folder' in change ? { folder_id: change.folder } : { name: change.name }, signal)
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
      reproject(change)
      const filter = match(change)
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
      const fence = Math.min(...client.getQueryCache().findAll(filter).map((query) => (query.state.data as Read | undefined)?.fence ?? -Infinity))
      const authoritative = detail ? client.getQueryData(detail.queryKey)?.fence ?? -Infinity : fence
      if (error instanceof UnknownWrite && authoritative >= started) error.refreshed()
      ledger.overlay(patch.entityKey, {}, Infinity, fence)
      if ('folder' in change && !('folder_id' in ledger.overlay(patch.entityKey, {}, -Infinity))) moves.delete(change.entity.file.id)
    },
  })
}

export function useArtifactChange() {
  return useMutation(artifactChange(useQueryClient()))
}
