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
  id, state, size: 3, offset, expires_at: '', candidate_id: state === 'complete' ? 'c'.repeat(32) : null, issue: null,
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
    abortUpload: call('abort'),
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

test('cancel during admission keeps the row until the committed create is aborted', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const create = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
  create.reply.resolve(session('s1'))
  const abort = await next('abort', 1)
  expect(abort.args).toEqual(['s1'])
  expect(queue.get()).toHaveLength(1) // still settling
  abort.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'abort'])
})

test('a lost create reply is recovered by the same UUID, then aborted', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  first.reply.reject(new TypeError('network')) // the server may have admitted it
  const again = await next('create', 1)
  expect(again.args[0]).toBe(first.args[0])
  again.reply.resolve(session('s1'))
  const abort = await next('abort', 2)
  expect(abort.args).toEqual(['s1'])
  abort.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls).toHaveLength(3)
})

test('cancel during admission: a 503 after the intent committed is settled by the same UUID', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  // The origin (or a gateway after forwarding) answers 503: the intent may be durable.
  first.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  const recover = await next('create', 1)
  expect(recover.args[0]).toBe(first.args[0])
  expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
  // The recovery itself gets a 503 too: still unknown, try the same UUID again.
  recover.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  const again = await next('create', 2)
  expect(again.args[0]).toBe(first.args[0])
  again.reply.resolve(session('s1'))
  const abort = await next('abort', 3)
  expect(abort.args).toEqual(['s1'])
  abort.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'create', 'create', 'abort'])
})

test('cancel during admission: a definitive refusal drops the row with no abort', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  first.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  const recover = await next('create', 1)
  // `upload_busy` is decided on the journal under the owner: this UUID is not
  // admitted, so there is nothing to abort.
  recover.reply.reject(new UploadHttpError(409, 'upload_busy', '', null, 5))
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'create'])
})

test('cancel during admission: owner contention keeps the doubt; the same UUID then settles it', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  queue.cancel(queue.get()[0].key)
  first.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  const recover = await next('create', 1)
  // The owner was busy: nothing about this UUID was read. Still unknown.
  recover.reply.reject(new UploadHttpError(503, 'upload_owner_busy', '', null, 1))
  const again = await next('create', 2)
  expect(again.args[0]).toBe(first.args[0])
  expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
  again.reply.resolve(session('s1'))
  const abort = await next('abort', 3)
  expect(abort.args).toEqual(['s1'])
  abort.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'create', 'create', 'abort'])
})

test('admission: owner contention after a lost reply keeps the doubt for a later cancel', async () => {
  const { api, calls, next } = fakeApi()
  let release!: () => void
  const held = new Promise<void>((resolve) => { release = resolve })
  // The contention wait is the one sleep that blocks, until the cancel aborts it.
  const sleep = (ms: number, signal?: AbortSignal) =>
    ms === 1000
      ? new Promise<void>((resolve, reject) => {
          signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
          void held.then(resolve)
        })
      : noSleep(ms, signal)
  const queue = createUploadQueue(() => {}, { api, sleep })
  queue.add([file()])
  const first = await next('create', 0)
  first.reply.reject(new TypeError('network')) // may have committed
  const second = await next('create', 1)
  second.reply.reject(new UploadHttpError(503, 'upload_owner_busy', '', null, 1))
  await until(queue, () => queue.get()[0]?.phase === 'waiting')
  queue.cancel(queue.get()[0].key)
  const recover = await next('create', 2)
  expect(recover.args[0]).toBe(first.args[0])
  recover.reply.resolve(session('s1'))
  const abort = await next('abort', 3)
  abort.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'create', 'create', 'abort'])
  release()
})

test('admission: owner contention on a first send leaves nothing to settle on cancel', async () => {
  const { api, calls, next } = fakeApi()
  const sleep = (ms: number, signal?: AbortSignal) =>
    new Promise<void>((_resolve, reject) => {
      signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
      void ms
    })
  const queue = createUploadQueue(() => {}, { api, sleep })
  queue.add([file()])
  const first = await next('create', 0)
  // Refused before the owner was taken: this request admitted nothing.
  first.reply.reject(new UploadHttpError(503, 'upload_owner_busy', '', null, 1))
  await until(queue, () => queue.get()[0]?.phase === 'waiting')
  queue.cancel(queue.get()[0].key)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create'])
})

