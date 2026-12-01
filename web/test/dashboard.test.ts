import { expect, test } from 'bun:test'
import { loader, storageText } from '../src/pages/dashboard'

test('storageText shows one shared volume, two separate ones, or unknown', () => {
  const disk = { total: 228e9, free: 85.3e9 }
  expect(storageText({ data: disk, artifacts: disk, shared: true })).toBe('storage: 85.3 GB free of 228 GB')
  expect(storageText({ data: disk, artifacts: { total: 2e12, free: 1.5e12 }, shared: false }))
    .toBe('data 85.3 GB free of 228 GB · artifacts 1.5 TB free of 2 TB')
  expect(storageText({ data: disk, artifacts: null, shared: null })).toBe('data 85.3 GB free of 228 GB · artifacts unknown')
  expect(storageText({ data: null, artifacts: null, shared: null })).toBe('storage unknown')
})

test('loader shows storage unknown when storage is missing or malformed', async () => {
  const realFetch = globalThis.fetch
  const services = { checked_at: '2026-12-01T00:00:00Z', error: null, services: [], revision: 'abc' }
  try {
    for (const storage of [undefined, null, 'full', { data: 'x', artifacts: { total: '1', free: null }, shared: 'yes' }]) {
      globalThis.fetch = (async () => Response.json({ ...services, storage })) as unknown as typeof fetch
      const snapshot = await loader({ request: new Request('http://test/'), params: {}, context: undefined } as any)
      expect(storageText(snapshot.storage)).toBe('storage unknown')
    }
  } finally {
    globalThis.fetch = realFetch
  }
})
