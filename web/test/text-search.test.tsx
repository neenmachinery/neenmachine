import { expect, test } from 'bun:test'
import { focusManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act } from 'react'
import { createRoot } from 'react-dom/client'

// Just enough DOM for react-dom to mount a component that renders nothing.
const listen = { addEventListener() {}, removeEventListener() {} }
const doc: Record<string, unknown> = { nodeType: 9, ...listen }
const container = { nodeType: 1, nodeName: 'DIV', tagName: 'DIV', ownerDocument: doc, ...listen }
doc.documentElement = container
doc.defaultView = { event: undefined, document: doc, HTMLIFrameElement: class {}, ...listen }
Object.assign(globalThis, { window: doc.defaultView, IS_REACT_ACT_ENVIRONMENT: true })
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { onLine: true } })
const { useTextSearch, maxTextQuery, pageWrites, usePages, usePageState, useUnsavedOpens } = await import('../src/pages/pagesQuery')

const page = (id: string, version = 1) => ({
  id, title: id, url: `https://pages.test:10000/p/${id}/`, updated_at: '2026-12-09T00:00:00Z', version, size: 1, file_count: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null,
  cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null, match: { at: null, snippet: [{ text: id, hit: true }] },
})

type Answer = (q: string, request: { url: URL; method: string }) => Promise<Response>
const hit: Answer = async q => Response.json([page(q)])
// Mounts the hook with a server that answers each request (by default a search with one hit named after its q);
// `show(box, url)` renders it again and returns once every answer the server gave has reached the hook.
async function mount(answer = hit) {
  const asked: string[] = []
  let open = 0
  const saved = globalThis.fetch
  globalThis.fetch = (async (input: string, init?: RequestInit) => {
    const url = new URL(input, 'http://x.invalid')
    const q = url.searchParams.get('q')
    if (q !== null) asked.push(q)
    open++
    try { return await answer(q ?? '', { url, method: init?.method ?? 'GET' }) } finally { open-- }
  }) as typeof fetch
  const client = new QueryClient()
  const root = createRoot(container as unknown as Element)
  let last: ReturnType<typeof useTextSearch> | undefined
  function Probe({ box, url }: { box: string; url: string }) { last = useTextSearch(box, url); return null }
  // The server's answers are in once no request runs that the server has already answered. TanStack tells React on
  // its next timer turn (notifyManager), so one more turn renders them.
  const turn = () => act(() => new Promise(resolve => setTimeout(resolve, 0)))
  const settle = async () => {
    for (let turns = 0; client.isFetching() > open; turns++) {
      if (turns > 1000) throw new Error('the hook never took the answer')
      await turn()
    }
    await turn()
  }
  const show = async (box: string, url: string) => {
    await act(async () => root.render(<QueryClientProvider client={client}><Probe box={box} url={url} /></QueryClientProvider>))
    await settle()
    return { state: last!.state, hits: last!.hits.map(hit => hit.id) }
  }
  const hide = () => act(() => root.render(<QueryClientProvider client={client}>{null}</QueryClientProvider>))
  const close = () => { act(() => root.unmount()); client.clear(); globalThis.fetch = saved }
  return { asked, client, show, hide, settle, current: () => last!, close }
}

test('hits are only ever for the trimmed box text, and a request waits for the URL to have it', async () => {
  const { asked, show, close } = await mount()
  try {
    expect(await show(' ab ', 'ab')).toEqual({ state: 'answer', hits: ['ab'] })
    // Typing ahead of the URL: no request, and the answer for `ab` is not shown for `abc`.
    expect(await show('abc', 'ab')).toEqual({ state: 'waiting', hits: [] })
    expect(asked).toEqual(['ab'])
    expect(await show('abc', 'abc')).toEqual({ state: 'answer', hits: ['abc'] })
    expect(asked).toEqual(['ab', 'abc'])
  } finally { close() }
})

test('a q longer than the server takes is never sent; the limit itself is, counted in characters as the server does', async () => {
  const { asked, show, current, close } = await mount()
  try {
    const long = 'x'.repeat(maxTextQuery + 1)
    expect(await show(long, long)).toEqual({ state: 'long', hits: [] })
    const most = 'x'.repeat(maxTextQuery)
    expect(await show(most, most)).toEqual({ state: 'answer', hits: [most] })
    // 110 characters, 210 UTF-16 units: the server takes it.
    const emoji = `marmalade ${'🍊'.repeat(100)}`
    expect(await show(emoji, emoji)).toEqual({ state: 'answer', hits: [emoji] })
    const emojiLong = '🍊'.repeat(maxTextQuery + 1)
    expect(await show(emojiLong, emojiLong)).toEqual({ state: 'long', hits: [] })
    expect(asked).toEqual([most, emoji])
    // The note gives the length the same way.
    expect(current().length).toBe(maxTextQuery + 1)
  } finally { close() }
})

