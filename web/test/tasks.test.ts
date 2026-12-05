import { afterEach, expect, test } from 'bun:test'
import { ApiError, get, invalidField, isArc, isArcRef, isPage, isProject, isTicket, isTicketPage, isTicketSummary, parseLabels, parseLinks, query, request } from '../src/pages/tasksApi'
import { readFilters } from '../src/pages/tasksFilters'

const author = { name: 'zeta', login: null }
const audit = { created_at: '2026-12-01T10:00:00.000000Z', updated_at: '2026-12-01T11:00:00.000000Z', created_by: author, updated_by: { name: 'henry', login: 'henry@example' } }
const ref = { id: 'a'.repeat(32), key: 'NM', name: 'neenmachine' }
const project = { ...ref, description: '', archived: false, version: 3, ticket_count: 2, open_ticket_count: 1, doc_count: 0, arc_count: 1, ...audit }
const arcRef = { id: 'c'.repeat(32), title: 'ship arcs', status: 'active' }
const arc = { ...arcRef, description: 'arc body', version: 2, progress: { done: 1, total: 2 }, project: ref, ...audit }
const summary = {
  id: 'b'.repeat(32), key: 'NM-1', number: 1, title: 'ship', status: 'todo', priority: 'high', labels: ['web'],
  comment_count: 0, version: 1, created_at: audit.created_at, updated_at: audit.updated_at, project: ref, arc: arcRef,
}
const ticket = { ...summary, ...audit, body: '', links: [{ url: 'https://example.com', title: '' }] }

const realFetch = globalThis.fetch
afterEach(() => {
  globalThis.fetch = realFetch
})
const respond = (status: number, body?: unknown) => {
  globalThis.fetch = (async () => new Response(body === undefined ? null : JSON.stringify(body), { status })) as unknown as typeof fetch
}

test('validators accept the API shapes and reject malformed ones', () => {
  expect(isProject(project)).toBe(true)
  expect(isArcRef(arcRef)).toBe(true)
  expect(isArc(arc)).toBe(true)
  expect(isTicket(ticket)).toBe(true)
  expect(isTicket({ ...ticket, arc: null })).toBe(true)
  expect(isPage(isTicketSummary)({ items: [summary], total: 1, limit: 50, offset: 0 })).toBe(true)
  expect(isTicketPage({ items: [summary], next_cursor: 'abc', has_more: true })).toBe(true)
  expect(isTicketPage({ items: [], next_cursor: null, has_more: false })).toBe(true)
  expect(isTicketPage({ items: [], next_cursor: null, has_more: true })).toBe(false)
  expect(isTicketPage({ items: [summary], total: 1, limit: 50, offset: 0 })).toBe(false)

  expect(isProject({ ...project, version: '3' })).toBe(false)
  expect(isProject({ ...project, arc_count: -1 })).toBe(false)
  expect(isArc({ ...arc, status: 'paused' })).toBe(false)
  expect(isArc({ ...arc, progress: { done: 3, total: 2 } })).toBe(false)
  expect(isArcRef({ ...arcRef, id: 'not-an-id' })).toBe(false)
  expect(isProject({ ...project, doc_count: -1 })).toBe(false)
  expect(isProject({ ...project, created_by: { name: 'x' } })).toBe(false)
  expect(isTicketSummary({ ...summary, status: 'started' })).toBe(false)
  expect(isTicketSummary({ ...summary, arc: undefined })).toBe(false)
  expect(isTicketSummary({ ...summary, labels: [1] })).toBe(false)
  expect(isTicketSummary({ ...summary, updated_at: 'yesterday' })).toBe(false)
  expect(isTicketSummary({ ...summary, project: null })).toBe(false)
  // A summary is not a full ticket: no body, links or authors.
  expect(isTicket(summary)).toBe(false)
  expect(isTicket({ ...ticket, links: [{ url: 'https://example.com' }] })).toBe(false)
  expect(isPage(isTicketSummary)({ items: [summary, { ...summary, key: 7 }], total: 2, limit: 50, offset: 0 })).toBe(false)
  expect(isPage(isTicketSummary)({ items: [], total: '0', limit: 50, offset: 0 })).toBe(false)
  expect(isPage(isProject)(null)).toBe(false)
})

test('a malformed success response is rejected; a refusal keeps its code and current resource', async () => {
  respond(200, { items: [{ key: 'NM' }], total: 1, limit: 50, offset: 0 })
  await expect(get('/projects', isPage(isProject))).rejects.toThrow('cannot read')
  respond(200, project)
  expect(await get('/projects/NM', isProject)).toEqual(project)
  respond(204)
  expect(await request('DELETE', '/tickets/NM-1?version=1', null)).toBeNull()

  respond(409, { code: 'stale_update', detail: 'NM-1 changed since you read it.', current: ticket })
  const stale = await request('PATCH', '/tickets/NM-1', isTicket, { version: 1, title: 'x' }).catch((error) => error)
  expect(stale).toBeInstanceOf(ApiError)
  expect([stale.status, stale.code, stale.current]).toEqual([409, 'stale_update', ticket])

  respond(502)
  const down = await get('/projects', isPage(isProject)).catch((error) => error)
  expect([down.status, down.code, down.message]).toEqual([502, '', 'request failed (502)'])
})

test('arc URL values stay canonical', () => {
  const id = 'c'.repeat(32)
  expect(readFilters(new URLSearchParams({ view: 'tickets', project: 'NM', arc: 'none' })).arc).toBe('none')
  expect(readFilters(new URLSearchParams({ view: 'tickets', project: 'NM', arc: id })).arc).toBe(id)
  expect(readFilters(new URLSearchParams({ view: 'projects', id: 'NM', arc: 'new' })).arc).toBe('new')
  expect(readFilters(new URLSearchParams({ view: 'tickets', arc: id.toUpperCase() })).arc).toBe('')
  expect(query({ project: 'NM', arc: 'none' })).toBe('project=NM&arc=none')
})

