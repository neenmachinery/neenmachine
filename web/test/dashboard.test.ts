import { expect, test } from 'bun:test'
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
