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
type Snapshot = { machines: Machine[] }
type Change = { id: string; retired: boolean }

// One snapshot lets the visibility toggle and the active summary use the same report data.
const query = queryOptions({
  queryKey: ['machine-health'],
  queryFn: async ({ signal }) => readJson<Snapshot>(await fetch('/api/machines?include_retired=1', { signal }),
    (body) => Array.isArray(body?.machines)),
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
  const change = useMutation({
    mutationKey: writeKey,
    mutationFn: save,
    onMutate: () => client.cancelQueries({ queryKey: query.queryKey }),
    onSuccess: async (_, update) => {
      // A focus refresh can start while the PATCH is in flight. Discard it before committing the confirmed fields.
      await client.cancelQueries({ queryKey: query.queryKey })
      client.setQueryData(query.queryKey, (data) => data && { machines: project(data.machines, update) },
        { updatedAt: client.getQueryState(query.queryKey)?.dataUpdatedAt })
    },
    onSettled: async (_, error) => {
      const filter = { queryKey: query.queryKey, exact: true }
      if (!(error instanceof UnknownWrite)) {
        void client.invalidateQueries(filter)
        return
      }
      // Invalidation also resolves on failed or paused reads; require new server data.
      const before = client.getQueryState(query.queryKey)?.dataUpdateCount ?? 0
      await client.invalidateQueries({ ...filter, refetchType: 'all' })
      if ((client.getQueryState(query.queryKey)?.dataUpdateCount ?? 0) > before) error.refreshed()
    },
  })
  // Pending fields overlay the server snapshot. On refusal, dropping them exposes the latest read, not a stale backup.
  const [pending] = useMutationState({ filters: { mutationKey: writeKey, status: 'pending' },
    select: (mutation) => mutation.state.variables as Change })
  const machines = snapshot.data?.machines
  return { snapshot, change, pending, machines: machines && pending ? project(machines, pending) : machines }
}
