import { afterEach, expect, test } from 'bun:test'
import { MutationObserver, QueryClient, QueryObserver } from '@tanstack/react-query'
import { artifactChange, artifactQuery, listingQuery } from '../src/pages/artifactsQuery'
import { ticketListQuery, ticketQuery, ticketStatusChange } from '../src/pages/tasksQuery'
import type { Artifact, Folder } from '../src/pages/artifactsApi'
import type { Ticket } from '../src/pages/tasksApi'

const original = globalThis.fetch
const time = '2026-12-02T00:00:00Z'
const author = { name: 'test', login: null }
const ticket: Ticket = {
  id: '1'.repeat(32), key: 'NM-1', title: 'original', number: 1, status: 'todo', priority: 'none', version: 1,
  body: '', links: [], labels: [], project: { id: '0'.repeat(32), key: 'NM', name: 'test' }, arc: null,
  comment_count: 0, created_at: time, updated_at: time, created_by: author, updated_by: author,
}
const file: Artifact = { id: 'file', name: 'file.pdf', kind: 'pdf', mime: 'application/pdf', folder_id: null, size: 103,
  sha256: 'a'.repeat(64), raw_url: '/raw', download_url: '/raw?download=1', created_at: time }
const folder = (id: string): Folder => ({ id, name: id, parent_id: null, created_at: time })
const client = () => new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
const observe = <T>(promise: Promise<T>) => promise.then(() => null, (error: Error) => error)
const json = (body: unknown, status = 200) => Response.json(body, { status })
const tick = () => new Promise((ok) => setTimeout(ok, 0))
async function until(condition: () => boolean) {
  const stop = performance.now() + 1000
  while (!condition()) {
    if (performance.now() > stop) throw new Error('timed out waiting for request')
    await tick()
  }
}
function gate<T>() {
  const { promise, resolve, reject } = Promise.withResolvers<T>()
  return { promise, resolve, reject }
}
function transport(handler: (url: URL, init: RequestInit) => Promise<Response> | Response) {
  globalThis.fetch = ((url: string, init: RequestInit = {}) => Promise.resolve(handler(new URL(url, 'http://localhost'), init))) as typeof fetch
}
afterEach(() => { globalThis.fetch = original })

for (const order of ['older first', 'newer first']) test(`same file, ${order}: newer intent holds through the other settle read; final shows last commit`, async () => {
  const cache = client()
  const options = artifactQuery(cache, file.id)
  let stored = file
  const requests = new Map<string, ReturnType<typeof gate<void>>>()
  transport(async (_url, init) => {
    if (init.method !== 'PATCH') return json(stored)
    const { folder_id } = JSON.parse(String(init.body))
    const response = gate<void>()
    requests.set(folder_id, response)
    await response.promise
    stored = { ...stored, folder_id }
    return json(stored)
  })
  await cache.fetchQuery(options)
  const where = () => cache.getQueryData(options.queryKey)?.shown.value?.folder_id
  const write = (folder: string) => new MutationObserver(cache, artifactChange(cache)).mutate({ entity: { file, kind: 'file' }, folder })
  const first = write('a')
  const second = write('b')
  try {
    expect(where()).toBe('b')
    await until(() => requests.size === 2)
    requests.get(order === 'older first' ? 'a' : 'b')!.resolve()
    await (order === 'older first' ? first : second)
    expect(where()).toBe('b')
    requests.get(order === 'older first' ? 'b' : 'a')!.resolve()
    await Promise.all([first, second])
    expect(where()).toBe(stored.folder_id)
    expect(cache.getQueryData(options.queryKey)?.shown.value).toEqual(stored)
  } finally { requests.forEach((request) => request.resolve()); await Promise.allSettled([first, second]); cache.clear() }
})

test('two folders: late failure cannot overwrite a successful rename or a refresh-owned field', async () => {
  const cache = client()
  let folders = [folder('a'), folder('b')]
  const failure = gate<Response>()
  const query = listingQuery(cache, '')
  transport((url, init) => {
    if (init.method !== 'PATCH') return json({ folders, items: [], path: [], total: 0 })
    if (url.pathname.endsWith('/a')) return failure.promise
    const b = { ...folders[1], name: 'saved b' }
    folders = [{ ...folders[0], created_at: 'refreshed' }, b]
    return json(b)
  })
  await cache.fetchQuery(query)
  const rename = (target: Folder, name: string) => new MutationObserver(cache, artifactChange(cache)).mutate({ entity: { ...target, kind: 'folder' }, name })
  const a = observe(rename(folders[0], 'pending a'))
  try {
    expect(cache.getQueryData(query.queryKey)?.shown.value?.folders[0].name).toBe('pending a')
    await rename(folders[1], 'saved b')
    const read = () => cache.getQueryData(query.queryKey)?.shown.value?.folders
    expect(read()).toEqual([{ ...folders[0], name: 'pending a' }, folders[1]])
    failure.resolve(json({ detail: 'name refused' }, 400))
    expect((await a)?.message).toBe('name refused')
    expect(read()).toEqual(folders)
  } finally { failure.resolve(json({}, 500)); await a; cache.clear() }
})