test('this q again after its search failed shows waiting, not the old failure, until its own answer', async () => {
  let fail = true
  let release = () => {}
  const { show, close } = await mount(async q => {
    if (fail) return new Response('down', { status: 502 })
    await new Promise<void>(resolve => { release = resolve })
    return hit(q)
  })
  try {
    expect((await show('ab', 'ab')).state).toBe('failed')
    fail = false
    expect((await show('', '')).state).toBe('off')
    // Typed again, the URL not yet there: the saved failure does not show.
    expect(await show('ab', '')).toEqual({ state: 'waiting', hits: [] })
    expect(await show('ab', 'ab')).toEqual({ state: 'waiting', hits: [] })
    release()
    expect(await show('ab', 'ab')).toEqual({ state: 'answer', hits: ['ab'] })
  } finally { close() }
})

test('a retry from the alert keeps the failure, busy, until its answer is in', async () => {
  let fail = true
  let release = () => {}
  const { show, current, settle, close } = await mount(async q => {
    if (fail) return new Response('down', { status: 502 })
    await new Promise<void>(resolve => { release = resolve })
    return hit(q, { url: new URL('http://x.invalid'), method: 'GET' })
  })
  try {
    expect((await show('ab', 'ab')).state).toBe('failed')
    fail = false
    let retried: Promise<unknown> | undefined
    await act(async () => { retried = current().retry() })
    expect(await show('ab', 'ab')).toEqual({ state: 'failed', hits: [] })
    expect(current().retrying).toBe(true)
    release()
    await act(async () => { await retried })
    await settle()
    expect({ state: current().state, hits: current().hits.map(hit => hit.id), retrying: current().retrying })
      .toEqual({ state: 'answer', hits: ['ab'], retrying: false })
  } finally { close() }
})

test('after a page write, a saved search answer is never shown as current', async () => {
  // The restore takes `radar` out of the page.
  let restored = false
  const { show, hide, client, close } = await mount(async (q, { url, method }) => {
    if (method === 'POST' && url.pathname.endsWith('/versions/1/restore')) { restored = true; return Response.json(page('kalman', 3)) }
    return Response.json(q === 'radar' && !restored ? [page('kalman', 2)] : [])
  })
  try {
    expect(await show('radar', 'radar')).toEqual({ state: 'answer', hits: ['kalman'] })
    // The library goes (the reader opens), the page is restored there, and the library shows again.
    await hide()
    await act(async () => { await pageWrites(client).mutationFn({ restore: page('kalman', 2), version: 1, ifCurrent: 2 }) })
    expect(restored).toBe(true)
    expect(await show('radar', 'radar')).toEqual({ state: 'answer', hits: [] })
  } finally { close() }
})

test('back to this tab, a saved search answer is read again, however young: another tab may have changed the page', async () => {
  // Another tab restores the page without `radar`, a few seconds after this tab's answer (within its staleTime).
  let elsewhere = false
  const { asked, show, close } = await mount(async q => Response.json(q === 'radar' && !elsewhere ? [page('kalman', 2)] : []))
  try {
    expect(await show('radar', 'radar')).toEqual({ state: 'answer', hits: ['kalman'] })
    await act(async () => focusManager.setFocused(false))
    elsewhere = true
    await act(async () => focusManager.setFocused(true))
    expect(await show('radar', 'radar')).toEqual({ state: 'answer', hits: [] })
    expect(asked).toEqual(['radar', 'radar'])
  } finally { focusManager.setFocused(undefined); close() }
})

test('a successful pages read clears the unsaved open even when the server saved it before the response failed', async () => {
  const first = page('kalman')
  const opened = { ...first, last_opened_at: '2026-12-10T00:00:00Z' }
  let serverPage: typeof first | typeof opened = first
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (url === '/artifacts/api/pages/kalman' && init?.method === 'PATCH') {
      serverPage = opened
      throw new TypeError('connection lost after commit')
    }
    if (url === '/artifacts/api/pages') return Response.json([serverPage])
    throw new Error(`unexpected request: ${url}`)
  }) as typeof fetch
  const client = new QueryClient()
  const root = createRoot(container as unknown as Element)
  let library: ReturnType<typeof usePages>['query']
  let open: ReturnType<typeof usePageState>['mutateAsync']
  let unsaved: ReturnType<typeof useUnsavedOpens>
  function Probe() {
    library = usePages().query
    open = usePageState().mutateAsync
    unsaved = useUnsavedOpens()
    return null
  }
  const turn = () => new Promise(resolve => setTimeout(resolve, 0))
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>))
    await act(async () => { await library.refetch(); await turn() })
    await act(async () => {
      await expect(open({ page: first, change: { opened: true } })).rejects.toThrow('connection lost after commit')
      await turn()
    })
    expect(unsaved!.has(first.id)).toBe(true)
    await act(async () => {
      const result = await library.refetch({ throwOnError: true })
      expect(result.data?.[0]?.last_opened_at).toBe(opened.last_opened_at)
    })
    await act(turn)
    expect(unsaved!.has(first.id)).toBe(false) // The Continue tile must no longer say "open not saved".
  } finally { act(() => root.unmount()); client.clear() }
})
