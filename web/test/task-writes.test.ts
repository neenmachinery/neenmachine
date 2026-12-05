import { expect, test } from 'bun:test'
import { InfiniteQueryObserver, MutationObserver, QueryClient, QueryObserver } from '@tanstack/react-query'
import { UnknownWrite } from '../src/api'
import { ApiError, get, isProject, type Project, type Ticket } from '../src/pages/tasksApi'
import { pendingTaskComments, taskCommentsQuery, taskEntity, taskWrite, ticketListQuery, ticketQuery } from '../src/pages/tasksQuery'

const author = { name: 'test', login: null }
const audit = { created_at: '2026-12-02T00:00:00Z', updated_at: '2026-12-02T00:00:00Z', created_by: author, updated_by: author }
const project: Project = { ...audit, id: '0'.repeat(32), key: 'NM', name: 'test', description: '', archived: false, version: 1,
  ticket_count: 2, open_ticket_count: 2, doc_count: 0, arc_count: 0 }
const a: Ticket = { ...audit, project, id: '1'.repeat(32), key: 'NM-1', number: 1, title: 'a', body: '', links: [],
  status: 'todo', priority: 'none', labels: [], comment_count: 0, version: 1, arc: null }
const b: Ticket = { ...a, id: '2'.repeat(32), key: 'NM-2', number: 2, title: 'b' }
const json = (value: unknown, status = 200) => Response.json(value, { status })
const list = (items: Ticket[]) => json({ items, next_cursor: null, has_more: false })
const gate = <T>() => Promise.withResolvers<T>()
const deadline = <T>(promise: Promise<T>) => new Promise<T>((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error('test gate timed out')), 1000)
  void promise.then((value) => { clearTimeout(timer); resolve(value) }, (error) => { clearTimeout(timer); reject(error) })
})
const rejected = (promise: Promise<unknown>) => promise.then(() => null, (error) => error)

async function withFetch(handle: (url: URL, init: RequestInit) => Response | Promise<Response>, run: (cache: QueryClient) => Promise<void>) {
  const original = globalThis.fetch
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  globalThis.fetch = ((url, init) => Promise.resolve(handle(new URL(String(url), 'http://test'), init ?? {}))) as typeof fetch
  try { await run(cache) } finally { await cache.cancelQueries(); cache.clear(); globalThis.fetch = original }
}

for (const scenario of ['two rows', 'older first', 'newer first'] as const) test(`ticket ${scenario}: neither an older settle nor a refresh erases newer intent`, async () => {
  const firstSent = gate<void>(), secondSent = gate<void>(), firstResponse = gate<Response>(), secondResponse = gate<Response>()
  let storedA = a, storedB = b
  const different = scenario === 'two rows'
  await withFetch((url, init) => {
    if (init.method === 'PATCH') {
      const body = JSON.parse(String(init.body))
      expect(body.version).toBe(1)
      if (body.priority === 'high') { firstSent.resolve(); return deadline(firstResponse.promise) }
      secondSent.resolve(); return deadline(secondResponse.promise)
    }
    return url.pathname.endsWith('/tickets') ? list([storedA, storedB]) : json(url.pathname.endsWith(a.key) ? storedA : storedB)
  }, async (cache) => {
    const detail = ticketQuery(cache, a.key), rows = ticketListQuery(cache, '/tickets?limit=50')
    await Promise.all([cache.fetchQuery(detail), cache.fetchInfiniteQuery(rows)])
    const seen: string[] = [], seenRows: string[] = []
    const stop = new QueryObserver(cache, detail).subscribe((result) => { if (result.data) seen.push(result.data.priority) })
    const stopRows = new InfiniteQueryObserver(cache, rows).subscribe((result) => {
      const priority = result.data?.[0]?.items[0]?.priority
      if (priority) seenRows.push(priority)
    })
    const write = (entity: Ticket, priority: Ticket['priority']) => rejected(new MutationObserver(cache, taskWrite(cache, 'ticket'))
      .mutate({ kind: 'ticket', entity, fields: { priority } }))
    const first = write(a, 'high'), second = write(different ? b : a, 'urgent')
    try {
      await deadline(Promise.all([firstSent.promise, secondSent.promise]))
      const afterOverlay = seen.length, afterRows = seenRows.length
      storedA = { ...storedA, title: 'other tab' }
      await cache.refetchQueries({ queryKey: ['tickets'] })
      expect(cache.getQueryData(detail.queryKey)?.shown.value).toMatchObject({ title: 'other tab', priority: different ? 'high' : 'urgent' })
      const commitA = () => { storedA = { ...storedA, priority: 'high', version: 2 }; firstResponse.resolve(json(storedA)) }
      const commitB = () => {
        if (different) { storedB = { ...storedB, priority: 'urgent', version: 2 }; secondResponse.resolve(json(storedB)) }
        else { storedA = { ...storedA, priority: 'urgent', version: 2 }; secondResponse.resolve(json(storedA)) }
      }
      const refuseA = () => firstResponse.resolve(json({ detail: 'refused' }, 400))
      if (scenario === 'older first') {
        commitA(); expect(await deadline(first)).toBeNull()
        expect(cache.getQueryData(detail.queryKey)?.shown.value?.priority).toBe('urgent')
        expect(cache.getQueryData(rows.queryKey)?.pages[0].shown.value?.items[0].priority).toBe('urgent')
        // A real version-checked server refuses the other request after A commits.
        secondResponse.resolve(json({ current: storedA, code: 'stale_update' }, 409))
        expect(await deadline(second)).toMatchObject({ status: 409 })
      } else {
        commitB(); expect(await deadline(second)).toBeNull()
        if (!different) expect(cache.getQueryData(detail.queryKey)?.shown.value?.priority).toBe('urgent')
        refuseA(); expect(await deadline(first)).toMatchObject({ status: 400 })
      }
      const expected = scenario === 'older first' ? 'high' : different ? 'none' : 'urgent'
      if (!different) {
        for (const observation of [seen.slice(afterOverlay), seenRows.slice(afterRows)]) {
          const converge = scenario === 'older first' ? observation.indexOf(expected) : -1
          expect(converge < 0 ? observation : observation.slice(0, converge)).not.toContain('none')
          expect((converge < 0 ? observation : observation.slice(0, converge)).every((item) => item === 'urgent')).toBe(true)
          if (converge >= 0) expect(observation.slice(converge).every((item) => item === expected)).toBe(true)
        }
      }
      expect(cache.getQueryData(detail.queryKey)?.shown.value).toEqual(storedA)
      expect(cache.getQueryData(rows.queryKey)?.pages[0].shown.value?.items).toEqual([storedA, storedB])
    } finally { firstResponse.resolve(json({}, 400)); secondResponse.resolve(json({}, 400)); await deadline(Promise.all([first, second])); stop(); stopRows() }
  })
})

