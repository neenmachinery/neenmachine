import { expect, test } from 'bun:test'
import { parseBridgeMessage, remember, restoreFragment } from '../src/pages/pageBridge'
import { isProgress, type PageProgress } from '../src/pages/pagesApi'

const n = 'AAAAAAAAAAAAAAAAAAAAAA'
const media = { nm: 1, n, type: 'media', id: 'intro_1-a', t: 12.5 }
const section = { nm: 1, n, type: 'section', id: 'part-2' }

test('the parser accepts exactly the two message shapes', () => {
  expect(parseBridgeMessage(media, n)).toEqual({ type: 'media', id: 'intro_1-a', t: 12.5 })
  expect(parseBridgeMessage({ ...media, t: 0 }, n)).toEqual({ type: 'media', id: 'intro_1-a', t: 0 })
  expect(parseBridgeMessage({ ...media, t: 86_400 }, n)).toEqual({ type: 'media', id: 'intro_1-a', t: 86_400 })
  expect(parseBridgeMessage({ ...section, id: 'a'.repeat(64) }, n)).toEqual({ type: 'section', id: 'a'.repeat(64) })
  expect(parseBridgeMessage(section, n)).toEqual({ type: 'section', id: 'part-2' })
  expect(parseBridgeMessage({ ...section, id: null }, n)).toEqual({ type: 'section', id: null })
})

test('the parser drops everything else', () => {
  const { n: _n, ...noNonce } = media
  const { t: _t, ...noTime } = media
  const cases: unknown[] = [
    null, undefined, 1, 'x', [media], new Map(Object.entries(media)), new Date(), Object.assign(Object.create(null), media),
    Object.assign(Object.create({ inherited: 1 }), media),
    { ...media, n: 'BBBBBBBBBBBBBBBBBBBBBB' }, { ...media, n: '' }, noNonce, { ...media, nm: 2 }, { ...media, nm: '1' },
    { ...media, type: 'restore' }, { ...media, type: 'Media' }, { ...section, t: 1 }, noTime, { ...media, extra: 1 }, { ...section, extra: undefined },
    { ...media, id: '<img src=x onerror=alert(1)>' }, { ...media, id: 'a.b' }, { ...media, id: '#a' }, { ...media, id: '' },
    { ...media, id: 'a'.repeat(65) }, { ...media, id: 'a\n' }, { ...media, id: 5 }, { ...media, id: null }, { ...section, id: undefined }, { ...section, id: false }, { ...section, id: 'x'.repeat(10_000) },
    { ...media, t: -1 }, { ...media, t: 86_400.01 }, { ...media, t: 1e9 }, { ...media, t: NaN }, { ...media, t: Infinity },
    { ...media, t: '5' }, { ...media, t: true }, { ...media, t: null }, { ...media, t: 5n },
  ]
  for (const data of cases) expect(parseBridgeMessage(data, n)).toBeNull()
})

test('the restore fragment carries the nonce and the stored progress, and decodes back', () => {
  expect(restoreFragment(n, null)).toBe(`#nm1.${n}`)
  const progress: PageProgress = { media: { v: 12.5, ['a'.repeat(64)]: 86_400 }, section: 'part-2' }
  const fragment = restoreFragment(n, progress)
  const [, nonce, encoded] = /^#nm1\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]+)$/.exec(fragment) ?? []
  expect(nonce).toBe(n)
  const decoded = JSON.parse(atob(encoded.replaceAll('-', '+').replaceAll('_', '/')))
  expect(decoded).toEqual(progress)
  expect(isProgress(decoded)).toBe(true)
})

test('stored progress has the server shape', () => {
  expect(isProgress({ media: {}, section: null })).toBe(true)
  const nine = Object.fromEntries([...'abcdefghi'].map(id => [id, 1]))
  for (const value of [
    null, {}, { media: {} }, { media: {}, section: null, x: 1 }, { media: [], section: null }, { media: nine, section: null },
    { media: { '<b>': 1 }, section: null }, { media: { v: -1 }, section: null }, { media: { v: '1' }, section: null },
    { media: {}, section: 'a.b' }, { media: {}, section: 5 },
  ]) expect(isProgress(value)).toBe(false)
})

test('media keeps the 8 most recently reported ids, one decimal each', () => {
  const media = new Map(Object.entries({ a: 1, b: 2, c: 3, d: 4, e: 5, f: 6, g: 7, h: 8 }))
  expect(remember(media, 'a', 1.04)).toBe(false)
  expect(remember(media, 'b', 2.06)).toBe(true)
  expect(remember(media, 'new', 9)).toBe(true)
  expect([...media]).toEqual([['c', 3], ['d', 4], ['e', 5], ['f', 6], ['g', 7], ['h', 8], ['b', 2.1], ['new', 9]])
  expect(remember(media, 'c', 3.3)).toBe(true)
  expect(remember(media, 'z', 0)).toBe(true)
  expect([...media.keys()]).toEqual(['e', 'f', 'g', 'h', 'b', 'new', 'c', 'z'])
})
