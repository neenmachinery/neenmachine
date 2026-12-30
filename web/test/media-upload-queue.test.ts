import { afterEach, expect, test } from 'bun:test'
import { abortUploadByClient, UploadHttpError, type UploadSession } from '../src/pages/mediaApi'
import { createUploadQueue, type UploadApi, type UploadQueue } from '../src/pages/mediaUpload'

type Deferred<T> = { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void }
function deferred<T>(): Deferred<T> {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

// Each barrier waits at most GUARD_MS; each test's own deadline is above it.
const GUARD_MS = 12_000
const TEST_MS = 20_000
const queues: UploadQueue[] = []
const realFetch = globalThis.fetch

// Drain on pass or failure: abort every transfer a test started.
afterEach(() => {
  for (const queue of queues.splice(0)) queue.stop()
  globalThis.fetch = realFetch
})

function makeQueue(...args: Parameters<typeof createUploadQueue>) {
  const queue = createUploadQueue(...args)
  queues.push(queue)
  return queue
}

const session = (id: string, offset = 0, state: UploadSession['state'] = 'receiving'): UploadSession => ({
  id, state, size: 3, offset, expires_at: '', candidate_id: state === 'complete' ? 'c'.repeat(32) : null,
})

// Every server call waits for the test to answer it, in order.
function fakeApi() {
  const calls: { op: string; args: unknown[]; reply: Deferred<unknown> }[] = []
  const waiters: (() => void)[] = []
  const call = (op: string) => (...args: unknown[]) => {
    const reply = deferred<unknown>()
    calls.push({ op, args, reply })
    for (const w of waiters.splice(0)) w()
    return reply.promise
  }
  const api = {
    createUpload: call('create'),
    readUpload: call('read'),
    completeUpload: call('complete'),
    abortUploadByClient: call('abortClient'),
    sendChunk: (id: string, blob: Blob, offset: number, opts: { signal: AbortSignal }) => {
      const p = call('chunk')(id, blob, offset)
      return new Promise((resolve, reject) => {
        opts.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
        p.then(resolve, reject)
      })
    },
  } as unknown as UploadApi
  // Woken by each new call; one hang guard per wait, no polling.
  const next = async (op: string, at: number) => {
    if (calls.length <= at) {
      await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => {
          waiters.splice(waiters.indexOf(wake) >>> 0, 1)
          reject(new Error(`no ${op} call #${at}; saw ${calls.map((c) => c.op).join(',')}`))
        }, GUARD_MS)
        const wake = () => { if (calls.length > at) { clearTimeout(timer); resolve() } else waiters.push(wake) }
        waiters.push(wake)
      })
    }
    expect(calls[at].op).toBe(op)
    return calls[at]
  }
  return { api, calls, next }
}

const noSleep = (_ms: number, signal?: AbortSignal) =>
  signal?.aborted ? Promise.reject(new DOMException('aborted', 'AbortError')) : Promise.resolve()

function until(queue: UploadQueue, check: () => boolean) {
  if (check()) return Promise.resolve()
  return new Promise<void>((resolve, reject) => {
    const stop = queue.subscribe(() => { if (check()) { cleanup(); resolve() } })
    const timer = setTimeout(() => { cleanup(); reject(new Error('queue did not settle')) }, GUARD_MS)
    function cleanup() { stop(); clearTimeout(timer) }
  })
}

const file = () => new File(['abc'], 'Clip (2020).mkv')

test('cancel during admission is settled by the UUID after the create returns', async () => {
  const { api, calls, next } = fakeApi()
  const queue = makeQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const create = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
  create.reply.resolve(session('s1'))
  const abort = await next('abortClient', 1)
  expect(abort.args).toEqual([create.args[0]])
  expect(queue.get()).toHaveLength(1) // still settling
  abort.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'abortClient'])
}, TEST_MS)

test('a lost create reply is canceled by the same UUID; a fenced UUID also confirms', async () => {
  const { api, calls, next } = fakeApi()
  const queue = makeQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  first.reply.reject(new TypeError('network')) // the server may or may not have it
  const abort = await next('abortClient', 1)
  expect(abort.args).toEqual([first.args[0]])
  abort.reply.reject(new UploadHttpError(410, 'upload_canceled', '', null, null))
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'abortClient'])
}, TEST_MS)