for (const phase of ['before send', 'during request', 'after commit', 'during reconcile'] as const) test(`ticket cancellation ${phase} is not success; raw reads determine the final state`, async () => {
  const sent = gate<void>(), reading = gate<void>(), release = gate<void>()
  const abort = new AbortController()
  let stored = a, dispatched = false, hold = false
  await withFetch(async (_url, init) => {
    if (init.method === 'PATCH') {
      dispatched = true
      if (phase !== 'during request') stored = { ...a, title: 'committed', version: 2 }
      sent.resolve()
      if (phase === 'during reconcile') { hold = true; return json(stored) }
      return deadline(new Promise<Response>((_, reject) => init.signal!.addEventListener('abort', () => reject(init.signal!.reason), { once: true })))
    }
    if (hold) { reading.resolve(); await deadline(release.promise); expect(init.signal?.aborted).toBe(false) }
    return json(stored)
  }, async (cache) => {
    const detail = ticketQuery(cache, a.key)
    await cache.fetchQuery(detail)
    if (phase === 'before send') abort.abort()
    const write = rejected(new MutationObserver(cache, taskWrite(cache, 'ticket'))
      .mutate({ kind: 'ticket', entity: a, fields: { title: 'committed' }, signal: abort.signal }))
    try {
      if (phase === 'during reconcile') await deadline(reading.promise)
      else if (phase !== 'before send') await deadline(sent.promise)
      abort.abort(); release.resolve()
      const error = await deadline(write)
      if (phase === 'before send') expect(error).toHaveProperty('name', 'AbortError')
      else { expect(error).toBeInstanceOf(UnknownWrite); expect(error.message).toContain('refreshed') }
      expect(dispatched).toBe(phase !== 'before send')
      expect(cache.getQueryData(detail.queryKey)?.shown.value).toEqual(stored)
    } finally { abort.abort(); release.resolve(); await deadline(write) }
  })
})

