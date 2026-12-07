import { afterEach, expect, test } from 'bun:test'
import { focusManager, InfiniteQueryObserver, MutationObserver, onlineManager, QueryClient, QueryObserver } from '@tanstack/react-query'
import { type FeedState, serverVersion, taskChangeFeed, ticketBulkChange, ticketChange, ticketListQuery, ticketQuery } from '../src/pages/tasksQuery'
import type { Status, TaskChange, Ticket } from '../src/pages/tasksApi'

const time = '2026-12-02T00:00:00.000000Z'
const author = { name: 'test', login: null }
const projectId = '0'.repeat(32)
const make = (n: number, fields: Partial<Ticket> = {}): Ticket => ({
  id: n.toString(16).padStart(32, '0'), key: `NM-${n}`, number: n, title: `ticket ${n}`, status: 'todo', priority: 'none', version: 1,
  body: '', links: [], labels: [], project: { id: projectId, key: 'NM', name: 'test' }, arc: null,
  comment_count: 0, created_at: time, updated_at: time, created_by: author, updated_by: author, ...fields,
})
const rank: Status[] = ['canceled', 'done', 'in_progress', 'todo', 'backlog']
// Queue order: status group, then newest first.
const queue = (a: Ticket, b: Ticket) => rank.indexOf(b.status) - rank.indexOf(a.status) || b.number - a.number
const path = '/tickets?limit=50'
const project = { id: projectId, key: 'NM', name: 'test', description: '', archived: false, version: 1, ticket_count: 0, open_ticket_count: 0,
  doc_count: 0, arc_count: 0, created_at: time, updated_at: time, created_by: author, updated_by: author }

