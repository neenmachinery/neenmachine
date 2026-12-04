import { expect, test } from 'bun:test'
import { QueryClient } from '@tanstack/react-query'
import { artifactUploads } from '../src/pages/artifactUploads'

class Transfer {
  static requests: Transfer[] = []
  upload: { onprogress?: (event: object) => void } = {}
  onload?: () => void
  onabort?: () => void
  onloadend?: () => void
  status = 0
  responseText = ''
  url = ''
  open(_: string, url: string) { this.url = url }
  send() { Transfer.requests.push(this) }
  abort() { this.onabort?.(); this.onloadend?.() }
  reply(status: number, body: object) {
    this.status = status
    this.responseText = JSON.stringify(body)
    this.onload?.()
    this.onloadend?.()
  }
}

function state(owner: ReturnType<typeof artifactUploads>, check: () => boolean) {
  if (check()) return Promise.resolve()
  return new Promise<void>((resolve, reject) => {
    const stop = owner.subscribe(() => { if (check()) { cleanup(); resolve() } })
    const timer = setTimeout(() => { cleanup(); reject(new Error('upload queue did not settle')) }, 1000)
    function cleanup() { stop(); clearTimeout(timer) }
  })
}

test('duplicate uploads own separate progress, queued cancel, refusal retry and dispatched stop', async () => {
  const client = new QueryClient()
  const xhr = Object.getOwnPropertyDescriptor(globalThis, 'XMLHttpRequest')
  const onLine = Object.getOwnPropertyDescriptor(navigator, 'onLine')
  const originalFetch = globalThis.fetch
  const file = new File(['abc'], 'same.zip')
  const item = { id: 'committed', name: file.name, size: 3, raw_url: '/artifacts/api/files/committed/raw', sha256: 'abc', folder_id: 'dest' }
  try {
    Object.defineProperty(navigator, 'onLine', { configurable: true, value: true })
    Object.defineProperty(globalThis, 'XMLHttpRequest', { configurable: true, value: Transfer })
    globalThis.fetch = (async () => Response.json({ items: [item], total: 1, folders: [], path: [] })) as typeof fetch
    const owner = artifactUploads(client)
    owner.add([file, file, file], 'dest', 10)
    const [first, canceled, last] = owner.get().map(({ id }) => id)
    expect(owner.get().map(({ state }) => state)).toEqual(['queued', 'queued', 'queued'])
    owner.cancel(canceled)
    await Promise.resolve()
    expect(Transfer.requests).toHaveLength(1)
    const [sent] = Transfer.requests
    expect(sent.url).toBe('/artifacts/api/files?folder=dest')
    sent.upload.onprogress?.({ lengthComputable: true, loaded: 3, total: 4 })
    expect(owner.get().map(({ id, progress }) => [id, progress])).toEqual([[first, 0.75], [last, undefined]])
    sent.reply(409, { detail: 'refused' })
    await state(owner, () => owner.get().at(-1)?.state === 'sending')
    owner.cancel(last)
    await state(owner, () => owner.get().at(-1)?.state === 'unknown')
    expect(owner.get().at(-1)?.message).toInclude('may have saved')
    owner.retry(last)
    owner.retry(first)
    expect(Transfer.requests).toHaveLength(3)
    Transfer.requests[2].reply(201, item)
    await state(owner, () => !owner.get().some(({ id }) => id === first))
    expect(owner.get().map(({ id, state }) => [id, state])).toEqual([[last, 'unknown']])
    expect(Transfer.requests).toHaveLength(3)
  } finally {
    if (xhr) Object.defineProperty(globalThis, 'XMLHttpRequest', xhr)
    else Reflect.deleteProperty(globalThis, 'XMLHttpRequest')
    if (onLine) Object.defineProperty(navigator, 'onLine', onLine)
    else Reflect.deleteProperty(navigator, 'onLine')
    globalThis.fetch = originalFetch
    client.clear()
    Transfer.requests = []
  }
})