test('409 installs the current ticket version and unowned fields beneath a newer status in every cached occurrence', async () => {
  const cache = client()
  let stored = ticket
  const requests = new Map<string, ReturnType<typeof gate<Response>>>()
  const reconciliation = gate<void>()
  const detail = ticketQuery(cache, ticket.key)
  const list = ticketListQuery(cache, '/tickets?limit=50')
  let holdReads = false
  let reads = 0
  transport(async (url, init) => {
    if (init.method === 'PATCH') {
      const body = JSON.parse(String(init.body))
      expect(body.version).toBe(1)
      const request = gate<Response>()
      requests.set(body.status, request)
      return request.promise
    }
    if (holdReads) { reads++; await reconciliation.promise }
    return url.pathname.endsWith('/tickets') ? json({ items: [stored], total: 1, limit: 50, offset: 0 }) : json(stored)
  })
  await Promise.all([cache.fetchQuery(detail), cache.fetchQuery(list)])
  const write = (status: Ticket['status']) => observe(new MutationObserver(cache, ticketStatusChange(cache)).mutate({ ticket, fields: { status } }))
  const first = write('in_progress')
  const second = write('done')
  try {
    await until(() => requests.size === 2)
    stored = { ...ticket, title: 'from another tab', status: 'backlog', version: 2 }
    holdReads = true
    requests.get('in_progress')!.resolve(json({ code: 'stale_update', current: stored }, 409))
    await until(() => reads === 2)
    const projected = { ...stored, status: 'done' }
    expect(cache.getQueryData(detail.queryKey)?.shown.value).toEqual(projected)
    expect(cache.getQueryData(list.queryKey)?.shown.value?.items[0]).toEqual(projected)
    reconciliation.resolve()
    expect(await first).toHaveProperty('status', 409)
    expect(cache.getQueryData(detail.queryKey)?.shown.value?.status).toBe('done')
    requests.get('done')!.resolve(json({ code: 'stale_update', current: stored }, 409))
    expect(await second).toHaveProperty('status', 409)
    expect(cache.getQueryData(detail.queryKey)?.shown.value).toEqual(stored)
  } finally {
    reconciliation.resolve()
    requests.forEach((request) => request.resolve(json({}, 500)))
    await Promise.all([first, second]); cache.clear()
  }
})

for (const phase of ['before dispatch', 'during request', 'after commit', 'during reconcile']) test(`abort ${phase} reconciles, without canceling the authoritative read`, async () => {
  const cache = client()
  const query = artifactQuery(cache, file.id)
  let stored = file
  let sent = false
  let refreshing = false
  const abort = new AbortController()
  const hold = gate<void>()
  transport(async (_, init) => {
    if (init.method !== 'PATCH') {
      if (sent && phase === 'during reconcile') { refreshing = true; await hold.promise }
      return json(stored)
    }
    sent = true
    if (phase !== 'during request') stored = { ...file, folder_id: 'target' }
    if (phase === 'during reconcile') return json(stored)
    return new Promise((_, reject) => init.signal!.addEventListener('abort', () => reject(init.signal!.reason), { once: true }))
  })
  await cache.fetchQuery(query)
  if (phase === 'before dispatch') abort.abort()
  const result = observe(new MutationObserver(cache, artifactChange(cache)).mutate({ entity: { file, kind: 'file' }, folder: 'target', signal: abort.signal }))
  try {
    if (phase === 'during reconcile') await until(() => refreshing)
    else if (phase !== 'before dispatch') await until(() => sent)
    abort.abort()
    hold.resolve()
    const error = await result
    expect(!!error).toBe(phase !== 'during reconcile')
    expect(sent).toBe(phase !== 'before dispatch')
    expect(cache.getQueryData(query.queryKey)?.shown.value).toEqual(stored)
  } finally { abort.abort(); hold.resolve(); await result; cache.clear() }
})

for (const kind of ['400', '500', 'timeout', 'malformed commit']) test(`${kind}: status converges to an authoritative read`, async () => {
  const cache = client()
  const query = ticketQuery(cache, ticket.key)
  let stored = ticket
  transport((_url, init) => {
    if (init.method !== 'PATCH') return json(stored)
    if (kind === 'timeout') throw new DOMException('timed out', 'TimeoutError')
    if (kind === 'malformed commit') { stored = { ...ticket, status: 'done', version: 2 }; return json({ status: 'done' }) }
    return json({ code: 'refused' }, Number(kind))
  })
  await cache.fetchQuery(query)
  const result = observe(new MutationObserver(cache, ticketStatusChange(cache)).mutate({ ticket, fields: { status: 'done' } }))
  try {
    expect(cache.getQueryData(query.queryKey)?.shown.value?.status).toBe('done')
    expect(await result).toBeInstanceOf(Error)
    expect(cache.getQueryData(query.queryKey)?.shown.value).toEqual(stored)
  } finally { await result; cache.clear() }
})

