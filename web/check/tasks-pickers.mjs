// Run against Vite: node check/tasks-pickers.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
const person = { name: 'fixture', login: null }
const stamp = '2026-01-01T00:00:00Z'
const audit = { created_by: person, updated_by: person, created_at: stamp, updated_at: stamp }
const ref = { id: 'a'.repeat(32), key: 'NM', name: 'neenmachine' }
const project = { ...ref, ...audit, description: '', archived: false, version: 1, ticket_count: 2, open_ticket_count: 2, doc_count: 0, arc_count: 1 }
const arc = { ...audit, id: 'b'.repeat(32), title: 'release', status: 'active', description: '', version: 1, progress: { done: 0, total: 0 }, project: ref }
const makeTicket = (n, title) => ({
  id: n.toString(16).padStart(32, '0'), key: `NM-${n}`, number: n, title, status: 'todo', priority: 'medium',
  labels: [], comment_count: 0, version: 1, created_at: stamp, updated_at: stamp, project: ref, arc: null,
})
const ticket1 = makeTicket(1, 'First ticket')
const ticket2 = makeTicket(2, 'Second ticket')
const list = (items) => ({ items, total: items.length, offset: 0, limit: 50 })
const deferred = () => {
  let resolve
  const promise = new Promise((done) => { resolve = done })
  return { promise, resolve }
}

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    await page.route('**/api/services', route => route.fulfill({ json: { services: [] } }))
    await page.route('**/tasks/api/**', route => {
      const path = new URL(route.request().url()).pathname
      const json = {
        '/tasks/api/projects': list([project]),
        '/tasks/api/projects/NM/docs': list([]),
        '/tasks/api/projects/NM/arcs': list([arc]),
        '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
        '/tasks/api/tickets': { items: [], has_more: false, next_cursor: null },
        '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
      }[path]
      return json ? route.fulfill({ json }) : route.abort()
    })
    await page.goto(`${base}/tasks?view=docs`)
    await page.getByRole('button', { name: /^filters/ }).click()
    const unselected = page.getByRole('combobox', { name: 'project choose a project', exact: true })
    await unselected.waitFor({ timeout: 5000 })
    await unselected.click()
    await page.getByRole('option', { name: /neenmachine/ }).click()
    await page.waitForURL(`${base}/tasks?view=docs&project=NM`)
    await page.getByRole('combobox', { name: 'project neenmachine', exact: true }).waitFor()

    await page.goto(`${base}/tasks`)
    await page.getByRole('button', { name: /^filters/ }).click()
    assert.equal(await page.getByRole('combobox', { name: /^arc / }).count(), 0)
    await page.getByRole('combobox', { name: 'project all active projects', exact: true }).click()
    await page.getByRole('option', { name: /neenmachine/ }).click()
    await page.waitForURL(`${base}/tasks?project=NM`)
    await page.getByRole('combobox', { name: 'arc all arcs' }).click()
    await page.getByRole('option', { name: /release/ }).click()
    await page.waitForURL(`${base}/tasks?project=NM&arc=${arc.id}`)
    await page.getByRole('combobox', { name: 'project neenmachine', exact: true }).click()
    await page.getByRole('option', { name: 'all active projects', exact: true }).click()
    await page.waitForURL(`${base}/tasks`)
    await page.getByRole('combobox', { name: 'project all active projects', exact: true }).waitFor()
    await page.close()

    // NM-218: verify initial/filter read concurrency (preserving /changes -> /tickets order)
    // and ensure unresolved ticket pages never present a false 0 count.
    const gated = await browser.newPage({ serviceWorkers: 'block' })
    gated.setDefaultTimeout(5000)
    let gates = {
      changes: { started: deferred(), release: deferred() },
      projects: { started: deferred(), release: deferred() },
      arcs: { started: deferred(), release: deferred() },
      tickets: { started: deferred(), release: deferred() },
    }
    const ticketRequests = []
    let ticketItems = [ticket1]
    await gated.route('**/api/services', route => route.fulfill({ json: { services: [] } }))
    await gated.route('**/tasks/api/**', async route => {
      const url = new URL(route.request().url())
      const path = url.pathname
      if (path === '/tasks/api/changes' && !url.searchParams.has('after')) {
        gates.changes?.started.resolve()
        if (gates.changes) await gates.changes.release.promise
        return route.fulfill({ json: { items: [], next_cursor: 7, has_more: false, reset_required: false } })
      }
      if (path === '/tasks/api/changes') {
        return route.fulfill({ json: { items: [], next_cursor: 7, has_more: false, reset_required: false } })
      }
      if (path === '/tasks/api/projects') {
        gates.projects?.started.resolve()
        if (gates.projects) await gates.projects.release.promise
        return route.fulfill({ json: list([project]) })
      }
      if (path === '/tasks/api/projects/NM/arcs') {
        gates.arcs?.started.resolve()
        if (gates.arcs) await gates.arcs.release.promise
        return route.fulfill({ json: list([arc]) })
      }
      if (path === '/tasks/api/views') {
        return route.fulfill({ json: { items: [], total: 0, limit: 100, offset: 0 } })
      }
      if (path === '/tasks/api/tickets') {
        ticketRequests.push(url.search)
        gates.tickets?.started.resolve()
        if (gates.tickets) await gates.tickets.release.promise
        return route.fulfill({ json: { items: ticketItems, has_more: false, next_cursor: null } })
      }
      return route.abort()
    })

    const nav = gated.goto(`${base}/tasks?project=NM`)
    await Promise.all([gates.changes.started.promise, gates.projects.started.promise, gates.arcs.started.promise])
    assert.equal(ticketRequests.length, 0, `${engine}: /tickets must wait for initial /changes cursor`)
    // Releasing /changes must let /tickets start while /projects and /arcs are still in flight.
    gates.changes.release.resolve()
    await Promise.race([
      gates.tickets.started.promise,
      new Promise((_, reject) => setTimeout(() => reject(new Error(`${engine}: /tickets waited for /projects and /arcs on initial load`)), 1500)),
    ])
    // Commit route while /tickets is still pending: cold unresolved list must not show 0 shown / 0 tickets.
    gates.projects.release.resolve()
    gates.arcs.release.resolve()
    await nav
    await gated.locator('.tasks-tickets [role="status"]', { hasText: 'loading…' }).waitFor()
    const coldHeader = await gated.locator('[data-task-group]').first().innerText()
    const coldLive = await gated.locator('.tasks-tickets [aria-live="polite"]').textContent()
    assert.doesNotMatch(coldHeader, /\b0 shown\b/, `${engine}: cold unresolved header must not show 0 shown (got ${JSON.stringify(coldHeader)})`)
    assert.doesNotMatch(coldLive ?? '', /\b0 tickets?\b/, `${engine}: cold unresolved live region must not say 0 tickets (got ${JSON.stringify(coldLive)})`)
    gates.tickets.release.resolve()
    await gated.locator('.rows [data-id="NM-1"]').waitFor()
    assert.equal(ticketRequests.length, 1, `${engine}: initial load must not duplicate /tickets`)

    // Clear from a populated filtered list: /tickets and /projects must start concurrently,
    // and prior visible rows/count must remain (busy) instead of flashing 0 tickets · loading…
    gates = {
      changes: null,
      projects: { started: deferred(), release: deferred() },
      arcs: null,
      tickets: { started: deferred(), release: deferred() },
    }
    ticketItems = [ticket1, ticket2]
    await gated.getByRole('button', { name: /^filters/ }).click()
    await gated.getByRole('button', { name: 'clear', exact: true }).click()
    await gates.projects.started.promise
    await Promise.race([
      gates.tickets.started.promise,
      new Promise((_, reject) => setTimeout(() => reject(new Error(`${engine}: cleared /tickets waited for /projects`)), 1500)),
    ])
    gates.projects.release.resolve()
    await gated.waitForURL(`${base}/tasks`)
    await gated.locator('.tasks-tickets .list-column[aria-busy="true"]').waitFor()
    assert.equal(await gated.locator('.rows [data-id="NM-1"]').count(), 1, `${engine}: prior row must stay visible while cleared tickets load`)
    const clearHeader = await gated.locator('[data-task-group]').first().innerText()
    const clearLive = await gated.locator('.tasks-tickets [aria-live="polite"]').textContent()
    assert.doesNotMatch(clearHeader, /\b0 shown\b/, `${engine}: cleared loading header must not show 0 shown (got ${JSON.stringify(clearHeader)})`)
    assert.doesNotMatch(clearLive ?? '', /\b0 tickets?\b/, `${engine}: cleared loading live region must not say 0 tickets (got ${JSON.stringify(clearLive)})`)
    gates.tickets.release.resolve()
    await gated.locator('.rows [data-id="NM-2"]').waitFor()
    assert.equal(ticketRequests.length, 2, `${engine}: clear transition must not duplicate /tickets`)

    // Clear from an empty filtered list (0 prior rows) to an uncached view: unresolved cleared list must suppress 0 count.
    gates = { changes: null, projects: null, arcs: null, tickets: null }
    ticketItems = []
    await gated.goto(`${base}/tasks?view=history&project=NM`)
    await gated.getByText('no tickets in history yet. done and canceled tickets move here after seven days.').waitFor()
    assert.equal(ticketRequests.length, 3)

    gates = {
      changes: null,
      projects: { started: deferred(), release: deferred() },
      arcs: null,
      tickets: { started: deferred(), release: deferred() },
    }
    ticketItems = [ticket1, ticket2]
    await gated.getByRole('button', { name: /^filters/ }).click()
    await gated.getByRole('button', { name: 'clear', exact: true }).click()
    await Promise.all([gates.projects.started.promise, gates.tickets.started.promise])
    gates.projects.release.resolve()
    await gated.waitForURL(`${base}/tasks?view=history`)
    await gated.locator('.tasks-tickets [role="status"]', { hasText: 'loading…' }).waitFor()
    const emptyClearHeader = await gated.locator('[data-task-group]').first().innerText()
    const emptyClearLive = await gated.locator('.tasks-tickets [aria-live="polite"]').textContent()
    assert.doesNotMatch(emptyClearHeader, /\b0 shown\b/, `${engine}: unresolved header after empty clear must not show 0 shown (got ${JSON.stringify(emptyClearHeader)})`)
    assert.doesNotMatch(emptyClearLive ?? '', /\b0 tickets?\b/, `${engine}: unresolved live region after empty clear must not say 0 tickets (got ${JSON.stringify(emptyClearLive)})`)
    gates.tickets.release.resolve()
    await gated.locator('.rows [data-id="NM-2"]').waitFor()
    assert.equal(ticketRequests.length, 4, `${engine}: empty-clear transition must not duplicate /tickets`)
    await gated.close()

    console.log(`${engine}: project accessible names, project selection, arc clearing, and NM-218 loading/concurrency passed`)
  } finally {
    await browser.close()
  }
}
