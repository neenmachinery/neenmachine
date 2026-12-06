// Run against Vite: node check/tasks-targets.mjs http://127.0.0.1:<port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
const stamp = '2026-01-01T00:00:00Z'
const ref = { id: 'a'.repeat(32), key: 'UX', name: 'a long project identity that still has to fit beside the open count' }
const person = { name: 'fixture', login: null }
const project = {
  ...ref, description: '', archived: false, version: 1, ticket_count: 120, open_ticket_count: 50000, doc_count: 0, arc_count: 0,
  created_at: stamp, updated_at: stamp, created_by: person, updated_by: person,
}
const tickets = [1, 2].map(number => ({
  id: String(number).repeat(32), key: `UX-${number}`, number, title: `ticket ${number}`, status: 'todo', priority: 'urgent',
  labels: [], comment_count: 0, version: 1, created_at: stamp, updated_at: stamp,
  project: ref, arc: null,
}))
const responses = {
  '/api/services': { services: [] },
  '/tasks/api/projects': { items: [project], total: 1, limit: 50, offset: 0 },
  '/tasks/api/projects/UX/docs': { items: [], total: 0, limit: 50, offset: 0 },
  '/tasks/api/projects/UX/arcs': { items: [], total: 0, limit: 50, offset: 0 },
  '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
  '/tasks/api/tickets': { items: tickets, next_cursor: null, has_more: false },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
}
const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [width, hasTouch] of [[1440, false], [1440, true], [390, false], [390, true], [320, false], [320, true]]) {
      const page = await browser.newPage({ viewport: { width, height: 900 }, hasTouch, serviceWorkers: 'block' })
      const errors = []
      page.on('pageerror', error => errors.push(error.message))
      page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
      await page.route('**/api/**', route => {
        const request = route.request()
        const json = responses[new URL(request.url()).pathname]
        if (request.method() === 'GET' && json) return route.fulfill({ json })
        errors.push(`unexpected API request: ${request.method()} ${request.url()}`)
        return route.abort()
      })
      await page.goto(`${base}/tasks`)
      const row = page.getByRole('link', { name: /UX-1 ticket 1/ })
      await row.waitFor({ timeout: 5000 })
      const minimum = hasTouch || width <= 700 ? 44 : 40
      const mode = `${engine}/${width}/${hasTouch ? 'coarse' : 'fine'}`
      assert.ok(await page.evaluate(pointer => matchMedia(`(pointer: ${pointer})`).matches, hasTouch ? 'coarse' : 'fine'), `${mode}: expected primary pointer`)
      const targets = [
        ...await page.getByRole('navigation', { name: 'views' }).getByRole('link').all(),
        page.getByRole('button', { name: 'view: active', exact: true }),
        page.getByRole('combobox', { name: 'project all active projects', exact: true }),
        ...['any status', 'any priority'].map(name => page.getByRole('button', { name, exact: true })),
        ...['label', 'search tickets'].map(name => page.getByRole('searchbox', { name, exact: true })),
      ]
      if (minimum === 44) targets.push(row, page.getByRole('link', { name: /UX-2 ticket 2/ }))
      else assert.equal(await row.evaluate(node => node.closest('li').getBoundingClientRect().height), 36, `${mode}: dense ticket row`)
      for (const target of targets) {
        const { name, height, hit } = await target.evaluate(node => {
          const { left, width, top, bottom, height } = node.getBoundingClientRect()
          return {
            name: node.getAttribute('aria-label') || node.textContent.trim(), height,
            hit: [top + 1, bottom - 1].every(y => node.contains(document.elementFromPoint(left + width / 2, y))),
          }
        }, undefined, { timeout: 5000 })
        if (height < minimum) failures.push(`${mode}: ${name} hit height ${height}px; expected at least ${minimum}px`)
        else if (!hit) failures.push(`${mode}: ${name} is not hittable at both edges`)
      }
      assert.equal(await page.evaluate(() => Math.max(document.body.scrollWidth, document.documentElement.scrollWidth)), width, `${mode}: no horizontal overflow`)
      if (width === 320) {
        await page.getByRole('link', { name: 'projects', exact: true }).click()
        await page.getByRole('link', { name: `${ref.key} ${ref.name}`, exact: true }).waitFor({ timeout: 5000 })
        await page.getByText('50000 open', { exact: true }).waitFor({ timeout: 5000 })
        const { scrollWidth, clientWidth } = await page.locator('.tasks .list-column').evaluate(list => ({
          scrollWidth: list.scrollWidth, clientWidth: list.clientWidth,
        }))
        if (scrollWidth > clientWidth) failures.push(`${mode}: projects list scrollWidth ${scrollWidth}px exceeds clientWidth ${clientWidth}px`)
      }
      const createMinimum = hasTouch ? 44 : 40
      for (const [view, name] of [['active', 'new ticket'], ['history', 'new ticket'], ['tickets', 'new ticket'], ['projects', 'new project'], ['docs&project=UX', 'new doc']]) {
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
        if (height < createMinimum) failures.push(`${label} hit height ${height}px; expected at least ${createMinimum}px`)
        if (!hit || overlap || scrollWidth > width) failures.push(`${label}: expected edge hits, no overlap, and no horizontal overflow`)

        const opener = await create.elementHandle({ timeout: 5000 })
        const heading = page.getByRole('heading', { name: view.startsWith('docs') ? `${name} in UX` : name, exact: true })
        const listUrl = page.url()
        for (const action of ['Escape', 'Back']) {
          await create.press('Enter')
          await page.waitForURL(`${listUrl}&id=new`, { timeout: 5000 })
          await heading.waitFor({ timeout: 5000 })
          // Text inputs keep Escape; use the preview's own keyboard surface.
          if (action === 'Escape') await page.getByRole('button', { name: 'close preview', exact: true }).press('Escape')
          else await page.goBack({ timeout: 5000 })
          await page.waitForURL(listUrl, { timeout: 5000 })
          await heading.waitFor({ state: 'hidden', timeout: 5000 })
          const focus = await opener.evaluate(async node => {
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
            if (document.activeElement !== node) return document.activeElement?.tagName ?? 'none'
            const style = getComputedStyle(node)
            return node.matches(':focus-visible') && style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0
              ? 'visible opener' : 'opener without visible focus'
          })
          console.log(`${label} / Enter → ${action}: ${focus}`)
          if (focus !== 'visible opener') failures.push(`${label} / Enter → ${action}: expected visible focus on exact opener; got ${focus}`)
        }
        await opener.dispose()
      }
      assert.deepEqual(errors, [], `${mode}: no page, console, or fixture errors`)
      await page.close()
    }
  } finally {
    await browser.close()
  }
}
assert.ok(!failures.length, failures.join('\n'))
console.log('Chromium and WebKit: task hit heights, hit testing, dense desktop rows, no overflow, and visible create-opener focus passed')
