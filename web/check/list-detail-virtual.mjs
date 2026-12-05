// From web, after `bun run build`: node check/list-detail-virtual.mjs
// 1. The virtual ListDetail at 50,000 grouped rows of two heights, in Chromium and WebKit: deep links land exactly on their
//    row, keys move focus across the window edge, back restores the scroll, changes above the view keep
//    the rows on screen still, a deleted focused row hands focus on, the DOM stays bounded.
// 2. A smoke of every ListDetail page on the built app with fixture APIs: select, keys, Escape, the phone sheet, and
//    tasks `show more` focusing the first new row on a middle page and on the last.
import assert from 'node:assert/strict'
import { existsSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { createServer, preview } from 'vite'

const total = 50_000
const web = fileURLToPath(new URL('..', import.meta.url))
assert.ok(existsSync(`${web}dist/index.html`), 'run bun run build first')
const server = await createServer({ root: web, logLevel: 'error', server: { host: '127.0.0.1', port: 0, watch: null } })
await server.listen()
const harness = new URL('/check/list-detail-harness.html', server.resolvedUrls.local[0]).href
const day = (id) => `day ${Math.floor((Number(id) - 1) / 97)}`
let largest = 0

// What the list shows: the row under the column's middle, the first row fully below the sticky label, the label,
// the last fully visible row, the rendered row count, focus and the selected id.
const facts = (page) => page.evaluate(() => {
  const column = document.querySelector('.list-column')
  if (!column) return { rendered: 0 }
  const box = column.getBoundingClientRect()
  const label = column.querySelector(':scope > .group-label')
  const line = label ? label.getBoundingClientRect().bottom : box.top
  const rendered = [...column.querySelectorAll('.rows [data-id]')]
  const inside = rendered.filter((node) => node.getBoundingClientRect().top >= line - 1 && node.getBoundingClientRect().bottom <= box.bottom + 1)
  const middle = document.elementFromPoint(box.left + box.width / 2, (line + box.bottom) / 2)?.closest('.row')?.querySelector('[data-id]')
  return {
    middle: middle?.dataset.id, first: inside[0]?.dataset.id, last: inside.at(-1)?.dataset.id, label: label?.textContent,
    rendered: rendered.length, top: column.scrollTop, tab: column.tabIndex, focused: document.activeElement?.dataset?.id ?? document.activeElement?.className,
    selected: new URL(location.href).searchParams.get('id'),
  }
})

// Wait for `check`, then for it to hold for 300 ms (Virtuoso settles its measurements after the first paint).
async function settle(page, what, check) {
  let last
  for (let started = Date.now(); Date.now() - started < 5000;) {
    last = await facts(page)
    largest = Math.max(largest, last.rendered)
    if (check(last)) {
      await page.waitForTimeout(300)
      last = await facts(page)
      if (check(last)) return last
    }
    await page.waitForTimeout(50)
  }
  throw new Error(`${what}: ${JSON.stringify(last)}`)
}

async function run(engine) {
  const browser = await engine.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } })
    const errors = []
    page.on('pageerror', (error) => errors.push(error.message))
    const open = (query) => page.goto(`${harness}${query}`)
    const say = (text) => console.log(`${engine.name()}: ${text}`)

    for (const [id, check] of [
      ['1', (f) => f.first === '1' && f.label === day(1)],
      [String(total / 2), (f) => f.middle === String(total / 2)],
      ['25001', (f) => f.middle === '25001'],
      [String(total), (f) => f.last === String(total)],
    ]) {
      await open(`?id=${id}`)
      const f = await settle(page, `deep link ${id}`, (f) => check(f) && f.selected === id && f.label === day(f.first))
      say(`deep link ${id} lands on it (middle ${f.middle}, first ${f.first}, last ${f.last}, ${f.rendered} rows in the DOM)`)
    }

    // Keys move focus row by row across the window's bottom and top edges and over a group heading (25027 starts day 258).
    await open('?id=25001')
    await settle(page, 'deep link before keys', (f) => f.middle === '25001')
    await page.focus('a[data-id="25001"]')
    for (let n = 0; n < 30; n++) await page.keyboard.press('ArrowDown')
    let f = await settle(page, 'down 30', (f) => f.selected === '25031' && f.focused === '25031' && Number(f.last) >= 25031)
    for (let n = 0; n < 60; n++) await page.keyboard.press('ArrowUp')
    f = await settle(page, 'up 60', (f) => f.selected === '24971' && f.focused === '24971' && Number(f.first) <= 24971 && f.label === day(f.first))
    say(`keys: down 30 and up 60 keep focus on the selected row (${f.focused}), label ${f.label}`)
    // Scrolled away, the focused row leaves the DOM: focus goes to the column, which is then the tab stop, and j comes back.
    await page.evaluate(() => { document.querySelector('.list-column').scrollTop = 0 })
    f = await settle(page, 'scroll away', (f) => f.first === '1' && f.focused === 'list-column' && f.tab === 0)
    await page.keyboard.press('j')
    f = await settle(page, 'j from the column', (f) => f.selected === '24972' && f.focused === '24972' && Number(f.first) <= 24972 && Number(f.last) >= 24972)
    say(`keys: a focused row scrolled out hands focus to the column (tab stop), j selects and focuses ${f.focused}`)

    // Back to an entry in the same list restores the scroll it had when it was left, and focuses its row.
    await page.click('a[data-id="24975"]')
    const kept = await settle(page, 'click 24975', (f) => f.selected === '24975' && f.focused === '24975')
    await page.click('a[data-id="24976"]')
    await settle(page, 'click 24976', (f) => f.selected === '24976')
    await page.evaluate(() => { document.querySelector('.list-column').scrollTop += 3000 })
    await settle(page, 'scroll 3000', (f) => f.top > kept.top + 2000 && Number(f.first) > 24976)
    await page.goBack()
    f = await settle(page, 'back', (f) => f.selected === '24975' && Math.abs(f.top - kept.top) <= 1 && f.middle === kept.middle && f.focused === '24975')
    say(`back: scrollTop ${f.top} (was ${kept.top}), middle row ${f.middle}`)
    // Back to a list that mounted again (Enter opened the row's page) restores the same rows.
    await page.keyboard.press('Enter')
    await page.waitForSelector('text=away from row 24975')
    await page.goBack()
    f = await settle(page, 'back after leaving', (f) => f.selected === '24975' && f.first === kept.first && f.middle === kept.middle && f.focused === '24975')
    say(`back after the list unmounted: first ${f.first}, middle ${f.middle} (was ${kept.first}, ${kept.middle})`)

    // Rows put in front keep the rows on screen still; at the top they show.
    const before = await page.evaluate(() => document.querySelector('a[data-id="24975"]').getBoundingClientRect().top)
    await page.evaluate(() => window.prepend(3))
    await page.waitForTimeout(300)
    const after = await page.evaluate(() => document.querySelector('a[data-id="24975"]')?.getBoundingClientRect().top)
    assert.ok(after !== undefined && Math.abs(after - before) <= 1, `prepend moved the rows on screen: ${before} -> ${after}`)
    await page.evaluate(() => { document.querySelector('.list-column').scrollTop = 0 })
    await settle(page, 'top', (f) => f.top === 0)
    await page.evaluate(() => window.prepend(2))
    f = await settle(page, 'prepend at top', (f) => f.first === '-4' && f.label === day(-4))
    say(`prepend: rows on screen stay still (${before} -> ${after}); at the top the new row -4 shows`)

    // A focused row whose item goes away hands focus to the item now at its place.
    await open('?id=25001')
    await settle(page, 'deep link before edits', (f) => f.middle === '25001')
    await page.focus('a[data-id="25003"]')
    await page.evaluate(() => window.edit((items) => items.filter(({ id }) => id !== '25003')))
    f = await settle(page, 'focused row deleted', (f) => f.focused === '25004')
    say(`delete: the focused row 25003 goes away, focus moves to ${f.focused}`)
    // Changes above the view, but below the first loaded row, keep the first row on screen in its place.
    const still = async (what, change) => {
      const { first } = await facts(page)
      const top = () => page.evaluate((id) => document.querySelector(`a[data-id="${id}"]`)?.getBoundingClientRect().top, first)
      const was = await top()
      await page.evaluate(change)
      await page.waitForTimeout(300)
      const now = await top()
      assert.ok(now !== undefined && Math.abs(now - was) <= 1, `${what} moved row ${first}: ${was} -> ${now}`)
      say(`${what}: row ${first} stays in place (${was} -> ${now})`)
    }
    await still('insert above the view', () => window.edit((items) => {
      const at = items.findIndex(({ id }) => id === '100') + 1
      return [...items.slice(0, at), { id: '100.5' }, ...items.slice(at)]
    }))
    await still('first row to a later group', () => window.edit(([head, ...rest]) => {
      const at = rest.findIndex(({ id }) => id === '30000') + 1
      return [...rest.slice(0, at), { ...head, group: 'day 309' }, ...rest.slice(at)]
    }))
    assert.deepEqual(errors, [])

    // The row in view (`N updates` focuses it) is the first row fully below the label: focusing it after a change
    // above the view does not scroll. Here the row before it sits 8 px under the label.
    await open('?id=25001')
    await settle(page, 'deep link before row in view', (f) => f.middle === '25001')
    await page.evaluate(() => {
      const column = document.querySelector('.list-column')
      const line = column.querySelector(':scope > .group-label').getBoundingClientRect().bottom
      const row = [...column.querySelectorAll('.rows .row')].find((node) => node.getBoundingClientRect().top >= line)
      column.scrollTop += row.getBoundingClientRect().top - line + 8
    })
    await page.waitForTimeout(300)
    await page.evaluate(() => window.edit((items) => [...items.slice(0, 100), { id: '100.5' }, ...items.slice(100)]))
    await page.waitForTimeout(300)
    const view = await page.evaluate(() => {
      const id = window.list.rowInView()
      const was = document.querySelector(`a[data-id="${id}"]`).getBoundingClientRect().top
      window.list.focusRow(id)
      return { id, was }
    })
    await page.waitForTimeout(300)
    const moved = await page.evaluate(({ id, was }) => document.querySelector(`a[data-id="${id}"]`).getBoundingClientRect().top - was, view)
    assert.ok(Math.abs(moved) <= 1, `focusing the row in view (${view.id}) after a change above moved it ${moved} px`)
    say(`row in view: ${view.id} keeps its place when focused after a change above (${moved} px)`)

    // The sticky label at group boundaries, as CSS sticky: the next heading pushes it up, its text changes only when that
    // heading reaches its top, and it paints over the heading lines. Steps of 4 px from 40 px before to 40 px after.
    for (const first of [98, 195, 292, 24930]) {
      await open(`?id=${first}`)
      await settle(page, `deep link ${first}`, (f) => f.selected === String(first))
      const heading = `day ${(first - 1) / 97}`
      const span = await page.evaluate((heading) => {
        const column = document.querySelector('.list-column')
        const label = column.querySelector(':scope > .group-label')
        const bottom = label.getBoundingClientRect().bottom - new DOMMatrix(getComputedStyle(label).transform).m42
        const h2 = [...column.querySelectorAll('.rows h2.group-label')].find((node) => node.textContent === heading)
        column.scrollTop += h2.getBoundingClientRect().top - bottom - 40
        return 40 + label.offsetHeight + 40
      }, heading)
      for (let step = 0; step <= span; step += 4) {
        const bad = await page.evaluate(async () => {
          await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))
          const column = document.querySelector('.list-column')
          const label = column.querySelector(':scope > .group-label')
          const box = label.getBoundingClientRect(), area = column.getBoundingClientRect()
          const top = box.top - new DOMMatrix(getComputedStyle(label).transform).m42
          const at = (y) => document.elementFromPoint(box.left + box.width / 2, y)?.closest('.group-label')
          const problems = []
          const shown = Math.max(box.top, area.top)
          if (box.bottom - shown > 2 && at((shown + box.bottom) / 2) !== label) problems.push('the label is not topmost at its center')
          for (const h2 of column.querySelectorAll('.rows h2.group-label')) {
            const r = h2.getBoundingClientRect()
            const overlap = Math.min(r.bottom, box.bottom) - Math.max(r.top, box.top, area.top)
            if (h2.textContent === label.textContent && r.top > top + 1) problems.push(`label ${label.textContent} shows while its heading is still below it (${r.top} > ${top})`)
            if (overlap > 1 && h2.textContent !== label.textContent) problems.push(`heading ${h2.textContent} overlaps label ${label.textContent} by ${overlap} px`)
            if (overlap > 1 && at(Math.max(r.top, box.top, area.top) + overlap / 2) !== label) problems.push(`heading ${h2.textContent} paints over the label`)
          }
          return problems.length ? `${problems.join('; ')} (scrollTop ${column.scrollTop})` : null
        })
        assert.equal(bad, null, `label at the day boundary before row ${first}, step ${step}`)
        await page.evaluate(() => { document.querySelector('.list-column').scrollTop += 4 })
      }
      say(`label: one label at the ${heading} boundary through ${span} px in 4 px steps`)
    }
    assert.deepEqual(errors, [])

    // Phone: a deep link opens the sheet with focus; back to the list focuses the row, in view.
    const phone = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: engine !== webkit })
    await phone.goto(`${harness}?id=25001`)
    await phone.waitForFunction(() => document.activeElement?.classList.contains('detail-panel'))
    await phone.getByRole('button', { name: 'back to list' }).click()
    f = await settle(phone, 'phone back', (f) => f.selected === null && f.focused === '25001' && Number(f.first) <= 25001 && Number(f.last) >= 25001)
    say(`phone: sheet takes focus, back to list focuses row ${f.focused}`)
  } finally {
    await browser.close()
  }
}

