// Against built worktree assets: node check/tasks-bulk.mjs http://127.0.0.1:<preview-port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const time = '2026-12-02T00:00:00Z'
const author = { name: 'fixture', login: null }
const audit = { created_at: time, updated_at: time, created_by: author, updated_by: author }
const project = { id: 'a'.repeat(32), key: 'UX', name: 'virtual queue' }
const resource = { ...project, ...audit, description: '', archived: false, version: 1, ticket_count: 1000, open_ticket_count: 1000, doc_count: 0, arc_count: 0 }
const make = (n) => ({ ...audit, project, number: n, id: n.toString(16).padStart(32, '0'), key: `UX-${n}`, title: `ticket ${n}`, status: 'todo',
  version: 1, priority: 'none', labels: [], body: '', links: [], arc: null, comment_count: 0 })
const delay = () => { let release; return { promise: new Promise(resolve => { release = resolve }), release } }
const display = (index) => `UX-${index} ticket ${index}`

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of [1440, 390, 320]) for (const colorScheme of ['light', 'dark']) {
      const touch = width < 701
      const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme, hasTouch: touch, serviceWorkers: 'block' })
      page.setDefaultTimeout(8000)
      const tickets = Array.from({ length: 1000 }, (_, i) => make(i + 1))
      const events = [], batches = [], errors = []
      let rank = tickets.map((_, i) => i), held = null
      const seen = new Set()
      page.on('pageerror', error => errors.push(error.message))
      page.on('requestfailed', request => errors.push(`${request.url()} ${request.failure()?.errorText}`))
      // Settle the panel's reads before Escape closes it, so the unmount aborts none of them (as tasks-targets does).
      await page.addInitScript(() => {
        const fetch = window.fetch, reads = new Set()
        window.fetch = (...args) => {
          const read = fetch(...args)
          if (!String(args[0]).includes('/changes')) {
            const settled = read.catch(() => {}).finally(() => reads.delete(settled))
            reads.add(settled)
          }
          return read
        }
        window.settleReads = async () => {
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(resolve))))
          while (reads.size) await Promise.all(reads)
        }
      })
      const settle = () => page.evaluate(() => window.settleReads())
      page.on('console', msg => {
        // The conflict is intentional and separately asserted.
        if (msg.type() === 'error' && !msg.text().includes('409')) errors.push(msg.text())
      })
      const change = (n, fields) => {
        const row = tickets[n - 1]
        Object.assign(row, fields, { version: row.version + 1 })
        events.push({ id: events.length + 1, entity_type: 'ticket', op: 'update', entity_id: row.id, project_id: project.id, version: row.version, occurred_at: time })
      }
      await page.route('**/api/**', async route => {
        const request = route.request(), url = new URL(request.url()), params = url.searchParams
        const reply = (json, status = 200) => route.fulfill({ json, status })
        switch (url.pathname) {
          case '/api/services': return reply({ services: [] })
          case '/tasks/api/projects': return reply({ items: [resource], limit: 50, offset: 0, total: 1 })
          case '/tasks/api/views': return reply({ items: [], limit: 100, offset: 0, total: 0 })
          case '/tasks/api/projects/UX/arcs': return reply({ items: [], limit: 50, offset: 0, total: 0 })
          case '/tasks/api/changes': {
            const after = Number(params.get('after') ?? events.length), items = events.slice(after, after + 200)
            return reply({ items, next_cursor: after + items.length, has_more: events.length > after + 200, reset_required: false })
          }
          case '/tasks/api/tickets': {
            if (request.method() === 'PATCH') {
              const { tickets: targets, changes } = request.postDataJSON()
              batches.push(targets)
              const conflict = targets.find(({ key, version }) => tickets[Number(key.slice(3)) - 1].version !== version)
              if (!conflict) targets.forEach(({ key }) => change(Number(key.slice(3)), changes))
              const items = targets.map(({ key }) => ({ key, outcome: 'updated', ticket: tickets[Number(key.slice(3)) - 1] }))
              if (held) await held.promise
              return conflict ? reply({ code: 'stale_update', detail: `${conflict.key} conflict; no ticket was changed.` }, 409) : reply({ items })
            }
            const from = Number(params.get('cursor') ?? 0), limit = Number(params.get('limit'))
            const ids = params.get('id')?.split(',')
            if (!ids) seen.add(from)
            const items = rank.slice(from).map(i => tickets[i]).filter(row => !ids || ids.includes(row.id)).slice(0, limit)
            const next = !ids && from + limit < tickets.length ? String(from + limit) : null
            return reply({ items, next_cursor: next, has_more: !!next })
          }
          default: {
            const match = /^\/tasks\/api\/tickets\/UX-(\d+)(\/comments)?$/.exec(url.pathname)
            if (match) return reply(match[2] ? { items: [], total: 0, limit: 50, offset: 0 } : tickets[Number(match[1]) - 1])
            errors.push(request.url())
            return route.abort()
          }
        }
      })
      const scroller = page.locator('.tasks-tickets .list-column')
      const row = (n) => page.getByRole('link', { name: display(n), exact: true })
      // A fine pointer hides the empty bar, so 0 selected there is no bar.
      const selected = (n) => n === 0 && !touch ? page.getByRole('group', { name: 'selection', exact: true }).waitFor({ state: 'hidden' })
        : page.getByRole('status').getByText(`${n.toLocaleString('en-US')} selected`, { exact: true }).waitFor()
      const button = (name) => page.getByRole('button', { name, exact: true })
      const labelOf = async (n) => row(n).locator('..').locator('.tasks-priority').innerText()
      async function choosePriority(priority = 'urgent') {
        const dialog = page.getByRole('dialog')
        // A phone has one `edit` action; the dialog asks for the field.
        if (touch) {
          await button('edit').click()
          await dialog.getByRole('combobox', { name: 'field choose…' }).click()
          await page.getByRole('option', { name: 'priority', exact: true }).click()
        } else await button('priority').click()
        await dialog.getByRole('combobox', { name: 'priority choose…' }).click()
        await page.getByRole('option', { name: priority, exact: true }).click()
        await dialog.getByRole('button', { name: 'apply', exact: true }).click()
      }
      const scroll = (n) => scroller.evaluate((node, top) => { node.scrollTop = top }, n)
      try {
        await page.goto(`${base}/tasks`)
        await row(1).waitFor()
        const loaded = (n) => page.locator('.list-column > .sr-only').getByText(`${n} tickets`, { exact: false }).waitFor()
        // A focused row the reader scrolls away from does not pull the list back when the next page loads.
        await row(2).focus()
        for (let n = 50; n < 1000; n += 50) {
          await loaded(n)
          if (n > 50) {
            await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
            assert(await scroller.evaluate(node => node.scrollTop) > 1000, `scroll stays down after page ${n / 50}`)
          }
          await scroll(1e7)
        }
        await loaded(1000)
        assert.equal(seen.size, 20)
        const last = row(1000)
        await scroll(1e7)
        await last.waitFor()
        const visible = await page.locator('.tasks-tickets .rows li').count()
        assert(visible < 60, `virtual rows mounted: ${visible}`)
        await scroll(0)
        await row(1).waitFor()
        // A fine pointer shows the bar only with a selection; touch keeps `select`.
        assert.equal(await page.getByRole('group', { name: 'selection', exact: true }).isVisible(), touch, 'idle bar only on touch')
        const height = (await row(1).locator('..').boundingBox()).height
        if (!touch) assert.equal(height, 36)
        if (touch) {
          await button('select').tap()
          await row(1).tap()
          await selected(1)
          await button('clear').tap()
          await row(1).dispatchEvent('pointerdown', { isPrimary: true, pointerType: 'touch', clientX: 30, clientY: 30 })
          await selected(1)
          await row(1).dispatchEvent('pointerup', { isPrimary: true, pointerType: 'touch' })
          await row(1).dispatchEvent('click', { detail: 1 })
          assert.equal(new URL(page.url()).searchParams.has('id'), false)
        } else {
          await row(1).focus()
          await page.keyboard.press('x')
          await page.keyboard.press('Shift+J')
          await selected(2)
          assert.equal(await row(2).evaluate(node => node === document.activeElement), true)
          await page.keyboard.press('Control+a')
          await selected(1000)
          assert.equal(seen.size, 20)
          // Escape in the bar clears the selection and hands focus to the focused row, not the page.
          await button('status').focus()
          await page.keyboard.press('Escape')
          await selected(0)
          assert.equal(await row(2).evaluate(node => node === document.activeElement), true, 'Escape in the bar focuses the row')
          await row(1).focus()
          await page.keyboard.press('x')
        }
        // Shift-click another logical endpoint after the anchor row has been recycled.
        const step = await row(1).locator('..').evaluate(node => node.getBoundingClientRect().height)
        await scroll(step * 194)
        await row(200).waitFor()
        assert.equal(await row(1).count(), 0)
        await row(200).click({ modifiers: ['Shift'] })
        await selected(200)
        const bar = page.getByRole('group', { name: 'selection', exact: true })
        const target = await bar.getByRole('button').evaluateAll(nodes => nodes.filter(node => node.getClientRects().length).map(node => {
          const r = node.getBoundingClientRect()
          return [r.width, r.height, document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === node]
        }))
        if (touch) assert(target.every(([w, h, hit]) => w >= 44 && h >= 44 && hit))
        if (touch) assert((await bar.boundingBox()).height < 60, `the phone bar stays one row: ${(await bar.boundingBox()).height}px`)
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width)
        change(999, { status: 'backlog' })
        rank = [998, ...rank.filter(i => i !== 998)]
        await button('1 update').waitFor()
        await selected(200)
        await button('1 update').click()
        await selected(200)
        await row(200).waitFor()
        // Every distinct priority UX-200 shows from here to the settled read: one visible transition, no flash back.
        await page.evaluate(() => {
          const read = () => {
            const link = [...document.querySelectorAll('.tasks-tickets a[data-id]')].find(node => node.textContent.startsWith('UX-200'))
            const value = link?.parentElement.querySelector('.tasks-priority')?.textContent
            if (value !== undefined && window.trail.at(-1) !== value) window.trail.push(value)
          }
          window.trail = []
          read()
          new MutationObserver(read).observe(document.querySelector('.tasks-tickets'), { subtree: true, childList: true, characterData: true, attributes: true })
        })
        held = delay()
        const start = performance.now()
        await choosePriority()
        await page.getByRole('status').getByText('applying changes to 200 tickets.', { exact: true }).waitFor()
        assert.equal(await labelOf(200), 'urgent')
        const optimistic = Math.round(performance.now() - start)
        assert.equal(batches.length, 1)
        assert.equal(batches[0].length, 200)
        // A dimmed action is inert while the write is pending (force: Playwright waits for aria-disabled to clear).
        await button(touch ? 'edit' : 'status').click({ force: true })
        assert.equal(await page.getByRole('dialog').count(), 0, 'pending bulk action opens nothing')
        held.release()
        held = null
        await page.waitForFunction(() => document.querySelector('.list-bulk button[aria-disabled="false"]'))
        assert.equal(await labelOf(200), 'urgent')
        assert.equal(await page.getByText('applying changes to 200 tickets.', { exact: true }).count(), 1)
        await page.waitForTimeout(300)
        const trail = await page.evaluate(() => window.trail)
        assert.equal(trail.length, 2, `one visible transition, got ${JSON.stringify(trail)}`)
        assert.equal(await page.locator('[data-sonner-toast]').count(), 0, 'no per-row toasts')
        {
          tickets[199].version++
          held = delay()
          await choosePriority('low')
          await row(200).locator('..').getByText('low', { exact: true }).waitFor()
          held.release()
          held = null
          await page.getByRole('alert').getByText('UX-200 conflict; no ticket was changed.').waitFor()
          assert.equal(await labelOf(200), 'urgent')
          await selected(200)
          await button('reload and reapply').click()
          await page.waitForFunction(() => !document.querySelector('.tasks-bulk-message [role=alert]') &&
            document.querySelector('.list-bulk button[aria-disabled="false"]'))
          assert.equal(await labelOf(200), 'low')
          assert.equal(batches[2].find(({ key }) => key === 'UX-200').version, 3)
          if (touch) {
            // A phone in select mode toggles on tap; Escape (a hardware keyboard) leaves the mode with the selection.
            await page.keyboard.press('Escape')
            await selected(0)
            assert.equal(await button('select').getAttribute('aria-pressed'), 'false')
          } else {
            await row(200).click()
            await page.getByRole('button', { name: 'back to tickets' }).waitFor()
            await settle()
            // The open row and the multi-selection show together: grey plus an accent edge on the open row, accent tint on the others.
            const look = (n) => row(n).locator('..').evaluate(node => ({ classes: node.className, background: getComputedStyle(node).backgroundColor, edge: getComputedStyle(node).boxShadow }))
            const open = await look(200), other = await look(199)
            assert.match(open.classes, /selected/)
            assert.match(open.classes, /picked/)
            assert.notEqual(open.edge, 'none', 'the open row has its own marker')
            assert.match(other.classes, /picked/)
            assert.notEqual(other.background, 'rgba(0, 0, 0, 0)', 'a picked row is tinted')
            await page.keyboard.press('Escape')
            await selected(0)
            const plain = await look(200)
            assert.doesNotMatch(plain.classes, /picked/)
            assert.notEqual(plain.background, 'rgba(0, 0, 0, 0)', 'the open row stays marked without a selection')
            assert.equal(new URL(page.url()).searchParams.get('id'), 'UX-200')
            await page.keyboard.press('Escape')
            await page.getByRole('button', { name: 'back to tickets' }).waitFor({ state: 'hidden' })
            // A feed delete of the focused row hands focus to the row that took its place, and j moves on from there.
            const active = () => page.evaluate(() => document.activeElement?.querySelector('.tasks-key')?.textContent ?? document.activeElement?.tagName)
            await row(201).focus()
            rank = rank.filter(i => i !== 200)
            events.push({ id: events.length + 1, entity_type: 'ticket', op: 'trash', entity_id: tickets[200].id, project_id: project.id, version: tickets[200].version + 1, occurred_at: time })
            await row(201).waitFor({ state: 'detached' })
            await page.waitForTimeout(300)
            assert.equal(await active(), 'UX-202', 'focus moves to the row after a feed-deleted focused row')
            await page.keyboard.press('j')
            assert.equal(await active(), 'UX-203', 'j moves on after a feed delete of the focused row')
            // A feed delete of a row above the focused one keeps focus on the same ticket.
            await row(205).focus()
            rank = rank.filter(i => i !== 203)
            events.push({ id: events.length + 1, entity_type: 'ticket', op: 'trash', entity_id: tickets[203].id, project_id: project.id, version: tickets[203].version + 1, occurred_at: time })
            await row(204).waitFor({ state: 'detached' })
            await page.waitForTimeout(300)
            assert.equal(await active(), 'UX-205', 'focus stays on its row when a row above leaves')
            // Browser Back returns focus to the ticket it shows, and Enter opens that ticket.
            const shown = () => new URL(page.url()).searchParams.get('id')
            await row(206).click()
            await page.waitForFunction(() => new URL(location.href).searchParams.get('id') === 'UX-206')
            await row(209).click()
            await page.waitForFunction(() => new URL(location.href).searchParams.get('id') === 'UX-209')
            await settle()
            await page.goBack()
            await page.waitForFunction(() => new URL(location.href).searchParams.get('id') === 'UX-206')
            assert.equal(await active(), 'UX-206', 'Back focuses the open ticket row')
            await page.keyboard.press('Enter')
            await page.waitForTimeout(200)
            assert.equal(shown(), 'UX-206', 'Enter after Back opens the shown ticket')
            // With the panel open, j shows the next ticket in it.
            await page.keyboard.press('j')
            await page.waitForFunction(() => new URL(location.href).searchParams.get('id') === 'UX-207')
            assert.equal(await active(), 'UX-207', 'j moves focus with the open ticket')
            await settle()
          }
        }
        assert.deepEqual(errors, [])
        console.log(`${engine}/${width}/${colorScheme}: rows=1000 selected=200 transition=${trail.join('→')} mounted=${visible} row=${height}px min-target=${Math.min(...target.map(([w, h]) => Math.min(w,h)))}px optimistic=${optimistic}ms (includes chooser interaction); conflict rollback + reload-reapply + Escape layers; no unexpected errors`)
      } finally { held?.release(); await page.close() }
    }
  } finally { await browser.close() }
}
