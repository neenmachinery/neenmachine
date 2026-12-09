import { expect, test } from 'bun:test'
import { mock } from 'node:test'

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

async function withThread(fetch: (url: string) => Response, check: (fixture: {
  win: EventTarget; logs: unknown[][]; thread: () => ReturnType<typeof import('../src/pages/useAgentThread').useAgentThread>
  act: typeof import('react').act; tick: (ms: number) => Promise<void>
}) => Promise<void>) {
  const { act, createElement } = await import('react')
  const { createRoot } = await import('react-dom/client')
  const { useAgentThread } = await import('../src/pages/useAgentThread')
  const win = Object.assign(new EventTarget(), { HTMLIFrameElement: class {} })
  const doc = Object.assign(new EventTarget(), { nodeType: 9, defaultView: win })
  const container = Object.assign(new EventTarget(), { nodeType: 1, tagName: 'DIV', ownerDocument: doc })
  const saved = { fetch: globalThis.fetch, window: globalThis.window, IS_REACT_ACT_ENVIRONMENT: Reflect.get(globalThis, 'IS_REACT_ACT_ENVIRONMENT') }
  const error = console.error
  const logs: unknown[][] = []
  Object.assign(globalThis, { window: win, IS_REACT_ACT_ENVIRONMENT: true, fetch: async (url: string) => fetch(url) })
  const root = createRoot(container as unknown as Element)
  let thread!: ReturnType<typeof useAgentThread>
  function Page() {
    thread = useAgentThread(row.id, { engine() {}, approval() {}, reconnect() {}, changed() {} })
    return null
  }
  mock.timers.enable({ apis: ['setTimeout'] })
  console.error = (...args) => { logs.push(args) }
  try {
    await act(async () => root.render(createElement(Page)))
    await check({ win, logs, thread: () => thread, act, tick: (ms) => act(async () => { mock.timers.tick(ms) }) })
  } finally {
    await act(async () => root.unmount())
    mock.timers.reset()
    Object.assign(globalThis, saved)
    console.error = error
  }
}

const snapshot = () => Response.json({ ...row, last_event_id: 7, messages: [], approvals: [] })
function openStream() {
  let stream!: ReadableStreamDefaultController
  const body = new ReadableStream({ start(controller) { stream = controller } })
  return { response: new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }), stream }
}

for (const order of ['after', 'before']) {
  test(`a stream error ${order} pagehide is not reported`, async () => {
    const { response, stream } = openStream()
    await withThread((url) => url.endsWith('/events') ? response : snapshot(), async ({ win, logs, thread, act, tick }) => {
      expect(thread().connected).toBe(true)
      const hide = () => win.dispatchEvent(new Event('pagehide'))
      if (order === 'after') hide()
      // Let the rejection reach the hook before dispatching pagehide.
      await act(async () => stream.error(new TypeError('Load failed')))
      if (order === 'before') hide()
      await tick(1_000)
      expect(logs).toEqual([])
      expect(thread().loadError).toBe('')
    })
  })
}

for (const step of ['snapshot', 'stream']) {
  test(`${step} logs only changed failures until that step succeeds`, async () => {
    let status = 503
    let requests = 0
    const { response, stream } = openStream()
    const expected = `${step}: request failed (503)`
    const entry = [`[agent] ${expected}`]
    await withThread((url) => {
      const actualStep = url.endsWith('/events') ? 'stream' : 'snapshot'
      if (actualStep === step) {
        requests++
        if (status !== 200) return new Response(null, { status })
      }
      return actualStep === 'stream' ? response : snapshot()
    }, async ({ logs, thread, act, tick }) => {
      await tick(1_000)
      expect(thread().loadError).toBe(expected)
      expect(logs).toEqual([entry])
      await tick(1_000)
      await tick(1_000)
      expect(requests).toBe(2)
      expect(logs).toEqual([entry])

      status = 502
      await tick(3_000)
      await tick(1_000)
      expect(logs).toEqual([entry, [`[agent] ${step}: request failed (502)`]])
      status = 503
      await tick(7_000)
      await tick(1_000)
      expect(logs.at(-1)).toEqual(entry)

      status = 200
      await tick(15_000)
      expect(thread().connected).toBe(true)
      expect(thread().loadError).toBe('')
      const reported = logs.length
      // For stream, fail the newly opened body with the same message as the last failed request.
      await act(async () => stream.error(new Error('request failed (503)')))
      if (step === 'snapshot') {
        status = 503
        await tick(2_000)
      }
      await tick(1_000)
      expect(thread().loadError).toBe(expected)
      expect(logs.slice(reported).filter(([message]) => message === entry[0])).toEqual([entry])
    })
  })
}