// ---- 2. every page that uses ListDetail, on the built app ----
const now = '2026-12-03T12:00:00Z'
const hex = (n) => n.toString(16).padStart(32, '0')
const file = (n) => ({ id: `file-${n}`, name: `smoke file ${n}.bin`, mime: 'application/octet-stream', kind: 'other', size: 12, sha256: 'a'.repeat(64),
  created_at: now, folder_id: null, raw_url: `/artifacts/api/files/file-${n}/raw`, download_url: `/artifacts/api/files/file-${n}/raw?download=1` })
const event = (n) => ({ id: n, source: 'neenmachine', kind: 'service_up', title: `smoke event ${n}`, url: null, scope: null, actor: null, occurred_at: now })
const message = (n, from, to) => ({ id: hex(n), from, to, title: `smoke message ${n}`, body: '', kind: 'info', in_reply_to: null,
  from_session_id: hex(1), to_session_id: hex(2), delivery_state: 'pending import', acknowledged_at: null, created_at: now, expires_at: '2099-01-01T00:00:00Z' })
const project = { id: '1'.repeat(32), key: 'UX', name: 'smoke', description: '', archived: false, version: 1, ticket_count: 70, open_ticket_count: 70,
  doc_count: 0, arc_count: 0, created_at: now, updated_at: now, created_by: { name: 'smoke', login: null }, updated_by: { name: 'smoke', login: null } }