// The tasks API as the feed and the queries use it: tickets, a PATCH that bumps versions, and the change log.
function server() {
  const tickets = new Map<string, Ticket>()
  const changes: TaskChange[] = []
  let pruned = 0, failing = false
  const requests: string[] = []
  let bulkResponse: ((response: Response, signal: AbortSignal) => Promise<Response>) | undefined
  const batches: { key: string; version: number }[][] = []
  // A cursor keeps the queue position of the row it was made from, as the server's keyset cursor does.
  const cursors = new Map<string, Ticket>()
  // As the server writes them: delete, trash and purge carry no version; restore carries the restored version.
  const log = (ticket: Ticket, op: TaskChange['op']) => changes.push({ id: changes.length + 1, entity_type: 'ticket', entity_id: ticket.id,
    project_id: projectId, op, version: ['delete', 'trash', 'purge'].includes(op) ? null : ticket.version, occurred_at: time })
  // Arcs by id; a ticket keeps its arc while the arc is in the trash and reads as unassigned.
  const arcs = new Map<string, { id: string; title: string; status: 'active'; trashed: boolean }>()
  const arcOf = (ticket: Ticket) => ticket.arc && !arcs.get(ticket.arc.id)?.trashed ? ticket.arc : null
  const arcWrite = (id: string, op: 'trash' | 'restore') => {
    arcs.get(id)!.trashed = op === 'trash'
    changes.push({ id: changes.length + 1, entity_type: 'arc', entity_id: id, project_id: projectId, op, version: op === 'restore' ? 1 : null, occurred_at: time })
  }
  const write = (ticket: Ticket, op: TaskChange['op'] = 'update') => {
    if (op === 'delete' || op === 'trash' || op === 'purge') tickets.delete(ticket.key)
    else tickets.set(ticket.key, ticket)
    log(ticket, op)
  }
  const edit = (key: string, fields: Partial<Ticket>) => write({ ...tickets.get(key)!, ...fields, version: tickets.get(key)!.version + 1 })
  globalThis.fetch = (async (input: string, init: RequestInit = {}) => {
    const url = new URL(input, 'http://localhost')
    const route = url.pathname.replace('/tasks/api', '')
    requests.push(`${init.method ?? 'GET'} ${route}${url.search}`)
    if (failing) return Response.json({ detail: 'down' }, { status: 503 })
    if (route === '/changes') {
      const high = changes.length
      const after = url.searchParams.get('after')
      if (after === null) return Response.json({ items: [], next_cursor: high, has_more: false, reset_required: false })
      const cursor = Number(after)
      if (cursor < pruned || cursor > high) return Response.json({ items: [], next_cursor: high, has_more: false, reset_required: true })
      const items = changes.slice(cursor, cursor + 200)
      return Response.json({ items, next_cursor: items.at(-1)?.id ?? cursor, has_more: cursor + 200 < high, reset_required: false })
    }
    if (route === '/tickets' && init.method === 'PATCH') {
      const { tickets: targets, changes } = JSON.parse(String(init.body))
      batches.push(targets)
      const conflict = targets.find(({ key, version }: { key: string; version: number }) => tickets.get(key)?.version !== version)
      const reply = conflict ? Response.json({ detail: `${conflict.key} conflict; no ticket was changed.` }, { status: 409 })
        : Response.json({ items: targets.map(({ key }: { key: string }) => {
          const { add_labels, ...fields } = changes
          edit(key, { ...fields, ...(add_labels && { labels: [...tickets.get(key)!.labels, ...add_labels].sort() }) })
          return { key, outcome: 'updated', ticket: tickets.get(key) }
        }) })
      return bulkResponse ? bulkResponse(reply, init.signal!) : reply
    }
    if (route === '/tickets') {
      // Pages by limit; the cursor is the key of the last row returned; `id`, `status` and `q` keep only matching tickets.
      const limit = Number(url.searchParams.get('limit')), after = url.searchParams.get('cursor'), ids = url.searchParams.get('id')?.split(',')
      const status = url.searchParams.get('status')?.split(','), q = url.searchParams.get('q'), arc = url.searchParams.get('arc')
      if (arc && arc !== 'none' && (!arcs.has(arc) || arcs.get(arc)!.trashed)) return Response.json({ code: 'arc_not_found', detail: 'gone' }, { status: 404 })
      const all = [...tickets.values()].sort(queue)
        .filter((ticket) => !after || queue(ticket, cursors.get(after)!) > 0)
        .filter((ticket) => !ids || ids.includes(ticket.id))
        .filter((ticket) => (!status || status.includes(ticket.status)) && (!q || ticket.title.includes(q)))
        .filter((ticket) => !arc || (arc === 'none' ? !arcOf(ticket) : arcOf(ticket)?.id === arc))
      const items = all.slice(0, limit).map(({ body: _b, links: _l, created_by: _c, updated_by: _u, ...summary }) => ({ ...summary, arc: arcOf(summary as Ticket) }))
      const more = all.length > limit
      if (more) cursors.set(items.at(-1)!.key, tickets.get(items.at(-1)!.key)!)
      return Response.json({ items, next_cursor: more ? items.at(-1)!.key : null, has_more: more })
    }
    if (route === '/projects/NM') return Response.json(project)
    if (route.startsWith('/arcs/')) {
      const { trashed, ...arc } = arcs.get(route.split('/')[2])!
      if (trashed) return Response.json({ code: 'arc_not_found', detail: 'gone' }, { status: 404 })
      return Response.json({ ...arc, description: '', version: 1, project: { id: projectId, key: 'NM', name: project.name },
        progress: { done: 0, total: 0 }, created_at: time, updated_at: time, created_by: author, updated_by: author })
    }
    const key = decodeURIComponent(route.split('/')[2])
    if (!tickets.has(key)) return Response.json({ code: 'ticket_not_found', detail: 'gone' }, { status: 404 })
    if (init.method === 'PATCH') {
      const { version, ...fields } = JSON.parse(String(init.body))
      if (version !== tickets.get(key)!.version) return Response.json({ code: 'stale_update', detail: 'stale', current: tickets.get(key) }, { status: 409 })
      edit(key, fields)
    }
    return Response.json({ ...tickets.get(key)!, arc: arcOf(tickets.get(key)!) })
  }) as typeof fetch
  const rename = (name: string) => {
    project.name = name
    changes.push({ id: changes.length + 1, entity_type: 'project', entity_id: projectId, project_id: projectId, op: 'update', version: 2, occurred_at: time })
  }
  return {
    tickets, changes, requests, write, edit, rename, arcs, arcWrite, batches,
    onBulkReply: (handler: typeof bulkResponse) => { bulkResponse = handler },
    prune: () => { pruned = changes.length },
    fail: (value: boolean) => { failing = value },
  }
}

