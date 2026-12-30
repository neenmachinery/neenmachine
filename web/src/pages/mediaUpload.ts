import { useCallback, useEffect, useRef, useState } from 'react'
import {
  abortUpload,
  completeUpload,
  createUpload,
  readUpload,
  sendChunk,
  UploadHttpError,
  type UploadSession,
} from './mediaApi'

// The tab keeps only the File, its UUID, the session id, and the committed position.
// Files go one at a time; a lost reply is settled by reading the authoritative session.

type UploadPhase = 'waiting' | 'uploading' | 'finishing' | 'blocked' | 'failed'

export type UploadItem = {
  key: string
  name: string
  size: number
  committed: number
  inflight: number
  phase: UploadPhase
  error: string | null
  settling: boolean
}

type Entry = Omit<UploadItem, 'settling'> & {
  file: File
  clientId: string
  sessionId: string | null
  controller: AbortController | null
  canceled: boolean
  running: boolean
  createDeadline: number
}

const MAX_CHUNK = 8 * 1024 * 1024
const MIN_CHUNK = 1024 * 1024
const CREATE_RETRY_MS = 10 * 60 * 1000

const wait = (ms: number, signal: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const timer = setTimeout(resolve, ms)
    signal.addEventListener('abort', () => { clearTimeout(timer); reject(new DOMException('aborted', 'AbortError')) }, { once: true })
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

export function useUploadQueue(onComplete: (candidateId: string | null) => void) {
  const entries = useRef<Entry[]>([])
  const running = useRef(false)
  const [items, setItems] = useState<UploadItem[]>([])
  const complete = useRef(onComplete)
  complete.current = onComplete

  const publish = useCallback(() => {
    setItems(entries.current.map(({ key, name, size, committed, inflight, phase, error, running }) => ({ key, name, size, committed, inflight, phase, error, settling: running })))
  }, [])

  const update = useCallback((entry: Entry, patch: Partial<Entry>) => {
    Object.assign(entry, patch)
    publish()
  }, [publish])

  const drop = useCallback((entry: Entry) => {
    entries.current = entries.current.filter((e) => e !== entry)
    publish()
  }, [publish])

  const transfer = useCallback(async (entry: Entry) => {
    const controller = new AbortController()
    entry.controller = controller
    const { signal } = controller
    update(entry, { phase: 'uploading', error: null })
    // Admit: retry the same UUID only inside the create window, before any chunk is sent.
    while (!entry.sessionId) {
      try {
        const session = await createUpload(entry.clientId, entry.file)
        update(entry, { sessionId: session.id, committed: session.offset ?? 0 })
      } catch (err) {
        if (err instanceof UploadHttpError && err.code === 'upload_busy') {
          update(entry, { phase: 'waiting' })
          await wait((err.retryAfter ?? 5) * 1000, signal)
          update(entry, { phase: 'uploading' })
          continue
        }
        if (err instanceof UploadHttpError) throw err
        if (Date.now() > entry.createDeadline) throw new UploadHttpError(0, 'upload_not_found', '', null, null)
        await wait(2000, signal)
      }
    }
    const id = entry.sessionId
    let chunk = MAX_CHUNK
    while (entry.committed < entry.size) {
      const end = Math.min(entry.size, entry.committed + chunk)
      try {
        const session = await sendChunk(id, entry.file.slice(entry.committed, end), entry.committed, {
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
            await wait((err.retryAfter ?? 2) * 1000, signal)
            continue
          }
          throw err
        }
        // Lost reply or network drop: read the authoritative offset, then send only what is missing.
        if ((err as Error).message === 'timeout') chunk = Math.max(MIN_CHUNK, chunk / 2)
        await wait(2000, signal)
        try {
          const session = await readUpload(id)
          update(entry, { committed: session.offset ?? entry.committed })
        } catch (readErr) {
          if (readErr instanceof UploadHttpError && readErr.status === 404) throw readErr
        }
      }
    }
    update(entry, { phase: 'finishing' })
    for (;;) {
      let session: UploadSession
      try {
        session = await completeUpload(id)
      } catch (err) {
        if (err instanceof UploadHttpError && err.status !== 503 && err.code !== 'upload_busy') throw err
        await wait(2000, signal)
        continue
      }
      if (session.state === 'complete') return session.candidate_id
      if (session.issue === 'space_reserve' || session.issue === 'name_conflict' || session.issue === 'integrity') {
        update(entry, { phase: 'blocked', error: message(session.issue) })
      }
      await wait(3000, signal)
    }
  }, [update])

  const pump = useCallback(async () => {
    if (running.current) return
    running.current = true
    try {
      for (;;) {
        const next = entries.current.find((e) => !e.canceled && e.phase === 'waiting' && !e.controller)
        if (!next) break
        next.running = true
        try {
          const candidateId = await transfer(next)
          drop(next)
          complete.current(candidateId)
        } catch (err) {
          if (next.canceled) continue
          const code = err instanceof UploadHttpError ? err.code : 'request_error'
          update(next, { phase: code === 'space_reserve' ? 'blocked' : 'failed', error: message(code) })
        } finally {
          next.running = false
          publish()
        }
      }
    } finally {
      running.current = false
    }
  }, [drop, publish, transfer, update])

  const add = useCallback((files: Iterable<File>) => {
    for (const file of files) {
      entries.current.push({
        key: crypto.randomUUID(), name: file.name, size: file.size, committed: 0, inflight: 0,
        phase: 'waiting', error: null, file, clientId: crypto.randomUUID(), sessionId: null,
        controller: null, canceled: false, running: false, createDeadline: Date.now() + CREATE_RETRY_MS,
      })
    }
    publish()
    void pump()
  }, [publish, pump])

  const retry = useCallback((key: string) => {
    const entry = entries.current.find((e) => e.key === key)
    // A transfer still settling its finalize keeps retrying by itself.
    if (!entry || entry.running) return
    if (entry.error === ERRORS.upload_not_found) {
      Object.assign(entry, { sessionId: null, committed: 0, clientId: crypto.randomUUID(), createDeadline: Date.now() + CREATE_RETRY_MS })
    }
    update(entry, { phase: 'waiting', error: null, controller: null })
    void pump()
  }, [pump, update])

  const cancel = useCallback(async (key: string) => {
    const entry = entries.current.find((e) => e.key === key)
    if (!entry) return
    entry.canceled = true
    entry.controller?.abort()
    drop(entry)
    if (entry.sessionId) {
      // Cancel the active request first, then ask the server to verify and remove the partial.
      for (let attempt = 0; attempt < 5; attempt++) {
        try {
          await abortUpload(entry.sessionId)
          break
        } catch (err) {
          if (err instanceof UploadHttpError && err.code === 'already_complete') { complete.current(null); break }
          await new Promise((resolve) => setTimeout(resolve, 1000))
        }
      }
    }
    void pump()
  }, [drop, pump])

  useEffect(() => () => { for (const entry of entries.current) entry.controller?.abort() }, [])

  // Leaving the tab drops the File; ask before losing an unfinished transfer.
  const active = items.some((item) => item.phase !== 'failed' && item.phase !== 'blocked')
  useEffect(() => {
    if (!active) return
    const guard = (event: BeforeUnloadEvent) => event.preventDefault()
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [active])

  return { items, add, cancel, retry }
}
