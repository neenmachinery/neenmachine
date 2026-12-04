import { mutationOptions, queryOptions, type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query'
import { readJson } from '../api'
import { FieldPatches } from '../fieldPatches'
import { api, type Artifact, type Crumb, type Folder, type Listing, isArtifact, list } from './artifactsApi'
import { mutate } from './artifactCommands'

const root = ['artifacts'] as const
const ledgers = new WeakMap<QueryClient, FieldPatches>()
function patches(client: QueryClient) {
  if (!ledgers.has(client)) ledgers.set(client, new FieldPatches())
  return ledgers.get(client)!
}

type Entity = { kind: 'folder'; id: string; name: string } | { kind: 'file'; id: string; folder_id: string | null; folder_path?: Crumb[] }
type Change = {
  entity: Extract<Entity, { kind: 'folder' }>; name: string; signal?: AbortSignal
} | {
  entity: Extract<Entity, { kind: 'file' }>; folder: string | null; path?: Crumb[]; signal?: AbortSignal
}
const keyOf = (kind: Entity['kind'], id: string) => `${kind}:${id}`
type Payload = { kind: 'listing'; value: Listing | null } | { kind: 'file'; value: Artifact | null }
type Read<P = Payload> = { raw: P; shown: P; fence: number }

function project<P extends Payload>(client: QueryClient, raw: P, fence: number): P {
  const ledger = patches(client)
  const crumb = <T extends Crumb>(value: T) => ledger.overlay(keyOf('folder', value.id), value, fence)
  const file = (value: Artifact) => {
    const row = ledger.overlay(keyOf('file', value.id), value, fence)
    return row.folder_path ? { ...row, folder_path: row.folder_path.map(crumb) } : row
  }
  if (!raw.value) return raw
  if (raw.kind === 'file') return { ...raw, value: file(raw.value) }
  return { ...raw, value: { ...raw.value, path: raw.value.path.map(crumb), folders: raw.value.folders.map(crumb), items: raw.value.items.map(file) } }
}

export function listingQuery(client: QueryClient, folder: string, q = '', everywhere = false, offset = 0, limit?: number) {
  return queryOptions({
    queryKey: [...root, 'listing', folder, q, everywhere, offset, limit] as const,
    queryFn: async ({ signal }): Promise<Read<Extract<Payload, { kind: 'listing' }>>> => {
      const fence = performance.now()
      const raw = { kind: 'listing', value: await list(folder, q, everywhere, offset, limit, signal) } as const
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

function affects(change: Change, key: readonly unknown[], raw?: Payload): boolean {
  const { entity } = change
  if (entity.kind === 'file') {
    if (key[1] === 'file') return key[2] === entity.id
    return key[2] === (entity.folder_id ?? '') || ('folder' in change && key[2] === (change.folder ?? '')) || key[4] === true ||
      (raw?.kind === 'listing' && !!raw.value?.items.some((file) => file.id === entity.id))
  }
  const contains = (rows?: Crumb[]) => rows?.some(({ id }) => id === entity.id)
  if (key[1] === 'file') return raw?.kind === 'file' && !!contains(raw.value?.folder_path)
  return !raw || (raw.kind === 'listing' && (contains(raw.value?.path) || contains(raw.value?.folders) ||
    !!raw.value?.items.some((file) => contains(file.folder_path))))
}

export function artifactChange(client: QueryClient) {
  const ledger = patches(client)
  const reproject = (change: Change) => client.setQueriesData<Read>(match(change), (read) => read && ({ ...read, shown: project(client, read.raw, read.fence) }))
  const match = (change: Change) => ({ queryKey: root, predicate: (query: { queryKey: readonly unknown[]; state: { data: unknown } }) =>
    affects(change, query.queryKey, (query.state.data as Read | undefined)?.raw) })

  return mutationOptions({
    networkMode: 'always',
    onMutate: async (change: Change) => {
      const canceled = client.cancelQueries(match(change), { silent: true, revert: true })
      const { entity } = change
      const fields = 'name' in change && entity.kind === 'folder'
        ? { name: { before: entity.name, optimistic: change.name } }
        : 'folder' in change && entity.kind === 'file'
          ? { folder_id: { before: entity.folder_id, optimistic: change.folder }, folder_path: { before: entity.folder_path, optimistic: change.path } }
          : {}
      const patch = ledger.begin(keyOf(entity.kind, entity.id), fields as Record<string, { before: unknown; optimistic: unknown }>)
      reproject(change)
      await canceled
      return { patch }
    },
    mutationFn: async (change) => {
      const { entity } = change
      change.signal?.throwIfAborted()
      const timeout = AbortSignal.timeout(15_000)
      const signal = change.signal ? AbortSignal.any([change.signal, timeout]) : timeout
      const path = `/${entity.kind === 'file' ? 'files' : 'folders'}/${encodeURIComponent(entity.id)}`
      const value = await mutate('PATCH', path, 'folder' in change ? { folder_id: change.folder } : { name: change.name }, signal).catch((error) => {
        if (signal.aborted) throw new DOMException('write interrupted. check the refreshed location or name before retrying.', 'TimeoutError')
        throw error
      })
      if (value?.id !== entity.id || (entity.kind === 'file' ? !isArtifact(value) : typeof (value as Folder).name !== 'string')) {
        throw new Error('the artifacts service sent a response this page cannot read.')
      }
      return value as Artifact | Folder
    },
    onSettled: async (_data, error, change, context) => {
      if (!context) return
      const { patch } = context
      if (!error || error.name === 'TimeoutError') ledger.confirm(patch)
      else ledger.reject(patch)
      reproject(change)
      const filter = match(change)
      if (change.entity.kind === 'file') {
        // A drag can move a row without ever opening its detail.
        const detail = artifactQuery(client, change.entity.id)
        if (!client.getQueryState(detail.queryKey)) await client.fetchQuery(detail).catch(() => {})
      }
      const queries = client.getQueryCache().findAll(filter)
      await client.cancelQueries(filter, { silent: true, revert: true })
      const started = performance.now()
      await client.invalidateQueries({ ...filter, refetchType: 'all' })
      // A route can unsubscribe from an already-running reconciliation. Reissue
      // canceled reads independently of it; failed reads wait for focus/retry.
      await client.refetchQueries({ ...filter, predicate: (query) => filter.predicate(query) &&
        query.state.fetchStatus === 'idle' && query.state.status !== 'error' &&
        ((query.state.data as Read | undefined)?.fence ?? -Infinity) < started }, { cancelRefetch: false })
      const fence = Math.min(...queries.map((query) => (query.state.data as Read | undefined)?.fence ?? -Infinity))
      ledger.overlay(patch.entityKey, {}, Infinity, fence)
    },
  })
}

export function useArtifactChange() {
  return useMutation(artifactChange(useQueryClient()))
}