test('a 409 on a local project edit installs the authoritative fields under the next patch', async () => {
  const sent = gate<void>(), newerSent = gate<void>(), reply = gate<Response>(), newerReply = gate<Response>()
  const current = { ...project, description: 'other tab', name: 'server', version: 2 }
  await withFetch((_url, init) => {
    if (init.method !== 'PATCH') return json(current)
    if (JSON.parse(String(init.body)).name === 'first') { sent.resolve(); return deadline(reply.promise) }
    newerSent.resolve(); return deadline(newerReply.promise)
  }, async (cache) => {
    const write = (name: string) => rejected(new MutationObserver(cache, taskWrite(cache, 'project'))
      .mutate({ kind: 'project', entity: project, fields: { name } }))
    const old = write('first'), newer = write('second')
    try {
      await deadline(Promise.all([sent.promise, newerSent.promise]))
      reply.resolve(json({ current, code: 'stale_update' }, 409))
      expect(await deadline(old)).toBeInstanceOf(ApiError)
      expect(taskEntity(cache, project)).toMatchObject({ description: 'other tab', name: 'second' })
      expect(taskEntity(cache, await get<Project>('/projects/NM', isProject))).toMatchObject({ description: 'other tab', name: 'second' })
      newerReply.resolve(json({ current, code: 'stale_update' }, 409))
      expect(await deadline(newer)).toBeInstanceOf(ApiError)
      expect(taskEntity(cache, project)).toEqual(current)
    } finally { reply.resolve(json({}, 400)); newerReply.resolve(json({}, 400)); await deadline(Promise.all([old, newer])) }
  })
})

test('a refused comment removes only its pending row; a successful one appears exactly once with its server id', async () => {
  const refusal = gate<Response>(), success = gate<Response>(), sentRefusal = gate<void>(), sentSuccess = gate<void>()
  const comment = { id: 'server-id', body: 'keep me', author, created_at: audit.created_at }
  let items: typeof comment[] = []
  await withFetch((url, init) => {
    if (init.method === 'POST') {
      if (JSON.parse(String(init.body)).body === 'refused') { sentRefusal.resolve(); return deadline(refusal.promise) }
      sentSuccess.resolve(); return deadline(success.promise)
    }
    expect(url.pathname).toBe('/tasks/api/tickets/NM-1/comments')
    return json({ items, total: items.length, limit: 500, offset: 0 })
  }, async (cache) => {
    const query = taskCommentsQuery(a.key, a.version)
    await cache.fetchQuery(query)
    const write = (body: string) => rejected(new MutationObserver(cache, taskWrite(cache, 'comment'))
      .mutate({ kind: 'comment', ticket: a, fields: { body } }))
    const refused = write('refused'), saved = write('keep me')
    try {
      await deadline(Promise.all([sentRefusal.promise, sentSuccess.promise]))
      expect(pendingTaskComments(cache, a.key).map(([, body]) => body)).toEqual(['keep me', 'refused'])
      refusal.resolve(json({ detail: 'refused' }, 400))
      expect(await deadline(refused)).toBeInstanceOf(ApiError)
      expect(pendingTaskComments(cache, a.key).map(([, body]) => body)).toEqual(['keep me'])
      items = [comment]; success.resolve(json({ comment, ticket_version: 2 }))
      expect(await deadline(saved)).toBeNull()
      expect(pendingTaskComments(cache, a.key)).toEqual([])
      expect(cache.getQueryData(query.queryKey)?.page.items).toEqual(items)
    } finally { refusal.resolve(json({}, 400)); success.resolve(json({}, 400)); await deadline(Promise.all([refused, saved])) }
  })
})

const arc = { ...audit, id: '3'.repeat(32), project, version: 1, title: 'milestone', description: '', status: 'planned' as const, progress: { done: 0, total: 0 } }
const doc = { ...audit, id: '4'.repeat(32), project, title: 'notes', body: '' }
for (const [kind, path, detail, fields, item] of [
  ['project', '/projects', '/projects/NM', { key: 'NM', name: project.name }, project],
  ['ticket', '/projects/NM/tickets', '/tickets/NM-1', { title: a.title }, a],
  ['arc', '/projects/NM/arcs', `/arcs/${arc.id}`, { title: arc.title }, arc],
  ['doc', '/projects/NM/docs', `/docs/${doc.id}`, { title: doc.title, body: doc.body }, doc],
] as const) test(`${kind} create uses the shared owner and never accepts a valid object for the wrong resource`, async () => {
  let wrong = false
  const wrongItem = { ...item, ...('project' in item ? { project: { ...project, key: 'OTHER' } } : { key: 'OTHER' }) }
  await withFetch((url, init) => {
    if (init.method === 'POST') {
      expect(url.pathname).toBe(`/tasks/api${path}`)
      expect(JSON.parse(String(init.body))).toEqual(fields)
      return json(wrong ? wrongItem : item, 201)
    }
    expect(url.pathname).toBe(`/tasks/api${detail}`)
    return json(item)
  }, async (cache) => {
    const write = () => new MutationObserver(cache, taskWrite(cache, kind)).mutate({ kind, project: 'NM', fields })
    expect(await write()).toEqual(item)
    wrong = true
    expect(await rejected(write())).toBeInstanceOf(UnknownWrite)
  })
})
