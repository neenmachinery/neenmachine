// Against built worktree assets: node check/tasks-bulk.mjs http://127.0.0.1:<preview-port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'
import { assertTaskRowState } from './task-row-contract.mjs'

const base = process.argv[2]
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const time = '2026-12-02T00:00:00Z'
const author = { name: 'fixture', login: null }
const audit = { created_at: time, updated_at: time, created_by: author, updated_by: author }
const project = { id: 'a'.repeat(32), key: 'UX', name: 'ticket queue' }
const resource = { ...project, ...audit, description: '', archived: false, version: 1, ticket_count: 1000, open_ticket_count: 1000, doc_count: 0, arc_count: 0 }
const make = (n) => ({ ...audit, project, number: n, id: n.toString(16).padStart(32, '0'), key: `UX-${n}`, title: `ticket ${n}`, status: 'todo',
  version: 1, priority: 'none', labels: [], body: '', links: [], arc: null, comment_count: 0 })
const delay = () => { let release; return { promise: new Promise(resolve => { release = resolve }), release } }
const display = (index) => `UX-${index} ticket ${index}`

// Every ListDetail focus path in one table: each row acts, then names the ticket that must have focus (or, for a
// deep link, be in view). Each path finds its row through ListDetail's row locator, by ticket.
async function focusPaths(engine, type) {
  const browser = await type.launch()
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
  page.setDefaultTimeout(8000)
  const tickets = Array.from({ length: 150 }, (_, i) => make(i + 1))
  const events = [], errors = []
  let rank = tickets.map((_, i) => i)
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/api/**', route => {
    const request = route.request(), url = new URL(request.url()), params = url.searchParams
    const reply = (json) => route.fulfill({ json })
    switch (url.pathname) {
      case '/api/services': return reply({ services: [] })
      case '/tasks/api/projects': return reply({ items: [resource], limit: 50, offset: 0, total: 1 })
      case '/tasks/api/views': return reply({ items: [], limit: 100, offset: 0, total: 0 })
      case '/tasks/api/projects/UX/arcs': return reply({ items: [], limit: 50, offset: 0, total: 0 })
      case '/tasks/api/changes': {
        const after = Number(params.get('after') ?? events.length), items = events.slice(after)
        return reply({ items, next_cursor: after + items.length, has_more: false, reset_required: false })
      }
      case '/tasks/api/tickets': {
        const from = Number(params.get('cursor') ?? 0), limit = Number(params.get('limit')), ids = params.get('id')?.split(',')
        // The queue puts in-progress tickets first, as the service does.
        const queue = [...rank.filter(i => tickets[i].status === 'in_progress'), ...rank.filter(i => tickets[i].status !== 'in_progress')]
        const items = queue.slice(from).map(i => tickets[i]).filter(row => !ids || ids.includes(row.id)).slice(0, limit)
        const next = !ids && from + limit < rank.length ? String(from + limit) : null
        return reply({ items, next_cursor: next, has_more: !!next })
      }
    }
    const match = /^\/tasks\/api\/tickets\/UX-(\d+)(\/comments)?$/.exec(url.pathname)
    if (!match) { errors.push(request.url()); return route.abort() }
    const ticket = tickets[Number(match[1]) - 1]
    if (request.method() === 'PATCH') {
      const { version: _, ...fields } = request.postDataJSON()
      Object.assign(ticket, fields, { version: ticket.version + 1 })
      return reply(ticket)
    }
    if (request.method() !== 'DELETE') return reply(match[2] ? { items: [], total: 0, limit: 50, offset: 0 } : ticket)
    rank = rank.filter(i => i !== ticket.number - 1)
    return reply({ id: 'b'.repeat(32), root_id: ticket.id, root_type: 'ticket', key: ticket.key, title: ticket.title, project, deleted_at: time, deleted_by: null, counts: { arcs: 0, tickets: 1, docs: 0 } })
  })
  const row = (n) => page.getByRole('link', { name: display(n), exact: true })
  const button = (name) => page.getByRole('button', { name, exact: true })
  const opened = (n) => page.waitForFunction((key) => new URL(location.href).searchParams.get('id') === key, `UX-${n}`)
  const settle = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(resolve, 100)))))
  const scrollTop = () => page.locator('.tasks-tickets .list-column').evaluate(node => node.scrollTop)
  // The first row on screen in the list column, and its top relative to the column's top.
  const firstRow = () => page.locator('.tasks-tickets .list-column').evaluate(list => {
    const top = list.getBoundingClientRect().top
    const row = [...list.querySelectorAll('.rows [data-id]')].find(row => row.getBoundingClientRect().bottom > top)
    return { key: row?.querySelector('.tasks-key')?.textContent, top: Math.round(row ? row.getBoundingClientRect().top - top : 0) }
  })
  // The focused row's ticket, else the focused element's tag (the list column, the page).
  const focused = () => page.evaluate(() => {
    const node = document.activeElement
    return node?.dataset.id === undefined ? node?.tagName : node.querySelector('.tasks-key')?.textContent
  })
  // The row is wholly inside the list column.
  const inView = (name) => {
    const list = document.querySelector('.tasks-tickets .list-column')?.getBoundingClientRect()
    const box = [...document.querySelectorAll('.tasks-tickets .rows [data-id]')].find(row => row.textContent.startsWith(name))?.getBoundingClientRect()
    return box && list ? box.top >= list.top && box.bottom <= list.bottom : 'not rendered'
  }
  const shown = (n) => page.evaluate(inView, `UX-${n}`)
  // Waits until a wheel scroll has stopped moving the list.
  const scrolledStill = () => page.waitForFunction(() => new Promise(resolve => {
    const list = document.querySelector('.tasks-tickets .list-column'), top = list.scrollTop
    setTimeout(() => resolve(list.scrollTop === top), 150)
  }))
  let left = 0, before
  const paths = [
    // Row 30 is below the fold: the list scrolls it into view once the tickets load.
    ['deep link to a far ticket', 30, async () => {
      await page.goto(`${base}/tasks?id=UX-30`)
      await button('back to tickets').waitFor()
    }, shown],
    ['close of a deep-linked ticket', 30, async () => { await button('back to tickets').click() }],
    // Focus leaves the list and comes back to the last focused row, not the first.
    ['tab stop after a close', 30, async () => {
      await page.keyboard.press('Shift+Tab')
      assert.notEqual(await focused(), 'UX-30', `${engine}: shift+tab leaves the list`)
      await page.keyboard.press('Tab')
    }],
    ['show more by Enter', 51, async () => {
      await button('show more').evaluate(node => node.focus({ preventScroll: true }))
      await page.keyboard.press('Enter')
    }],
    // As Safari clicks: no focus on the button, focus falls to the page. (A real click scrolls, and the list loads at its end first.)
    ['show more by click', 101, async () => {
      await button('show more').evaluate(node => {
        node.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, isPrimary: true }))
        document.activeElement?.blur()
        node.click()
      })
    }],
    ['Back', 95, async () => {
      await row(95).click()
      await opened(95)
      await row(98).click()
      await opened(98)
      await settle()
      left = await scrollTop()
      await page.goBack()
      await opened(95)
    }],
    ['j on the list with the panel open', 96, async () => { await page.keyboard.press('j'); await opened(96) }],
    ['j from inside the open panel', 97, async () => {
      await button('back to tickets').focus()
      await page.keyboard.press('j')
      await opened(97)
    }],
    ['move to trash', 98, async () => {
      await settle()
      await button('move to trash').click()
      await row(97).waitFor({ state: 'detached' })
    }],
    ['feed delete of the focused row', 100, async () => {
      await row(99).focus()
      rank = rank.filter(i => i !== 98)
      events.push({ id: events.length + 1, entity_type: 'ticket', op: 'trash', entity_id: tickets[98].id, project_id: project.id, version: 2, occurred_at: time })
      await row(99).waitFor({ state: 'detached' })
    }],
    // Forward to the entry `Back` left: its scroll returns and its open row has focus.
    ['POP restore', 98, async () => {
      await page.goForward()
      await opened(98)
      await settle()
      assert.ok(Math.abs(await scrollTop() - left) <= 1, `${engine}: POP restore returns to scrollTop ${left}`)
    }],
    // A feed refresh at the top puts new tickets above the focused row: focus stays on its ticket.
    ['rows inserted above the focused row', 3, async () => {
      await page.goto(`${base}/tasks`)
      await row(3).focus()
      const added = [151, 152, 153].map(make)
      tickets.push(...added)
      rank = [150, 151, 152, ...rank]
      for (const ticket of added) events.push({ id: events.length + 1, entity_type: 'ticket', op: 'create', entity_id: ticket.id, project_id: project.id, version: 1, occurred_at: time })
      await row(153).waitFor()
    }],
    // A click or Enter on the open ticket adds no history entry, so Back closes the panel.
    ['Back after a click and Enter on the open ticket', 5, async () => {
      await row(5).click()
      await opened(5)
      const entries = await page.evaluate(() => history.length)
      await row(5).click()
      await settle()
      await row(5).press('Enter')
      await settle()
      assert.equal(await page.evaluate(() => history.length), entries, `${engine}: the open ticket again adds no history entry`)
      await page.goBack()
      await page.waitForFunction(() => !new URL(location.href).searchParams.has('id'))
    }],
    // A status edit moves the open ticket to the in-progress group at the top: closing finds its row there.
    ['close after a status edit moved the ticket', 40, async () => {
      await page.goto(`${base}/tasks?id=UX-40`)
      await button('back to tickets').waitFor()
      await page.locator('.tasks-tickets .rows [data-id]').first().waitFor()
      await page.locator('.tasks-tickets .list-column').evaluate(node => { node.scrollTop = 1400 })
      await settle()
      await page.locator('.detail-panel').getByRole('combobox', { name: 'status todo', exact: true }).click()
      await page.getByRole('listbox').getByRole('option', { name: 'in progress', exact: true }).click()
      await page.waitForFunction(() => document.querySelector('.tasks-tickets .rows [data-id]')?.dataset.id === 'UX-40')
      await settle()
      await page.keyboard.press('Escape')
      await page.waitForFunction(() => !new URL(location.href).searchParams.has('id'))
    }],
    // Another view replaces the list; Back shows it again at the row that was first on screen, where it was.
    ['Back from another view', 0, async () => {
      // Use a fixed offset so WebKit's wheel inertia cannot change the entry after we sample it.
      await page.locator('.tasks-tickets .list-column').evaluate(node => { node.scrollTop = 717 })
      await scrolledStill()
      await page.locator('[data-task-view-trigger]').click()
      before = await firstRow()
      assert.ok(Math.abs(before.top) > 2, `${engine}: the first row is part hidden (${before.key} at ${before.top})`)
      await page.getByRole('menuitem', { name: 'projects', exact: true }).click()
      await page.locator('.tasks-tickets').waitFor({ state: 'detached' })
      await page.goBack()
      await page.locator('.tasks-tickets .rows [data-id]').first().waitFor()
    }, async () => {
      const now = await firstRow()
      assert.ok(now.key === before.key && Math.abs(now.top - before.top) <= 1, `${engine}: Back shows ${before.key} at ${before.top}, not ${now.key} at ${now.top}`)
      return true
    }],
  ]
  try {
    // Every row runs, in order, so one run names each path that fails (a later row can fail because an earlier one did).
    const failures = []
    for (const [name, expected, act, check] of paths) {
      try {
        await act()
        await settle()
        if (check) assert.equal(await check(expected), true, `${engine}: ${name} shows UX-${expected}`)
        else assert.equal(await focused(), `UX-${expected}`, `${engine}: ${name} focuses UX-${expected}`)
      } catch (error) { failures.push(`${name}: ${error.message.split('\n')[0]}`) }
    }
    assert.deepEqual(failures, [])
    assert.deepEqual(errors, [])
    console.log(`${engine}: focus paths ${paths.map(([name]) => name).join(', ')}`)
  } finally { await browser.close() }
}

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  await focusPaths(engine, type)
  const browser = await type.launch()
  try {
    for (const width of [390, 1440, 320]) for (const colorScheme of ['light', 'dark']) {
      const touch = width < 701
      const page = await browser.newPage({ viewport: { width, height: touch ? 844 : 900 }, colorScheme, hasTouch: touch, serviceWorkers: 'block' })
      page.setDefaultTimeout(8000)
      const tickets = Array.from({ length: 1000 }, (_, i) => make(i + 1))
      const events = [], batches = [], errors = []
      let rank = tickets.map((_, i) => i), held = null
      const seen = new Set()
      let unavailable = false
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
        if (!unavailable && msg.type() === 'error' && !msg.text().includes('409')) errors.push(msg.text())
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
          case '/tasks/api/projects': return unavailable ? reply({}, 503) : reply({ items: [resource], limit: 50, offset: 0, total: 1 })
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
      // A fine pointer hides the empty bar, so 0 selected there is no bar; touch keeps `select` and names no count.
      const selected = (n) => n === 0 ? (touch ? page.waitForFunction(() => document.querySelector('.list-bulk [role=status]')?.textContent === '')
        : page.getByRole('group', { name: 'selection', exact: true }).waitFor({ state: 'hidden' }))
        : page.getByRole('status').getByText(`${n.toLocaleString('en-US')} selected`, { exact: true }).waitFor()
      const button = (name) => page.getByRole('button', { name, exact: true })
      const labelOf = async (n) => row(n).locator('..').locator('.tasks-priority').textContent()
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
        const auditFailures = []
        const audit = (check) => {
          try { check() } catch (error) { auditFailures.push(error) }
        }
        // Start with the loader's project read failing, not the later ticket query.
        unavailable = true
        await page.goto(`${base}/tasks`)
        await page.locator('main [role=alert]').waitFor()
        const header = await page.locator('main').evaluate(main => ({
          title: main.querySelector('h1')?.textContent,
          standard: !!main.querySelector('header h1'),
          description: main.querySelector('header p')?.textContent,
        }))
        audit(() => assert.deepEqual(header, { title: 'Tasks', standard: true, description: 'Browse and triage tickets.' },
          'P-07: standard Tasks route header and description remain on initial loader failure'))
        unavailable = false
        await page.goto(`${base}/tasks`)
        await row(1).waitFor()
        // Scroll the actual nested list with input, before any programmatic paging.
        const box = await scroller.boundingBox()
        await page.mouse.move(box.x + box.width / 2, box.y + 120)
        await page.mouse.wheel(0, 480)
        await page.waitForFunction(() => document.querySelector('.tasks-tickets .list-column').scrollTop > 100)
        const context = await scroller.evaluate(list => {
          const bounds = list.getBoundingClientRect()
          const group = list.querySelector('[data-task-group]').getBoundingClientRect()
          const select = list.parentElement.querySelector('.list-select-mode').getBoundingClientRect()
          return { chaining: getComputedStyle(list).overscrollBehaviorY,
            sticky: Math.abs(group.top - bounds.top) <= 2,
            selectTop: Math.round(select.top), selectBottom: Math.round(select.bottom),
            listBottom: Math.round(bounds.bottom), viewportBottom: innerHeight }
        })
        if (touch) audit(() => assert.ok(context.selectTop >= context.listBottom && context.selectBottom <= context.viewportBottom,
          `P-03: incomplete or detached mobile select control overlays the scrolling ticket rows: ${JSON.stringify(context)}`))
        audit(() => assert.deepEqual({ chaining: context.chaining, sticky: context.sticky }, { chaining: 'auto', sticky: true },
          'P-04: nested Tasks scroll must allow chaining and keep the group toolbar in its sticky list context'))
        if (auditFailures.length) throw new AggregateError(auditFailures, `${engine} ${width} ${colorScheme}: Tasks polish`)
        await scroll(0)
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
          // A click that does not take focus, so the focused row stays row 2 while the page loads.
          if (n < 1000) await button('show more').evaluate(node => node.click())
        }
        await loaded(1000)
        assert.equal(seen.size, 20)
        const last = row(1000)
        await scroll(1e7)
        await last.waitFor()
        await scroll(0)
        await row(1).waitFor()
        // A fine pointer shows the bar only with a selection; touch keeps `select`.
        assert.equal(await page.getByRole('group', { name: 'selection', exact: true }).isVisible(), touch, 'idle bar only on touch')
        const height = (await row(1).locator('..').boundingBox()).height
        // Direction A single-line desktop ticket rows keep their 47 px desktop rhythm (NM-258).
        if (!touch) assert.equal(height, 47, "direction A single-line desktop row")
        if (touch) {
          await selected(0)
          // The empty count stays rendered, so screen readers have the live region before its first change.
          assert.ok(await page.locator('.list-bulk [role=status]').evaluate(node => node.getClientRects().length > 0), 'the empty count stays in the accessibility tree')
          await button('select').tap()
          await selected(0)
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
        // Shift-click a row far below the anchor, scrolled out of view.
        const step = await row(1).locator('..').evaluate(node => node.getBoundingClientRect().height)
        await scroll(step * 194)
        await row(200).waitFor()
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
            const link = document.querySelector('.tasks-tickets [data-id="UX-200"]')
            const value = link?.querySelector('.tasks-priority')?.textContent
            if (value !== undefined && window.trail.at(-1) !== value) window.trail.push(value)
          }
          window.trail = []
          read()
          new MutationObserver(read).observe(document.querySelector('.tasks-tickets'), { subtree: true, childList: true, characterData: true, attributes: true })
        })
        held = delay()
        const start = performance.now()
        await choosePriority()
        // The rows change at apply, while the dialog is still closing.
        const atApply = await page.waitForFunction(() => {
          const link = document.querySelector('.tasks-tickets [data-id="UX-200"]')
          return link?.querySelector('.tasks-priority')?.textContent === 'urgent' && { dialog: !!document.querySelector('.tasks-bulk-dialog') }
        }).then(handle => handle.jsonValue())
        const optimistic = Math.round(performance.now() - start)
        await page.getByRole('status').getByText('applying changes to 200 tickets.', { exact: true }).waitFor()
        assert.equal(batches.length, 1)
        assert.equal(batches[0].length, 200)
        // A dimmed action is inert while the write is pending (force: Playwright waits for aria-disabled to clear).
        await page.getByRole('dialog').waitFor({ state: 'detached' })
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
            await assertTaskRowState(row(200), { current: true, picked: true })
            await assertTaskRowState(row(199), { picked: true })
            const background = n => row(n).locator('..').evaluate(node => getComputedStyle(node).backgroundColor)
            const open = await background(200), other = await background(199)
            assert.notEqual(other, 'rgba(0, 0, 0, 0)', 'a picked row is tinted')
            assert.equal(open, other, 'the open row keeps the picked tint while selected')
            await page.keyboard.press('Escape')
            await selected(0)
            await assertTaskRowState(row(200), { current: true })
            const plain = await background(200)
            assert.notEqual(plain, 'rgba(0, 0, 0, 0)', 'the open row stays marked without a selection')
            assert.notEqual(plain, other, 'picked and current-only backgrounds are distinct')
            assert.equal(new URL(page.url()).searchParams.get('id'), 'UX-200')
            await page.keyboard.press('Escape')
            await page.getByRole('button', { name: 'back to tickets' }).waitFor({ state: 'hidden' })
          }
        }
        assert.deepEqual(errors, [])
        console.log(`${engine}/${width}/${colorScheme}: rows=1000 selected=200 transition=${trail.join('→')} row=${height}px min-target=${Math.min(...target.map(([w, h]) => Math.min(w,h)))}px optimistic=${optimistic}ms (includes chooser interaction, dialog still shown: ${atApply.dialog}); conflict rollback + reload-reapply + Escape layers; no unexpected errors`)
      } finally { held?.release(); await page.close() }
    }
  } finally { await browser.close() }
}
