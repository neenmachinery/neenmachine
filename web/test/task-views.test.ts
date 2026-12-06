import { afterEach, expect, test } from 'bun:test'
import { MutationObserver, QueryClient, QueryObserver } from '@tanstack/react-query'
import { applyTaskChanges } from '../src/pages/tasksQuery'
import { readFilters } from '../src/pages/tasksFilters'
import { savedViews, staleView, writeView } from '../src/pages/tasksViews'

const fetchBefore = globalThis.fetch
const client = new QueryClient()
afterEach(() => { globalThis.fetch = fetchBefore; client.clear() })
const author = { name: 'test', login: null }
const time = '2026-12-01T00:00:00Z'
const saved = { id: 'a'.repeat(32), name: 'triage', version: 1, url: '/tasks?view=active&label=bug&label=ux',
  created_at: time, updated_at: time, created_by: author, updated_by: author }
const renamed = { ...saved, name: 'new name', version: 2 }
const endpoint = `/tasks/api/views/${saved.id}`
function mock(...replies: Response[]) {
  const requests: unknown[] = []
  globalThis.fetch = (async (path: string, init: RequestInit) => {
    requests.push([init.method, path, init.body ? JSON.parse(String(init.body)) : null])
    const next = replies.shift()
    if (!next) throw new Error(`unexpected request: ${path}`)
    return next
  }) as unknown as typeof fetch
  return requests
}

test('save sends ticket filters without selection and rename/delete send the read version', async () => {
  const requests = mock(Response.json(saved, { status: 201 }), Response.json(renamed), new Response(null, { status: 204 }))
  const write = new MutationObserver(client, writeView(client))
  const filters = readFilters(new URLSearchParams('view=active&project=NM&status=todo,done&priority=high&label=bug&label=ux&arc=none&q=a+b&id=new'))
  const created = await write.mutate({ kind: 'save', name: saved.name, filters })
  expect(created).toEqual(saved)
  const next = await write.mutate({ kind: 'rename', view: created!, name: renamed.name })
  expect(next).toEqual(renamed)
  await write.mutate({ kind: 'delete', view: next! })
  expect(requests).toEqual([
    ['POST', '/tasks/api/views', { name: saved.name, filter: { view: 'active', project: 'NM', status: ['todo', 'done'],
      priority: ['high'], label: ['bug', 'ux'], arc: 'none', q: 'a b' } }],
    ['PATCH', endpoint, { name: renamed.name, version: 1 }],
    ['DELETE', `${endpoint}?version=2`, null],
  ])
})

test('a collision carries API copy and a stale rename carries current without retrying or replacing draft variables', async () => {
  const collision = { code: 'duplicate_view_name', detail: 'a view with that name already exists; choose another name.' }
  const stale = { code: 'stale_update', detail: 'view changed since you read it.', current: renamed }
  const requests = mock(Response.json(collision, { status: 409 }), Response.json(stale, { status: 409 }))
  const write = new MutationObserver(client, writeView(client))
  await expect(write.mutate({ kind: 'rename', view: saved, name: 'taken' })).rejects.toThrow(collision.detail)
  expect(staleView(write.getCurrentResult().error)).toBeNull()
  const draft = { kind: 'rename', view: saved, name: 'my draft' } as const
  await expect(write.mutate(draft)).rejects.toThrow(stale.detail)
  expect(staleView(write.getCurrentResult().error)).toEqual(renamed)
  expect(write.getCurrentResult().variables).toEqual(draft)
  expect(requests).toHaveLength(2)
})

test('returning to tasks reads a view renamed while the feed was unmounted', async () => {
  const page = (view: typeof saved) => Response.json({ items: [view], total: 1, limit: 100, offset: 0 })
  // Another client renames the view between these reads; no feed event is delivered.
  const requests = mock(page(saved), page(renamed))
  const query = () => client.getQueryCache().find({ queryKey: savedViews.queryKey })
  const first = new QueryObserver(client, savedViews)
  const leave = first.subscribe(() => {})
  try {
    await query()?.promise
    expect(first.getCurrentResult().data).toEqual([saved])
    expect(requests).toHaveLength(1)
  } finally { leave() }

  const returned = new QueryObserver(client, savedViews)
  const stop = returned.subscribe(() => {})
  try {
    await query()?.promise
    returned.setOptions({ ...savedViews })
    expect(requests).toHaveLength(2)
    expect(returned.getCurrentResult().data).toEqual([renamed])
  } finally { stop() }
})

test('a batch of view changes refetches only the views query, once', async () => {
  const page = (items: (typeof saved)[]) => Response.json({ items, total: items.length, limit: 100, offset: 0 })
  const another = { ...renamed, id: 'b'.repeat(32), version: 1 }
  const requests = mock(page([]), page([saved, another]))
  const observer = new QueryObserver(client, savedViews)
  const stop = observer.subscribe(() => {})
  const ticketKey = ['tickets', 'list', '/tickets?limit=50']
  try {
    await observer.refetch()
    client.setQueryData(ticketKey, {})
    const changed = { id: 1, entity_type: 'view', entity_id: saved.id, project_id: '', op: 'create', version: 1, occurred_at: time } as const
    const moved = await applyTaskChanges(client, [changed, { ...changed, id: 2, entity_id: another.id }], () => false)
    expect(observer.getCurrentResult().data).toEqual([saved, another])
    expect(requests).toHaveLength(2)
    expect(client.getQueryState(ticketKey)?.isInvalidated).toBe(false)
    expect(moved.size).toBe(0)
  } finally { stop() }
})
