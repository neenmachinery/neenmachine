import { expect, test } from 'bun:test'
import { QueryClient, QueryClientProvider, QueryObserver } from '@tanstack/react-query'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import type { LoaderFunctionArgs } from 'react-router'
import { loadLibrary } from '../src/pages/pagesLibrary'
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

// A server whose library reads are counted and answered when `answer` is called.
function server() {
  const reads: string[] = []
  const waiting: (() => void)[] = []
  const saved = globalThis.fetch
  globalThis.fetch = (async (input: string) => {
    reads.push(new URL(input, 'http://x.invalid').pathname)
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
    function Probe() { shown = usePages(); return null }
    try {
      expect(loadLibrary(args('http://x.invalid/pages'), client)).toBeNull()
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
    expect(loadLibrary(args('http://x.invalid/pages'), client)).toBeNull()
    stop()
    client.clear()
    client.setQueryData(['pages'], [])
    expect(loadLibrary(args('http://x.invalid/pages'), client)).toBeNull()
    expect(net.reads).toEqual([])
  } finally {
    client.clear()
    net.close()
  }
})
