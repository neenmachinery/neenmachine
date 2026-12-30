import { expect, test } from 'bun:test'
import { UploadHttpError, type UploadSession } from '../src/pages/mediaApi'
import { createUploadQueue, type UploadApi, type UploadQueue } from '../src/pages/mediaUpload'

type Deferred<T> = { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void }
function deferred<T>(): Deferred<T> {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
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
        const timer = setTimeout(() => reject(new Error(`no ${op} call #${at}; saw ${calls.map((c) => c.op).join(',')}`)), 2000)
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
    const timer = setTimeout(() => { cleanup(); reject(new Error('queue did not settle')) }, 2000)
    function cleanup() { stop(); clearTimeout(timer) }
  })
}

const file = () => new File(['abc'], 'Clip (2020).mkv')

test('cancel during admission is settled by the UUID after the create returns', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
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
})

test('a lost create reply is canceled by the same UUID; a fenced UUID also confirms', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  first.reply.reject(new TypeError('network')) // the server may or may not have it
  const abort = await next('abortClient', 1)
  expect(abort.args).toEqual([first.args[0]])
  abort.reply.reject(new UploadHttpError(410, 'upload_canceled', '', null, null))
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'abortClient'])
})

test('a lost cancel reply keeps the row and retries the same UUID; past its window it offers Retry', async () => {
  const { api, calls, next } = fakeApi()
  let clock = 0
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep, now: () => clock })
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
})

test('cancel of an upload that already finished drops the row and refreshes', async () => {
  const { api, next } = fakeApi()
  const done: (string | null)[] = []
  const queue = createUploadQueue((id) => done.push(id), { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.reject(new UploadHttpError(507, 'space_reserve', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'blocked')
  queue.cancel(queue.get()[0].key)
  ;(await next('abortClient', 2)).reply.reject(new UploadHttpError(409, 'already_complete', '', null, null))
  await until(queue, () => queue.get().length === 0)
  expect(done).toEqual([null])
})

test('cancel of a file never sent makes no call', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file(), file()])
  await next('create', 0)
  queue.cancel(queue.get()[1].key)
  await until(queue, () => queue.get().length === 1)
  expect(calls.map((c) => c.op)).toEqual(['create'])
})

test('a lost create reply or a 503 resends the same UUID, never a new one', async () => {
  const { api, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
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
})

test('another body in flight: the chunk waits and is sent again', async () => {
  const { api, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.reject(new UploadHttpError(409, 'upload_busy', '', null, 1))
  const again = await next('chunk', 2)
  expect(queue.get()[0].error).toBeNull()
  again.reply.resolve(session('s1', 3))
  ;(await next('complete', 3)).reply.resolve(session('s1', 3, 'complete'))
  await until(queue, () => queue.get().length === 0)
})

test('a name already waiting in intake blocks the finish until it clears', async () => {
  const { api, next } = fakeApi()
  const done: (string | null)[] = []
  const queue = createUploadQueue((id) => done.push(id), { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.resolve(session('s1', 3))
  ;(await next('complete', 2)).reply.reject(new UploadHttpError(409, 'name_conflict', '', null, null))
  const again = await next('complete', 3)
  again.reply.resolve(session('s1', 3, 'complete'))
  await until(queue, () => queue.get().length === 0)
  expect(done).toEqual(['c'.repeat(32)])
})

test('retry after an admission left in doubt past its window reuses the same UUID', async () => {
  const { api, next } = fakeApi()
  let clock = 0
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep, now: () => clock })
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
})