// One tab: a QueryClient with the ticket list and one detail mounted, and its feed on a manual clock.
async function tab(start: number | null, { atTop = () => true, dirty = (_key: string) => false, list: listPath = path } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } })
  const list = new InfiniteQueryObserver(client, ticketListQuery(client, listPath))
  const detail = new QueryObserver(client, ticketQuery(client, 'NM-1'))
  const off = [list.subscribe(() => {}), detail.subscribe(() => {})]
  await until(() => list.getCurrentResult().isSuccess && detail.getCurrentResult().isSuccess)
  const timers: { ms: number; run: () => void; canceled: boolean }[] = []
  const states: FeedState[] = []
  const feed = taskChangeFeed(client, start, {
    atTop: () => atTop(), dirty: (key) => dirty(key), onState: (state) => states.push(state),
    schedule: (run, ms) => {
      const timer = { ms, run, canceled: false }
      timers.push(timer)
      return () => { timer.canceled = true }
    },
  })
  const rows = () => list.getCurrentResult().data!.flatMap((page) => page!.items.map(({ key, title, status, version }) => `${key} ${title} ${status} v${version}`))
  const labels = () => list.getCurrentResult().data!.flatMap((page) => page!.items.map(({ key, arc }) => `${key} ${arc?.title ?? '-'}`))
  const names = () => list.getCurrentResult().data!.flatMap((page) => page!.items.map(({ project }) => project.name))
  // Run the newest pending timer, as the clock would, and wait for its poll to schedule the next one.
  const tick = async () => {
    const count = timers.length
    timers.at(-1)!.run()
    await until(() => timers.length > count)
  }
  return { client, feed, timers, states, rows, labels, names, tick, refetch: () => list.refetch(), detail: () => detail.getCurrentResult().data,
    close: () => { feed.stop(); off.forEach((stop) => stop()); client.clear() } }
}

async function until(condition: () => boolean) {
  const stop = performance.now() + 2000
  while (!condition()) {
    if (performance.now() > stop) throw new Error('timed out')
    await new Promise((ok) => setTimeout(ok, 1))
  }
}

afterEach(() => {
  focusManager.setFocused(undefined)
  onlineManager.setOnline(true)
})

test('a hidden tab stops polling and catches up at once when visible again', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  try {
    await until(() => a.timers.length === 1)
    expect(a.timers[0].ms).toBe(2000)
    focusManager.setFocused(false)
    api.edit('NM-1', { title: 'renamed while hidden' })
    const before = api.requests.length
    a.timers[0].run()
    await new Promise((ok) => setTimeout(ok, 20))
    expect(api.requests.length).toBe(before)
    expect(a.timers.length).toBe(1)
    expect(a.rows()).toEqual(['NM-1 ticket 1 todo v1'])

    focusManager.setFocused(true)
    await until(() => a.timers.length === 2)
    expect(a.rows()).toEqual(['NM-1 renamed while hidden todo v2'])
    expect(a.detail()?.title).toBe('renamed while hidden')
    // An in-place edit does not walk the list again: the only other list read is the one membership check.
    expect(api.requests.filter((request) => request.startsWith('GET /tickets?') && !request.includes('&id=')).length).toBe(1)
  } finally { a.close() }
})

test('a saved view change passes the feed without pausing it or touching tickets', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  try {
    await until(() => a.timers.length === 1)
    api.changes.push({ id: 2, entity_type: 'view', entity_id: 'f'.repeat(32), project_id: '', op: 'create', version: 1, occurred_at: time })
    await a.tick()
    expect(a.states.at(-1)?.paused ?? null).toBeNull()
    api.edit('NM-1', { title: 'after the view' })
    await a.tick()
    expect(api.requests.filter((request) => request.startsWith('GET /changes')).at(-1)).toBe('GET /changes?after=2')
    expect(a.rows()).toEqual(['NM-1 after the view todo v2'])
  } finally { a.close() }
})

test('trash, purge and restore rows keep the feed polling: a trashed ticket leaves, a restored one returns or counts', async () => {
  const api = server()
  api.write(make(1), 'create')
  api.write(make(2), 'create')
  let top = true
  const a = await tab(2, { atTop: () => top })
  const lastRead = () => api.requests.filter((request) => request.startsWith('GET /changes')).at(-1)
  try {
    await until(() => a.timers.length === 1)
    api.write(make(2), 'trash')
    await a.tick()
    expect(a.states.at(-1)?.paused ?? null).toBeNull()
    expect(a.timers.at(-1)!.ms).toBe(2000)
    expect(a.rows()).toEqual(['NM-1 ticket 1 todo v1'])

    api.write(make(2), 'restore')
    await a.tick()
    expect(a.states.at(-1)?.paused ?? null).toBeNull()
    expect(lastRead()).toBe('GET /changes?after=3')
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1', 'NM-1 ticket 1 todo v1'])

    top = false
    api.write(make(1), 'trash')
    await a.tick()
    api.write(make(1), 'restore')
    await a.tick()
    expect(a.states.at(-1)).toEqual({ paused: null, updates: 1 })
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1'])

    api.write(make(2), 'trash')
    api.write(make(2), 'purge')
    await a.tick()
    expect(lastRead()).toBe('GET /changes?after=6')
    expect(a.rows()).toEqual([])
  } finally { a.close() }
})

