import { afterEach, expect, test } from 'bun:test'
import { focusManager, InfiniteQueryObserver, MutationObserver, onlineManager, QueryClient, QueryObserver } from '@tanstack/react-query'
import { serverVersion, taskChangeFeed, ticketListQuery, ticketQuery, ticketStatusChange } from '../src/pages/tasksQuery'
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
const path = '/tickets?limit=50'

// The tasks API as the feed and the queries use it: tickets, a PATCH that bumps versions, and the change log.
function server() {
  const tickets = new Map<string, Ticket>()
  const changes: TaskChange[] = []
  let pruned = 0, failing = false
  const requests: string[] = []
  const log = (ticket: Ticket, op: TaskChange['op']) => changes.push({ id: changes.length + 1, entity_type: 'ticket', entity_id: ticket.id,
    project_id: projectId, op, version: op === 'delete' ? null : ticket.version, occurred_at: time })
  const write = (ticket: Ticket, op: TaskChange['op'] = 'update') => {
    if (op === 'delete') tickets.delete(ticket.key)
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
    if (route === '/tickets') {
      const items = [...tickets.values()].sort((a, b) => rank.indexOf(b.status) - rank.indexOf(a.status) || b.number - a.number)
        .map(({ body: _b, links: _l, created_by: _c, updated_by: _u, ...summary }) => summary)
      return Response.json({ items, next_cursor: null, has_more: false })
    }
    const key = decodeURIComponent(route.split('/')[2])
    if (!tickets.has(key)) return Response.json({ code: 'ticket_not_found', detail: 'gone' }, { status: 404 })
    if (init.method === 'PATCH') {
      const { version, ...fields } = JSON.parse(String(init.body))
      if (version !== tickets.get(key)!.version) return Response.json({ code: 'stale_update', detail: 'stale', current: tickets.get(key) }, { status: 409 })
      edit(key, fields)
    }
    return Response.json(tickets.get(key))
  }) as typeof fetch
  return {
    tickets, changes, requests, write, edit,
    prune: () => { pruned = changes.length },
    fail: (value: boolean) => { failing = value },
  }
}

// One tab: a QueryClient with the ticket list and one detail mounted, and its feed on a manual clock.
async function tab(start: number | null, { atTop = () => true, dirty = (_key: string) => false } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } })
  const list = new InfiniteQueryObserver(client, ticketListQuery(client, path))
  const detail = new QueryObserver(client, ticketQuery(client, 'NM-1'))
  const off = [list.subscribe(() => {}), detail.subscribe(() => {})]
  await until(() => list.getCurrentResult().isSuccess && detail.getCurrentResult().isSuccess)
  const timers: { ms: number; run: () => void; canceled: boolean }[] = []
  const states: { paused: boolean; updates: number }[] = []
  const feed = taskChangeFeed(client, start, {
    atTop: () => atTop(), dirty: (key) => dirty(key), onState: (state) => states.push(state),
    schedule: (run, ms) => {
      const timer = { ms, run, canceled: false }
      timers.push(timer)
      return () => { timer.canceled = true }
    },
  })
  const rows = () => list.getCurrentResult().data!.flatMap((page) => page!.items.map(({ key, title, status, version }) => `${key} ${title} ${status} v${version}`))
  // Run the newest pending timer, as the clock would, and wait for its poll to schedule the next one.
  const tick = async () => {
    const count = timers.length
    timers.at(-1)!.run()
    await until(() => timers.length > count)
  }
  return { client, feed, timers, states, rows, tick, detail: () => detail.getCurrentResult().data,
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
    // An in-place edit does not walk the list again.
    expect(api.requests.filter((request) => request.startsWith('GET /tickets?')).length).toBe(1)
  } finally { a.close() }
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
    expect(a.states.at(-1)).toEqual({ paused: true, updates: 0 })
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
    await until(() => a.states.at(-1)?.paused === false)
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
    expect(a.states.at(-1)).toEqual({ paused: false, updates: 1 })

    await a.feed.showUpdates()
    expect(a.states.at(-1)).toEqual({ paused: false, updates: 0 })
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1', 'NM-1 from elsewhere todo v2'])

    top = true
    api.write(make(1), 'delete')
    await a.tick()
    expect(a.rows()).toEqual(['NM-2 ticket 2 todo v1'])
    expect(serverVersion(a.client, make(1).id)).toBe(Number.MAX_SAFE_INTEGER)
    expect(a.detail()?.title).toBe('ticket 1')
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
    await new MutationObserver(a.client, ticketStatusChange(a.client)).mutate({ ticket: a.detail()!, fields: { status: 'done' } })
    api.edit('NM-2', { title: 'b edit' })
    await a.tick()
    await b.tick()
    const expected = ['NM-2 b edit todo v2', 'NM-1 ticket 1 done v2']
    expect(a.rows()).toEqual(expected)
    expect(b.rows()).toEqual(expected)
    expect(b.detail()).toEqual(api.tickets.get('NM-1'))
  } finally { a.close(); b.close() }
})
