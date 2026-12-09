import { expect, test } from 'bun:test'
import { listConversations, readConversation, readEngine, watchEvents } from '../src/pages/agentApi'

const row = { id: 'inbox', title: 'inbox', running: false, updated_at: '2026-12-09', archived_at: null }

function removeProperty(target: object, key: string) {
  const descriptor = Object.getOwnPropertyDescriptor(target, key)
  Reflect.deleteProperty(target, key)
  return () => { if (descriptor) Object.defineProperty(target, key, descriptor) }
}

test('agent opens the stream and receives a delta without newer browser APIs', async () => {
  const restore = [removeProperty(AbortSignal, 'any'), removeProperty(AbortSignal, 'timeout'), removeProperty(globalThis, 'TextDecoderStream')]
  const fetch = globalThis.fetch
  const stop = new AbortController()
  const paths: string[] = []
  const frame = new TextEncoder().encode('id: 8\r\nevent: delta\r\ndata: {"message_key":"m","text":"café"}\r\n\r\n')
  const split = frame.indexOf(0xc3) + 1
  globalThis.fetch = (async (url: string, options?: RequestInit) => {
    paths.push(url)
    if (url === '/agent/api/status') return Response.json({ engine: 'ready' })
    if (url === '/agent/api/conversations?archived=false') return Response.json({ conversations: [{ ...row, preview: '', pending_approvals: 0 }] })
    if (url === '/agent/api/conversations/inbox') return Response.json({ ...row, last_event_id: 7, messages: [], approvals: [] })
    if (url === '/agent/api/conversations/inbox/events' && new Headers(options?.headers).get('Last-Event-ID') === '7') {
      return new Response(new ReadableStream({ start(controller) {
        controller.enqueue(frame.slice(0, split))
        controller.enqueue(frame.slice(split))
        controller.close()
      } }), { headers: { 'Content-Type': 'text/event-stream' } })
    }
    return new Response(null, { status: 404 })
  }) as typeof fetch
  let opened = false
  const deltas: string[] = []
  let failure: unknown
  try {
    if (AbortSignal.any || AbortSignal.timeout || globalThis.TextDecoderStream) throw new Error('browser APIs were not removed')
    await readEngine(stop.signal)
    const [selected] = await listConversations(false, '', stop.signal)
    const snapshot = await readConversation(selected.id, stop.signal)
    await watchEvents(selected.id, snapshot.last_event_id, stop.signal, () => { opened = true }, (id, event) => {
      if (event.type === 'delta') deltas.push(`${id}: ${event.text}`)
      stop.abort()
    })
  } catch (cause) { failure = cause } finally {
    stop.abort()
    globalThis.fetch = fetch
    restore.forEach((undo) => undo())
  }
  expect(opened, `stream opened after ${paths.join(', ') || 'no requests'}; failure: ${failure ?? 'none'}`).toBe(true)
  expect(deltas).toEqual(['8: café'])
})

test('a failed list request shows its step and message by the composer and is logged once', async () => {
  const { createElement } = await import('react')
  const { renderToStaticMarkup } = await import('react-dom/server')
  const { MemoryRouter } = await import('react-router')
  const { AgentThread } = await import('../src/pages/AgentThread')
  // The unchanged base has no formatter; its composer must still reach the markup assertion.
  const api = await import('../src/pages/agentApi')
  const fetch = globalThis.fetch
  const error = console.error
  const logs: unknown[][] = []
  globalThis.fetch = (async () => new Response(null, { status: 503 })) as unknown as typeof fetch
  console.error = (...args) => { logs.push(args) }
  try {
    const listError = await listConversations(false, '', new AbortController().signal).then(
      () => '', (cause) => api.connectionFailure?.('list', cause) ?? cause.message,
    )
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(AgentThread, {
      id: null, engine: 'ready', checking: false, listError, statusError: '',
      approvals: { pending: [], settled: new Map(), busy: new Set(), error: '', readError: '', refresh() {}, receive() {}, async decide() {} },
      drafts: { drafts: new Map(), pending: { current: new Set() }, set() {} },
      check() {}, updateStatus() {}, changed() {}, onFirstSend() {},
    })))
    expect(html).toMatch(/role="status"><p class="agent-error">list: request failed \(503\)<\/p>.*class="agent-compose"/)
    expect(logs).toEqual([['[agent] list: request failed (503)']])
  } finally {
    globalThis.fetch = fetch
    console.error = error
  }
})

test('a stream error after pagehide is not reported', async () => {
  const { act, createElement } = await import('react')
  const { createRoot } = await import('react-dom/client')
  const { useAgentThread } = await import('../src/pages/useAgentThread')
  const win = Object.assign(new EventTarget(), { HTMLIFrameElement: class {} })
  const doc = Object.assign(new EventTarget(), { nodeType: 9, defaultView: win })
  const container = Object.assign(new EventTarget(), { nodeType: 1, tagName: 'DIV', ownerDocument: doc })
  const saved = { window: globalThis.window, IS_REACT_ACT_ENVIRONMENT: Reflect.get(globalThis, 'IS_REACT_ACT_ENVIRONMENT') }
  const fetch = globalThis.fetch
  const error = console.error
  const logs: unknown[][] = []
  let stream!: ReadableStreamDefaultController
  const body = new ReadableStream({ start(controller) { stream = controller } })
  globalThis.fetch = (async (url: string) => url.endsWith('/events')
    ? new Response(body, { headers: { 'Content-Type': 'text/event-stream' } })
    : Response.json({ ...row, last_event_id: 7, messages: [], approvals: [] })) as typeof fetch
  Object.assign(globalThis, { window: win, IS_REACT_ACT_ENVIRONMENT: true })
  const root = createRoot(container as unknown as Element)
  let thread!: ReturnType<typeof useAgentThread>
  function Page() {
    thread = useAgentThread(row.id, { engine() {}, approval() {}, reconnect() {}, changed() {} })
    return null
  }
  try {
    await act(async () => root.render(createElement(Page)))
    expect(thread.connected).toBe(true)
    console.error = (...args) => { logs.push(args) }
    await act(async () => {
      win.dispatchEvent(new Event('pagehide'))
      stream.error(new TypeError('Load failed'))
    })
    expect(logs).toEqual([])
    expect(thread.loadError).toBe('')
  } finally {
    await act(async () => root.unmount())
    Object.assign(globalThis, saved, { fetch })
    console.error = error
  }
})
