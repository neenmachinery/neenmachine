import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import {
  abortUploadByClient,
  completeUpload,
  createUpload,
  readUpload,
  sendChunk,
  UploadHttpError,
  type UploadSession,
} from './mediaApi'

// The tab keeps only the File, its UUID, the session id, and the committed position.
// Files go one at a time; a lost reply is settled by reading the authoritative session.
// Cancel is always by the UUID: the server fences it whether or not a create arrived,
// so a create delivered later is refused and nothing is orphaned. A canceled entry stays
// (as `canceling`) until the server confirms; past its window it stays with Retry.
// Two end states stay until dismissed: `added` (a cancel lost to the finish) and
// `unknown` (an interrupted finish the server could not trace; never sent again).

type UploadPhase = 'waiting' | 'uploading' | 'finishing' | 'blocked' | 'failed' | 'canceling' | 'added' | 'unknown'

export type UploadItem = {
  key: string
  name: string
  size: number
  committed: number
  inflight: number
  phase: UploadPhase
  error: string | null
  settling: boolean
  canceled: boolean
}

type Entry = Omit<UploadItem, 'settling' | 'canceled'> & {
  file: File
  clientId: string
  sessionId: string | null
  sent: boolean // a create with this UUID may have reached the server
  controller: AbortController | null
  canceled: boolean
  running: boolean
  createDeadline: number
}

export type UploadApi = {
  createUpload: typeof createUpload
  readUpload: typeof readUpload
  completeUpload: typeof completeUpload
  abortUploadByClient: typeof abortUploadByClient
  sendChunk: typeof sendChunk
}

type Sleep = (ms: number, signal?: AbortSignal) => Promise<void>

const MAX_CHUNK = 8 * 1024 * 1024
const MIN_CHUNK = 1024 * 1024
const CREATE_RETRY_MS = 10 * 60 * 1000
const CANCEL_RETRY_MS = 2000
const CANCEL_UNCONFIRMED = 'Cancel not confirmed'
const OUTCOME_UNKNOWN = 'This file may already be in your library.'

const realSleep: Sleep = (ms, signal) =>
  new Promise<void>((resolve, reject) => {
    if (signal?.aborted) { reject(new DOMException('aborted', 'AbortError')); return }
    const timer = setTimeout(resolve, ms)
    signal?.addEventListener('abort', () => { clearTimeout(timer); reject(new DOMException('aborted', 'AbortError')) }, { once: true })
  })

const ERRORS: Record<string, string> = {
  space_reserve: 'Not enough room to add this file',
  unsupported_type: 'Only video files can be added',
  invalid_name: "This file name can't be used",
  invalid_size: "This file can't be added",
  upload_not_found: 'Upload expired. Add the file again',
  upload_integrity: 'The partial upload changed on disk',
  media_unavailable: 'Media storage is not available',
}

const message = (code: string) => ERRORS[code] ?? 'Upload failed'

// A reply that does not prove what happened: a lost reply, a timeout, or any 5xx.
const inDoubt = (err: unknown) =>
  !(err instanceof UploadHttpError) || err.status === 0 || err.status === 408 || err.status === 429 || err.status >= 500