test('a restore newer than the loaded row shows that version; a detail a trash emptied reads again on restore', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  try {
    await until(() => a.timers.length === 1)
    // One page holds update v2, trash and restore: only the restore (v2) reaches the handler.
    api.edit('NM-1', { title: 'renamed' })
    api.write(api.tickets.get('NM-1')!, 'trash')
    api.write({ ...make(1), title: 'renamed', version: 2 }, 'restore')
    await a.tick()
    expect(a.rows()).toEqual(['NM-1 renamed todo v2'])

    api.write(api.tickets.get('NM-1')!, 'trash')
    await a.tick()
    expect(a.detail()).toBeNull()
    api.write({ ...make(1), title: 'renamed', version: 2 }, 'restore')
    await a.tick()
    expect(a.detail()?.title).toBe('renamed')
  } finally { a.close() }
})

test('arc trash and restore move its tickets through arc filters and count tickets, never the arc', async () => {
  const api = server()
  const arcA = { id: 'a'.repeat(32), title: 'arc a', status: 'active' as const }, arcB = { id: 'b'.repeat(32), title: 'arc b', status: 'active' as const }
  for (const arc of [arcA, arcB]) api.arcs.set(arc.id, { ...arc, trashed: false })
  api.write(make(1), 'create')
  for (let n = 2; n <= 4; n++) api.write(make(n, { arc: arcA }), 'create')
  // Scrolled down an unassigned list; this tab has loaded none of arc a's tickets.
  const list = '/tickets?limit=50&project=NM&arc=none'
  const a = await tab(4, { atTop: () => false, list })
  try {
    await until(() => a.timers.length === 1)
    expect(a.labels()).toEqual(['NM-1 -'])

    api.requests.length = 0
    api.arcWrite(arcA.id, 'trash')
    await a.tick()
    expect(a.states.at(-1)?.updates).toBe(3)
    // Buffered by the feed: the list itself has not read again.
    expect(api.requests).not.toContain(`GET ${list}`)
    await a.feed.showUpdates()
    expect(a.labels()).toEqual(['NM-4 -', 'NM-3 -', 'NM-2 -', 'NM-1 -'])

    api.arcWrite(arcA.id, 'restore')
    await a.tick()
    expect(a.labels()).toEqual(['NM-4 arc a', 'NM-3 arc a', 'NM-2 arc a', 'NM-1 -'])
    expect(a.states.at(-1)?.updates).toBe(3)
    await a.feed.showUpdates()
    expect(a.labels()).toEqual(['NM-1 -'])

    // A restored arc that holds none of the loaded rows changes nothing.
    api.arcWrite(arcB.id, 'trash')
    api.arcWrite(arcB.id, 'restore')
    await a.tick()
    expect(a.labels()).toEqual(['NM-1 -'])
    expect(a.states.at(-1)?.updates).toBe(0)
  } finally { a.close() }
})

test('trash and purge drop a buffered update of that ticket', async () => {
  for (const op of ['trash', 'purge'] as const) {
    const api = server()
    for (let n = 1; n <= 2; n++) api.write(make(n), 'create')
    const a = await tab(2, { atTop: () => false })
    try {
      await until(() => a.timers.length === 1)
      api.edit('NM-2', { status: 'done' })
      await a.tick()
      expect(a.states.at(-1)?.updates).toBe(1)
      api.write(api.tickets.get('NM-2')!, op)
      await a.tick()
      expect(a.states.at(-1)?.updates).toBe(0)
    } finally { a.close() }
  }
})

test('a burst drains every has_more page in one poll; an expired cursor rereads and installs the high water', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  try {
    await until(() => a.timers.length === 1)
    for (let n = 0; n < 450; n++) api.edit('NM-1', { title: `edit ${n}` })
    await a.tick()
    const reads = api.requests.filter((request) => request.startsWith('GET /changes'))
    expect(reads.slice(-3)).toEqual(['GET /changes?after=1', 'GET /changes?after=201', 'GET /changes?after=401'])
    expect(a.rows()).toEqual(['NM-1 edit 449 todo v451'])

    api.write(make(2), 'create')
    api.prune()
    const lists = api.requests.filter((request) => request.startsWith('GET /tickets?')).length
    await a.tick()
    expect(api.requests.filter((request) => request.startsWith('GET /changes')).at(-1)).toBe('GET /changes?after=451')
    expect(api.requests.filter((request) => request.startsWith('GET /tickets?')).length).toBe(lists + 1)
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1', 'NM-1 edit 449 todo v451'])
    api.edit('NM-2', { title: 'after reset' })
    await a.tick()
    expect(api.requests.filter((request) => request.startsWith('GET /changes')).at(-1)).toBe('GET /changes?after=452')
    expect(a.rows()).toContain('NM-2 after reset todo v2')
  } finally { a.close() }
})

