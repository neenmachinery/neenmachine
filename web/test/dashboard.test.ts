import { expect, jest, test } from 'bun:test'
import { QueryClient } from '@tanstack/react-query'
import { storageVolumes } from '../src/pages/dashboard'
import { dashboardQuery } from '../src/pages/dashboardQuery'

test('storageVolumes shows one shared volume, two separate ones, or unknown', () => {
  const disk = { total: 228e9, free: 85.3e9 }
  const artifacts = { total: 2e12, free: 1.5e12 }
  expect(storageVolumes({ data: disk, artifacts: disk, shared: true })).toEqual([['Shared volume', disk]])
  expect(storageVolumes({ data: disk, artifacts, shared: false })).toEqual([['Data', disk], ['Artifacts', artifacts]])
  expect(storageVolumes({ data: disk, artifacts: null, shared: null })).toEqual([['Data', disk], ['Artifacts', null]])
})

test('dashboard query shows storage unknown when storage is missing or malformed', async () => {
  const services = { checked_at: '2026-12-01T00:00:00Z', error: null, services: [], revision: 'abc' }
  for (const storage of [undefined, null, 'full', { data: 'x', artifacts: { total: '1', free: null }, shared: 'yes' }]) {
    globalThis.fetch = (async () => Response.json({ ...services, storage })) as unknown as typeof fetch
    const client = new QueryClient()
    try {
      const snapshot = await client.fetchQuery(dashboardQuery)
      expect(snapshot.storage).toEqual({ data: null, artifacts: null, shared: null })
    } finally {
      client.clear()
    }
  }
})

// A read the server or proxy never answers used to leave Home on its loading rows for good.
test('dashboard query fails with a retry when the service check stalls', async () => {
  const stalled = ((_: unknown, init?: RequestInit) => new Promise((_, reject) => {
    init?.signal?.addEventListener('abort', () => reject(init.signal!.reason))
  })) as unknown as typeof fetch
  globalThis.fetch = stalled
  jest.useFakeTimers()
  const client = new QueryClient()
  try {
    const read = client.fetchQuery(dashboardQuery).then(() => 'answered', (error: Error) => error.message)
    jest.advanceTimersByTime(10_001)
    jest.useRealTimers()
    const outcome = await Promise.race([read, new Promise((resolve) => setTimeout(resolve, 1000, 'still loading'))])
    expect(outcome).toBe('the service check did not answer in 10 s. retry.')
  } finally {
    jest.useRealTimers()
    client.clear()
  }
})
