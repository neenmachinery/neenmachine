import { expect, test } from 'bun:test'
import { mock } from 'node:test'

import { type MainSnapshot, watchMain } from '../src/pages/agentMainApi'
import { useMainThread } from '../src/pages/useMainThread'
import { replaceGlobals } from './globals'

const main = '/agent/api/main'
const events = `${main}/events`
const eventHeaders = { 'Content-Type': 'text/event-stream' }

function removeProperty(target: object, key: string) {
  const descriptor = Object.getOwnPropertyDescriptor(target, key)
  Reflect.deleteProperty(target, key)
  return () => { if (descriptor) Object.defineProperty(target, key, descriptor) }
}

test('main thread opens SSE and decodes a split UTF-8 delta without newer browser APIs', async () => {
  const stop = new AbortController()
  const frame = new TextEncoder().encode('id: 8\r\nevent: delta\r\ndata: {"message_key":"m","text":"café"}\r\n\r\n')
  const split = frame.indexOf(0xc3) + 1
  const restoreFetch = replaceGlobals({ fetch: async (url: string, options?: RequestInit) => {
    expect(url).toBe(events)
    expect(new Headers(options?.headers).get('Last-Event-ID')).toBe('7')
    const body = new ReadableStream({ start(controller) {
      controller.enqueue(frame.slice(0, split))
      controller.enqueue(frame.slice(split))
      controller.close()
    } })
    return new Response(body, { headers: eventHeaders })
  } })
  const restore = [removeProperty(AbortSignal, 'any'), removeProperty(AbortSignal, 'timeout'), removeProperty(globalThis, 'TextDecoderStream')]
  const received: unknown[] = []
  try {
    expect(AbortSignal.any).toBeUndefined()
    expect(AbortSignal.timeout).toBeUndefined()
    expect(globalThis.TextDecoderStream).toBeUndefined()
    await watchMain(7, stop.signal, () => received.push('opened'), (id, event) => {
      received.push([id, event])
      stop.abort()
    })
    expect(received).toEqual(['opened', [8, { type: 'delta', key: 'm', text: 'café' }]])
  } finally {
    stop.abort()
    restoreFetch()
    restore.forEach((undo) => undo())
  }
})

type Thread = ReturnType<typeof useMainThread>
async function withThread(fetch: (url: string, options?: RequestInit) => Response, check: (fixture: {
  thread: () => Thread; act: typeof import('react').act; tick: (ms: number) => Promise<void>; unmount: () => Promise<void>
}) => Promise<void>) {
  const { act, createElement } = await import('react')
  const { createRoot } = await import('react-dom/client')
  const win = Object.assign(new EventTarget(), { HTMLIFrameElement: class {} })
  const doc = Object.assign(new EventTarget(), { nodeType: 9, defaultView: win })
  const container = Object.assign(new EventTarget(), { nodeType: 1, tagName: 'DIV', ownerDocument: doc })
  const restore = replaceGlobals({ window: win, IS_REACT_ACT_ENVIRONMENT: true, fetch: async (url: string, options?: RequestInit) => fetch(url, options) })
  const root = createRoot(container as unknown as Element)
  let thread!: Thread
  function ThreadProbe() {
    thread = useMainThread(true)
    return null
  }
  let mounted = true
  async function unmount() {
    if (!mounted) return
    mounted = false
    await act(async () => root.unmount())
  }
  mock.timers.enable({ apis: ['setTimeout'] })
  try {
    await act(async () => root.render(createElement(ThreadProbe)))
    await check({ thread: () => thread, act, tick: (ms) => act(async () => { mock.timers.tick(ms) }), unmount })
  } finally {
    try { await unmount() } finally {
      mock.timers.reset()
      restore()
    }
  }
}

const snapshot = () => Response.json({
  conversation_id: 'main', last_event_id: 7, messages: [], has_older: false, approvals: [], warnings: [],
  status: { state: 'ready' }, queue: [], active: null,
} satisfies MainSnapshot)

function openStream() {
  let stream!: ReadableStreamDefaultController<Uint8Array>
  const body = new ReadableStream<Uint8Array>({ start(controller) { stream = controller } })
  return { response: new Response(body, { headers: eventHeaders }), stream }
}

test('main thread clears the initial load error after a snapshot and retries a failed stream open', async () => {
  const { response, stream } = openStream()
  const requests: string[] = []
  let failSnapshot = true
  let failStream = true
  try {
    await withThread((url) => {
      requests.push(url)
      if (url === main) {
        if (!failSnapshot) return snapshot()
        failSnapshot = false
      } else if (url === events) {
        if (!failStream) return response
        failStream = false
      }
      return new Response(null, { status: 503 })
    }, async ({ thread, tick }) => {
      expect(requests).toEqual([main])
      expect(thread().link).toBe('reconnecting')
      expect(thread().loadError).not.toBe('')

      await tick(1_000)
      expect(requests).toEqual([main, main, events])
      expect(thread().link).toBe('reconnecting')
      expect(thread().loadError).toBe('')

      await tick(1_999)
      expect(requests).toHaveLength(3)
      await tick(1)
      expect(requests).toEqual([main, main, events, events])
      expect(thread().link).toBe('live')
    })
  } finally {
    stream.close()
  }
})

for (const order of ['before', 'after'] as const) {
  test(`main thread does not retry a stream error ${order} owner cleanup`, async () => {
    const { response, stream } = openStream()
    let attempts = 0
    let signal: AbortSignal | null | undefined
    await withThread((url, options) => {
      if (url === main) return snapshot()
      attempts++
      signal = options?.signal
      return response
    }, async ({ thread, act, tick, unmount }) => {
      expect(thread().link).toBe('live')
      expect(signal?.aborted).toBe(false)
      if (order === 'after') {
        await unmount()
        expect(signal?.aborted).toBe(true)
      }
      await act(async () => stream.error(new TypeError('Load failed')))
      if (order === 'before') {
        expect(thread().link).toBe('reconnecting')
        await unmount()
      }
      await tick(15_000)
      expect(attempts).toBe(1)
    })
  })
}