test('failures back off to 30 s with a paused status; offline keeps stale rows and polls nothing', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  try {
    await until(() => a.timers.length === 1)
    api.fail(true)
    for (let n = 0; n < 5; n++) await a.tick()
    expect(a.timers.map(({ ms }) => ms)).toEqual([2000, 4000, 8000, 16000, 30000, 30000])
    expect(a.states.at(-1)).toEqual({ paused: 'failed', updates: 0 })
    expect(a.rows()).toEqual(['NM-1 ticket 1 todo v1'])

    onlineManager.setOnline(false)
    const before = api.requests.length
    a.timers.at(-1)!.run()
    await new Promise((ok) => setTimeout(ok, 20))
    expect(api.requests.length).toBe(before)
    expect(a.rows()).toEqual(['NM-1 ticket 1 todo v1'])

    api.fail(false)
    api.edit('NM-1', { title: 'back online' })
    onlineManager.setOnline(true)
    await until(() => a.states.at(-1)?.paused === null)
    expect(a.timers.at(-1)!.ms).toBe(2000)
    expect(a.rows()).toEqual(['NM-1 back online todo v2'])
  } finally { a.close() }
})

test('stop ends polling: no timer runs and focus or reconnecting polls nothing', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  await until(() => a.timers.length === 1)
  a.close()
  expect(a.timers[0].canceled).toBe(true)
  const before = api.requests.length
  focusManager.setFocused(false)
  focusManager.setFocused(true)
  onlineManager.setOnline(false)
  onlineManager.setOnline(true)
  await new Promise((ok) => setTimeout(ok, 20))
  expect(api.requests.length).toBe(before)
})

test('a dirty selected ticket keeps its detail and learns the newer version; moves wait as N updates', async () => {
  const api = server()
  api.write(make(1), 'create')
  let top = false
  const a = await tab(1, { dirty: (key) => key === 'NM-1', atTop: () => top })
  try {
    await until(() => a.timers.length === 1)
    api.edit('NM-1', { title: 'from elsewhere' })
    api.write(make(2), 'create')
    await a.tick()
    expect(a.detail()?.title).toBe('ticket 1')
    expect(serverVersion(a.client, make(1).id)).toBe(2)
    // The in-place title edit shows in the list; the new row waits for the reader.
    expect(a.rows()).toEqual(['NM-1 from elsewhere todo v2'])
    expect(a.states.at(-1)).toEqual({ paused: null, updates: 1 })

    await a.feed.showUpdates()
    expect(a.states.at(-1)).toEqual({ paused: null, updates: 0 })
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1', 'NM-1 from elsewhere todo v2'])

    top = true
    api.write(make(1), 'delete')
    await a.tick()
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1'])
    // The panel keeps the open form and its draft; the query only says the ticket is gone.
    expect(a.detail()).toBeNull()
  } finally { a.close() }
})

test('two tabs converge on one write through the overlay', async () => {
  const api = server()
  api.write(make(1), 'create')
  api.write(make(2), 'create')
  const a = await tab(2)
  const b = await tab(2)
  try {
    await until(() => a.timers.length === 1 && b.timers.length === 1)
    await new MutationObserver(a.client, ticketChange(a.client)).mutate({ ticket: a.detail()!, fields: { status: 'done' } })
    api.edit('NM-2', { title: 'b edit' })
    await a.tick()
    await b.tick()
    const expected = ['NM-2 b edit todo v2', 'NM-1 ticket 1 done v2']
    expect(a.rows()).toEqual(expected)
    expect(b.rows()).toEqual(expected)
    expect(b.detail()).toEqual(api.tickets.get('NM-1'))
  } finally { a.close(); b.close() }
})

