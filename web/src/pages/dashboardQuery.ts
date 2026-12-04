import { queryOptions } from '@tanstack/react-query'
import { readJson } from '../api'

export type Job = {
  name: string
  cron: string
  last_run_at: string | null
  status: string | null
  next_run_at: string | null
}

export type Service = {
  name: string
  route: string
  health: { state: string; latency_ms: number | null; detail: string | null }
  schedule: Job[]
}

export type Disk = { total: number; free: number } | null
export type Storage = { data: Disk; artifacts: Disk; shared: boolean | null }

type Snapshot = {
  checked_at: string
  services: Service[]
  storage: Storage
  revision: string
}

export const dashboardQuery = queryOptions({
  queryKey: ['dashboard'],
  staleTime: 15_000,
  gcTime: 10 * 60_000,
  retry: false,
  queryFn: async ({ signal }): Promise<Snapshot> => {
    const response = await fetch('/api/services', { signal, cache: 'no-store' })
    const body = await readJson<Snapshot & { error: string | null }>(response, (body) => Array.isArray(body?.services))
    const { error, ...snapshot } = body
    if (error) throw new Error(`cannot read the service manifests: ${error}. fix the manifest, then retry.`)
    return { ...snapshot, storage: storageOf(snapshot.storage) }
  },
})

// An older backend (mid-deploy) sends no storage; bad values must not take the whole page down.
const diskOf = (disk: any): Disk =>
  Number.isFinite(disk?.total) && Number.isFinite(disk?.free) ? { total: disk.total, free: disk.free } : null
const storageOf = (storage: any): Storage => ({
  data: diskOf(storage?.data),
  artifacts: diskOf(storage?.artifacts),
  shared: typeof storage?.shared === 'boolean' ? storage.shared : null,
})