const ticket = (n) => ({ id: hex(n), key: `UX-${n}`, number: n, title: `smoke ticket ${n}`, status: 'todo', priority: 'none', labels: [], comment_count: 0,
  version: 1, created_at: now, updated_at: now, project: { id: project.id, key: 'UX', name: 'smoke' }, arc: null })
const tickets = (from, count) => Array.from({ length: count }, (_, i) => ticket(from + i))
const api = {
  '/api/services': () => ({ checked_at: now, error: null, revision: 'smoke', storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true },
    services: ['alpha', 'beta', 'gamma'].map((name) => ({ name, route: `/${name}`, health: { state: 'up', latency_ms: 2, detail: null }, schedule: [] })) }),
  '/activity/api/sources': () => ({ sources: ['github', 'linear', 'neenmachine'].map((name) => ({ name, status: 'never', last_polled_at: null, last_success_at: null, error: null })),
    kinds: { github: ['pr_opened'], linear: ['issue_created'], neenmachine: ['service_up'] } }),
  '/activity/api/events': () => ({ next: null, events: [3, 2, 1].map(event) }),
  '/artifacts/api/files': () => ({ folders: [], path: [], items: [1, 2, 3].map(file), total: 3 }),
  '/artifacts/api/limits': () => ({ max_bytes: 2_000_000 }),
  '/artifacts/api/trash': () => ({ total: 3, items: [1, 2, 3].map((n) => ({ id: `entry-${n}`, root_type: 'file', root_id: `file-${n}`, name: `trashed ${n}.bin`,
    deleted_at: now, path: [], folders: 0, files: 1, size: 12 })) }),
  '/artifacts/api/pages': () => [1, 2, 3].map((n) => ({ id: `page-${n}`, title: `smoke page ${n}`, url: `https://pages.invalid/${n}/`, updated_at: now, size: 128, file_count: 1 })),
  '/relay/api/admin/messages': () => ({ next_cursor: null, items: [message(3, 'desk/one/a', 'laptop/two/b'), message(4, 'desk/three/c', 'laptop/four/d'), message(5, 'desk/five/e', 'laptop/six/f')] }),
  '/relay/api/admin/joins': () => ({ items: [], next_cursor: null }),
  '/relay/api/admin/machines': () => ({ items: [], next_cursor: null }),
  '/relay/api/admin/enrollment-tokens': () => ({ items: [], next_cursor: null }),
  '/tasks/api/projects': () => ({ items: [project], total: 1, limit: 50, offset: 0 }),
  '/tasks/api/projects/UX/arcs': () => ({ items: [], total: 0, limit: 50, offset: 0 }),
  '/tasks/api/changes': () => ({ items: [], next_cursor: 1, has_more: false, reset_required: false }),
  '/tasks/api/tickets': (url) => ({
    two: { items: tickets(51, 10), next_cursor: 'three', has_more: true },
    three: { items: tickets(61, 10), next_cursor: null, has_more: false },
  })[url.searchParams.get('cursor')] ?? { items: tickets(1, 50), next_cursor: 'two', has_more: true },
}
const files = (n) => ({ [`/artifacts/api/files/file-${n}`]: () => file(n) })
Object.assign(api, files(1), files(2), files(3))
for (const n of [1, 2, 3]) api[`/activity/api/events/${n}/detail`] = () => ({ event: event(n), detail: null, error: null })