test('N updates counts each ticket once, only for changes to the loaded list; renames apply in place; a refetch clears it', async () => {
  const api = server()
  for (let n = 1; n <= 4; n++) api.write(make(n), 'create')
  const a = await tab(4, { atTop: () => false, list: '/tickets?limit=2' })
  try {
    await until(() => a.timers.length === 1)
    expect(a.rows()).toEqual(['NM-4 ticket 4 todo v1', 'NM-3 ticket 3 todo v1'])
    // An edit to an unloaded ticket, a new ticket beyond the loaded page, and a project rename move no loaded row.
    api.edit('NM-2', { title: 'unloaded' })
    api.write(make(5, { status: 'canceled' }), 'create')
    api.rename('renamed')
    await a.tick()
    api.edit('NM-2', { title: 'unloaded again' })
    await a.tick()
    expect(a.states.at(-1)?.updates).toBe(0)
    expect(a.names()).toEqual(['renamed', 'renamed'])

    // A loaded row that changes status counts once, however often it changes; a new ticket in the loaded range counts.
    api.edit('NM-4', { status: 'in_progress' })
    await a.tick()
    api.edit('NM-4', { priority: 'high' })
    api.write(make(6), 'create')
    await a.tick()
    expect(a.states.at(-1)?.updates).toBe(2)
    expect(a.rows()).toEqual(['NM-4 ticket 4 todo v1', 'NM-3 ticket 3 todo v1'])

    // A refetch (the focus backstop) applies them, so the count clears.
    await a.refetch()
    expect(a.rows()).toEqual(['NM-6 ticket 6 todo v1', 'NM-3 ticket 3 todo v1'])
    expect(a.states.at(-1)?.updates).toBe(0)
  } finally { a.close() }
})

test('an unloaded ticket another actor moves into the loaded list shows at the top and counts when scrolled', async () => {
  for (const top of [true, false]) {
    const api = server()
    for (let n = 1; n <= 4; n++) api.write(make(n), 'create')
    const a = await tab(4, { atTop: () => top, list: '/tickets?limit=2' })
    try {
      await until(() => a.timers.length === 1)
      // NM-2 lies beyond the loaded page and in no cache (the tab's detail is NM-1); as backlog it belongs at the head of the queue.
      api.edit('NM-2', { status: 'backlog', priority: 'urgent' })
      await a.tick()
      if (top) expect(a.rows()).toEqual(['NM-2 ticket 2 backlog v2', 'NM-4 ticket 4 todo v1'])
      else {
        expect(a.states.at(-1)?.updates).toBe(1)
        expect(a.rows()).toEqual(['NM-4 ticket 4 todo v1', 'NM-3 ticket 3 todo v1'])
      }
    } finally { a.close() }
  }
})

test('a loaded ticket another actor moves out of a filtered list leaves at the top and counts when scrolled', async () => {
  // The status filter leaves on a status change; the search filter leaves on a title edit that keeps the row in place.
  const cases = [
    { list: '/tickets?limit=50&status=todo', fields: { status: 'done' as const } },
    { list: '/tickets?limit=50&q=ticket', fields: { title: 'renamed' } },
  ]
  for (const { list, fields } of cases) for (const top of [true, false]) {
    const api = server()
    for (let n = 1; n <= 2; n++) api.write(make(n), 'create')
    const a = await tab(2, { atTop: () => top, list })
    try {
      await until(() => a.timers.length === 1)
      api.edit('NM-2', fields)
      await a.tick()
      if (top) expect(a.rows()).toEqual(['NM-1 ticket 1 todo v1'])
      else {
        expect(a.states.at(-1)?.updates).toBe(1)
        await a.feed.showUpdates()
        expect(a.rows()).toEqual(['NM-1 ticket 1 todo v1'])
      }
    } finally { a.close() }
  }
})

test('the feed does not read a ticket again when this tab holds that version (its own write)', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  try {
    await until(() => a.timers.length === 1)
    await new MutationObserver(a.client, ticketChange(a.client)).mutate({ ticket: a.detail()!, fields: { status: 'done' } })
    const reads = () => api.requests.filter((request) => request === 'GET /tickets/NM-1').length
    const before = reads()
    await a.tick()
    expect(a.rows()).toEqual(['NM-1 ticket 1 done v2'])
    expect(reads()).toBe(before)
  } finally { a.close() }
})

test('offline shows the quiet paused status before any request fails', async () => {
  const api = server()
  api.write(make(1), 'create')
  const a = await tab(1)
  try {
    await until(() => a.timers.length === 1)
    onlineManager.setOnline(false)
    expect(a.states.at(-1)).toEqual({ paused: 'offline', updates: 0 })
    onlineManager.setOnline(true)
    await until(() => a.states.at(-1)?.paused === null)
  } finally { a.close() }
})


