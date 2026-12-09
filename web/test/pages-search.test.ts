import { expect, test } from 'bun:test'
import { searchPages } from '../src/pages/pagesApi'

const page = (id: string, match: unknown) => ({
  id, title: id, url: `https://pages.test:10000/p/${id}/`, updated_at: '2026-12-09T00:00:00Z', version: 1, size: 1, file_count: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null,
  cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null, match,
})

test('searchPages keeps hits with a well-formed match and drops the rest', async () => {
  const part = { text: 'a', hit: true }
  globalThis.fetch = (async () => Response.json([
    page('text', { at: null, snippet: [part, { text: 'b', hit: false }] }),
    page('caption', { at: 72.5, snippet: [] }),
    page('zero', { at: 0, snippet: [part] }),
    page('negative', { at: -1, snippet: [part] }),
    page('infinite', { at: 'Infinity', snippet: [part] }),
    page('missing-at', { snippet: [part] }),
    page('extra-key', { at: null, snippet: [part], html: '<b>' }),
    page('not-a-list', { at: null, snippet: 'a' }),
    page('hit-not-boolean', { at: null, snippet: [{ text: 'a', hit: 1 }] }),
    page('text-not-string', { at: null, snippet: [{ text: 1, hit: true }] }),
    page('part-extra-key', { at: null, snippet: [{ text: 'a', hit: true, html: '<b>' }] }),
    page('no-match', undefined),
  ])) as unknown as typeof fetch
  const hits = await searchPages('a', new AbortController().signal)
  expect(hits.map(hit => hit.id)).toEqual(['text', 'caption', 'zero'])
  expect(hits[1].match).toEqual({ at: 72.5, snippet: [] })
})