const pages = [
  { path: '/', first: 'alpha', second: 'beta' },
  { path: '/activity', first: '3', second: '2' },
  { path: '/artifacts', first: 'file-1', second: 'file-2' },
  { path: '/artifacts?view=trash', first: 'entry-1', second: 'entry-2' },
  { path: '/pages', first: 'page-1', second: 'page-2' },
  { path: '/relay', first: null, second: null },
  { path: '/tasks?view=tickets&project=UX', first: 'UX-1', second: 'UX-2' },
]

async function callers(engine, origin) {
  const browser = await engine.launch()
  const unknown = new Set()
  try {
    for (const phone of [false, true]) {
      const context = await browser.newContext({ serviceWorkers: 'block', viewport: phone ? { width: 390, height: 844 } : { width: 1000, height: 800 }, hasTouch: phone })
      // 1000 px: below the artifacts Finder columns (1101 px), so every page shows ListDetail; above the phone layout (700 px).
      await context.route('**/*', (route) => {
        const url = new URL(route.request().url())
        if (url.origin !== origin) return route.abort()
        if (!url.pathname.includes('/api/')) return route.continue()
        const answer = api[url.pathname]
        if (!answer) unknown.add(url.pathname)
        return answer ? route.fulfill({ json: answer(url) }) : route.fulfill({ status: 404, json: { detail: 'no fixture' } })
      })
      const page = await context.newPage()
      const errors = []
      page.on('pageerror', (error) => errors.push(error.message))
      for (let { path, first, second } of pages) {
        await page.goto(origin + path)
        const rows = page.locator('.list-column .rows [data-id]')
        await rows.first().waitFor()
        // Relay rows are the conversation pairs; take their ids from the page.
        first ??= await rows.nth(0).getAttribute('data-id')
        second ??= await rows.nth(1).getAttribute('data-id')
        const at = () => page.evaluate(() => ({ id: new URL(location.href).searchParams.get('id'), focused: document.activeElement?.dataset?.id ?? null,
          sheet: document.activeElement?.classList.contains('detail-panel') ?? false }))
        const wait = (what, check) => page.waitForFunction(() => true).then(async () => {
          for (let tries = 0; tries < 80; tries++) { if (check(await at())) return; await page.waitForTimeout(50) }
          throw new Error(`${engine.name()} ${phone ? 'phone' : 'desktop'} ${path}: ${what} ${JSON.stringify(await at())}`)
        })
        await page.locator(`.list-column [data-id="${first}"]`).click()
        await wait('click selects', (f) => f.id === first)
        if (phone) {
          await wait('sheet focus', (f) => f.sheet)
          await page.locator('.detail-panel .panel-bar button').first().click()
          await wait('back to the list focuses the row', (f) => f.id === null && f.focused === first)
        } else {
          await page.keyboard.press('ArrowDown')
          await wait('down moves selection and focus', (f) => f.id === second && f.focused === second)
          await page.keyboard.press('Escape')
          await wait('escape closes and keeps focus on the row', (f) => f.id === null && f.focused === second)
        }
        if (path.startsWith('/tasks') && !phone) {
          // By keyboard: a WebKit click does not focus the button, and More moves focus only from the button.
          // A middle page (the button stays), then the last page (the button goes).
          for (const first of ['UX-51', 'UX-61']) {
            await page.getByRole('button', { name: 'show more' }).focus()
            await page.keyboard.press('Enter')
            await wait(`show more focuses the first new row ${first}`, (f) => f.focused === first)
          }
        }
        console.log(`${engine.name()} ${phone ? 'phone' : 'desktop'} ${path}: pass${path.startsWith('/tasks') && !phone ? ' (show more focuses UX-51, then UX-61)' : ''}`)
      }
      assert.deepEqual(errors, [])
      await context.close()
    }
    if (unknown.size) console.log(`${engine.name()}: answered 404 for ${[...unknown].join(', ')}`)
  } finally {
    await browser.close()
  }
}

let built
try {
  for (const engine of [chromium, webkit]) await run(engine)
  assert.ok(largest < 120, `DOM not bounded: ${largest} rows`)
  console.log(`pass: ${total} rows; at most ${largest} rows were in the DOM at once`)
  await server.close()
  built = await preview({ root: web, logLevel: 'error', preview: { host: '127.0.0.1', port: 0 } })
  const origin = new URL(built.resolvedUrls.local[0]).origin
  for (const engine of [chromium, webkit]) await callers(engine, origin)
  console.log(`pass: ListDetail pages on the built app`)
} finally {
  await server.close()
  await built?.close()
}