test('200 versions publish together; delayed response and feed echo do not replay the edit', async () => {
  const api = server()
  const selected = Array.from({ length: 200 }, (_, index) => make(index + 1))
  for (const ticket of [...selected, make(201)]) api.write(ticket, 'create')
  const a = await tab(201, { list: '/tickets?limit=200', atTop: () => false })
  const write = new MutationObserver(a.client, ticketBulkChange(a.client))
  let release!: () => void
  const hold = new Promise<void>((resolve) => { release = resolve })
  api.onBulkReply(async (response) => { await Promise.race([hold, Bun.sleep(2000)]); return response })
  try {
    // Load the second page before selecting the first 200 ids.
    const list = new InfiniteQueryObserver(a.client, ticketListQuery(a.client, '/tickets?limit=200'))
    await list.fetchNextPage()
    api.edit('NM-201', { title: 'external edit' })
    const done = write.mutate({ tickets: selected, edit: { status: 'done' } })
    await until(() => api.batches.length === 1)
    expect(api.batches[0]).toEqual(selected.map(({ key, version }) => ({ key, version })))
    expect(a.rows().filter((row) => row.endsWith('done v1'))).toHaveLength(200)
    expect(a.detail()?.status).toBe('done')
    const feed = a.tick()
    await until(() => a.rows()[0].includes('external edit'))
    expect(a.rows().filter((row) => row.endsWith('done v1'))).toHaveLength(200)
    const order = a.rows().map((row) => row.split(' ')[0])
    release()
    await done
    await feed
    expect(a.rows().filter((row) => row.endsWith('done v2'))).toHaveLength(200)
    expect(a.rows().map((row) => row.split(' ')[0])).toEqual(order)
    expect(a.states.at(-1)?.updates).toBe(0)
  } finally { release(); a.close() }
})

test('bulk conflicts roll back the whole selection, name the ticket, and can reload and reapply', async () => {
  const api = server()
  const tickets = [make(1), make(2)]
  for (const ticket of tickets) api.write(ticket, 'create')
  const a = await tab(2)
  const write = new MutationObserver(a.client, ticketBulkChange(a.client))
  const command = { tickets, edit: { priority: 'urgent' as const } }
  try {
    api.edit('NM-2', { title: 'another writer' })
    await expect(write.mutate(command)).rejects.toThrow('NM-2 conflict; no ticket was changed.')
    expect(a.detail()?.priority).toBe('none')
    expect([...api.tickets.values()].map(({ priority }) => priority)).toEqual(['none', 'none'])
    await write.mutate({ ...command, reload: true })
    expect(api.batches[1]).toEqual([{ key: 'NM-1', version: 1 }, { key: 'NM-2', version: 2 }])
    expect(a.rows()[0]).toBe('NM-2 another writer todo v3')
    expect(a.detail()?.priority).toBe('urgent')
    expect([...api.tickets.values()].map(({ priority }) => priority)).toEqual(['urgent', 'urgent'])
  } finally { a.close() }
})

test('bulk duplicate and canceled input do not dispatch; abort after commit refreshes independently', async () => {
  const api = server()
  const ticket = make(1)
  api.write(ticket, 'create')
  const a = await tab(1)
  const write = new MutationObserver(a.client, ticketBulkChange(a.client))
  const command = { tickets: [ticket], edit: { add_labels: ['bulk'] } }
  try {
    await expect(write.mutate({ ...command, tickets: [ticket, ticket] })).rejects.toThrow('distinct tickets')
    const before = new AbortController()
    before.abort()
    await expect(write.mutate({ ...command, signal: before.signal })).rejects.toThrow()
    expect(api.batches).toHaveLength(0)
    const during = new AbortController()
    api.onBulkReply(async (_response, signal) => {
      during.abort()
      signal.throwIfAborted()
      throw new Error('expected abort')
    })
    await expect(write.mutate({ ...command, signal: during.signal })).rejects.toThrow('current state refreshed')
    expect(api.batches).toHaveLength(1)
    expect(a.detail()?.labels).toEqual(['bulk'])
    expect(a.detail()?.version).toBe(2)
  } finally { a.close() }
})

