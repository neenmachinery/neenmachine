import { expect, test } from 'bun:test'
import { publicationDraftStorage, type SavedDraft } from '../src/pages/publicationDraftStorage'

function memory() {
  const entries = new Map<string, string>()
  return { getItem: (key: string) => entries.get(key) ?? null, setItem: entries.set.bind(entries), removeItem: entries.delete.bind(entries) }
}

const now = 1_800_000_000_000
const draft: SavedDraft = { kind: 'upload', source: '', name: 'index.html', title: 'my page', step: 3, version: 'abc', savedAt: now }

test('draft storage isolates route and entity, keeps version, and excludes file bytes', () => {
  const storage = memory()
  const first = publicationDraftStorage(storage, '/pages', 'a')
  const second = publicationDraftStorage(storage, '/pages', 'b')
  const otherRoute = publicationDraftStorage(storage, '/artifacts', 'a')
  const withFile = { ...draft, file: new File(['secret bytes'], 'index.html') }
  first.save(withFile)
  second.save({ ...draft, title: 'other' })
  expect(first.read(now)).toEqual(draft)
  expect(otherRoute.read(now)).toBeUndefined()
  first.clear()
  expect(first.read(now)).toBeUndefined()
  expect(second.read(now)?.title).toBe('other')
})

test('draft expires at seven days and cannot reappear on a clock change', () => {
  const store = publicationDraftStorage(memory(), '/pages', 'new')
  store.save(draft)
  const expiry = now + 7 * 24 * 60 * 60 * 1000
  expect(store.read(expiry - 1)).toEqual(draft)
  expect(store.read(expiry)).toBeUndefined()
  expect(store.read(now)).toBeUndefined()
})
