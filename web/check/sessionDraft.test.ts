import { beforeEach, expect, test } from 'bun:test'
import { draftKey, readSessionDraft } from '../src/sessionDraft'
import { publicationFields } from '../src/pages/publicationDraft'

const now = 1_800_000_000_000
const draft = { kind: 'upload', source: '', name: 'index.html', title: 'my page', step: 2, version: 'abc', savedAt: now, awaitingResult: undefined }
const key = draftKey('publication', '/pages', 'new')
beforeEach(() => {
  const entries = new Map<string, string>()
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: (key: string) => entries.get(key) ?? null, setItem: entries.set.bind(entries), removeItem: entries.delete.bind(entries),
  } })
})

test('reads existing publication metadata only; isolates routes, entities and scopes', () => {
  expect(key).toBe('nm:publication:["/pages","new"]')
  sessionStorage.setItem(key, JSON.stringify({ ...draft, file: 'outside input' }))
  expect(readSessionDraft(key, publicationFields, now)).toEqual(draft)
  for (const other of [draftKey('publication', '/artifacts', 'new'), draftKey('publication', '/pages', 'different'), draftKey('task', '/pages', 'new')]) {
    expect(readSessionDraft(other, publicationFields, now)).toBeUndefined()
  }
})

test('expires at seven days and cannot reappear on a clock change', () => {
  sessionStorage.setItem(key, JSON.stringify(draft))
  const expiry = now + 7 * 24 * 60 * 60 * 1000
  expect(readSessionDraft(key, publicationFields, expiry - 1)).toEqual(draft)
  expect(readSessionDraft(key, publicationFields, expiry)).toBeUndefined()
  expect(sessionStorage.getItem(key)).toBeNull()
  expect(readSessionDraft(key, publicationFields, now)).toBeUndefined()
})

test('ignores and removes broken JSON, future dates, and invalid fields', () => {
  for (const raw of ['', '{', 'null', JSON.stringify({ ...draft, savedAt: now + 1 }), JSON.stringify({ ...draft, step: 4 })]) {
    sessionStorage.setItem(key, raw)
    expect(readSessionDraft(key, publicationFields, now)).toBeUndefined()
    expect(sessionStorage.getItem(key)).toBeNull()
  }
})