test('bulk refusal, unreadable success, and abort while reads cancel leave no optimistic field behind', async () => {
  const api = server()
  const tickets = [make(1), make(2)]
  for (const ticket of tickets) api.write(ticket, 'create')
  const a = await tab(2)
  const write = new MutationObserver(a.client, ticketBulkChange(a.client))
  const command = { tickets, edit: { status: 'done' as const } }
  const served = globalThis.fetch
  try {
    // A refusal: nothing was written, so every row returns to its read value.
    api.onBulkReply(async () => Response.json({ detail: 'labels are invalid.' }, { status: 422 }))
    await expect(write.mutate(command)).rejects.toThrow('labels are invalid.')
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1', 'NM-1 ticket 1 todo v1'])
    // A success whose versions do not match the request: the page cannot trust it and reads the server instead.
    api.onBulkReply(async (response) => {
      const body = await response.json()
      body.items[0].ticket = { ...body.items[0].ticket, version: 9 }
      return Response.json(body)
    })
    await expect(write.mutate(command)).rejects.toThrow('current state refreshed')
    expect(a.rows()).toEqual(['NM-2 ticket 2 done v2', 'NM-1 ticket 1 done v2'])
    // Abort while the batch cancels an in-flight list read: no request, no overlay.
    api.onBulkReply(undefined)
    const abort = new AbortController()
    let reading = false
    globalThis.fetch = (async (input: string, init: RequestInit = {}) => {
      if ((init.method ?? 'GET') === 'GET' && String(input).includes('/tickets?')) {
        reading = true
        await new Promise((_, reject) => init.signal!.addEventListener('abort', () => { abort.abort(); reject(init.signal!.reason) }))
      }
      return served(input, init)
    }) as typeof fetch
    void a.refetch()
    await until(() => reading)
    await expect(write.mutate({ tickets: [make(1, { status: 'done', version: 2 })], edit: { status: 'todo' }, signal: abort.signal })).rejects.toThrow()
    expect(api.batches).toHaveLength(2)
    expect(a.rows()).toEqual(['NM-2 ticket 2 done v2', 'NM-1 ticket 1 done v2'])
  } finally {
    globalThis.fetch = served
    a.close()
  }
})

test('a bulk write with no answer and no read back keeps its overlay until a later read', async () => {
  const api = server()
  const tickets = [make(1), make(2)]
  for (const ticket of tickets) api.write(ticket, 'create')
  const a = await tab(2)
  const write = new MutationObserver(a.client, ticketBulkChange(a.client))
  try {
    // The server commits, the reply is lost, and the read back fails too: the page cannot know, so it keeps showing the edit.
    api.onBulkReply(async () => {
      api.fail(true)
      throw new TypeError('network down')
    })
    await expect(write.mutate({ tickets, edit: { status: 'done' } })).rejects.toThrow('status unknown')
    await until(() => a.client.isFetching() === 0)
    expect(a.rows()).toEqual(['NM-2 ticket 2 done v1', 'NM-1 ticket 1 done v1'])
    // Every query showing the batch is marked stale, so the next focus or mount reads the truth.
    expect(a.client.getQueryCache().findAll({ queryKey: ['tickets'] }).map((query) => query.state.isInvalidated)).toEqual([true, true])
    api.fail(false)
    await a.refetch()
    expect(a.rows()).toEqual(['NM-2 ticket 2 done v2', 'NM-1 ticket 1 done v2'])
  } finally { a.close() }
})

test('a bulk edit after a confirmed single edit of the same field shows the bulk value, not the older one', async () => {
  const api = server()
  const tickets = [make(1), make(2)]
  for (const ticket of tickets) api.write(ticket, 'create')
  const a = await tab(2)
  const single = new MutationObserver(a.client, ticketChange(a.client))
  const write = new MutationObserver(a.client, ticketBulkChange(a.client))
  const served = globalThis.fetch
  try {
    // The single edit commits but its read back fails, so its confirmed overlay outlives the last read.
    globalThis.fetch = (async (input: string, init: RequestInit = {}) => (init.method ?? 'GET') === 'GET'
      ? Response.json({ detail: 'unavailable' }, { status: 503 }) : served(input, init)) as typeof fetch
    await single.mutate({ ticket: tickets[0], fields: { priority: 'high' } })
    globalThis.fetch = served
    expect(a.detail()?.priority).toBe('high')
    await write.mutate({ tickets: [api.tickets.get('NM-1')!, api.tickets.get('NM-2')!], edit: { priority: 'urgent' } })
    expect(api.tickets.get('NM-1')!.priority).toBe('urgent')
    expect(a.detail()?.priority).toBe('urgent')
  } finally {
    globalThis.fetch = served
    a.close()
  }
})
