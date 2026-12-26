import { expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider, QueryObserver } from '@tanstack/react-query'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import type { LoaderFunctionArgs } from 'react-router'
import { type LibraryRead, loadLibrary } from '../src/pages/pagesLibrary'
import { usePages } from '../src/pages/pagesQuery'
import { useGlobals } from './globals'

// Just enough DOM for react-dom to mount a component that renders nothing.
const listen = { addEventListener() {}, removeEventListener() {} }
const doc: Record<string, unknown> = { nodeType: 9, ...listen }
const container = { nodeType: 1, nodeName: 'DIV', tagName: 'DIV', ownerDocument: doc, ...listen }
doc.documentElement = container
doc.defaultView = { event: undefined, document: doc, HTMLIFrameElement: class {}, ...listen }
useGlobals({ window: doc.defaultView, navigator: { onLine: true }, IS_REACT_ACT_ENVIRONMENT: true })

const args = (url: string) => ({ request: new Request(url), params: {} }) as unknown as LoaderFunctionArgs
const turn = () => act(() => new Promise(resolve => setTimeout(resolve, 0)))

// A server whose library reads are counted and answered when `answer` is called, or at once with a 500 when it fails.
function server({ fails = false } = {}) {
  const reads: string[] = []
  const waiting: (() => void)[] = []
  const saved = globalThis.fetch
  globalThis.fetch = (async (input: string) => {
    reads.push(new URL(input, 'http://x.invalid').pathname)
    if (fails) return Response.json({ detail: 'down' }, { status: 500 })
    await new Promise<void>(resolve => waiting.push(resolve))
    return Response.json([])
  }) as typeof fetch
  return { reads, answer: () => waiting.splice(0).forEach(resolve => resolve()), close: () => { globalThis.fetch = saved } }
}

test('the route loader starts the library read once, and the page mounting during or after it reads no more', async () => {
  for (const mountWhile of ['in flight', 'answered'] as const) {
    const net = server()
    const client = new QueryClient()
    const root = createRoot(container as unknown as Element)
    let shown: ReturnType<typeof usePages> | undefined
    const route = loadLibrary(args('http://x.invalid/pages'), client) as LibraryRead
    function Probe() { shown = usePages(true, route); return null }
    try {
      expect(route).toEqual({ started: true })
      expect(net.reads).toEqual(['/artifacts/api/pages'])
      if (mountWhile === 'answered') { net.answer(); await turn() }
      await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>))
      net.answer()
      for (let turns = 0; !shown?.query.isSuccess; turns++) {
        if (turns > 1000) throw new Error('the page never took the answer')
        await turn()
      }
      expect(net.reads).toEqual(['/artifacts/api/pages'])
    } finally {
      act(() => root.unmount())
      client.clear()
      net.close()
    }
  }
})

test('a cached or watched library and an old ?id= link start no read', async () => {
  const net = server()
  const client = new QueryClient()
  try {
    expect(loadLibrary(args('http://x.invalid/pages?id=a%20b'), client)).toMatchObject({ status: 302 })
    // The palette watches the same key before any text is typed: it has no data, and the page's own rules apply.
    const palette = new QueryObserver(client, { queryKey: ['pages'], enabled: false, queryFn: () => [] })
    const stop = palette.subscribe(() => {})
    expect(loadLibrary(args('http://x.invalid/pages'), client)).toEqual({ started: false })
    stop()
    client.clear()
    client.setQueryData(['pages'], [])
    expect(loadLibrary(args('http://x.invalid/pages'), client)).toEqual({ started: false })
    expect(net.reads).toEqual([])
  } finally {
    client.clear()
    net.close()
  }
})

test('a library read that fails before the page mounts is read once per visit, and other watchers read it again', async () => {
  const net = server({ fails: true })
  const client = new QueryClient()
  const root = createRoot(container as unknown as Element)
  let shown: ReturnType<typeof usePages> | undefined
  const settle = async () => {
    for (let turns = 0; !shown?.query.isError; turns++) {
      if (turns > 1000) throw new Error('the library never failed')
      await turn()
    }
  }
  const visit = async () => {
    const route = loadLibrary(args('http://x.invalid/pages'), client) as LibraryRead
    for (let turns = 0; client.getQueryState(['pages'])?.status !== 'error'; turns++) {
      if (turns > 1000) throw new Error('the loader read never failed')
      await turn()
    }
    function Page() { shown = usePages(true, route); return null }
    await act(async () => root.render(<QueryClientProvider client={client}><Page /></QueryClientProvider>))
    await settle()
    await turn()
  }
  try {
    await visit()
    expect(net.reads).toEqual(['/artifacts/api/pages'])
    // Leaving and coming back reads the failed list once more, as the page alone did.
    await act(async () => root.render(<QueryClientProvider client={client}>{null}</QueryClientProvider>))
    await visit()
    expect(net.reads).toEqual(['/artifacts/api/pages', '/artifacts/api/pages'])
    // A watcher outside the route keeps the library's own rule: it reads a failed list again when it mounts.
    function Other() { shown = usePages(); return null }
    shown = undefined
    await act(async () => root.render(<QueryClientProvider client={client}><Other /></QueryClientProvider>))
    for (let turns = 0; net.reads.length < 3; turns++) {
      if (turns > 1000) throw new Error('the other watcher never read again')
      await turn()
    }
    await settle()
    expect(net.reads).toHaveLength(3)
  } finally {
    act(() => root.unmount())
    client.clear()
    net.close()
  }
})