export function createUploadQueue(
  onComplete: (candidateId: string | null) => void,
  {
    api = { createUpload, readUpload, completeUpload, abortUploadByClient, sendChunk },
    sleep = realSleep,
    now = Date.now,
  }: { api?: UploadApi; sleep?: Sleep; now?: () => number } = {},
) {
  let entries: Entry[] = []
  let snapshot: UploadItem[] = []
  let pumping = false
  // The queue's one lifetime, ended by stop (the page left). Every request, wait, and
  // state change goes through it: after stop no request starts, every wait ends at once,
  // and a late reply changes nothing. A request already sent settles on the server.
  const lifetime = new AbortController()
  const alive = lifetime.signal
  const listeners = new Set<() => void>()

  const request = <T>(start: () => Promise<T>): Promise<T> => {
    if (alive.aborted) return Promise.reject(new DOMException('aborted', 'AbortError'))
    return new Promise<T>((resolve, reject) => {
      const onStop = () => reject(new DOMException('aborted', 'AbortError'))
      alive.addEventListener('abort', onStop, { once: true })
      new Promise<T>((run) => run(start())).then(resolve, reject).finally(() => alive.removeEventListener('abort', onStop))
    })
  }

  const publish = () => {
    if (alive.aborted) return
    snapshot = entries.map(({ key, name, size, committed, inflight, phase, error, running, canceled }) => ({ key, name, size, committed, inflight, phase, error, settling: running, canceled }))
    for (const listener of listeners) { if (alive.aborted) return; listener() }
  }
  const update = (entry: Entry, patch: Partial<Entry>) => { if (!alive.aborted) { Object.assign(entry, patch); publish() } }
  const drop = (entry: Entry) => { if (!alive.aborted) { entries = entries.filter((e) => e !== entry); publish() } }
  // The one way the page hears of a completion: checked when it runs, after every await and
  // after the publication before it (a subscriber may stop the queue), so a reply already
  // fulfilled when the page left tells it nothing.
  const complete = (candidateId: string | null) => { if (!alive.aborted) onComplete(candidateId) }

  // Admit: the same UUID is the only retry, inside the create window, before any chunk.
  // Returns the create's session (null when already admitted); a UUID the server already
  // finished answers with its end state, never a new session.
  const admit = async (entry: Entry, signal: AbortSignal): Promise<UploadSession | null> => {
    while (!entry.sessionId) {
      entry.sent = true
      try {
        const session = await request(() => api.createUpload(entry.clientId, entry.file))
        update(entry, { sessionId: session.id, committed: session.offset ?? 0 })
        return session
      } catch (err) {
        if (signal.aborted || !inDoubt(err) || (err as UploadHttpError).code === 'space_reserve') throw err
        if (now() > entry.createDeadline) throw new UploadHttpError(0, 'upload_not_found', '', null, null)
        await sleep(((err as UploadHttpError).retryAfter ?? 2) * 1000, signal)
      }
    }
    return null
  }

  const send = async (entry: Entry, id: string, signal: AbortSignal) => {
    let chunk = MAX_CHUNK
    while (entry.committed < entry.size) {
      if (signal.aborted) throw new DOMException('aborted', 'AbortError')
      const end = Math.min(entry.size, entry.committed + chunk)
      try {
        const session = await request(() => api.sendChunk(id, entry.file.slice(entry.committed, end), entry.committed, {
          signal,
          onProgress: (sent) => update(entry, { inflight: sent }),
        }))
        update(entry, { committed: session.offset ?? entry.committed, inflight: 0 })
      } catch (err) {
        update(entry, { inflight: 0 })
        if (signal.aborted) throw err
        if (err instanceof UploadHttpError) {
          if (err.code === 'offset_mismatch' && err.offset !== null) { update(entry, { committed: err.offset }); continue }
          if (err.code === 'upload_busy' || err.status === 503 || err.status === 408 || err.code === 'client_disconnected') {
            if (err.status === 408) chunk = Math.max(MIN_CHUNK, chunk / 2)
            await sleep((err.retryAfter ?? 2) * 1000, signal)
            continue
          }
          throw err
        }
        // Lost reply or network drop: read the authoritative offset, then send only what is missing.
        if ((err as Error).message === 'timeout') chunk = Math.max(MIN_CHUNK, chunk / 2)
        await sleep(2000, signal)
        try {
          const session = await request(() => api.readUpload(id))
          update(entry, { committed: session.offset ?? entry.committed })
        } catch (readErr) {
          if (signal.aborted) throw readErr
          if (readErr instanceof UploadHttpError && !inDoubt(readErr)) throw readErr
        }
      }
    }
  }

  const finish = async (entry: Entry, id: string, signal: AbortSignal) => {
    update(entry, { phase: 'finishing' })
    for (;;) {
      try {
        return await request(() => api.completeUpload(id))
      } catch (err) {
        if (signal.aborted || !inDoubt(err)) throw err
        await sleep(2000, signal)
      }
    }
  }

  const transfer = async (entry: Entry) => {
    // Aborted by a cancel of this entry or by the end of the queue's lifetime.
    const controller = new AbortController()
    const end = () => controller.abort()
    alive.addEventListener('abort', end, { once: true })
    entry.controller = controller
    const { signal } = controller
    try {
      update(entry, { phase: 'uploading', error: null })
      const admitted = await admit(entry, signal)
      if (signal.aborted) throw new DOMException('aborted', 'AbortError')
      if (admitted && admitted.state !== 'receiving') return admitted
      const id = entry.sessionId as string
      await send(entry, id, signal)
      if (signal.aborted) throw new DOMException('aborted', 'AbortError')
      return await finish(entry, id, signal)
    } finally {
      alive.removeEventListener('abort', end)
    }
  }

  // Cancel settles server state before the row goes: only 204, or 410 for a UUID already
  // fenced, confirms it. A 409 means the finish won: the row shows the truth (added, or
  // possibly added) and nothing is deleted. A reply in doubt is retried inside the window;
  // any other answer, or the window passing, keeps the row as "Cancel not confirmed" with
  // Retry. A UUID never sent has nothing to fence.
  const settleCancel = async (entry: Entry) => {
    if (!entry.sent) { drop(entry); return }
    entry.running = true
    update(entry, { phase: 'canceling', error: null })
    const until = now() + CREATE_RETRY_MS
    let end: Partial<Entry> | null = null
    try {
      for (;;) {
        try {
          await request(() => api.abortUploadByClient(entry.clientId))
          break
        } catch (err) {
          if (alive.aborted) return
          if (err instanceof UploadHttpError && err.status === 410) break
          if (err instanceof UploadHttpError && err.status === 409 && err.code === 'already_complete') {
            end = { phase: 'added', error: null }
            break
          }
          if (err instanceof UploadHttpError && err.status === 409 && err.code === 'outcome_unknown') {
            end = { phase: 'unknown', error: OUTCOME_UNKNOWN }
            break
          }
          if (!inDoubt(err) || now() > until) {
            update(entry, { phase: 'failed', error: CANCEL_UNCONFIRMED })
            return
          }
          await sleep(CANCEL_RETRY_MS, alive)
        }
      }
    } catch (err) {
      if (alive.aborted) return
      throw err
    } finally {
      entry.running = false
      publish()
    }
    if (!end) { drop(entry); return }
    update(entry, end)
    if (end.phase === 'added') complete(null)
  }

  const pump = async () => {
    if (pumping || alive.aborted) return
    pumping = true
    try {
      while (!alive.aborted) {
        const next = entries.find((e) => !e.canceled && e.phase === 'waiting' && !e.controller)
        if (!next) break
        next.running = true
        try {
          const session = await transfer(next)
          if (alive.aborted) return
          if (session.state === 'complete') {
            // A cancel the finish beat is not confirmed: the file was added, and the row says so.
            if (next.canceled) update(next, { phase: 'added', error: null })
            else drop(next)
            complete(session.candidate_id)
          } else {
            update(next, { phase: 'unknown', error: OUTCOME_UNKNOWN })
          }
        } catch (err) {
          if (alive.aborted) return
          if (next.canceled) {
            next.running = false
            await settleCancel(next)
            continue
          }
          const code = err instanceof UploadHttpError ? err.code : 'request_error'
          update(next, { phase: code === 'space_reserve' ? 'blocked' : 'failed', error: message(code) })
        } finally {
          next.running = false
          publish()
        }
      }
    } finally {
      pumping = false
    }
  }

  return {
    get: () => snapshot,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    add(files: Iterable<File>) {
      for (const file of files) {
        entries.push({
          key: crypto.randomUUID(), name: file.name, size: file.size, committed: 0, inflight: 0,
          phase: 'waiting', error: null, file, clientId: crypto.randomUUID(), sessionId: null, sent: false,
          controller: null, canceled: false, running: false, createDeadline: now() + CREATE_RETRY_MS,
        })
      }
      publish()
      void pump()
    },
    retry(key: string) {
      const entry = entries.find((e) => e.key === key)
      // A transfer or cancel still settling keeps retrying by itself; an end state is final.
      if (!entry || entry.running || entry.phase === 'added' || entry.phase === 'unknown') return
      if (entry.canceled) {
        if (entry.error === CANCEL_UNCONFIRMED) void settleCancel(entry)
        return
      }
      if (entry.error === ERRORS.upload_not_found) {
        // The same UUID is the only retry of an admission: a server row it may have made
        // is found again, never orphaned by a new UUID.
        Object.assign(entry, { sessionId: null, committed: 0, createDeadline: now() + CREATE_RETRY_MS })
      }
      update(entry, { phase: 'waiting', error: null, controller: null })
      void pump()
    },
    cancel(key: string) {
      const entry = entries.find((e) => e.key === key)
      if (!entry || entry.canceled) return
      // Cancel the active request first; the transfer then settles the server side.
      update(entry, { canceled: true, phase: 'canceling', error: null, inflight: 0 })
      entry.controller?.abort()
      if (!entry.running) void settleCancel(entry)
      void pump()
    },
    dismiss(key: string) {
      const entry = entries.find((e) => e.key === key)
      if (entry && (entry.phase === 'added' || entry.phase === 'unknown')) drop(entry)
    },
    stop() {
      lifetime.abort()
    },
  }
}

export type UploadQueue = ReturnType<typeof createUploadQueue>

export function useUploadQueue(onComplete: (candidateId: string | null) => void) {
  const complete = useRef(onComplete)
  complete.current = onComplete
  const [queue] = useState(() => createUploadQueue((id) => complete.current(id)))
  const items = useSyncExternalStore(queue.subscribe, queue.get)
  useEffect(() => () => queue.stop(), [queue])

  // Leaving the tab drops the File; ask before losing an unfinished transfer.
  const active = items.some((item) => !['failed', 'blocked', 'added', 'unknown'].includes(item.phase))
  useEffect(() => {
    if (!active) return
    const guard = (event: BeforeUnloadEvent) => event.preventDefault()
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [active])

  return { items, add: queue.add, cancel: queue.cancel, retry: queue.retry, dismiss: queue.dismiss }
}
