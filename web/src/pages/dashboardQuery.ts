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

// The server probes each service for at most 1 s, all at once. A read that has not answered by this deadline has
// stalled (no proxy timeout ends it), so it fails with a retry instead of leaving home loading forever.
const homeDeadlineMs = 10_000

export const dashboardQuery = queryOptions({
  queryKey: ['dashboard'],
  staleTime: 15_000,
  gcTime: 10 * 60_000,
  retry: false,
  queryFn: async ({ signal }): Promise<Snapshot> => {
    // One controller for both stops: WebKit can drop a fetch's abort through an `AbortSignal.any` signal.
    const read = new AbortController()
    const leave = () => read.abort(signal.reason)
    signal.addEventListener('abort', leave, { once: true })
    let late = false
    const timer = setTimeout(() => { late = true; read.abort() }, homeDeadlineMs)
    let body: Snapshot & { error: string | null }
    try {
      const response = await fetch('/api/services', { signal: read.signal, cache: 'no-store' })
      body = await readJson(response, (body) => Array.isArray(body?.services))
    } catch (error) {
      // Leaving the page cancels the read; only the deadline is a failure to show.
      if (late && !signal.aborted) throw new Error(`the service check did not answer in ${homeDeadlineMs / 1000} s. retry.`)
      throw error
    } finally {
      clearTimeout(timer)
      signal.removeEventListener('abort', leave)
    }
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