test('a 422 names the field to focus; labels and links parse as typed', () => {
  expect(invalidField(new ApiError(422, 'invalid_request', 'title: String should have at least 1 character'))).toBe('title')
  expect(invalidField(new ApiError(422, 'invalid_request', 'links.0.url: Value error'))).toBe('links')
  expect(invalidField(new ApiError(409, 'stale_update', 'title: changed'))).toBeNull()
  expect(parseLabels(' Web, api  web\nbug ')).toEqual(['web', 'api', 'bug'])
  expect(parseLinks('https://example.com/pr/1 the PR\n\n  /artifacts?id=x  ')).toEqual([
    { url: 'https://example.com/pr/1', title: 'the PR' }, { url: '/artifacts?id=x', title: '' },
  ])
})

test('history inside and back into /tasks paints cached rows without waiting for a read (NM-28)', async () => {
  const { loader, shouldRevalidate } = await import('../src/pages/tasks')
  const at = (search: string) => new URL(`http://nm.test/tasks${search}`)
  const move = (from: string, to: string) => shouldRevalidate({ currentUrl: at(from), nextUrl: at(to), defaultShouldRevalidate: true } as never)
  // Views, filters and Back/Forward between them change only the URL; the cache shows the rows.
  expect([move('?view=projects', '?view=tickets'), move('?view=tickets', '?view=projects'), move('?view=docs&project=NM', '?view=docs&project=NM&q=x')])
    .toEqual([false, false, false])
  const { queryClient } = await import('../src/queryClient')
  const { projectsQuery } = await import('../src/pages/tasksEntities')
  const { taskChangeFeed } = await import('../src/pages/tasksQuery')

  // Entering the page again with a warm cache: the feed resumes where it stopped and the rows come from the cache.
  const requests: string[] = []
  // Every read fails at once, so a loader that reads returns and the request list below names it.
  globalThis.fetch = (async (url: string) => {
    requests.push(String(url))
    return Response.json({ detail: 'down' }, { status: 503 })
  }) as unknown as typeof fetch
  taskChangeFeed(queryClient, 7, { dirty: () => false, atTop: () => true, onState: () => {}, schedule: () => () => {} }).stop()
  requests.length = 0
  queryClient.setQueryData(projectsQuery('', false).queryKey, { pages: [{ items: [project], total: 1, limit: 50, offset: 0 }], pageParams: [0] })
  const request = new Request('http://nm.test/tasks?view=projects')
  expect(await loader({ request, params: {}, context: undefined } as never)).toEqual({ cursor: 7 })
  expect(requests).toEqual([])
})

test('a typed picker query lists the server matches first, so Enter picks the first match; options that do not match leave', async () => {
  const { createElement } = await import('react')
  const { renderToStaticMarkup } = await import('react-dom/server')
  const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query')
  const { ArcPicker, ProjectPicker } = await import('../src/pages/tasksFilters')
  const { arcsQuery, projectQuery, projectsQuery } = await import('../src/pages/tasksEntities')
  const client = new QueryClient()
  const zebra = { ...project, id: 'd'.repeat(32), key: 'ZEBRA', name: 'zebra crossing' }
  client.setQueryData(projectQuery('NM').queryKey, project)
  client.setQueryData(projectsQuery('zeb', false).queryKey, { pages: [{ items: [zebra], total: 1, limit: 50, offset: 0 }], pageParams: [0] })
  const alpha = { ...project, id: 'e'.repeat(32), key: 'ALPHA', name: 'alpha' }
  client.setQueryData(projectsQuery('al', false).queryKey, { pages: [{ items: [alpha], total: 1, limit: 50, offset: 0 }], pageParams: [0] })
  client.setQueryData(projectsQuery('all', false).queryKey, { pages: [{ items: [], total: 0, limit: 50, offset: 0 }], pageParams: [0] })
  client.setQueryData(arcsQuery('NM', 'zul').queryKey, { items: [{ ...arc, title: 'zulu arc late' }], total: 1, limit: 50, offset: 0 })
  // The option labels a picker hands its combobox, in order, after the reader types `typed`.
  const shown = (picker: (props: never) => any, props: object, typed: string) => {
    let labels: string[] = []
    function Typed() {
      const { props: combobox } = picker(props as never)
      if (combobox.query !== typed) combobox.onQueryChange(typed, { reason: 'input-change' })
      labels = combobox.options.map(({ label }: { label: string }) => label)
      return null
    }
    renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(Typed)))
    return labels
  }
  const onValueChange = () => {}
  expect(shown(ProjectPicker, { value: '', all: 'all active projects', placeholder: 'project', onValueChange }, 'zeb')).toEqual(['zebra crossing'])
  expect(shown(ProjectPicker, { value: 'NM', all: 'all active projects', placeholder: 'project', onValueChange }, 'zeb')).toEqual(['zebra crossing'])
  expect(shown(ProjectPicker, { value: 'NM', all: 'all active projects', placeholder: 'project', onValueChange }, 'all')).toEqual(['all active projects'])
  // A fixed option and a server row both match: the server row comes first, so Enter picks it.
  expect(shown(ProjectPicker, { value: '', all: 'all active projects', placeholder: 'project', onValueChange }, 'al')).toEqual(['alpha', 'all active projects'])
  const fixed = [{ value: '', label: 'all arcs' }, { value: 'none', label: 'unassigned' }]
  expect(shown(ArcPicker, { project: 'NM', value: '', fixed, onValueChange }, 'zul')).toEqual(['zulu arc late'])
})