test('a lost cancel reply keeps the row and retries the same UUID; past its window it offers Retry', async () => {
  const { api, calls, next } = fakeApi()
  let clock = 0
  const queue = makeQueue(() => {}, { api, sleep: noSleep, now: () => clock })
  queue.add([file()])
  const create = await next('create', 0)
  create.reply.reject(new UploadHttpError(507, 'space_reserve', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'blocked')
  queue.cancel(queue.get()[0].key)
  const first = await next('abortClient', 1)
  first.reply.reject(new TypeError('network')) // the 204 was lost
  const second = await next('abortClient', 2)
  expect(second.args).toEqual([create.args[0]])
  expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
  clock += 11 * 60 * 1000 // the cancel window passes with no confirmation
  second.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  await until(queue, () => queue.get()[0]?.error === 'Cancel not confirmed')
  expect(queue.get().map((i) => [i.phase, i.settling])).toEqual([['failed', false]])
  queue.retry(queue.get()[0].key)
  const again = await next('abortClient', 3)
  expect(again.args).toEqual([create.args[0]])
  again.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'abortClient', 'abortClient', 'abortClient'])
}, TEST_MS)

test('cancel that loses to the finish shows the row as added and deletes nothing', async () => {
  const { api, calls, next } = fakeApi()
  const done: (string | null)[] = []
  const queue = makeQueue((id) => done.push(id), { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.reject(new UploadHttpError(507, 'space_reserve', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'blocked')
  queue.cancel(queue.get()[0].key)
  ;(await next('abortClient', 2)).reply.reject(new UploadHttpError(409, 'already_complete', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'added')
  expect(queue.get().map((i) => [i.phase, i.error, i.settling])).toEqual([['added', null, false]])
  expect(done).toEqual([null]) // the library refreshes to show the added file
  queue.dismiss(queue.get()[0].key)
  expect(queue.get()).toHaveLength(0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'chunk', 'abortClient'])
}, TEST_MS)

test('cancel while finishing that the finish wins keeps the row as added and deletes nothing', async () => {
  const { api, calls, next } = fakeApi()
  const done: (string | null)[] = []
  const queue = makeQueue((id) => done.push(id), { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.resolve(session('s1', 3))
  const complete = await next('complete', 2)
  expect(queue.get()[0].phase).toBe('finishing')
  queue.cancel(queue.get()[0].key)
  complete.reply.resolve({ ...session('s1', 0, 'complete'), offset: null, size: null })
  await until(queue, () => queue.get()[0]?.phase === 'added')
  expect(queue.get().map((i) => [i.phase, i.error, i.settling])).toEqual([['added', null, false]])
  expect(done).toEqual(['c'.repeat(32)])
  expect(calls.map((c) => c.op)).toEqual(['create', 'chunk', 'complete'])
}, TEST_MS)

// Only 204 or 410 confirms a cancel; 409 already_complete is the truthful "added".
const cancelReplies: [string, () => unknown, 'dropped' | 'added' | 'unconfirmed' | 'retried'][] = [
  ['204', () => undefined, 'dropped'],
  ['410', () => new UploadHttpError(410, 'upload_canceled', '', null, null), 'dropped'],
  ['409 already_complete', () => new UploadHttpError(409, 'already_complete', '', null, null), 'added'],
  ['200', () => new UploadHttpError(200, 'request_error', '', null, null), 'unconfirmed'],
  ['500', () => new UploadHttpError(500, 'request_error', '', null, null), 'retried'],
  ['network', () => new TypeError('network'), 'retried'],
]
for (const [label, reply, outcome] of cancelReplies) {
  test(`a cancel answered ${label} is ${outcome}`, async () => {
    const { api, calls, next } = fakeApi()
    const queue = makeQueue(() => {}, { api, sleep: noSleep })
    queue.add([file()])
    const create = await next('create', 0)
    create.reply.reject(new UploadHttpError(507, 'space_reserve', '', null, null))
    await until(queue, () => queue.get()[0]?.phase === 'blocked')
    queue.cancel(queue.get()[0].key)
    const abort = await next('abortClient', 1)
    const answer = reply()
    if (answer === undefined) abort.reply.resolve(undefined)
    else abort.reply.reject(answer)
    if (outcome === 'dropped') await until(queue, () => queue.get().length === 0)
    if (outcome === 'added') await until(queue, () => queue.get()[0]?.phase === 'added')
    if (outcome === 'unconfirmed') {
      await until(queue, () => queue.get()[0]?.error === 'Cancel not confirmed')
      expect(queue.get().map((i) => [i.phase, i.settling])).toEqual([['failed', false]])
    }
    if (outcome === 'retried') {
      const again = await next('abortClient', 2)
      expect(again.args).toEqual([create.args[0]])
      expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
      again.reply.resolve(undefined)
      await until(queue, () => queue.get().length === 0)
    }
    expect(calls.map((c) => c.op)).toEqual(outcome === 'retried' ? ['create', 'abortClient', 'abortClient'] : ['create', 'abortClient'])
  }, TEST_MS)
}

test('abortUploadByClient resolves only on 204 and reports the exact status otherwise', async () => {
  const statuses: [number, string | null][] = [[204, null], [200, 'request_error'], [202, 'request_error'], [410, 'upload_canceled'], [409, 'already_complete'], [500, 'request_error']]
  for (const [status, code] of statuses) {
    globalThis.fetch = (async () => code !== null && status >= 400
      ? Response.json({ code, detail: '' }, { status })
      : new Response(status === 204 ? null : '{}', { status })) as unknown as typeof fetch
    const outcome = await abortUploadByClient('00000000-0000-4000-8000-000000000000').then(
      () => 'ok',
      (err: UploadHttpError) => `${err.status} ${err.code}`,
    )
    expect([status, outcome]).toEqual([status, code === null ? 'ok' : `${status} ${code}`])
  }
}, TEST_MS)

test('a finish whose outcome the server cannot prove asks the user, and never sends again', async () => {
  const { api, calls, next } = fakeApi()
  const done: (string | null)[] = []
  const queue = makeQueue((id) => done.push(id), { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.resolve(session('s1', 3))
  ;(await next('complete', 2)).reply.resolve({ ...session('s1', 0, 'outcome_unknown'), offset: null, size: null })
  await until(queue, () => queue.get()[0]?.phase === 'unknown')
  expect(queue.get()[0].error).toBe('This file may already be in your library.')
  queue.retry(queue.get()[0].key) // no automatic or manual re-upload
  queue.dismiss(queue.get()[0].key)
  expect(queue.get()).toHaveLength(0)
  expect(done).toEqual([])
  expect(calls.map((c) => c.op)).toEqual(['create', 'chunk', 'complete'])
}, TEST_MS)

test('a create for a UUID that already finished is done, with nothing sent again', async () => {
  const { api, calls, next } = fakeApi()
  const done: (string | null)[] = []
  const queue = makeQueue((id) => done.push(id), { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve({ ...session('s1', 0, 'complete'), offset: null, size: null })
  await until(queue, () => queue.get().length === 0)
  expect(done).toEqual(['c'.repeat(32)])
  expect(calls.map((c) => c.op)).toEqual(['create'])
}, TEST_MS)

test('cancel of a file never sent makes no call', async () => {
  const { api, calls, next } = fakeApi()
  const queue = makeQueue(() => {}, { api, sleep: noSleep })
  queue.add([file(), file()])
  await next('create', 0)
  queue.cancel(queue.get()[1].key)
  await until(queue, () => queue.get().length === 1)
  expect(calls.map((c) => c.op)).toEqual(['create'])
}, TEST_MS)

test('a lost create reply or a 503 resends the same UUID, never a new one', async () => {
  const { api, next } = fakeApi()
  const queue = makeQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  first.reply.reject(new TypeError('network'))
  const second = await next('create', 1)
  expect(second.args[0]).toBe(first.args[0])
  second.reply.reject(new UploadHttpError(503, 'upload_owner_busy', '', null, 1))
  const third = await next('create', 2)
  expect(third.args[0]).toBe(first.args[0])
  third.reply.resolve(session('s1'))
  const chunk = await next('chunk', 3)
  expect(chunk.args.slice(0, 1)).toEqual(['s1'])
}, TEST_MS)

test('another body in flight: the chunk waits and is sent again', async () => {
  const { api, next } = fakeApi()
  const queue = makeQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.reject(new UploadHttpError(409, 'upload_busy', '', null, 1))
  const again = await next('chunk', 2)
  expect(queue.get()[0].error).toBeNull()
  again.reply.resolve(session('s1', 3))
  ;(await next('complete', 3)).reply.resolve(session('s1', 3, 'complete'))
  await until(queue, () => queue.get().length === 0)
}, TEST_MS)

test('a name already waiting in intake blocks the finish until it clears', async () => {
  const { api, next } = fakeApi()
  const done: (string | null)[] = []
  const queue = makeQueue((id) => done.push(id), { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.resolve(session('s1', 3))
  ;(await next('complete', 2)).reply.reject(new UploadHttpError(409, 'name_conflict', '', null, null))
  const again = await next('complete', 3)
  again.reply.resolve(session('s1', 3, 'complete'))
  await until(queue, () => queue.get().length === 0)
  expect(done).toEqual(['c'.repeat(32)])
}, TEST_MS)

test('retry after an admission left in doubt past its window reuses the same UUID', async () => {
  const { api, next } = fakeApi()
  let clock = 0
  const queue = makeQueue(() => {}, { api, sleep: noSleep, now: () => clock })
  queue.add([file()])
  const first = await next('create', 0)
  clock += 11 * 60 * 1000
  first.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'failed')
  queue.retry(queue.get()[0].key)
  const again = await next('create', 1)
  expect(again.args[0]).toBe(first.args[0])
  again.reply.resolve(session('s1'))
  await next('chunk', 2)
}, TEST_MS)