test('unmount during an active reconciliation does not strand the cache on a canceled read', async () => {
  const cache = client()
  const query = artifactQuery(cache, file.id)
  const mounted = new QueryObserver(cache, query)
  const hold = gate<void>()
  let stored = file
  let readsAfterCommit = 0
  transport(async (_, init) => {
    if (init.method === 'PATCH') {
      stored = { ...file, folder_id: 'target', size: 200 }
      return json(stored)
    }
    if (stored !== file && ++readsAfterCommit === 1) await hold.promise
    return json(stored)
  })
  const unsubscribe = mounted.subscribe(() => {})
  await cache.fetchQuery(query)
  const write = new MutationObserver(cache, artifactChange(cache)).mutate({ entity: { file, kind: 'file' }, folder: 'target' })
  try {
    await until(() => readsAfterCommit === 1)
    unsubscribe()
    hold.resolve()
    await write
    expect(readsAfterCommit).toBe(2)
    expect(cache.getQueryData(query.queryKey)?.shown.value).toEqual(stored)
  } finally { unsubscribe(); hold.resolve(); await write; cache.clear() }
})

test('unselected drag moves the id from source to cached destination before PATCH returns', async () => {
  const cache = client()
  const source = listingQuery(cache, '')
  const destination = listingQuery(cache, 'target')
  const matching = listingQuery(cache, 'target', 'FILE')
  const excluded = listingQuery(cache, 'target', 'other')
  const everywhere = listingQuery(cache, '', 'file', true)
  let stored = file
  const hold = gate<void>()
  transport(async (url, init) => {
    if (init.method === 'PATCH') { await hold.promise; stored = { ...file, folder_id: 'target' }; return json(stored) }
    if (url.pathname.endsWith('/file')) return json(stored)
    const folder = url.searchParams.get('folder') || null
    const matches = url.searchParams.get('q') !== 'other'
    const items = matches && (url.searchParams.has('everywhere') || stored.folder_id === folder) ? [stored] : []
    return json({ folders: [], path: [], items, total: items.length })
  })
  const reads = [source, destination, matching, excluded, everywhere]
  await Promise.all(reads.map((query) => cache.fetchQuery(query)))
  const ids = () => reads.map((query) => cache.getQueryData(query.queryKey)?.shown.value?.items.map(({ id }) => id))
  const write = new MutationObserver(cache, artifactChange(cache)).mutate({ entity: { file, kind: 'file' }, folder: 'target' })
  try {
    expect(ids()).toEqual([[], [file.id], [file.id], [], [file.id]])
    expect(cache.getQueryState(artifactQuery(cache, file.id).queryKey)).toBeUndefined()
    hold.resolve()
    await write
    expect(ids()).toEqual([[], [file.id], [file.id], [], [file.id]])
  } finally { hold.resolve(); await write; cache.clear() }
})

for (const domain of ['artifact', 'ticket'] as const) {
  for (const fault of ['malformed 2xx', 'transport loss'] as const) {
    test(`${domain}: ${fault} after commit plus failed reconcile keeps the overlay until a later read`, async () => {
      const cache = client()
      const artifact = artifactQuery(cache, file.id)
      const task = ticketQuery(cache, ticket.key)
      const isArtifact = domain === 'artifact'
      const original = isArtifact ? file : ticket
      const committed = isArtifact ? { ...file, folder_id: 'target', size: 512 } : { ...ticket, version: 2, status: 'done', title: 'from server' }
      let stored: unknown = original
      let unreadable = false
      transport((_url, init) => {
        if (init.method === 'PATCH') {
          stored = committed
          unreadable = true
          if (fault === 'transport loss') throw new TypeError('connection lost')
          return json({})
        }
        return unreadable ? json({}, 503) : json(stored)
      })
      const read = async () => isArtifact ? cache.fetchQuery(artifact) : cache.fetchQuery(task)
      await read()
      const result = isArtifact
        ? observe(new MutationObserver(cache, artifactChange(cache)).mutate({ entity: { file, kind: 'file' }, folder: 'target' }))
        : observe(new MutationObserver(cache, ticketStatusChange(cache)).mutate({ ticket, fields: { status: 'done' } }))
      try {
        const error = await result
        const shown = () => isArtifact ? cache.getQueryData(artifact.queryKey)?.shown.value : cache.getQueryData(task.queryKey)?.shown.value
        expect(shown()).toMatchObject(isArtifact ? { folder_id: 'target' } : { status: 'done' })
        expect(error?.message).toMatch(/status unknown/)
        unreadable = false
        await read()
        expect(shown()).toEqual(committed)
      } finally { cache.clear() }
    })
  }
}
