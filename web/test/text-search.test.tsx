import { expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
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
const { useTextSearch, maxTextQuery } = await import('../src/pages/pagesQuery')

const page = (id: string) => ({
  id, title: id, url: `https://pages.test:10000/p/${id}/`, updated_at: '2026-12-09T00:00:00Z', version: 1, size: 1, file_count: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null,
  cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null, match: { at: null, snippet: [{ text: id, hit: true }] },
})

const hit = async (q: string) => Response.json([page(q)])
// Mounts the hook with a server that answers each q (by default with one hit named after it); `show(box, url)` renders
// it again.
async function mount(answer = hit) {
  const asked: string[] = []
  const saved = globalThis.fetch
  globalThis.fetch = (async (input: string) => {
    const q = new URL(input, 'http://x.invalid').searchParams.get('q')!
    asked.push(q)
    return answer(q)
  }) as typeof fetch
  const client = new QueryClient()
  const root = createRoot(container as unknown as Element)
  let last: ReturnType<typeof useTextSearch> | undefined
  function Probe({ box, url }: { box: string; url: string }) { last = useTextSearch(box, url); return null }
  const show = async (box: string, url: string) => {
    await act(async () => root.render(<QueryClientProvider client={client}><Probe box={box} url={url} /></QueryClientProvider>))
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
    return { state: last!.state, hits: last!.hits.map(hit => hit.id) }
  }
  const close = () => { act(() => root.unmount()); client.clear(); globalThis.fetch = saved }
  return { asked, show, close }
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

test('a q longer than the server takes is never sent; the limit itself is', async () => {
  const { asked, show, close } = await mount()
  try {
    const long = 'x'.repeat(maxTextQuery + 1)
    expect(await show(long, long)).toEqual({ state: 'long', hits: [] })
    const most = 'x'.repeat(maxTextQuery)
    expect(await show(most, most)).toEqual({ state: 'answer', hits: [most] })
    expect(asked).toEqual([most])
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
