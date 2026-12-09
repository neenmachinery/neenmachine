import { expect, test } from 'bun:test'
import { pageList } from '../src/pages/pagesApi'

const page = {
  id: 'a', title: 'A', url: 'https://pages.test:10000/p/a/', updated_at: '2026-12-01T00:00:00Z', size: 1, file_count: 1, version: 1,
  subtitle: null, kind: 'lesson', tags: ['math'], duration_sec: null, reading_time_min: 3, author: null, source_ticket: null, cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null,
}

test('a malformed page row is dropped and the valid rows stay', () => {
  const rows = [page, { ...page, id: 'b', kind: 'movie' }, { ...page, id: 'c', cover_url: 'https://elsewhere/x.png' }, null, { ...page, id: 'd' }]
  expect(pageList(rows).map(row => row.id)).toEqual(['a', 'd'])
})
