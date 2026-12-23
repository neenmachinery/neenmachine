// Run against Vite: node check/tasks-pickers.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { chromium, webkit } from 'playwright'

export const GATE_TIMEOUT_MS = 10_000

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

export async function waitForGates(entries, label, timeoutMs = GATE_TIMEOUT_MS) {
  const pending = new Set(entries.map(([name]) => name))
  let timer
  const waits = Promise.all(entries.map(([name, promise]) =>
    promise.then(() => { pending.delete(name) })
  ))
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => {
      reject(new assert.AssertionError({
        message: `${label} timed out after ${timeoutMs}ms waiting for: ${[...pending].join(', ')}`,
      }))
    }, timeoutMs)
  })
  try {
    await Promise.race([waits, deadline])
  } finally {
    clearTimeout(timer)
  }
}

export async function runTasksPickers(base) {
  for (const [engine, type] of Object.entries({ chromium, webkit })) {
    const browser = await type.launch()
    try {
      const page = await browser.newPage({ serviceWorkers: 'block' })
      await page.route('**/api/services', route => route.fulfill({ json: { services: [] } }))
      await page.route('**/tasks/api/**', route => {
        const routePath = new URL(route.request().url()).pathname
        const json = {
          '/tasks/api/projects': list([project]),
          '/tasks/api/projects/NM/docs': list([]),
          '/tasks/api/projects/NM/arcs': list([arc]),
          '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
          '/tasks/api/tickets': { items: [], has_more: false, next_cursor: null },
          '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
        }[routePath]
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
      let closed = false
      let activeNav = null
      let gates = {
        changes: { started: deferred(), release: deferred() },
        projects: { started: deferred(), release: deferred() },
        arcs: { started: deferred(), release: deferred() },
        tickets: { started: deferred(), release: deferred() },
      }
      const releaseAllGates = () => {
        for (const gate of Object.values(gates)) gate?.release.resolve()
      }
      const holdGate = async (gate, route, json) => {
        if (gate) {
          gate.started.resolve()
          await gate.release.promise
        }
        if (closed) {
          await route.abort().catch(() => {})
          return
        }
        await route.fulfill({ json }).catch(() => {})
      }
      const ticketRequests = []
      let ticketItems = [ticket1]
      try {
        await gated.route('**/api/services', route => (closed ? route.abort() : route.fulfill({ json: { services: [] } })).catch(() => {}))
        await gated.route('**/tasks/api/**', async route => {
          const url = new URL(route.request().url())
          const routePath = url.pathname
          if (routePath === '/tasks/api/changes' && !url.searchParams.has('after')) {
            return holdGate(gates.changes, route, { items: [], next_cursor: 7, has_more: false, reset_required: false })
          }
          if (routePath === '/tasks/api/changes') {
            return holdGate(null, route, { items: [], next_cursor: 7, has_more: false, reset_required: false })
          }
          if (routePath === '/tasks/api/projects') {
            return holdGate(gates.projects, route, list([project]))
          }
          if (routePath === '/tasks/api/projects/NM/arcs') {
            return holdGate(gates.arcs, route, list([arc]))
          }
          if (routePath === '/tasks/api/views') {
            return holdGate(null, route, { items: [], total: 0, limit: 100, offset: 0 })
          }
          if (routePath === '/tasks/api/tickets') {
            ticketRequests.push(url.search)
            return holdGate(gates.tickets, route, { items: ticketItems, has_more: false, next_cursor: null })
          }
          return route.abort().catch(() => {})
        })

        const nav = gated.goto(`${base}/tasks?project=NM`)
        activeNav = nav
        void nav.catch(() => {})
        await waitForGates([
          ['changes', gates.changes.started.promise],
          ['projects', gates.projects.started.promise],
          ['arcs', gates.arcs.started.promise],
        ], `${engine}: initial /changes, /projects, and /arcs gates`)
        assert.equal(ticketRequests.length, 0, `${engine}: /tickets must wait for initial /changes cursor`)
        // Releasing /changes must let /tickets start while /projects and /arcs are still in flight.
        gates.changes.release.resolve()
        await waitForGates([
          ['tickets', gates.tickets.started.promise],
        ], `${engine}: /tickets must start after /changes without waiting for /projects and /arcs`)
        // Commit route while /tickets is still pending: cold unresolved list must not show 0 shown / 0 tickets.
        gates.projects.release.resolve()
        gates.arcs.release.resolve()
        await nav
        activeNav = null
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
        await waitForGates([
          ['projects', gates.projects.started.promise],
          ['tickets', gates.tickets.started.promise],
        ], `${engine}: cleared /projects and /tickets must start concurrently`)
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
        await waitForGates([
          ['projects', gates.projects.started.promise],
          ['tickets', gates.tickets.started.promise],
        ], `${engine}: empty-clear /projects and /tickets must start concurrently`)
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
      } finally {
        closed = true
        releaseAllGates()
        await gated.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
        if (!gated.isClosed()) await gated.close().catch(() => {})
        await activeNav?.catch(() => {})
      }

      console.log(`${engine}: project accessible names, project selection, arc clearing, and NM-218 loading/concurrency passed`)

      // NM-287: TaskViewSwitcher uses shared Menu (shared note inset for empty "no saved views",
      // overflowed Home scrollTop + first-item focus without stationary-pointer steal, and keep-open retry wiring).
      const viewPage = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
      viewPage.setDefaultTimeout(5000)
      try {
        let savedViewsMode = 'empty'
        let viewReads = 0
        const overflowViews = Array.from({ length: 28 }, (_, index) => ({
          ...audit,
          id: (index + 1).toString(16).padStart(32, '0'),
          name: `saved view ${String(index + 1).padStart(2, '0')}`,
          url: `/tasks?view=active&q=v${index + 1}`,
          version: 1,
        }))
        await viewPage.route('**/api/services', route => route.fulfill({ json: { services: [] } }))
        await viewPage.route('**/tasks/api/**', route => {
          const routePath = new URL(route.request().url()).pathname
          if (routePath === '/tasks/api/views') {
            viewReads += 1
            if (savedViewsMode === 'error') {
              return route.fulfill({ status: 500, json: { error: { code: 'internal', message: 'views failed' } } })
            }
            const items = savedViewsMode === 'overflow' ? overflowViews : []
            return route.fulfill({ json: { items, total: items.length, limit: 100, offset: 0 } })
          }
          const json = {
            '/tasks/api/projects': list([project]),
            '/tasks/api/tickets': { items: [], has_more: false, next_cursor: null },
            '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
          }[routePath]
          return json ? route.fulfill({ json }) : route.abort()
        })

        // 1. Empty "no saved views" must render with shared Menu note inset and aria-describedby.
        await viewPage.goto(`${base}/tasks`)
        const viewTrigger = viewPage.locator('[data-task-view-trigger]')
        const viewMenu = viewPage.getByRole('menu', { name: 'ticket views', exact: true })
        await viewTrigger.click()
        await viewMenu.waitFor()
        const emptyNote = viewMenu.locator('.choice-menu-note', { hasText: 'no saved views' })
        await emptyNote.waitFor({ timeout: 2000 })
        const noteMetrics = await viewMenu.evaluate(menuNode => {
          const noteNode = menuNode.querySelector('.choice-menu-note')
          const style = noteNode ? getComputedStyle(noteNode) : null
          const menuRect = menuNode.getBoundingClientRect()
          const noteRect = noteNode?.getBoundingClientRect()
          return {
            describedBy: menuNode.getAttribute('aria-describedby'),
            noteId: noteNode?.id ?? null,
            marginTop: style?.marginTop,
            padding: style ? `${style.paddingTop} ${style.paddingRight} ${style.paddingBottom} ${style.paddingLeft}` : null,
            leftInset: noteRect ? Math.round(noteRect.left - menuRect.left) : null,
            rightInset: noteRect ? Math.round(menuRect.right - noteRect.right) : null,
          }
        })
        assert.ok(noteMetrics.noteId && noteMetrics.describedBy === noteMetrics.noteId,
          `${engine}: empty "no saved views" must be linked via shared Menu aria-describedby (got ${JSON.stringify(noteMetrics)})`)
        assert.equal(noteMetrics.marginTop, '4px', `${engine}: empty "no saved views" must use shared Menu note top inset`)
        assert.equal(noteMetrics.padding, '6px 8px 4px 8px', `${engine}: empty "no saved views" must use shared Menu note padding`)
        assert.ok(noteMetrics.leftInset >= 4 && noteMetrics.rightInset >= 4,
          `${engine}: empty "no saved views" must stay inset inside popup (got ${JSON.stringify(noteMetrics)})`)
        await viewPage.keyboard.press('Escape')
        await viewMenu.waitFor({ state: 'hidden' })

        // 2. Overflowed task view menu: End then Home must scroll back to top and focus first eligible item ("active")
        // even with a stationary pointer hovering over the menu.
        savedViewsMode = 'overflow'
        await viewPage.goto(`${base}/tasks`)
        await viewTrigger.focus()
        await viewPage.keyboard.press('ArrowDown')
        await viewMenu.waitFor()
        await viewMenu.getByRole('menuitem', { name: 'saved view 28', exact: true }).waitFor()
        const overflow = await viewMenu.evaluate(node => ({ scrollHeight: node.scrollHeight, clientHeight: node.clientHeight }))
        assert.ok(overflow.scrollHeight > overflow.clientHeight, `${engine}: expected overflowed task view menu (${JSON.stringify(overflow)})`)

        const hoveredItem = viewMenu.getByRole('menuitem').nth(3)
        const box = await hoveredItem.boundingBox()
        const [mx, my] = [box.x + box.width / 2, box.y + box.height / 2]
        await viewPage.mouse.move(mx, my, { steps: 2 })
        await viewPage.keyboard.press('End')
        await viewPage.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
        await viewPage.mouse.move(mx, my)
        await viewPage.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
        const afterEnd = await viewMenu.evaluate(node => ({
          scrollTop: node.scrollTop,
          active: document.activeElement?.textContent?.trim() ?? '',
        }))
        assert.ok(afterEnd.scrollTop > 0, `${engine}: End must scroll overflowed task view menu down (got scrollTop=${afterEnd.scrollTop})`)
        assert.match(afterEnd.active, /^saved view 28/, `${engine}: End must focus last item without pointer steal (got ${JSON.stringify(afterEnd.active)})`)

        await viewPage.keyboard.press('Home')
        await viewPage.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
        await viewPage.mouse.move(mx, my)
        await viewPage.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
        const afterHome = await viewMenu.evaluate(node => {
          const first = node.querySelector('[role="menuitem"]')
          const menuRect = node.getBoundingClientRect()
          const firstRect = first?.getBoundingClientRect()
          return {
            scrollTop: node.scrollTop,
            active: document.activeElement?.textContent?.trim() ?? '',
            firstVisible: !!firstRect && firstRect.top >= menuRect.top && firstRect.bottom <= menuRect.bottom,
          }
        })
        assert.ok(afterHome.scrollTop <= 4, `${engine}: Home in overflowed task view menu must scroll to top (got scrollTop=${afterHome.scrollTop})`)
        assert.equal(afterHome.active, 'active', `${engine}: Home must focus first eligible item "active" (got ${JSON.stringify(afterHome.active)})`)
        assert.equal(afterHome.firstVisible, true, `${engine}: first item must be visible at top after Home`)
        await viewPage.keyboard.press('Escape')
        await viewMenu.waitFor({ state: 'hidden' })

        // 3. Error retry item stays open (closeOnClick=false) and reloads saved views.
        savedViewsMode = 'error'
        await viewPage.goto(`${base}/tasks`)
        await viewTrigger.click()
        await viewMenu.waitFor()
        const retry = viewMenu.getByRole('menuitem', { name: 'retry loading saved views', exact: true })
        await retry.waitFor({ timeout: GATE_TIMEOUT_MS })
        const readsBeforeRetry = viewReads
        savedViewsMode = 'empty'
        await retry.click()
        await viewMenu.locator('.choice-menu-note', { hasText: 'no saved views' }).waitFor()
        assert.equal(await viewMenu.isVisible(), true, `${engine}: retry item must keep menu open`)
        assert.equal(viewReads, readsBeforeRetry + 1, `${engine}: retry item must refetch saved views`)

        console.log(`${engine}: NM-287 task view menu shared note inset, overflow Home scrollTop, and keep-open retry passed`)
      } finally {
        await viewPage.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
        if (!viewPage.isClosed()) await viewPage.close().catch(() => {})
      }
    } finally {
      await browser.close()
    }
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  await runTasksPickers(process.argv[2])
}
