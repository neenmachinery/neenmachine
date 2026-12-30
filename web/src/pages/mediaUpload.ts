import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import {
  abortUpload,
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
// A canceled entry stays (as `canceling`) until its abort is confirmed: by session id
// when known, else by its UUID (the server finds what the UUID admitted without
// admitting it), so a create that commits after Cancel is aborted, never orphaned. A
// cancel not confirmed in its window stays visible with Retry; it is never dropped.

type UploadPhase = 'waiting' | 'uploading' | 'finishing' | 'blocked' | 'failed' | 'canceling'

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

// none: never sent; pending: in flight; unknown: sent, reply lost; refused: the server
// said no (nothing admitted); admitted: `sessionId` is known.
type CreateState = 'none' | 'pending' | 'unknown' | 'refused' | 'admitted'

type Entry = Omit<UploadItem, 'settling' | 'canceled'> & {
  file: File
  clientId: string
  sessionId: string | null
  create: CreateState
  controller: AbortController | null
  canceled: boolean
  running: boolean
  createDeadline: number
}

export type UploadApi = {
  createUpload: typeof createUpload
  readUpload: typeof readUpload
  completeUpload: typeof completeUpload
  abortUpload: typeof abortUpload
  abortUploadByClient: typeof abortUploadByClient
  sendChunk: typeof sendChunk
}

type Sleep = (ms: number, signal?: AbortSignal) => Promise<void>

const MAX_CHUNK = 8 * 1024 * 1024
const MIN_CHUNK = 1024 * 1024
const CREATE_RETRY_MS = 10 * 60 * 1000
const CANCEL_RETRY_MS = 2000
const CANCEL_UNCONFIRMED = 'Cancel not confirmed'

const realSleep: Sleep = (ms, signal) =>
  new Promise<void>((resolve, reject) => {
    if (signal?.aborted) { reject(new DOMException('aborted', 'AbortError')); return }
    const timer = setTimeout(resolve, ms)
    signal?.addEventListener('abort', () => { clearTimeout(timer); reject(new DOMException('aborted', 'AbortError')) }, { once: true })
  })

const ERRORS: Record<string, string> = {
  space_reserve: 'Not enough room to add this file',
  name_conflict: 'A file with this name is already waiting to import',
  unsupported_type: 'Only video files can be added',
  invalid_name: "This file name can't be used",
  invalid_size: "This file can't be added",
  upload_not_found: 'Upload expired. Add the file again',
  upload_integrity: 'The partial upload changed on disk',
  integrity: 'The partial upload changed on disk',
  media_unavailable: 'Media storage is not available',
}

const message = (code: string) => ERRORS[code] ?? 'Upload failed'

// What a failed create (first send or recovery by the same UUID) proves. `busy`: read
// under the owner, the one slot is held and this UUID is not admitted. `contended`: the
// owner was busy, so this request read and changed nothing; an earlier doubt stays.
// `refused`: answered before anything was admitted (validation, conflict), or kept as
// integrity evidence no abort can remove. `unknown`: the intent may have committed
// (lost reply, timeout, any other 5xx, or a gateway error after forwarding), so the
// UUID is kept and settled before the row goes.
type CreateOutcome = 'busy' | 'contended' | 'refused' | 'unknown'
const createOutcome = (err: unknown): CreateOutcome => {
  if (!(err instanceof UploadHttpError)) return 'unknown'
  if (err.code === 'upload_busy') return 'busy'
  if (err.code === 'upload_owner_busy') return 'contended'
  if (err.status === 0 || err.status === 408 || err.status === 429 || err.status >= 500) return 'unknown'
  return 'refused'
}

export function createUploadQueue(
  onComplete: (candidateId: string | null) => void,
  {
    api = { createUpload, readUpload, completeUpload, abortUpload, abortUploadByClient, sendChunk },
    sleep = realSleep,
    now = Date.now,
  }: { api?: UploadApi; sleep?: Sleep; now?: () => number } = {},
) {
  let entries: Entry[] = []
  let snapshot: UploadItem[] = []
  let pumping = false
  const listeners = new Set<() => void>()

  const publish = () => {
    snapshot = entries.map(({ key, name, size, committed, inflight, phase, error, running, canceled }) => ({ key, name, size, committed, inflight, phase, error, settling: running, canceled }))
    for (const listener of listeners) listener()
  }
  const update = (entry: Entry, patch: Partial<Entry>) => { Object.assign(entry, patch); publish() }
  const drop = (entry: Entry) => { entries = entries.filter((e) => e !== entry); publish() }

  // Admit: the same UUID is the only retry, inside the create window, before any chunk.
  const admit = async (entry: Entry, signal: AbortSignal) => {
    while (!entry.sessionId) {
      const prior = entry.create
      entry.create = 'pending'
      try {
        const session = await api.createUpload(entry.clientId, entry.file)
        update(entry, { sessionId: session.id, committed: session.offset ?? 0, create: 'admitted' })
      } catch (err) {
        const outcome = createOutcome(err)
        if (outcome === 'busy' || outcome === 'contended') {
          // busy: proven not admitted. contended: this send changed nothing, so an
          // earlier unknown stays unknown and a later cancel still settles it.
          entry.create = outcome === 'contended' && prior === 'unknown' ? 'unknown' : 'refused'
          // Another upload or step (maybe another tab) holds the slot or the owner.
          update(entry, { phase: 'waiting' })
          await sleep(((err as UploadHttpError).retryAfter ?? 5) * 1000, signal)
          update(entry, { phase: 'uploading' })
          continue
        }
        entry.create = outcome
        if (outcome === 'refused') throw err
        // Unknown: the same UUID settles it. Out of room is shown, then retried on demand.
        if (err instanceof UploadHttpError && err.code === 'space_reserve') throw err
        if (now() > entry.createDeadline) throw new UploadHttpError(0, 'upload_not_found', '', null, null)
        await sleep(2000, signal)
      }
    }
  }

  const send = async (entry: Entry, id: string, signal: AbortSignal) => {
    let chunk = MAX_CHUNK
    while (entry.committed < entry.size) {
      const end = Math.min(entry.size, entry.committed + chunk)
      try {
        const session = await api.sendChunk(id, entry.file.slice(entry.committed, end), entry.committed, {
          signal,
          onProgress: (sent) => update(entry, { inflight: sent }),
        })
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
          const session = await api.readUpload(id)
          update(entry, { committed: session.offset ?? entry.committed })
        } catch (readErr) {
          if (readErr instanceof UploadHttpError && readErr.status === 404) throw readErr
        }
      }
    }
  }

  const finish = async (entry: Entry, id: string, signal: AbortSignal) => {
    update(entry, { phase: 'finishing' })
    for (;;) {
      let session: UploadSession
      try {
        session = await api.completeUpload(id)
      } catch (err) {
        if (err instanceof UploadHttpError && err.status !== 503 && err.code !== 'upload_busy') throw err
        await sleep(2000, signal)
        continue
      }
      if (session.state === 'complete') return session.candidate_id
      if (session.issue === 'space_reserve' || session.issue === 'name_conflict' || session.issue === 'integrity') {
        update(entry, { phase: 'blocked', error: message(session.issue) })
      }
      await sleep(3000, signal)
    }
  }

  const transfer = async (entry: Entry) => {
    const controller = new AbortController()
    entry.controller = controller
    const { signal } = controller
    update(entry, { phase: 'uploading', error: null })
    await admit(entry, signal)
    if (signal.aborted) throw new DOMException('aborted', 'AbortError')
    const id = entry.sessionId as string
    await send(entry, id, signal)
    return finish(entry, id, signal)
  }

  // Cancel settles server state before the row goes. A known session is aborted by its
  // id; a create that may have committed (or may still commit) is aborted by its UUID,
  // which needs no admission. The row stays visible as `canceling` until a confirmed
  // answer; past the window it stays as "Cancel not confirmed" with Retry.
  const settleCancel = async (entry: Entry) => {
    entry.running = true
    update(entry, { phase: 'canceling', error: null })
    const until = now() + CREATE_RETRY_MS
    try {
      for (;;) {
        try {
          if (entry.sessionId) await api.abortUpload(entry.sessionId)
          else if (entry.create !== 'none' && entry.create !== 'refused') await api.abortUploadByClient(entry.clientId)
          break
        } catch (err) {
          if (err instanceof UploadHttpError && err.code === 'already_complete') { onComplete(null); break }
          // The server keeps a changed partial as evidence; cancel cannot remove it.
          if (err instanceof UploadHttpError && err.code === 'upload_integrity') break
          if (now() > until) {
            update(entry, { phase: 'failed', error: CANCEL_UNCONFIRMED })
            return
          }
          await sleep(CANCEL_RETRY_MS)
        }
      }
    } finally {
      entry.running = false
      publish()
    }
    drop(entry)
  }

  const pump = async () => {
    if (pumping) return
    pumping = true
    try {
      for (;;) {
        const next = entries.find((e) => !e.canceled && e.phase === 'waiting' && !e.controller)
        if (!next) break
        next.running = true
        try {
          const candidateId = await transfer(next)
          drop(next)
          onComplete(candidateId)
        } catch (err) {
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
          phase: 'waiting', error: null, file, clientId: crypto.randomUUID(), sessionId: null, create: 'none',
          controller: null, canceled: false, running: false, createDeadline: now() + CREATE_RETRY_MS,
        })
      }
      publish()
      void pump()
    },
    retry(key: string) {
      const entry = entries.find((e) => e.key === key)
      // A transfer or cancel still settling keeps retrying by itself.
      if (!entry || entry.running) return
      if (entry.canceled) {
        if (entry.error === CANCEL_UNCONFIRMED) void settleCancel(entry)
        return
      }
      if (entry.error === ERRORS.upload_not_found) {
        // The same UUID is the only retry of an admission: a server row it may have made
        // is found again, never orphaned by a new UUID. The session is in doubt.
        Object.assign(entry, { sessionId: null, create: 'unknown', committed: 0, createDeadline: now() + CREATE_RETRY_MS })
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
    stop() {
      for (const entry of entries) entry.controller?.abort()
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
  const active = items.some((item) => item.phase !== 'failed' && item.phase !== 'blocked')
  useEffect(() => {
    if (!active) return
    const guard = (event: BeforeUnloadEvent) => event.preventDefault()
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [active])

  return { items, add: queue.add, cancel: queue.cancel, retry: queue.retry }
}
