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

  // Missing arc: no "key or link", honest project-filtered Trash link, and no back-button overlap at 1440.
  await page.goto(`${base}/tasks?view=projects&id=NM&arc=${missingArc}`)
  assert.deepEqual(await readPanel('not found'), {
    body: 'this arc does not exist. it may be in trash, or the link is wrong. check NM in trash.',
    linkText: 'check NM in trash',
    href: '/tasks?view=trash&q=NM',
  })
  const missingGap = await page.evaluate(() => {
    const r1 = document.querySelector('.detail-panel .panel-bar button')?.getBoundingClientRect()
    const r2 = [...document.querySelectorAll('.detail-panel .tasks-panel button')].find(b => b.textContent?.trim() === 'back to project')?.getBoundingClientRect()
    return r1 && r2 ? r2.top - r1.bottom : -1
  })
  assert.ok(missingGap >= 4, `missing arc back buttons overlap (gap ${missingGap}px)`)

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

  // NM-113 Clause 3 & 4: same-app cross-tab trash updates doc/arc panels honestly, preserves edit drafts,
  // blocks stale in-flight GETs from resurrecting trashed content, and keeps project arc count in lockstep.
  {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    let docTrashed = false
    let arcTrashed = false
    const changes = []
    let holdDocGet = null
    let holdProjectGet = null
    const pushChange = (entity_type, entity_id, op) => {
      changes.push({ id: changes.length + 1, entity_type, entity_id, project_id: pid, op, version: null, occurred_at: audit.updated_at })
    }
    const trashEntry = (root_type, root_id, title) => ({
      id: 'e'.repeat(31) + (root_type === 'doc' ? '1' : '2'), root_type, root_id, key: null, title, project: projectRef,
      deleted_at: audit.updated_at, deleted_by: audit.updated_by, counts: { arcs: 0, tickets: 0, docs: 0 },
    })
    await context.route('**/api/services', (route) => route.fulfill({ json: { services: [] } }))
    await context.route('**/tasks/api/**', async (route) => {
      const url = new URL(route.request().url())
      const path = url.pathname.slice('/tasks/api'.length)
      const method = route.request().method()
      if (path === '/changes') {
        const after = url.searchParams.get('after')
        if (after === null) return route.fulfill({ json: { items: [], next_cursor: changes.length, has_more: false, reset_required: false } })
        const cursor = Number(after)
        const items = changes.slice(cursor)
        return route.fulfill({ json: { items, next_cursor: items.at(-1)?.id ?? cursor, has_more: false, reset_required: false } })
      }
      const currentProject = { ...project, arc_count: arcTrashed ? 0 : 1, doc_count: docTrashed ? 0 : 1 }
      if (path === '/projects') return route.fulfill({ json: { items: [currentProject], total: 1, limit: 50, offset: 0 } })
      if (path === '/projects/NM') {
        if (holdProjectGet) await Promise.race([holdProjectGet.promise, new Promise(r => setTimeout(r, 4000))])
        return route.fulfill({ json: currentProject })
      }
      if (path === '/projects/NM/arcs') return route.fulfill({ json: { items: arcTrashed ? [] : [arc], total: arcTrashed ? 0 : 1, limit: 50, offset: 0 } })
      if (path === '/projects/NM/docs') return route.fulfill({ json: { items: docTrashed ? [] : [doc], total: docTrashed ? 0 : 1, limit: 50, offset: 0 } })
      if (path === '/tickets') return route.fulfill({ json: { items: [], next_cursor: null, has_more: false } })
      if (path === `/docs/${did}` && method === 'GET') {
        const snapshot = docTrashed
        if (holdDocGet) await Promise.race([holdDocGet.promise, new Promise(r => setTimeout(r, 4000))])
        return snapshot ? route.fulfill({ status: 404, json: { code: 'doc_not_found', detail: 'doc not found' } }) : route.fulfill({ json: doc })
      }
      if (path === `/docs/${did}` && method === 'DELETE') {
        docTrashed = true
        pushChange('doc', did, 'trash')
        return route.fulfill({ json: trashEntry('doc', did, doc.title) })
      }
      if (path === `/arcs/${aid}` && method === 'GET') {
        return arcTrashed ? route.fulfill({ status: 404, json: { code: 'arc_not_found', detail: 'arc not found' } }) : route.fulfill({ json: arc })
      }
      if (path === `/arcs/${aid}` && method === 'DELETE') {
        arcTrashed = true
        pushChange('arc', aid, 'trash')
        return route.fulfill({ json: trashEntry('arc', aid, arc.title) })
      }
      return route.fulfill({ status: 404, json: { code: 'not_found', detail: 'not found' } })
    })
    const tab1 = await context.newPage()
    const tab2 = await context.newPage()
    try {
      tab1.setDefaultTimeout(5000)
      tab2.setDefaultTimeout(5000)
      // 1. Same-app Tab 2 trashes a doc while Tab 1 views it: Tab 1 updates to "in trash" without stale content.
      await tab1.goto(`${base}/tasks?view=docs&project=NM&id=${did}`)
      await tab1.getByRole('heading', { name: 'Design Spec', exact: true }).waitFor()
      await tab2.goto(`${base}/tasks?view=docs&project=NM&id=${did}`)
      await tab2.getByRole('heading', { name: 'Design Spec', exact: true }).waitFor()
      await tab2.getByRole('button', { name: 'move to trash', exact: true }).click()
      await tab2.waitForURL(u => !u.searchParams.has('id'))
      await tab1.evaluate(() => window.dispatchEvent(new Event('focus')))
      await tab1.locator('main .detail-panel .event-kind', { hasText: 'in trash' }).waitFor()
      await tab1.locator('main .detail-panel').getByText('this doc was moved to trash. restore it from trash.', { exact: true }).waitFor()

      // Restore doc, then verify edit mode keeps draft when doc is trashed externally.
      docTrashed = false
      pushChange('doc', did, 'restore')
      await tab1.evaluate(() => window.dispatchEvent(new Event('focus')))
      await tab1.getByRole('heading', { name: 'Design Spec', exact: true }).waitFor()
      await tab1.getByRole('button', { name: 'edit', exact: true }).click()
      await tab1.locator('#doc-body').fill('unsaved doc draft')
      docTrashed = true
      pushChange('doc', did, 'trash')
      await tab1.evaluate(() => window.dispatchEvent(new Event('focus')))
      await tab1.locator('main .detail-panel').getByText(/was moved to trash elsewhere, so it cannot be saved/, { exact: false }).waitFor()
      assert.equal(await tab1.locator('#doc-body').inputValue(), 'unsaved doc draft')
      assert.equal(await tab1.getByRole('button', { name: 'save', exact: true }).isDisabled(), true)
      await tab1.getByRole('button', { name: 'discard draft', exact: true }).click()
      await tab1.locator('main .detail-panel .event-kind', { hasText: 'in trash' }).waitFor()

      // Stale in-flight GET /docs/<id> resolving after a /changes trash event must NOT overwrite "in trash".
      docTrashed = false
      pushChange('doc', did, 'restore')
      await tab1.goto(`${base}/tasks?view=docs&id=${did}`)
      await tab1.getByRole('heading', { name: 'Design Spec', exact: true }).waitFor()
      holdDocGet = Promise.withResolvers()
      pushChange('doc', did, 'update')
      const staleRead = tab1.waitForRequest(req => req.method() === 'GET' && new URL(req.url()).pathname === `/tasks/api/docs/${did}`)
      await tab1.evaluate(() => window.dispatchEvent(new Event('focus')))
      await staleRead
      docTrashed = true
      pushChange('doc', did, 'trash')
      await tab1.evaluate(() => window.dispatchEvent(new Event('focus')))
      await tab1.locator('main .detail-panel .event-kind', { hasText: 'in trash' }).waitFor()
      holdDocGet.resolve()
      holdDocGet = null
      await tab1.waitForTimeout(100)
      assert.equal(await tab1.locator('main .detail-panel .event-kind').textContent(), 'in trash')

      // 2. Same-app Tab 2 trashes an arc while Tab 1 views it, and Clause 4 concurrency: delayed GET /projects/NM
      // must not leave "1 arc" beside "no arcs yet." when /projects/NM/arcs returns empty first.
      await tab1.goto(`${base}/tasks?view=projects&id=NM&arc=${aid}`)
      await tab1.getByRole('heading', { name: 'Q4 Polish', exact: true }).waitFor()
      holdProjectGet = Promise.withResolvers()
      await tab2.goto(`${base}/tasks?view=projects&id=NM&arc=${aid}`)
      await tab2.getByRole('heading', { name: 'Q4 Polish', exact: true }).waitFor()
      await tab2.getByRole('button', { name: 'move to trash', exact: true }).click()
      await tab2.waitForURL(u => !u.searchParams.has('arc'))
      await tab2.getByText('no arcs yet.', { exact: true }).waitFor()
      assert.ok(await tab2.locator('main .detail-panel').getByText('0 arcs', { exact: true }).isVisible(), 'project header must say 0 arcs beside no arcs yet even while GET /projects/NM is in flight')
      assert.equal(await tab2.locator('main .detail-panel').getByText('1 arc', { exact: true }).count(), 0)
      holdProjectGet.resolve()
      holdProjectGet = null

      await tab1.evaluate(() => window.dispatchEvent(new Event('focus')))
      await tab1.locator('main .detail-panel .event-kind', { hasText: 'in trash' }).waitFor()
      await tab1.locator('main .detail-panel').getByText('this arc was moved to trash. restore it from trash.', { exact: true }).waitFor()
    } finally {
      holdDocGet?.resolve()
      holdProjectGet?.resolve()
      await context.unrouteAll({ behavior: 'ignoreErrors' })
      await context.close()
    }
  }

  console.log('tasks-not-found: passed')
} finally {
  await browser.close()
}
