import { afterEach, expect, test } from 'bun:test'
import { QueryClient, QueryObserver } from '@tanstack/react-query'
import { type LibraryRow, type LibraryWindow, libraryWindowQuery } from '../src/pages/mediaApi'

// A fake library endpoint: `rows` newest first; each request waits until the test answers.
const row = (n: number, state: LibraryRow['state'] = 'imported'): LibraryRow => ({
  id: n.toString(16).padStart(32, '0'), title: `Film ${n}`, year: 2001, state, issue: null, version: 1,
  can_manual_import: false, link_state: 'ready', jellyfin_url: null,
})

type Pending = { url: URL; answer: (rows: LibraryRow[] | null) => void; signal?: AbortSignal | null }
const realFetch = globalThis.fetch
let pending: Pending[] = []
let wake: (() => void) | null = null
let cleanups: (() => void)[] = []

// Each barrier waits at most GUARD_MS; each test's own deadline is above it.
const GUARD_MS = 12_000
const TEST_MS = 20_000

function serve() {
  globalThis.fetch = ((input: string, init?: RequestInit) => new Promise<Response>((resolve, reject) => {
    const url = new URL(input, 'http://x')
    init?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
    pending.push({
      url,
      signal: init?.signal,
      answer: (rows) => {
        if (rows === null) { resolve(new Response('{}', { status: 503 })); return }
        const after = url.searchParams.get('library_after')
        const limit = Number(url.searchParams.get('limit') ?? 30)
        const start = after ? Number(after) : 0
        const items = rows.slice(start, start + limit)
        const next = start + limit < rows.length ? String(start + limit) : null
        resolve(Response.json({ review: { items: [], next_after: null }, library: { items, next_after: next }, jellyfin_home_url: null }))
      },
    })
    wake?.()
  })) as typeof fetch
}

async function request(): Promise<Pending> {
  if (!pending.length) {
    await new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => { wake = null; reject(new Error('no request')) }, GUARD_MS)
      wake = () => { clearTimeout(timer); wake = null; resolve() }
    })
  }
  return pending.shift() as Pending
}

function settled(observer: QueryObserver<LibraryWindow>, check: (w: LibraryWindow | undefined) => boolean) {
  const now = observer.getCurrentResult()
  if (!now.isFetching && check(now.data)) return Promise.resolve()
  return new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => { stop(); reject(new Error('window did not settle')) }, GUARD_MS)
    const stop = observer.subscribe((r) => { if (!r.isFetching && check(r.data)) { clearTimeout(timer); stop(); resolve() } })
  })
}

// Drain on pass or failure: stop observers, clear clients, answer every open request.
afterEach(() => {
  for (const cleanup of cleanups.splice(0)) cleanup()
  for (const open of pending.splice(0)) open.answer(null)
  globalThis.fetch = realFetch
  wake = null
})

function observe(size: { current: number }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const observer = new QueryObserver(client, libraryWindowQuery('library', size))
  const stop = observer.subscribe(() => {})
  cleanups.push(() => { stop(); client.clear() })
  return { client, observer }
}

const ids = (w: LibraryWindow | undefined) => (w?.items ?? []).map((r) => r.title)

test('a poll during More never lands in the larger window, and refresh keeps the window', async () => {
  serve()
  const size = { current: 30 }
  const { observer } = observe(size)
  let rows = Array.from({ length: 70 }, (_, n) => row(n))
  ;(await request()).answer(rows)
  await settled(observer, (w) => w?.items.length === 30)
  expect(observer.getCurrentResult().data?.next_after).toBe('30')

  void observer.refetch() // the poll starts with the old size
  const poll = await request()
  size.current = 60 // More
  void observer.refetch({ cancelRefetch: true })
  expect(poll.signal?.aborted).toBe(true)
  const more = await request()
  poll.answer(rows) // a late reply for the old size is dropped
  // The larger window is read again from its first row, never from the old cursor.
  expect(more.url.searchParams.get('library_after')).toBeNull()
  expect(more.url.searchParams.get('limit')).toBe('60')
  more.answer(rows)
  await settled(observer, (w) => w?.size === 60)
  expect(ids(observer.getCurrentResult().data)).toEqual(rows.slice(0, 60).map((r) => r.title))

  // A row changes in the first page: the refresh updates it and keeps all 60 rows.
  rows = [row(999, 'importing'), ...rows]
  void observer.refetch()
  ;(await request()).answer(rows)
  await settled(observer, (w) => w?.items[0]?.title === 'Film 999')
  expect(observer.getCurrentResult().data?.items).toHaveLength(60)
}, TEST_MS)

test('a failed More keeps the loaded rows; a mutation refetch during More reads the new size', async () => {
  serve()
  const size = { current: 30 }
  const { client, observer } = observe(size)
  const rows = Array.from({ length: 70 }, (_, n) => row(n))
  ;(await request()).answer(rows)
  await settled(observer, (w) => w?.items.length === 30)

  size.current = 60
  void observer.refetch({ cancelRefetch: true })
  ;(await request()).answer(null) // 503
  await settled(observer, () => observer.getCurrentResult().isError)
  const failed = observer.getCurrentResult()
  expect(failed.data?.items).toHaveLength(30) // rows stay; More shows a local Retry
  expect(failed.data?.size).toBe(30)

  void observer.refetch({ cancelRefetch: true }) // Retry
  const retry = await request()
  void client.invalidateQueries({ queryKey: ['media', 'library'] }) // a mutation lands meanwhile
  expect(retry.signal?.aborted).toBe(true)
  const after = await request()
  expect(after.url.searchParams.get('limit')).toBe('60')
  after.answer(rows)
  await settled(observer, (w) => w?.size === 60)
  expect(observer.getCurrentResult().data?.items).toHaveLength(60)
}, TEST_MS)

test('a window over the server page limit follows its own cursor inside one read', async () => {
  serve()
  const { observer } = observe({ current: 130 })
  const rows = Array.from({ length: 200 }, (_, n) => row(n))
  const first = await request()
  expect(first.url.searchParams.get('limit')).toBe('100')
  first.answer(rows)
  const second = await request()
  expect([second.url.searchParams.get('library_after'), second.url.searchParams.get('limit')]).toEqual(['100', '30'])
  second.answer(rows)
  await settled(observer, (w) => w?.size === 130)
  expect(observer.getCurrentResult().data?.items).toHaveLength(130)
  expect(observer.getCurrentResult().data?.next_after).toBe('130')
}, TEST_MS)
