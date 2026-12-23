// Run against Vite: node check/tasks-targets.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'
import { settledOpen } from './settled-overlay.mjs'
import { assertTaskRowState, currentTaskRow, taskRowMinimum } from './task-row-contract.mjs'

const base = process.argv[2]
const stamp = '2026-01-01T00:00:00Z'
const ref = { id: 'a'.repeat(32), key: 'UX', name: 'a long project identity that still has to fit beside the open count' }
const person = { name: 'fixture', login: null }
const project = {
  ...ref, description: '', archived: false, version: 1, ticket_count: 120, open_ticket_count: 50000, doc_count: 0, arc_count: 2,
  created_at: stamp, updated_at: stamp, created_by: person, updated_by: person,
}
const tickets = [1, 2].map(number => ({
  id: String(number).repeat(32), key: `UX-${number}`, number, title: `ticket ${number}`, status: 'todo', priority: 'urgent',
  labels: [], links: [], body: '', created_by: person, updated_by: person, comment_count: 0, version: 1, created_at: stamp, updated_at: stamp,
  project: ref, arc: null,
}))
const arcs = [
  { id: 'b'.repeat(32), title: 'zero arc', description: '', status: 'planned', version: 1, project: ref, progress: { done: 0, total: 0 }, created_at: stamp, updated_at: stamp, created_by: person, updated_by: person },
  { id: 'c'.repeat(32), title: 'active arc', description: '', status: 'active', version: 1, project: ref, progress: { done: 1, total: 3 }, created_at: stamp, updated_at: stamp, created_by: person, updated_by: person },
]
const responses = {
  '/api/services': { services: [] },
  '/tasks/api/projects': { items: [project], total: 1, limit: 50, offset: 0 },
  '/tasks/api/projects/UX': project,
  '/tasks/api/projects/UX/docs': { items: [], total: 0, limit: 50, offset: 0 },
  '/tasks/api/projects/UX/arcs': { items: arcs, total: arcs.length, limit: 50, offset: 0 },
  [`/tasks/api/arcs/${arcs[1].id}`]: arcs[1],
  '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
  '/tasks/api/tickets/UX-1': tickets[0],
  '/tasks/api/tickets/UX-1/comments': { items: [], total: 0, limit: 500, offset: 0 },
  '/tasks/api/tickets': { items: tickets, next_cursor: null, has_more: false },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
}
const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of [1440, 390, 320]) for (const hasTouch of [false, true]) for (const colorScheme of ['light', 'dark']) {
      const page = await browser.newPage({ viewport: { width, height: 900 }, hasTouch, colorScheme, serviceWorkers: 'block' })
      const mode = `${engine}/${width}/${hasTouch ? 'coarse' : 'fine'}/${colorScheme}`
      page.setDefaultTimeout(5000)
      const errors = []
      page.on('pageerror', error => errors.push(error.message))
      page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
      page.on('requestfailed', request => errors.push(`failed request: ${request.url()} (${request.failure()?.errorText})`))
      page.on('response', response => { if (response.status() >= 400) errors.push(`HTTP ${response.status()}: ${response.url()}`) })
      await page.route('**/api/**', route => {
        const request = route.request()
        const json = responses[new URL(request.url()).pathname]
        if (request.method() === 'GET' && json) return route.fulfill({ json })
        errors.push(`unexpected API request: ${request.method()} ${request.url()}`)
        return route.abort()
      })
      // Settle every fixture read before a navigation, so neither the hard navigation nor an unmount aborts it.
      await page.addInitScript(() => {
        const fetch = window.fetch, reads = new Set()
        window.fetch = (...args) => {
          const read = fetch(...args)
          const settled = read.catch(() => {}).finally(() => reads.delete(settled))
          reads.add(settled)
          return read
        }
        window.settleReads = async () => {
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(resolve))))
          while (reads.size) await Promise.all(reads)
        }
      })
      const inflight = new Set()
      let idle = () => {}
      const end = request => { if (inflight.delete(request) && !inflight.size) idle() }
      page.on('request', request => { if (new URL(request.url()).pathname.includes('/api/')) inflight.add(request) })
      page.on('requestfinished', end)
      page.on('requestfailed', end)
      // The page proves which reads started; Playwright proves each one finished on the wire.
      const settle = step => Promise.race([
        (async () => {
          await page.evaluate(() => window.settleReads())
          if (inflight.size) await new Promise(resolve => { idle = resolve })
        })(),
        new Promise((_, reject) => setTimeout(() => reject(new Error(`${mode} ${step}: fixture reads did not settle within 5 s (${[...inflight].map(request => request.url()).join(', ') || 'page reads'})`)), 5000).unref()),
      ])
      await page.goto(`${base}/tasks`)
      const row = page.getByRole('link', { name: /UX-1 ticket 1/ })
      await row.waitFor({ timeout: 5000 })
      await assertTaskRowState(row)
      const minimum = taskRowMinimum(hasTouch || width <= 700)
      assert.ok(await page.evaluate(pointer => matchMedia(`(pointer: ${pointer})`).matches, hasTouch ? 'coarse' : 'fine'), `${mode}: expected primary pointer`)
      const trigger = page.getByRole('button', { name: 'filters', exact: true })
      const filters = [
        page.getByRole('combobox', { name: 'project all active projects', exact: true }),
        ...['status', 'priority'].map(name => page.getByRole('group', { name, exact: true }).getByRole('checkbox').first()),
        page.getByRole('searchbox', { name: 'label', exact: true }),
        page.getByRole('searchbox', { name: 'search tickets', exact: true }),
      ]
      const targets = [trigger, page.locator('[data-task-view-trigger]'),
        ...await page.getByRole('group', { name: 'selection', exact: true }).getByRole('button').all(),
      ]
      targets.push(row, page.getByRole('link', { name: /UX-2 ticket 2/ }))
      const measure = async (target, { covered = false, checkWidth = false } = {}) => {
        const { name, width, height, hit } = await target.evaluate(node => {
          const { left, width, top, bottom, height } = node.getBoundingClientRect()
          return {
            name: node.getAttribute('aria-label') || node.textContent.trim(), width, height,
            hit: [top + 1, bottom - 1].every(y => node.contains(document.elementFromPoint(left + width / 2, y))),
          }
        }, undefined, { timeout: 5000 })
        if (height < minimum) failures.push(`${mode}: ${name} hit height ${height}px; expected at least ${minimum}px`)
        if (checkWidth && width < minimum) failures.push(`${mode}: ${name} hit width ${width}px; expected at least ${minimum}px`)
        if (!covered && !hit) failures.push(`${mode}: ${name} is not hittable at both edges`)
      }
      for (const target of targets) await measure(target, { checkWidth: target === row || target === targets.at(-1) })
      {
        await trigger.click()
        const disclosure = page.getByRole('dialog', { name: 'filter tickets' })
        const done = disclosure.getByRole('button', { name: 'done', exact: true })
        await settledOpen(page, await disclosure.elementHandle())
        // At desktop height the popover can scroll; measure each control in its visible position.
        for (const target of [...filters, done]) {
          await target.evaluate(node => node.scrollIntoView({ block: 'nearest' }))
          await measure(target)
        }
        await done.click()
        await done.waitFor({ state: 'hidden' })
      }
      assert.equal(await page.evaluate(() => Math.max(document.body.scrollWidth, document.documentElement.scrollWidth)), width, `${mode}: no horizontal overflow`)
      if (width === 320) {
        await settle('projects view')
        await page.locator('[data-task-view-trigger]').click()
        await page.getByRole('menuitem', { name: 'projects', exact: true }).click()
        await page.getByRole('link', { name: `${ref.key} ${ref.name}`, exact: true }).waitFor({ timeout: 5000 })
        await page.getByText('50000 open', { exact: true }).waitFor({ timeout: 5000 })
        const { scrollWidth, clientWidth } = await page.locator('.tasks .list-column').evaluate(list => ({
          scrollWidth: list.scrollWidth, clientWidth: list.clientWidth,
        }))
        if (scrollWidth > clientWidth) failures.push(`${mode}: projects list scrollWidth ${scrollWidth}px exceeds clientWidth ${clientWidth}px`)
      }
      await settle('reload tickets')
      await page.goto(`${base}/tasks`)
      await settle('open row')
      await row.press('Enter')
      const rowUrl = `${base}/tasks?id=UX-1`
      await page.waitForURL(rowUrl)
      const panel = page.locator('.detail-panel')
      const currentRow = currentTaskRow(page, row)
      await currentRow.waitFor()
      await assertTaskRowState(currentRow, { current: true })
      // Phone detail covers the list. Prove the row keeps its geometry; edge hit-testing applies only when exposed.
      await measure(currentRow, { covered: width <= 700, checkWidth: true })
      const status = panel.getByRole('combobox', { name: 'status todo', exact: true })
      await status.press('Enter')
      const menu = page.getByRole('listbox')
      await menu.waitFor()
      await page.keyboard.press('Escape')
      await menu.waitFor({ state: 'hidden' })
      assert.equal(page.url(), rowUrl, `${mode}: menu owned first Escape`)
      assert.ok(await status.evaluate(node => document.activeElement === node), `${mode}: menu restores trigger`)
      await settle('menu Escape')
      await page.keyboard.press('Escape')
      await page.waitForURL(`${base}/tasks`)
      await panel.waitFor({ state: 'hidden' })
      assert.ok(await row.evaluate(node => document.activeElement === node), `${mode}: second Escape restores row`)
      await settle('edit')
      await row.press('Enter')
      await panel.getByRole('button', { name: 'edit', exact: true }).click()
      const editTitle = panel.getByRole('textbox', { name: 'title', exact: true })
      await editTitle.focus()
      await settle('edit Escape')
      await page.keyboard.press('Escape')
      await page.waitForURL(`${base}/tasks`)
      await panel.waitFor({ state: 'hidden' })
      assert.ok(await row.evaluate(node => document.activeElement === node), `${mode}: edit Escape restores row`)

      // The bulk selection is the next layer: Escape clears it before it closes the panel.
      const selection = page.getByRole('group', { name: 'selection', exact: true })
      const count = selection.getByRole('status')
      const second = page.getByRole('link', { name: /UX-2 ticket 2/ })
      await settle('bulk selection')
      if (width > 700) {
        await row.press('Enter')
        await page.waitForURL(rowUrl)
        await panel.waitFor()
        await second.focus()
        await page.keyboard.press('x')
      } else {
        const select = selection.getByRole('button', { name: 'select', exact: true })
        await (hasTouch ? select.tap() : select.click())
        await (hasTouch ? second.tap() : second.click())
      }
      await count.getByText('1 selected', { exact: true }).waitFor()
      const listed = page.url()
      await page.keyboard.press('Escape')
      // A fine pointer hides the empty bar; touch keeps `select` (off) and names no count.
      if (await page.evaluate(() => matchMedia('(min-width: 701px) and (pointer: fine)').matches)) await selection.waitFor({ state: 'hidden' })
      else {
        await page.waitForFunction(() => document.querySelector('.list-bulk [role=status]')?.textContent === '')
        assert.equal(await selection.getByRole('button', { name: 'select', exact: true }).getAttribute('aria-pressed'), 'false', `${mode}: Escape leaves select mode`)
      }
      assert.equal(page.url(), listed, `${mode}: bulk selection owned first Escape`)
      if (width > 700) {
        await page.keyboard.press('Escape')
        await page.waitForURL(`${base}/tasks`)
        await panel.waitFor({ state: 'hidden' })
      }
      console.log(`${mode}: menu and bulk selection each own one Escape; then Escape closes the panel and restores row`)

      const createMinimum = hasTouch || width <= 700 ? 44 : 40
      for (const [view, name] of [['active', 'new ticket'], ['history', 'new ticket'], ['tickets', 'new ticket'], ['projects', 'new project'], ['docs&project=UX', 'new doc']]) {
        await settle(`${view} view`)
        await page.goto(`${base}/tasks?view=${view}`)
        const create = page.getByRole('button', { name, exact: true })
        const { height, hit, overlap, scrollWidth } = await create.evaluate(node => {
          const { left, right, top, bottom, width, height } = node.getBoundingClientRect()
          const midX = left + width / 2, midY = top + height / 2
          const hit = [[midX, top + 1], [midX, bottom - 1], [left + 1, midY], [right - 1, midY]]
            .every(([x, y]) => node.contains(document.elementFromPoint(x, y)))
          const overlap = [...node.closest('header').querySelectorAll('h1, button, a')].some(other => {
            if (other === node) return false
            const rect = other.getBoundingClientRect()
            return rect.width > 0 && rect.height > 0 && left < rect.right && right > rect.left && top < rect.bottom && bottom > rect.top
          })
          return { height, hit, overlap, scrollWidth: Math.max(document.body.scrollWidth, document.documentElement.scrollWidth) }
        }, undefined, { timeout: 5000 })
        const label = `${mode}/${view}: ${name}`
        console.log(`${label}: ${height}px; edges ${hit ? 'hit' : 'miss'}; overlap ${overlap}; scrollWidth ${scrollWidth}px`)
        if (height !== createMinimum) failures.push(`${label} hit height ${height}px; expected exactly ${createMinimum}px`)
        if (!hit || overlap || scrollWidth > width) failures.push(`${label}: expected edge hits, no overlap, and no horizontal overflow`)

        const opener = await create.elementHandle({ timeout: 5000 })
        const heading = page.getByRole('heading', { name: view.startsWith('docs') ? `${name} in UX` : name, exact: true })
        const listUrl = page.url()
        const createUrl = `${listUrl}&id=new`
        const field = page.getByRole('textbox', { name: name === 'new project' ? 'name' : 'title', exact: true })
        const open = async () => {
          await settle(`${view} open create`)
          await create.press('Enter')
          await page.waitForURL(createUrl)
          await heading.waitFor()
        }
        const close = page.getByRole('button', { name: `back to ${view.startsWith('docs') ? 'docs' : view === 'projects' ? 'projects' : 'tickets'}`, exact: true })
        const actions = {
          Escape: async () => {
            if (name === 'new project' || width <= 700) await field.focus()
            assert.ok(await field.evaluate(node => document.activeElement === node), `${label}: expected focused create field`)
            assert.equal(await field.evaluate(node => node.dispatchEvent(new KeyboardEvent('keydown', {
              key: 'Escape', bubbles: true, cancelable: true, isComposing: true,
            }))), true, `${label}: IME Escape must not be consumed`)
            assert.equal(page.url(), createUrl, `${label}: composing must not dismiss`)
            await page.keyboard.press('Escape')
          },
          pointer: () => hasTouch ? close.tap() : close.click(),
          Back: () => page.goBack(),
        }
        for (const [action, dismiss] of Object.entries(actions)) {
          await open()
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width, `${label}: no panel overflow`)
          await settle(`${view} ${action}`)
          await dismiss()
          await page.waitForURL(listUrl)
          await heading.waitFor({ state: 'hidden' })
          const focus = await opener.evaluate(async node => {
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
            if (document.activeElement !== node) return document.activeElement?.tagName ?? 'none'
            const style = getComputedStyle(node)
            return node.matches(':focus-visible') && style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0
              ? 'visible opener' : 'opener without visible focus'
          })
          console.log(`${label} / Enter → ${action}: ${focus}`)
          const expected = action === 'pointer' ? /^(visible opener|opener without visible focus)$/ : /^visible opener$/
          assert.match(focus, expected, `${label} / ${action}: expected focus on exact opener`)
          if (action === 'Escape') {
            const key = await page.evaluate(() => history.state.key)
            await page.keyboard.press('Escape')
            assert.equal(page.url(), listUrl, `${label}: duplicate Escape must not navigate`)
            assert.equal(await page.evaluate(() => history.state.key), key, `${label}: duplicate Escape must not replace history`)
            assert.ok(await opener.evaluate(node => document.activeElement === node), `${label}: duplicate Escape must not move focus`)
          }
        }

        await settle(`${view} direct link`)
        await page.goto(createUrl)
        await heading.waitFor()
        await field.focus()
        await settle(`${view} direct link Escape`)
        await page.keyboard.press('Escape')
        await page.waitForURL(listUrl)
        await heading.waitFor({ state: 'hidden' })
        await create.and(page.locator(':focus')).waitFor() // The current create action is the fallback, not a prior opener.
        console.log(`${label}: direct link closes safely; duplicate Escape is inert`)

        if (view === 'tickets') {
          await open()
          await field.fill('keep this create draft')
          await page.keyboard.press('Escape')
          const guard = page.getByRole('dialog', { name: 'leave this draft?', exact: true })
          await settle('keep draft')
          await guard.getByRole('button', { name: 'leave and keep draft', exact: true }).click()
          await page.waitForURL(listUrl)
          await heading.waitFor({ state: 'hidden' })
          await create.and(page.locator(':focus')).waitFor()
          await open()
          assert.equal(await field.inputValue(), 'keep this create draft', `${label}: draft survives dismissal`)
          await settle('reload draft')
          await page.reload()
          assert.equal(await field.inputValue(), 'keep this create draft', `${label}: draft survives reload`)
          await settle('draft reloaded')
          console.log(`${label}: draft survives Escape, keep, reopen, and reload`)
        }
        await opener.dispose()
      }
      await settle('context end')
      assert.deepEqual(errors, [], `${mode}: no page, console, or fixture errors`)
      await page.close()
    }

    // Phone rows with slow reads: `hold` keeps the /tasks reads started after it is set until `release()` (5 s fallback),
    // so the second step always lands while the first step's load is pending.
    const slowSheet = async (name, run) => {
      const mode = `${engine}/390/coarse/${name}`
      const page = await browser.newPage({ viewport: { width: 390, height: 900 }, hasTouch: true, serviceWorkers: 'block' })
      let hold = null, release = () => {}
      try {
        page.setDefaultTimeout(5000)
        await page.route('**/api/**', async route => {
          const json = responses[new URL(route.request().url()).pathname]
          if (route.request().method() !== 'GET' || !json) return route.abort()
          if (hold) await hold
          return route.fulfill({ json }).catch(() => {})
        })
        await page.goto(`${base}/tasks`)
        await page.getByRole('link', { name: /UX-1 ticket 1/ }).waitFor()
        await page.getByRole('button', { name: 'filters', exact: true }).tap()
        const sheet = page.getByRole('dialog', { name: 'filter tickets' })
        const status = sheet.getByRole('group', { name: 'status', exact: true })
        await status.getByRole('checkbox').first().waitFor()
        await page.waitForFunction(() => document.getAnimations().every(animation => animation.playState !== 'running'))
        const tap = async name => {
          const box = await status.getByRole('checkbox', { name, exact: true }).boundingBox()
          await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
        }
        hold = Promise.race([new Promise(resolve => { release = resolve }), new Promise(resolve => setTimeout(resolve, 5000))])
        await tap('backlog')
        await page.locator('main.tasks[aria-busy="true"]').waitFor()
        await run({ mode, page, sheet, tap, release })
      } finally {
        release()
        await page.close()
      }
    }

    // Row `filters quick picks`: a second status tap in the phone filters sheet, while the first is still loading,
    // adds to the first pick instead of replacing it.
    await slowSheet('filters quick picks', async ({ mode, page, tap, release }) => {
      await tap('todo')
      release()
      await page.locator('main.tasks[aria-busy="true"]').waitFor({ state: 'detached' })
      const search = new URL(page.url()).search
      assert.ok(search.endsWith('status=backlog%2Ctodo'), `${mode}: expected the URL to end with status=backlog%2Ctodo, got ${search}`)
      console.log(`${mode}: both picks stick`)
    })

    // Row `view switch while loading`: after a status tap, a switch to the projects view keeps the current filters
    // (the `filters` button) in the bar until the projects view commits.
    await slowSheet('view switch while loading', async ({ mode, page, sheet, release }) => {
      await sheet.getByRole('button', { name: 'done', exact: true }).tap()
      await sheet.waitFor({ state: 'hidden' })
      const read = page.waitForRequest(request => new URL(request.url()).pathname.startsWith('/tasks/api/'))
      await page.locator('[data-task-view-trigger]').tap()
      await page.getByRole('menuitem', { name: 'projects', exact: true }).tap()
      await read
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
      const shown = await page.getByRole('button', { name: /^filters/ }).count()
      assert.equal(shown, 1, `${mode}: expected the filters button to stay until the projects view commits, got ${shown}`)
      release()
      await page.waitForURL(/view=projects/)
      await page.getByRole('button', { name: 'filters', exact: true }).waitFor()
      await page.locator('[data-task-view-trigger]').getByText('projects', { exact: false }).waitFor()
      console.log(`${mode}: filters stay until the view commits`)
    })

    // Project overview: unassigned "view all" follows unassigned rows, and arc progress keeps meter semantics only for positive totals.
    {
      const mode = `${engine}/1440/fine/project-overview`
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
      let unassignedEmpty = false
      try {
        page.setDefaultTimeout(5000)
        await page.route('**/api/**', route => {
          const url = new URL(route.request().url())
          if (route.request().method() !== 'GET') return route.abort()
          if (url.pathname === '/tasks/api/tickets' && url.searchParams.get('arc') === 'none' && unassignedEmpty) {
            return route.fulfill({ json: { items: [], next_cursor: null, has_more: false } })
          }
          const json = responses[url.pathname]
          return json ? route.fulfill({ json }) : route.abort()
        })
        await page.goto(`${base}/tasks?view=projects&id=UX`)
        const panel = page.locator('.detail-panel')
        await panel.getByText('ticket 1', { exact: true }).waitFor()
        const viewAll = panel.getByRole('link', { name: 'view all', exact: true })
        assert.equal(await viewAll.count(), 1, `${mode}: view all appears when unassigned tickets exist`)
        assert.equal(await viewAll.getAttribute('href'), '/tasks?view=tickets&project=UX&arc=none')

        const zeroRow = panel.getByRole('link', { name: /zero arc/ })
        assert.equal(await zeroRow.getByRole('meter').count(), 0, `${mode}: 0/0 arc omits meter role`)
        const zeroTrack = zeroRow.locator('[aria-hidden="true"]:not(svg)')
        assert.equal(await zeroTrack.count(), 1, `${mode}: 0/0 arc renders a decorative progress track`)
        const zeroBox = await zeroTrack.boundingBox()
        assert.ok(zeroBox && zeroBox.width > 0 && zeroBox.height > 0, `${mode}: 0/0 decorative track is visible`)

        const positiveMeter = panel.getByRole('link', { name: /active arc/ }).getByRole('meter', { name: 'tickets complete' })
        assert.equal(await positiveMeter.getAttribute('aria-valuenow'), '1', `${mode}: positive arc preserves meter value`)
        assert.equal(await positiveMeter.getAttribute('aria-valuemax'), '3', `${mode}: positive arc preserves meter max`)

        unassignedEmpty = true
        await page.reload()
        await panel.getByText('no unassigned tickets.', { exact: true }).waitFor()
        assert.equal(await viewAll.count(), 0, `${mode}: view all is hidden when unassigned tickets are empty`)
        console.log(`${mode}: unassigned link and arc progress semantics passed`)
      } finally {
        await page.close()
      }
    }

    // NM-113 Clause 1: arc detail back-to-projects and back-to-project buttons never overlap at 1440 or 390.
    for (const width of [1440, 390]) {
      const phone = width <= 700
      const mode = `${engine}/${width}/${phone ? 'coarse' : 'fine'}/arc-back-buttons`
      const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 }, isMobile: phone, hasTouch: phone, serviceWorkers: 'block' })
      try {
        page.setDefaultTimeout(5000)
        await page.route('**/api/**', route => {
          if (route.request().method() !== 'GET') return route.abort()
          const json = responses[new URL(route.request().url()).pathname]
          return json ? route.fulfill({ json }) : route.abort()
        })
        for (const [label, url, heading] of [
          ['loaded-arc', `/tasks?view=projects&id=UX&arc=${arcs[1].id}`, arcs[1].title],
          ['new-arc', '/tasks?view=projects&id=UX&arc=new', 'new arc in UX'],
        ]) {
          await page.goto(base + url)
          const panel = page.locator('.detail-panel')
          await panel.getByRole('heading', { name: heading, exact: true }).waitFor()
          const backToProjects = panel.locator('.panel-bar').getByRole('button', { name: /back to projects/ })
          const backToProject = panel.locator('.tasks-panel').getByRole('button', { name: 'back to project', exact: true })
          await backToProjects.waitFor()
          await backToProject.waitFor()
          const minimum = phone ? 44 : 40
          const check = await page.evaluate(() => {
            const bar = document.querySelector('.detail-panel .panel-bar')
            const b1 = bar?.querySelector('button')
            const b2 = [...document.querySelectorAll('.detail-panel .tasks-panel button')].find(b => b.textContent?.trim() === 'back to project')
            const rBar = bar?.getBoundingClientRect()
            const r1 = b1?.getBoundingClientRect()
            const r2 = b2?.getBoundingClientRect()
            const hit = (node, r) => [
              [r.left + r.width / 2, r.top + 1],
              [r.left + r.width / 2, r.bottom - 1],
              [r.left + 1, r.top + r.height / 2],
              [r.right - 1, r.top + r.height / 2],
            ].every(([x, y]) => node.contains(document.elementFromPoint(x, y)))
            return {
              gapY: r1 && r2 ? Math.round((r2.top - r1.bottom) * 10) / 10 : null,
              barContainsBack: !!(rBar && r1 && r1.top >= rBar.top - 0.5 && r1.bottom <= rBar.bottom + 0.5),
              h1: r1 ? Math.round(r1.height) : 0,
              h2: r2 ? Math.round(r2.height) : 0,
              hit1: !!(b1 && r1 && hit(b1, r1)),
              hit2: !!(b2 && r2 && hit(b2, r2)),
              overflow: Math.max(document.body.scrollWidth, document.documentElement.scrollWidth),
            }
          })
          if (check.gapY === null || check.gapY < 4 || !check.barContainsBack) {
            failures.push(`${mode} ${label}: back buttons overlap or overflow panel bar (${JSON.stringify(check)})`)
          }
          if (check.h1 < minimum || check.h2 < minimum || !check.hit1 || !check.hit2) {
            failures.push(`${mode} ${label}: back buttons failed hit target check (${JSON.stringify(check)})`)
          }
          if (check.overflow > width) failures.push(`${mode} ${label}: horizontal overflow ${check.overflow}px > ${width}px`)
        }
        await page.locator('.tasks-panel').getByRole('button', { name: 'back to project', exact: true }).click()
        await page.waitForURL(url => !url.searchParams.has('arc'))
        await page.locator('.detail-panel').getByRole('heading', { name: ref.name, exact: true }).waitFor()
        console.log(`${mode}: arc back buttons separated and hittable`)
      } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' })
        await page.close()
      }
    }

    // NM-225: unknown/500 write failure context, long title/name allocation at 1440 & 390, and failed-save scroll+focus.
    {
      const longProject = 'LongUnbrokenProjectName_' + 'p'.repeat(150)
      const longArc = 'LongUnbrokenArcTitle_' + 'a'.repeat(150)
      const longTitle = 'LongUnbrokenTicketTitle_' + 't'.repeat(150)
      const longDoc = 'LongUnbrokenDocTitle_' + 'd'.repeat(150)
      const longRef = { id: 'a'.repeat(32), key: 'UX', name: longProject }
      const longProj = { ...project, ...longRef, doc_count: 1 }
      const longArcObj = { ...arcs[1], title: longArc, project: longRef }
      const longDocObj = {
        id: 'd'.repeat(32), title: longDoc, body: 'doc body', project: longRef,
        created_at: stamp, updated_at: stamp, created_by: person, updated_by: person,
      }
      const longTicket = {
        ...tickets[0], title: longTitle, project: longRef,
        arc: { id: longArcObj.id, title: longArcObj.title, status: longArcObj.status },
      }
      const longResponses = {
        ...responses,
        '/tasks/api/projects': { items: [longProj], total: 1, limit: 50, offset: 0 },
        '/tasks/api/projects/UX': longProj,
        '/tasks/api/projects/UX/arcs': { items: [longArcObj], total: 1, limit: 50, offset: 0 },
        '/tasks/api/projects/UX/docs': { items: [longDocObj], total: 1, limit: 50, offset: 0 },
        '/tasks/api/tickets': { items: [longTicket], next_cursor: null, has_more: false },
        '/tasks/api/tickets/UX-1': longTicket,
      }

      // Clause 1 + Clause 3: write failure context (offline + 500 HTML) and failed-save scroll + focus on Save.
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
      try {
        const mode = `${engine}/1440/nm225`
        page.setDefaultTimeout(5000)
        page.on('dialog', dialog => dialog.accept())
        let writeMode = 'offline'
        await page.route('**/api/**', route => {
          const req = route.request()
          if (req.method() !== 'GET') {
            if (writeMode === 'offline') return route.abort('failed')
            return route.fulfill({ status: 500, contentType: 'text/html', body: '<html><body><h1>500 Internal Server Error</h1></body></html>' })
          }
          const json = longResponses[new URL(req.url()).pathname]
          return json ? route.fulfill({ json }) : route.abort()
        })

        // 1a. Project edit offline preserves tasks-service unreachable hint and project key.
        await page.goto(`${base}/tasks?view=projects&id=UX`)
        await page.getByRole('button', { name: 'edit', exact: true }).click()
        await page.locator('#project-description').fill('offline edit')
        writeMode = 'offline'
        await page.getByRole('button', { name: 'save', exact: true }).click()
        const projectError = page.locator('form.form .form-error')
        await projectError.filter({ hasText: /./ }).waitFor()
        const projOfflineText = await projectError.innerText()
        if (!/UX/.test(projOfflineText) || !/cannot reach the tasks service/i.test(projOfflineText) || /request failed/i.test(projOfflineText)) {
          failures.push(`${mode}: project offline error lost service/entity context: ${JSON.stringify(projOfflineText)}`)
        }

        // 1b. Project edit 500 HTML preserves tasks-service context without generic "request failed" or raw HTML.
        writeMode = 'html500'
        await page.getByRole('button', { name: 'save', exact: true }).click()
        await projectError.filter({ hasText: /500/ }).waitFor()
        const proj500Text = await projectError.innerText()
        if (!/UX/.test(proj500Text) || !/tasks service/i.test(proj500Text) || /request failed/i.test(proj500Text) || /</.test(proj500Text)) {
          failures.push(`${mode}: project 500 error lost service/entity context or leaked raw text: ${JSON.stringify(proj500Text)}`)
        }

        // 1c. Ticket inline status change toast names the ticket and service on offline drop.
        await page.goto(`${base}/tasks?id=UX-1`)
        writeMode = 'offline'
        await page.getByRole('combobox', { name: /status/ }).click()
        await page.getByRole('option', { name: 'done' }).click()
        const toast = page.locator('[data-sonner-toaster] [data-title]').first()
        await toast.waitFor()
        const toastText = await toast.innerText()
        if (!/UX-1/.test(toastText) || !/cannot reach the tasks service/i.test(toastText)) {
          failures.push(`${mode}: status toast lost ticket key or service context: ${JSON.stringify(toastText)}`)
        }

        // 1d + 3a. Ticket edit save 500 HTML: error preserves UX-1 + tasks service, focus stays on Save, and both error and Save scroll into view.
        await page.getByRole('button', { name: 'edit', exact: true }).click()
        await page.locator('#ticket-title').waitFor()
        writeMode = 'html500'
        await page.evaluate(() => {
          const panel = document.querySelector('.detail-panel')
          const btn = document.querySelector('form.form button[type="submit"]')
          const pr = panel.getBoundingClientRect(), br = btn.getBoundingClientRect()
          panel.scrollTop += br.bottom - pr.bottom + 2
        })
        const saveBtn = page.getByRole('button', { name: 'save', exact: true })
        await saveBtn.focus()
        await saveBtn.press('Enter')
        const ticketError = page.locator('form.form .form-error')
        await ticketError.filter({ hasText: /./ }).waitFor()
        const ticket500Text = await ticketError.innerText()
        if (!/UX-1/.test(ticket500Text) || !/tasks service/i.test(ticket500Text) || /request failed/i.test(ticket500Text) || /</.test(ticket500Text)) {
          failures.push(`${mode}: ticket edit 500 error lost service/entity context: ${JSON.stringify(ticket500Text)}`)
        }
        const editCheck = await page.evaluate(() => {
          const panel = document.querySelector('.detail-panel')
          const btn = document.querySelector('form.form button[type="submit"]')
          const err = document.querySelector('form.form .form-error')
          const pr = panel.getBoundingClientRect(), br = btn.getBoundingClientRect(), er = err.getBoundingClientRect()
          return {
            activeIsSave: document.activeElement === btn,
            saveInView: br.top >= pr.top && br.bottom <= pr.bottom + 1,
            errInView: er.top >= pr.top && er.bottom <= pr.bottom + 1,
            panelBottom: Math.round(pr.bottom), saveBottom: Math.round(br.bottom), errTop: Math.round(er.top),
          }
        })
        if (!editCheck.activeIsSave) failures.push(`${mode}: failed ticket save moved focus away from Save`)
        if (!editCheck.saveInView || !editCheck.errInView) {
          failures.push(`${mode}: failed ticket save did not scroll Save and error into view together (${JSON.stringify(editCheck)})`)
        }

        // 3b. Ticket create form failure also keeps focus on submit and scrolls submit + error into view.
        await page.goto(`${base}/tasks?id=new`)
        await page.locator('#ticket-title').fill('new ticket draft')
        await page.evaluate(() => {
          const panel = document.querySelector('.detail-panel')
          const btn = document.querySelector('form.form button[type="submit"]')
          const pr = panel.getBoundingClientRect(), br = btn.getBoundingClientRect()
          panel.scrollTop += br.bottom - pr.bottom + 2
        })
        const createBtn = page.getByRole('button', { name: 'create ticket', exact: true })
        await createBtn.focus()
        await createBtn.press('Enter')
        await ticketError.filter({ hasText: /./ }).waitFor()
        const createText = await ticketError.innerText()
        if (!/UX/.test(createText) || !/tasks service/i.test(createText) || /request failed/i.test(createText)) {
          failures.push(`${mode}: ticket create 500 error lost service/project context: ${JSON.stringify(createText)}`)
        }
        const createCheck = await page.evaluate(() => {
          const panel = document.querySelector('.detail-panel')
          const btn = document.querySelector('form.form button[type="submit"]')
          const err = document.querySelector('form.form .form-error')
          const pr = panel.getBoundingClientRect(), br = btn.getBoundingClientRect(), er = err.getBoundingClientRect()
          return {
            activeIsSubmit: document.activeElement === btn,
            submitInView: br.top >= pr.top && br.bottom <= pr.bottom + 1,
            errInView: er.top >= pr.top && er.bottom <= pr.bottom + 1,
          }
        })
        if (!createCheck.activeIsSubmit || !createCheck.submitInView || !createCheck.errInView) {
          failures.push(`${mode}: failed ticket create did not keep focus and scroll submit+error into view (${JSON.stringify(createCheck)})`)
        }
      } finally {
        await page.unrouteAll({ behavior: 'ignoreErrors' })
        await page.close()
      }

      // Clause 2: long titles/names allocate safely at 1440 and 390 without horizontal overflow or off-screen actions.
      for (const width of [1440, 390]) {
        const phone = width === 390
        const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 }, isMobile: phone, hasTouch: phone, serviceWorkers: 'block' })
        try {
          const mode = `${engine}/${width}/nm225-long`
          page.setDefaultTimeout(5000)
          await page.route('**/api/**', route => {
            if (route.request().method() !== 'GET') return route.abort()
            const json = longResponses[new URL(route.request().url()).pathname]
            return json ? route.fulfill({ json }) : route.abort()
          })
          for (const [viewName, url] of [
            ['ticket-view', '/tasks?id=UX-1'],
            ['ticket-create', '/tasks?id=new'],
            ['project-view', '/tasks?view=projects&id=UX'],
            ['doc-view', `/tasks?view=docs&project=UX&id=${longDocObj.id}`],
          ]) {
            await page.goto(base + url)
            await page.locator('.detail-panel').waitFor()
            await page.locator('.detail-panel h2').first().waitFor()
            const layout = await page.evaluate(vw => {
              const panel = document.querySelector('.detail-panel')
              const list = document.querySelector('.list-column')
              const actions = [...document.querySelectorAll('.detail-panel .actions button, .detail-panel .actions a, .detail-panel form button[type="submit"]')]
                .map(el => ({ text: el.textContent?.trim(), right: Math.round(el.getBoundingClientRect().right), left: Math.round(el.getBoundingClientRect().left) }))
              return {
                docOverflow: document.documentElement.scrollWidth > vw,
                panelOverflow: panel ? panel.scrollWidth > panel.clientWidth + 1 : false,
                panelScrollW: panel?.scrollWidth, panelClientW: panel?.clientWidth,
                listOverflow: list ? list.scrollWidth > list.clientWidth + 1 : false,
                offscreen: actions.filter(a => a.right > vw + 1 || a.left < -1),
              }
            }, width)
            if (layout.docOverflow || layout.panelOverflow || layout.listOverflow || layout.offscreen.length) {
              failures.push(`${mode} ${viewName}: overflow or offscreen actions (${JSON.stringify(layout)})`)
            }
          }
          if (phone) {
            await page.getByRole('button', { name: 'edit', exact: true }).click()
            await page.locator('#doc-title').waitFor()
            const saveBtn = page.getByRole('button', { name: 'save', exact: true })
            await saveBtn.focus()
            await saveBtn.press('Enter')
            const docError = page.locator('form.form .form-error')
            await docError.filter({ hasText: /cannot reach the tasks service/i }).waitFor()
            const failedSave = await page.evaluate(vw => {
              const panel = document.querySelector('.detail-panel')
              const btn = document.querySelector('form.form button[type="submit"]')
              const err = document.querySelector('form.form .form-error')
              const pr = panel.getBoundingClientRect(), br = btn.getBoundingClientRect(), er = err.getBoundingClientRect()
              const lineHeight = parseFloat(getComputedStyle(err).lineHeight) || 16
              return {
                docOverflow: document.documentElement.scrollWidth > vw,
                panelOverflow: panel.scrollWidth > panel.clientWidth + 1,
                panelScrollW: panel.scrollWidth, panelClientW: panel.clientWidth,
                errWraps: er.width <= pr.width + 1 && err.scrollWidth <= err.clientWidth + 1 && er.height > lineHeight * 1.5,
                activeIsSave: document.activeElement === btn,
                saveVisible: br.left >= pr.left - 1 && br.right <= pr.right + 1 && br.top >= pr.top - 1 && br.bottom <= pr.bottom + 1,
              }
            }, width)
            if (failedSave.docOverflow || failedSave.panelOverflow || !failedSave.errWraps || !failedSave.activeIsSave || !failedSave.saveVisible) {
              failures.push(`${mode} doc-edit-failed-save: overflow, unwrapped error, or displaced/unfocused submit (${JSON.stringify(failedSave)})`)
            }
          }
        } finally {
          await page.unrouteAll({ behavior: 'ignoreErrors' })
          await page.close()
        }
      }
      console.log(`${engine}: NM-225 write-failure, long-title, and failed-save scroll checks ran`)
    }
  } finally {
    await browser.close()
  }
}
assert.ok(!failures.length, failures.join('\n'))
console.log('Chromium and WebKit: task hit heights, hit testing, dense desktop rows, no overflow, and panel dismissal, focus, and draft checks passed')