test('a lost create reply during a transfer resends the same UUID, never a new one', async () => {
  const { api, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  first.reply.reject(new TypeError('network'))
  const again = await next('create', 1)
  expect(again.args[0]).toBe(first.args[0])
  again.reply.resolve(session('s1'))
  const chunk = await next('chunk', 2)
  expect(chunk.args.slice(0, 1)).toEqual(['s1'])
})

test('a 503 on create during a transfer resends the same UUID, never fails the row', async () => {
  const { api, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const first = await next('create', 0)
  first.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  const again = await next('create', 1)
  expect(again.args[0]).toBe(first.args[0])
  again.reply.resolve(session('s1'))
  const chunk = await next('chunk', 2)
  expect(chunk.args.slice(0, 1)).toEqual(['s1'])
})

test('a second tab waits while another upload holds the slot during a network pause', async () => {
  const { api, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const busy = await next('create', 0)
  busy.reply.reject(new UploadHttpError(409, 'upload_busy', '', null, 5))
  await until(queue, () => queue.get()[0]?.phase === 'uploading' || queue.get()[0]?.phase === 'waiting')
  const retry = await next('create', 1)
  expect(retry.args[0]).toBe(busy.args[0])
  // Still refused: the entry keeps waiting and never errors out or deletes anything.
  retry.reply.reject(new UploadHttpError(409, 'upload_busy', '', null, 5))
  const third = await next('create', 2)
  expect(queue.get()[0].error).toBeNull()
  third.reply.resolve(session('s2'))
  await next('chunk', 3)
})

test('cancel of a failed admitted upload aborts it before the row goes', async () => {
  const { api, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  ;(await next('create', 0)).reply.resolve(session('s1'))
  ;(await next('chunk', 1)).reply.reject(new UploadHttpError(507, 'space_reserve', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'blocked')
  queue.cancel(queue.get()[0].key)
  const abort = await next('abort', 2)
  abort.reply.reject(new UploadHttpError(409, 'upload_busy', '', null, 1))
  const again = await next('abort', 3)
  expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
  again.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
})

test('ENOSPC after the durable intent, then cancel: one abort by the UUID, row dropped only after it is confirmed', async () => {
  const { api, calls, next } = fakeApi()
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep })
  queue.add([file()])
  const create = await next('create', 0)
  // The intent committed, then the slot create ran out of room: every POST of this
  // UUID answers 507, so the session id is never learned.
  create.reply.reject(new UploadHttpError(507, 'space_reserve', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'blocked')
  queue.cancel(queue.get()[0].key)
  const abort = await next('abortClient', 1)
  expect(abort.args).toEqual([create.args[0]])
  expect(queue.get().map((i) => i.phase)).toEqual(['canceling'])
  abort.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'abortClient'])
})

test('a cancel not confirmed by its deadline stays visible with Retry, which resends the same UUID', async () => {
  const { api, calls, next } = fakeApi()
  let clock = 0
  const queue = createUploadQueue(() => {}, { api, sleep: noSleep, now: () => clock })
  queue.add([file()])
  const create = await next('create', 0)
  create.reply.reject(new UploadHttpError(507, 'space_reserve', '', null, null))
  await until(queue, () => queue.get()[0]?.phase === 'blocked')
  queue.cancel(queue.get()[0].key)
  const first = await next('abortClient', 1)
  clock += 11 * 60 * 1000 // the cancel window passes with no confirmation
  first.reply.reject(new UploadHttpError(503, 'media_unavailable', '', null, null))
  await until(queue, () => queue.get()[0]?.error === 'Cancel not confirmed')
  expect(queue.get().map((i) => [i.phase, i.settling])).toEqual([['failed', false]])
  queue.retry(queue.get()[0].key)
  const again = await next('abortClient', 2)
  expect(again.args).toEqual([create.args[0]])
  again.reply.resolve(undefined)
  await until(queue, () => queue.get().length === 0)
  expect(calls.map((c) => c.op)).toEqual(['create', 'abortClient', 'abortClient'])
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
