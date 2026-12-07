import { expect, test } from 'bun:test'
import { InfiniteQueryObserver, MutationObserver, QueryClient, QueryObserver } from '@tanstack/react-query'
import { UnknownWrite } from '../src/api'
import { artifactChange, artifactQuery, listingQuery, trashQuery, uploadLimits } from '../src/pages/artifactsQuery'
import { ticketListQuery, ticketQuery, ticketChange } from '../src/pages/tasksQuery'
import type { Artifact, Folder } from '../src/pages/artifactsApi'
import type { Ticket } from '../src/pages/tasksApi'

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
    return url.pathname.endsWith('/tickets') ? json({ items: [stored], next_cursor: null, has_more: false }) : json(stored)
  })
  await Promise.all([cache.fetchQuery(detail), cache.fetchInfiniteQuery(list)])
  const write = (status: Ticket['status']) => observe(new MutationObserver(cache, ticketChange(cache)).mutate({ ticket, fields: { status } }))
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
    expect(cache.getQueryData(list.queryKey)?.pages[0].shown.value?.items[0]).toEqual(projected)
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

test('priority shows before its write lands and a refused priority rolls back without touching a pending status', async () => {
  const cache = client()
  const detail = ticketQuery(cache, ticket.key)
  const list = ticketListQuery(cache, '/tickets?limit=50')
  const requests = new Map<string, ReturnType<typeof gate<Response>>>()
  transport((url, init) => {
    if (init.method === 'PATCH') {
      const body = JSON.parse(String(init.body))
      const request = gate<Response>()
      requests.set('priority' in body ? 'priority' : 'status', request)
      return request.promise
    }
    return url.pathname.endsWith('/tickets') ? json({ items: [ticket], next_cursor: null, has_more: false }) : json(ticket)
  })
  await Promise.all([cache.fetchQuery(detail), cache.fetchInfiniteQuery(list)])
  const shown = () => [cache.getQueryData(detail.queryKey)?.shown.value, cache.getQueryData(list.queryKey)?.pages[0].shown.value?.items[0]]
  const write = (fields: Partial<Ticket>) => observe(new MutationObserver(cache, ticketChange(cache)).mutate({ ticket, fields }))
  const priority = write({ priority: 'high' })
  const status = write({ status: 'done' })
  try {
    await until(() => requests.size === 2)
    for (const row of shown()) expect(row).toMatchObject({ priority: 'high', status: 'done' })
    requests.get('priority')!.resolve(json({ code: 'invalid' }, 400))
    expect(await priority).toHaveProperty('status', 400)
    for (const row of shown()) expect(row).toMatchObject({ priority: 'none', status: 'done' })
  } finally {
    requests.forEach((request) => request.resolve(json({}, 500)))
    await Promise.all([priority, status]); cache.clear()
  }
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
  const result = observe(new MutationObserver(cache, ticketChange(cache)).mutate({ ticket, fields: { status: 'done' } }))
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

test('file move projects one membership and total per cached listing family', async () => {
  let cache = client()
  const families = [['', '', false], ['target', '', false], ['', 'FILE', false],
    ['target', 'FILE', false], ['target', 'other', false], ['', 'FILE', true], ['target', 'ﬁle', false]] as const
  const pages = () => families.map(([folder, q, everywhere]) =>
    [0, 50].map((offset) => listingQuery(cache, folder, q, everywhere, offset)))
  let stored = file
  let hold = gate<void>()
  let dispatched = false
  let outcome = ''
  let canceledRead = false
  let blockRead = false
  let latePage: ReturnType<typeof gate<void>> | undefined
  transport(async (url, init) => {
    if (init.method === 'PATCH') {
      dispatched = true
      await hold.promise
      if (outcome === 'refused') return json({ detail: 'refused' }, 400)
      stored = { ...file, folder_id: 'target' }
      if (outcome === 'canceled') init.signal?.throwIfAborted()
      return json(stored)
    }
    if (url.pathname.endsWith('/file')) return json(stored)
    if (blockRead) await new Promise<void>((resolve) => init.signal?.addEventListener('abort', () => {
      canceledRead = true
      resolve()
    }, { once: true }))
    const folder = url.searchParams.get('folder') || null
    const q = url.searchParams.get('q') ?? ''
    const everywhere = url.searchParams.has('everywhere')
    const included = q !== 'other' && (everywhere || stored.folder_id === folder)
    const offset = Number(url.searchParams.get('offset'))
    if (q === 'ﬁle' && offset === 50) await latePage?.promise
    // A repeated id in a stale everywhere page must not render twice.
    const items = included && (offset === 0 || everywhere) ? [stored] : []
    return json({ folders: [], path: [], items, total: 50 + Number(included) })
  })
  const read = () => Promise.all(pages().flat().map((query) => cache.fetchQuery(query)))
  const assertFamilies = (moved: boolean, held = false) => {
    const members = moved ? [0, 1, 0, 1, 0, 1, Number(!held)] : [1, 0, 1, 0, 0, 1, 0]
    const values = pages().map((family) => family.map(({ queryKey }) => cache.getQueryData(queryKey)?.shown.value))
    expect(values.map((family) => family.map((page) => page?.total))).toEqual(members.map((n) => [50 + n, 50 + n]))
    expect(values.map((family) => family.flatMap((page) => page?.items ?? []).filter(({ id }) => id === file.id).length)).toEqual(members)
  }
  try {
    for (outcome of ['refused', 'canceled', 'success']) {
      stored = file
      dispatched = false
      hold = gate<void>()
      cache.clear()
      await read()
      const controller = new AbortController()
      blockRead = outcome === 'canceled'
      const refresh = blockRead ? observe(cache.fetchQuery(pages()[0][1])) : undefined
      blockRead = false
      const write = new MutationObserver(cache, artifactChange(cache)).mutate({
        entity: { file, kind: 'file' }, folder: 'target', signal: controller.signal,
      })
      const result = observe(write)
      try {
        await until(() => dispatched)
        assertFamilies(true, true)
        if (outcome === 'canceled') controller.abort()
        if (outcome === 'success') {
          // An unproved Unicode match stays stale until the first server page
          // arrives. Its new total must reach the still-refetching sibling.
          latePage = gate<void>()
          hold.resolve()
          const [first] = pages().at(-1)!
          await until(() => cache.getQueryData(first.queryKey)?.shown.value?.total === 51)
          assertFamilies(true)
        }
      } finally { latePage?.resolve(); hold.resolve(); await result; await refresh }
      const error = await result
      if (outcome === 'success') expect(error).toBeNull()
      else if (outcome === 'canceled') expect(error).toBeInstanceOf(UnknownWrite)
      else expect(error).toHaveProperty('status', 400)
      if (outcome === 'canceled') expect(canceledRead).toBe(true)
      assertFamilies(outcome !== 'refused')
    }
    cache.clear()
    cache = client()
    await read()
    assertFamilies(true)
  } finally { cache.clear() }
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
        : observe(new MutationObserver(cache, ticketChange(cache)).mutate({ ticket, fields: { status: 'done' } }))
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

test('a list refetch walks its pages again from the first, so a ticket inserted above a page boundary hides no row', async () => {
  const cache = client()
  const row = (n: number): Ticket => ({ ...ticket, id: n.toString(16).padStart(32, '0'), key: `NM-${n}`, number: n })
  const stored = [4, 3, 2, 1].map(row)
  transport((url) => {
    const after = url.searchParams.get('cursor')
    const start = after ? stored.findIndex(({ id }) => id === after) + 1 : 0
    const items = stored.slice(start, start + 2)
    const more = start + 2 < stored.length
    return json({ items, next_cursor: more ? items.at(-1)!.id : null, has_more: more })
  })
  const observer = new InfiniteQueryObserver(cache, ticketListQuery(cache, '/tickets?limit=2'))
  const stop = observer.subscribe(() => {})
  try {
    await observer.refetch()
    await observer.fetchNextPage()
    stored.unshift(row(5))
    const { data, hasNextPage } = await observer.refetch()
    expect(data!.flatMap((page) => page!.items.map(({ key }) => key))).toEqual(['NM-5', 'NM-4', 'NM-3', 'NM-2'])
    expect(hasNextPage).toBe(true)
  } finally { stop(); cache.clear() }
})

for (const change of ['folder rename', 'file move to the root']) test(`${change} sends its write while limits and trash reads are cached`, async () => {
  const cache = client()
  const query = listingQuery(cache, '')
  let listing = { folders: [folder('a')], items: [{ ...file, folder_id: 'a' }], path: [], total: 1 }
  let patched = false
  transport((url, init) => {
    if (url.pathname.endsWith('/limits')) return json({ max_bytes: 1 })
    if (url.pathname.endsWith('/trash')) return json({ items: [], total: 0 })
    if (init.method !== 'PATCH') return json(listing)
    patched = true
    const body = JSON.parse(String(init.body))
    if ('name' in body) return json((listing = { ...listing, folders: [{ ...folder('a'), name: body.name }] }).folders[0])
    return json((listing = { ...listing, items: [{ ...file, folder_id: null }] }).items[0])
  })
  await Promise.all([cache.fetchQuery(query), cache.fetchQuery(uploadLimits()), cache.fetchQuery(trashQuery(''))])
  const write = new MutationObserver(cache, artifactChange(cache))
  const error = await observe(change === 'folder rename'
    ? write.mutate({ entity: { ...folder('a'), kind: 'folder' }, name: 'renamed' })
    : write.mutate({ entity: { kind: 'file', file: { ...file, folder_id: 'a' } }, folder: null }))
  try {
    expect(patched).toBe(true)
    expect(error).toBeNull()
    const shown = cache.getQueryData(query.queryKey)?.shown.value
    if (change === 'folder rename') expect(shown?.folders[0].name).toBe('renamed')
    else expect(shown?.items[0].folder_id).toBeNull()
  } finally { cache.clear() }
})
