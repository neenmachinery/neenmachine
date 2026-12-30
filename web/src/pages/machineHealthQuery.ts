import { queryOptions, useMutation, useMutationState, useQuery, useQueryClient } from '@tanstack/react-query'
import { isWriteRefusal, readJson, UnknownWrite } from '../api'

export type NamedPath = { path: string; bytes: number }
type Usage = { bytes: number; largest: NamedPath[] }
type Report = {
  observed_at: string
  path_detail: 'named' | 'aggregate'
  disk: { total_bytes: number; free_bytes: number } | null
  scratch: Usage | null
  worktrees: (Usage & { count: number }) | null
  sync: { finished_at: string; ok: boolean; failed_count: number; uploaded_bytes: number; freed_bytes: number;
    worktrees_removed: number; worktrees_freed_bytes: number } | null
  system: { os: string; os_version: string; uptime_seconds: number } | null
  battery: { maximum_capacity_percent: number; cycle_count: number; condition: string } | null
}
export type Machine = {
  id: string
  name: string
  last_report_at: string
  state: 'healthy' | 'warning' | 'critical' | 'stale' | 'retired' | 'checking'
  warnings: string[]
  latest: Report | null
  history: { observed_at: string; disk_free_bytes: number }[]
}
// An unknown write outcome belongs to one machine; the next read reconciles it.
type Ambiguity = { state: 'unresolved' | 'reconciled'; id: string }
type Snapshot = { machines: Machine[]; ambiguity?: Ambiguity }
type Change = { id: string; retired: boolean }

// One snapshot holds active and retired reports, so a retire or restore moves a row between groups without a second read.
const query = queryOptions({
  queryKey: ['machine-health'],
  queryFn: async ({ signal, client, queryKey }): Promise<Snapshot> => {
    const { machines } = await readJson<Pick<Snapshot, 'machines'>>(
      await fetch('/api/machines?include_retired=1', { signal }), (body) => Array.isArray(body?.machines))
    // Commit reconciliation with the server snapshot, regardless of what triggered the read.
    const ambiguity = client.getQueryData<Snapshot>(queryKey)?.ambiguity
    return { machines, ambiguity: ambiguity && { ...ambiguity, state: 'reconciled' } }
  },
  retry: false,
})
const writeKey = ['machine-health', 'retirement']

function project(machines: Machine[], change: Change) {
  return machines.map((machine): Machine => machine.id !== change.id ? machine : {
    ...machine, state: change.retired ? 'retired' : 'checking', warnings: [],
  })
}

async function save(change: Change) {
  const response = await fetch(`/api/machines/${encodeURIComponent(change.id)}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ retired: change.retired }),
  }).catch((error) => { throw new UnknownWrite(error) })
  if (isWriteRefusal(response.status)) throw new Error('the server refused the change.')
  await readJson(response, (body) => body?.ok === true).catch((error) => { throw new UnknownWrite(error) })
}

export function useMachineHealth() {
  const client = useQueryClient()
  const snapshot = useQuery(query)
  const filter = { queryKey: query.queryKey, exact: true }
  const updateSnapshot = (apply: (data: Snapshot) => Snapshot) => client.setQueryData(query.queryKey,
    (data) => data && apply(data), { updatedAt: client.getQueryState(query.queryKey)?.dataUpdatedAt })
  const change = useMutation({
    mutationKey: writeKey,
    mutationFn: save,
    onMutate: () => client.cancelQueries(filter),
    onSuccess: async (_, update) => {
      // A focus refresh can start while the PATCH is in flight. Discard it before applying the write outcome.
      await client.cancelQueries(filter)
      updateSnapshot((data) => ({ machines: project(data.machines, update), ambiguity: undefined }))
    },
    onError: async (error, update) => {
      if (!(error instanceof UnknownWrite)) return
      await client.cancelQueries(filter)
      updateSnapshot((data) => ({ ...data, ambiguity: { state: 'unresolved', id: update.id } }))
    },
    onSettled: () => { void client.invalidateQueries(filter) },
  })
  // Pending fields overlay the server snapshot. On refusal, dropping them exposes the latest read, not a stale backup.
  const [pending] = useMutationState({ filters: { mutationKey: writeKey, status: 'pending' },
    select: (mutation) => mutation.state.variables as Change })
  const { machines, ambiguity } = snapshot.data ?? {}
  // A write notice names its machine, so the page can show it on that machine's row.
  const notice = ambiguity ? { id: ambiguity.id, text: ambiguity.state === 'reconciled' ? 'write not confirmed. current state refreshed.' : 'status unknown. refresh before retrying.' }
    : change.isError && !(change.error instanceof UnknownWrite) && change.variables
      ? { id: change.variables.id, text: `could not ${change.variables.retired ? 'retire' : 'restore'} machine. ${change.error.message}` } : undefined
  return { snapshot, change: change.mutate, pending, notice, machines: machines && pending ? project(machines, pending) : machines }
}
