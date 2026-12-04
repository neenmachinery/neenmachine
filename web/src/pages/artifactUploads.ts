import { useEffect, useSyncExternalStore } from 'react'
import { type QueryClient, useQueryClient } from '@tanstack/react-query'
import { isWriteRefusal, UnknownWrite } from '../api'
import { size } from '../size'
import { api, isArtifact } from './artifactsApi'
import { errorText, failure } from './artifactCommands'
import { listingQuery, refreshArtifacts, useArtifactsOnline } from './artifactsQuery'

type Upload = { id: number; file: File; folder: string; progress?: number; message?: string;
  state: 'queued' | 'sending' | 'refused' | 'unknown' | 'too-large' | 'saved' }

function send({ file, folder }: Upload, signal: AbortSignal, progress: (fraction: number) => void) {
  return new Promise<void>((resolve, reject) => {
    signal.throwIfAborted()
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${api}/files?${new URLSearchParams({ folder })}`)
    xhr.upload.onprogress = ({ lengthComputable, loaded, total }) => {
      if (lengthComputable && total > 0) progress(Math.min(loaded / total, 1))
    }
    const unknown = () => reject(new UnknownWrite('upload response not received'))
    xhr.onerror = xhr.onabort = unknown
    xhr.onload = () => {
      if (isWriteRefusal(xhr.status)) return reject(new Error(errorText(xhr.status, xhr.responseText)))
      try {
        const body = JSON.parse(xhr.responseText)
        if (xhr.status === 201 && isArtifact(body) && body.folder_id === (folder || null)) return resolve()
      } catch {}
      unknown()
    }
    const abort = () => xhr.abort()
    signal.addEventListener('abort', abort, { once: true })
    xhr.onloadend = () => signal.removeEventListener('abort', abort)
    const form = new FormData()
    form.append('file', file)
    try { xhr.send(form) } catch { unknown() }
  })
}

// Serialize transfers: each intent owns a unique key, not its filename or content hash.
// The API does not provide a receipt for a lost response, or promise that abort rolls back.
export function artifactUploads(client: QueryClient) {
  let rows: Upload[] = []
  let next = 0
  let active: { id: number; controller: AbortController } | undefined
  const listeners = new Set<() => void>()
  const set = (value: Upload[]) => { rows = value; for (const notify of listeners) notify() }
  const update = (id: number, change: Partial<Upload>) => set(rows.map((row) => row.id === id ? { ...row, ...change } : row))
  const discard = (id: number) => set(rows.filter((row) => row.id !== id))
  const online = () => navigator.onLine

  async function pump() {
    if (active || !online()) return
    const row = rows.find(({ state }) => state === 'queued')
    if (!row) return
    const { id, folder } = row
    const controller = new AbortController()
    active = { id, controller }
    update(id, { state: 'sending', progress: undefined })
    try {
      await send(row, controller.signal, (progress) => update(id, { progress }))
      update(id, { state: 'saved', message: 'uploaded. refreshing files…' })
      await refreshArtifacts(client)
      const listing = listingQuery(client, folder)
      const read = await client.fetchQuery(listing).catch(() => undefined)
      if (read) discard(id)
      else update(id, { message: 'uploaded. refresh to see the file.' })
    } catch (error) {
      const unknown = error instanceof UnknownWrite
      update(id, { state: unknown ? 'unknown' : 'refused', message: unknown && controller.signal.aborted
        ? 'transfer stopped. the server may have saved this file; check before uploading again.' : failure(error) })
      if (unknown) void refreshArtifacts(client)
    } finally {
      active = undefined
      void pump()
    }
  }

  return {
    get: () => rows,
    subscribe: (notify: () => void) => { listeners.add(notify); return () => { listeners.delete(notify) } },
    add(files: File[], folder: string, max: number) {
      if (!files.length || !online()) return
      set([...rows, ...files.map((file): Upload => ({ id: next++, file, folder, ...(file.size > max
        ? { state: 'too-large', message: `larger than the ${size(max)} limit` } : { state: 'queued' }) }))])
      // Let the placeholder commit before the transfer starts.
      queueMicrotask(() => void pump())
    },
    cancel(id: number) {
      const state = rows.find((row) => row.id === id)?.state
      if (state === 'sending' && active?.id === id) active.controller.abort()
      else if (state && state !== 'sending') discard(id)
    },
    retry(id: number) {
      if (!online() || rows.find((row) => row.id === id)?.state !== 'refused') return
      update(id, { state: 'queued', message: undefined })
      void pump()
    },
    resume: () => { void pump() },
  }
}

const owners = new WeakMap<QueryClient, ReturnType<typeof artifactUploads>>()
export function useArtifactUploads() {
  const client = useQueryClient()
  if (!owners.has(client)) owners.set(client, artifactUploads(client))
  const owner = owners.get(client)!
  const rows = useSyncExternalStore(owner.subscribe, owner.get)
  const online = useArtifactsOnline()
  useEffect(() => { if (online) owner.resume() }, [online, owner])
  return { owner, rows }
}
