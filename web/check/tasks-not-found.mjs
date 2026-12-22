// Run against a local Vite server: node check/tasks-not-found.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium } from 'playwright'

const base = process.argv[2]
const pid = '00000000000000000000000000000001'
const did = '00000000000000000000000000000002'
const aid = '00000000000000000000000000000003'
const missingDoc = '00000000000000000000000000000098'
const missingArc = '00000000000000000000000000000099'
const audit = {
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
  created_by: { name: 'henry', login: 'henry' },
  updated_by: { name: 'henry', login: 'henry' },
}
const projectRef = { id: pid, key: 'NM', name: 'neenmachine' }
const project = { ...projectRef, description: '', archived: false, version: 1, ticket_count: 0, open_ticket_count: 0, arc_count: 1, doc_count: 1, ...audit }
const doc = { id: did, title: 'Design Spec', body: 'hello', project: projectRef, ...audit }
const arc = { id: aid, title: 'Q4 Polish', description: '', status: 'active', version: 1, project: projectRef, progress: { done: 0, total: 0 }, ...audit }

const browser = await chromium.launch()
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
  await page.route('**/api/services', (route) => route.fulfill({ json: { services: [] } }))
  await page.route('**/tasks/api/**', (route) => {
    const path = new URL(route.request().url()).pathname.slice('/tasks/api'.length)
    const method = route.request().method()
    if (path === '/changes') return route.fulfill({ json: { items: [], next_cursor: 0, has_more: false, reset_required: false } })
    if (path === '/projects') return route.fulfill({ json: { items: [project], total: 1, limit: 50, offset: 0 } })
    if (path === '/projects/NM') return route.fulfill({ json: project })
    if (path === '/projects/NM/arcs') return route.fulfill({ json: { items: [arc], total: 1, limit: 50, offset: 0 } })
    if (path === '/projects/NM/docs') return route.fulfill({ json: { items: [doc], total: 1, limit: 50, offset: 0 } })
    if (path === '/tickets') return route.fulfill({ json: { items: [], next_cursor: null, has_more: false } })
    if (path === `/arcs/${aid}` && method === 'GET') return route.fulfill({ json: arc })
    if (path === `/arcs/${aid}` && method === 'DELETE') return route.fulfill({ status: 404, json: { code: 'arc_not_found', detail: 'arc not found' } })
    if (path === `/docs/${did}` && method === 'GET') return route.fulfill({ json: doc })
    if (path === `/docs/${did}` && method === 'DELETE') return route.fulfill({ status: 404, json: { code: 'doc_not_found', detail: 'doc not found' } })
    if (path === `/docs/${missingDoc}`) return route.fulfill({ status: 404, json: { code: 'doc_not_found', detail: 'doc not found' } })
    if (path === `/arcs/${missingArc}`) return route.fulfill({ status: 404, json: { code: 'arc_not_found', detail: 'arc not found' } })
    if (path === '/tickets/NM-999') return route.fulfill({ status: 404, json: { code: 'ticket_not_found', detail: 'ticket not found' } })
    if (path === '/projects/NOPE') return route.fulfill({ status: 404, json: { code: 'project_not_found', detail: 'project not found' } })
    return route.fulfill({ status: 404, json: { code: 'not_found', detail: 'not found' } })
  })

  const panel = page.locator('main .detail-panel')
  const readPanel = async (kind) => {
    await panel.locator('.event-kind', { hasText: kind }).waitFor()
    const body = await panel.locator('.tasks-panel').last().locator('p').nth(1).innerText()
    const link = panel.locator('.tasks-panel').last().locator('a').last()
    return { body, linkText: await link.innerText(), href: await link.getAttribute('href') }
  }

  // Missing doc with project: no "key or link", honest project-filtered Trash link.
  await page.goto(`${base}/tasks?view=docs&project=NM&id=${missingDoc}`)
  assert.deepEqual(await readPanel('not found'), {
    body: 'this doc does not exist. it may be in trash, or the link is wrong. check NM in trash.',
    linkText: 'check NM in trash',
    href: '/tasks?view=trash&q=NM',
  })

  // Missing doc without project: no "key or link", unfiltered Trash link with no empty q=.
  await page.goto(`${base}/tasks?view=docs&id=${missingDoc}`)
  assert.deepEqual(await readPanel('not found'), {
    body: 'this doc does not exist. it may be in trash, or the link is wrong. open trash.',
    linkText: 'open trash',
    href: '/tasks?view=trash',
  })

  // Missing arc: no "key or link", honest project-filtered Trash link.
  await page.goto(`${base}/tasks?view=projects&id=NM&arc=${missingArc}`)
  assert.deepEqual(await readPanel('not found'), {
    body: 'this arc does not exist. it may be in trash, or the link is wrong. check NM in trash.',
    linkText: 'check NM in trash',
    href: '/tasks?view=trash&q=NM',
  })

  // Loaded arc moved to trash elsewhere: searches Trash by arc title, not project key.
  await page.goto(`${base}/tasks?view=projects&id=NM&arc=${aid}`)
  await page.getByRole('heading', { name: 'Q4 Polish', exact: true }).waitFor()
  await page.getByRole('button', { name: 'move to trash', exact: true }).click()
  assert.deepEqual(await readPanel('in trash'), {
    body: 'this arc was moved to trash. restore it from trash.',
    linkText: 'restore it from trash',
    href: '/tasks?view=trash&q=Q4+Polish',
  })

  // Loaded doc moved to trash elsewhere: searches Trash by doc title, not project key.
  await page.goto(`${base}/tasks?view=docs&project=NM&id=${did}`)
  await page.getByRole('heading', { name: 'Design Spec', exact: true }).waitFor()
  await page.getByRole('button', { name: 'move to trash', exact: true }).click()
  assert.deepEqual(await readPanel('in trash'), {
    body: 'this doc was moved to trash. restore it from trash.',
    linkText: 'restore it from trash',
    href: '/tasks?view=trash&q=Design+Spec',
  })

  // Keyed entities (ticket, project) keep "key or link" and item-specific restore link.
  await page.goto(`${base}/tasks?view=tickets&id=NM-999`)
  assert.deepEqual(await readPanel('not found'), {
    body: 'NM-999 does not exist. it may be in trash, or the key or link is wrong. restore it from trash.',
    linkText: 'restore it from trash',
    href: '/tasks?view=trash&q=NM-999',
  })

  await page.goto(`${base}/tasks?view=projects&id=NOPE`)
  assert.deepEqual(await readPanel('not found'), {
    body: 'project NOPE does not exist. it may be in trash, or the key or link is wrong. restore it from trash.',
    linkText: 'restore it from trash',
    href: '/tasks?view=trash&q=NOPE',
  })

  console.log('tasks-not-found: passed')
} finally {
  await browser.close()
}
