// After `bun run build`, run `node check/url-owner.mjs` (ROWS=<regex> and CELLS=<regex> narrow the table). Starts and stops its own
// Vite preview on 127.0.0.1 with mocked APIs and added latency, in Chromium and WebKit, 1440 desktop and 390 touch.
// One table over every URL-kept search box and filter (src/urlParams.ts owns every URL param write):
// - B: Back pressed while a write is pending (+100/+220 ms API latency) lands on the previous entry, a second Back on
//   the one before, and Forward on the control page: no entry is overwritten and none is added.
// - L: a sidebar link clicked while a write is pending lands on the link; Back returns to the page, not overwritten.
// - R: a row clicked 80 or 200 ms after typing (0 or +220 ms latency) keeps both the search and the opened row,
//   in one new entry; Back shows the list as it was. Pages opens its reader, and Back keeps the search.
// - F: opening an artifact folder does not carry the top-level query. On desktop test a pending query (flushed to the
//   left entry and restored on Back); on the phone, where the modal covers the folder until dismissal, clear the
//   disclosed search and then open the folder.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const only = process.env.ROWS ? new RegExp(process.env.ROWS) : null
const cells = process.env.CELLS ? new RegExp(process.env.CELLS) : null
const now = '2026-12-07T12:00:00Z'
const hex = (n) => n.toString(16).padStart(32, '0')
const author = { name: 'url', login: null }
const project = { id: hex(1), key: 'ZETA', name: 'focus', description: '', archived: false, version: 1, ticket_count: 3, open_ticket_count: 3,
  doc_count: 0, arc_count: 1, created_at: now, updated_at: now, created_by: author, updated_by: author }
const arc = { id: hex(2), title: 'release', status: 'active', description: '', version: 1, created_at: now, updated_at: now,
  created_by: author, updated_by: author, project: { id: project.id, key: project.key, name: project.name }, progress: { done: 0, total: 0 } }
const tickets = Array.from({ length: 3 }, (_, index) => ({
  id: hex(16 + index), key: `ZETA-${index + 1}`, number: index + 1, title: `ticket row ${index + 1}`, status: 'todo', priority: 'none',
  labels: [], comment_count: 0, version: 1, created_at: now, updated_at: now, project: { id: project.id, key: project.key, name: project.name }, arc: null,
}))
const events = Array.from({ length: 5 }, (_, i) => ({ id: i + 1, source: i ? 'neenmachine' : 'github', kind: i ? 'artifact_uploaded' : 'pr_opened',
  title: `ticket event ${i + 1}`, url: i ? null : 'https://github.com/example/project/pull/7', occurred_at: now }))
const pr = { type: 'github_pr', context: { type: 'pr', number: 7, url: events[0].url, title: 'ticket event 1' }, state: 'open', author: 'url', head: 'a', base: 'main',
  created_at: now, merged_at: null, closed_at: null, labels: [], checks: null, reviews: null, conversation: null, problems: {}, files: [], files_truncated: false,
  body: 'body' }
const file = (i) => ({ id: `ticket-file-${i}`, name: `ticket file ${i}.txt`, kind: 'text', mime: 'text/plain', size: 7, sha256: '0'.repeat(64),
  created_at: now, folder_id: null, raw_url: `/artifacts/api/files/ticket-file-${i}/raw`, download_url: `/artifacts/api/files/ticket-file-${i}/raw?download=1` })
const files = [1, 2, 3].map(file)
const folder = { id: hex(64), name: 'zz folder', parent_id: null, created_at: now }
const inside = { ...file(9), name: 'inside file.txt', folder_id: folder.id }
const trashed = [1, 2, 3].map((i) => ({ id: hex(32 + i), root_type: 'file', root_id: `gone-${i}`, name: `ticket trashed ${i}.txt`, deleted_at: now,
  path: [], folders: 0, files: 1, size: 3 }))
const page = (i, extra) => ({ id: hex(48 + i), title: `ticket page ${i}`, url: `https://pages.invalid/${i}/`, updated_at: now, version: 1, size: 1, file_count: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null,
  last_opened_at: null, done_at: null, progress: null, series: null, ...extra })
const pages = [page(1, { kind: 'lesson', tags: ['math', 'ops'] }), page(2, { kind: 'report', tags: ['math', 'ops'], done_at: now }), page(3, {})]
const fixtures = {
  '/api/services': { checked_at: now, revision: 'fixture', error: null, storage: null, services: [] },
  '/tasks/api/projects': { items: [project], total: 1, limit: 50, offset: 0 },
  '/tasks/api/projects/ZETA': project,
  '/tasks/api/projects/ZETA/arcs': { items: [arc], total: 1, limit: 50, offset: 0 },
  '/tasks/api/tickets': { items: tickets, next_cursor: null, has_more: false },
  ...Object.fromEntries(tickets.map((ticket) => [`/tasks/api/tickets/${ticket.key}`, ticket])),
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
  '/activity/api/sources': { sources: ['github', 'linear', 'neenmachine', 'slack', 'email', 'calendar'].map((name) => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: ['pr_opened'], linear: [], neenmachine: ['artifact_uploaded'], slack: [], email: [], calendar: [] } },
  '/activity/api/events': { events, next: null },
  ...Object.fromEntries(events.map((event) => [`/activity/api/events/${event.id}/detail`, { event, detail: event.id === 1 ? pr : null, error: null }])),
  '/artifacts/api/files': { path: [], folders: [folder], items: files, total: files.length },
  ...Object.fromEntries(files.map((row) => [`/artifacts/api/files/${row.id}`, row])),
  '/artifacts/api/trash': { items: trashed, total: trashed.length },
  '/artifacts/api/limits': { max_bytes: 1048576 },
  '/artifacts/api/pages': pages,
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  '/board/api/boards': { items: [], total: 0, limit: 50, offset: 0 },
  '/relay/api/admin/machines': { items: [], next_cursor: null },
  '/relay/api/admin/enrollment-tokens': { items: [], next_cursor: null },
  '/relay/api/admin/joins': { items: [], next_cursor: null },
  '/relay/api/admin/messages': { items: [], next_cursor: null },
}
const empty = { items: [], next_cursor: null, has_more: false, total: 0, limit: 50, offset: 0 }

// Each control page: the sidebar link that opens it and the steps after it (a Trash view).
const places = {
  tasks: { nav: 'tasks', path: '/tasks', ready: (p) => p.getByText('ticket row 2').first() },
  'tasks trash': { nav: 'tasks', path: '/tasks?view=trash', step: async (p) => {
    await p.locator('[data-task-view-trigger]').first().click()
    await p.getByRole('menuitem', { name: 'trash', exact: true }).click()
  }, ready: (p) => p.getByRole('searchbox', { name: 'search Trash' }) },
  activity: { nav: 'activity', path: '/activity', ready: (p) => p.getByText('ticket event 2').first() },
  artifacts: { nav: 'artifacts', path: '/artifacts', ready: (p) => p.getByText('ticket file 2.txt').first() },
  'artifacts trash': { nav: 'artifacts', path: '/artifacts?view=trash', step: (p) => p.getByRole('link', { name: 'trash', exact: true }).click(),
    ready: (p) => p.getByText('ticket trashed 2.txt').first() },
  pages: { nav: 'pages', path: '/pages', ready: (p) => p.getByText('ticket page 2').first() },
  relay: { nav: 'relay', path: '/relay', ready: (p) => p.getByRole('button', { name: 'joins', exact: true }) },
}
const boxes = {
  tasks: (p) => p.getByRole('searchbox', { name: 'search tickets' }),
  'tasks trash': (p) => p.getByRole('searchbox', { name: 'search Trash' }),
  activity: (p) => p.getByRole('searchbox', { name: 'search titles' }),
  artifacts: (p) => p.getByRole('dialog', { name: 'filter artifacts' }).getByRole('searchbox'),
  'artifacts trash': (p) => p.locator('main input[type="search"]').first(),
  pages: (p) => p.getByRole('searchbox', { name: 'search pages' }),
}

const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
const results = []
const failures = []

try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) {
        const touch = width < 700
        const cell = `${engine.name()} ${width}${touch ? ' touch' : ''}`
        if (cells && !cells.test(cell)) continue
        const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
        context.setDefaultTimeout(5000)
        let delay = 0
        await context.route('**/api/**', async (route) => {
          const { pathname } = new URL(route.request().url())
          if (route.request().method() !== 'GET') return route.abort()
          if (delay) await new Promise((resolve) => setTimeout(resolve, delay))
          // The folder lists its own file; a search in it finds nothing.
          const query = new URL(route.request().url()).searchParams
          if (pathname === '/artifacts/api/files' && query.get('folder') === folder.id) {
            const items = query.get('q') ? [] : [inside]
            return route.fulfill({ json: { path: [{ id: folder.id, name: folder.name }], folders: [], items, total: items.length } })
          }
          return route.fulfill({ json: fixtures[pathname] ?? empty })
        })
        // A fresh tab per row: history.length is capped at 50, and the rows count entries with it.
        let p = await context.newPage()
        const wait = (ms) => p.waitForTimeout(ms)
        const here = () => { const url = new URL(p.url()); return url.pathname + url.search }
        const length = () => p.evaluate(() => history.length)
        const back = () => p.evaluate(() => history.back())
        const forward = () => p.evaluate(() => history.forward())
        const nav = async (name, keyboard = false) => {
          if (!touch) return p.locator('#site-nav').getByRole('link', { name, exact: true }).click()
          const menu = p.getByRole('button', { name: 'open menu' })
          if (keyboard) await menu.press('Enter')
          else await menu.click()
          const link = p.getByRole('dialog').getByRole('link', { name, exact: true })
          if (keyboard) await link.press('Enter')
          else await link.click()
        }
        // Builds history in the app: home, then board, then the control page. Returns the entries' URLs.
        const open = async (place) => {
          delay = 0
          await p.close()
          p = await context.newPage()
          const { nav: link, path, step, ready } = places[place]
          await p.goto(base + '/')
          await p.locator('.content main h1').first().waitFor()
          await nav('board')
          await p.waitForURL((url) => url.pathname === '/board')
          await p.locator('.content main h1', { hasText: 'board' }).waitFor()
          const entries = ['/', '/board']
          await nav(link)
          await p.waitForURL((url) => url.pathname === places[place].path.split('?')[0])
          if (step) {
            await (place === 'tasks trash' ? p.getByText('ticket row 2').first() : p.getByText('ticket file 2.txt').first()).waitFor()
            entries.push(here())
            await step(p)
            await p.waitForURL((url) => url.pathname + url.search === path)
          }
          await ready(p).waitFor()
          await wait(300)
          entries.push(here())
          return entries
        }
        const filterNames = { tasks: 'filter tickets', pages: 'filter pages', artifacts: 'filter artifacts' }
        const filters = async (place) => {
          const scope = p.getByRole('dialog', { name: filterNames[place] })
          if (!await scope.isVisible()) await p.getByRole('button', { name: /^filters/ }).click()
          await scope.waitFor()
          return scope
        }
        const tasksFilters = () => filters('tasks')
        const done = async (place, keyboard = false) => {
          const scope = p.getByRole('dialog', { name: filterNames[place] })
          if (!await scope.isVisible()) return
          const button = scope.getByRole('button', { name: 'done', exact: true })
          if (keyboard) await button.press('Enter')
          else await button.click()
          await scope.waitFor({ state: 'hidden' })
        }
        const box = async (place) => {
          if (place in filterNames) await filters(place)
          return boxes[place](p)
        }
        const pick = async (scope, combobox, option) => {
          await scope.getByRole('combobox', { name: combobox }).click()
          await p.getByRole('option', { name: option }).click()
        }
        const menus = {
          'tasks project': ['tasks', async () => pick(await tasksFilters(), /^project/, /focus/)],
          'tasks arc': ['tasks', async () => {
            await pick(await tasksFilters(), /^project/, /focus/)
            await p.waitForURL((url) => url.searchParams.get('project') === 'ZETA')
            await wait(300)
            await done('tasks')
          }, async () => pick(await tasksFilters(), /^arc/, /release/)],
          'tasks status': ['tasks', async () => (await tasksFilters()).getByRole('group', { name: 'status' }).getByRole('checkbox').first().click()],
          'tasks priority': ['tasks', async () => (await tasksFilters()).getByRole('group', { name: 'priority' }).getByRole('checkbox').first().click()],
          'tasks clear': ['tasks', async () => {
            await pick(await tasksFilters(), /^project/, /focus/)
            await p.waitForURL((url) => url.searchParams.get('project') === 'ZETA')
            await wait(300)
            await done('tasks')
          }, async () => (await tasksFilters()).getByRole('button', { name: 'clear', exact: true }).click()],
          'activity source': ['activity', async () => pick(p, /^source/, 'github')],
          'activity kind': ['activity', async () => pick(p, /^kind/, /artifact/)],
          'activity PR tab': ['activity', async () => {
            await p.getByText('ticket event 1').first().click()
            await p.getByRole('tab', { name: 'files' }).waitFor()
            await wait(300)
          }, () => p.getByRole('tab', { name: 'files' }).click()],
          'artifacts everywhere': ['artifacts', async () => (await filters('artifacts')).getByRole('radio', { name: 'everywhere' }).click()],
          'pages kind': ['pages', async () => pick(await filters('pages'), /^kind/, /lesson/)],
          'pages tags': ['pages', async () => pick(await filters('pages'), /^tags/, /math/)],
          'pages status': ['pages', async () => pick(await filters('pages'), /^status/, /done/)],
          'relay view': ['relay', () => p.getByRole('button', { name: 'joins', exact: true }).click()],
        }
        // B: act, then Back while the write is pending. `act` resolves once the user's last input is in.
        const backPending = async (place, act, latency, after, setup) => {
          const entries = await open(place)
          if (setup) {
            const before = await length()
            await setup()
            if (await length() > before) entries.push(here())
            else entries[entries.length - 1] = here()
          }
          const start = await length()
          delay = latency
          await act()
          await wait(after)
          // A push or replace that committed before Back is a real entry; the browser URL changes only on commit.
          const shown = here()
          const pushed = await length() - start
          await back()
          await wait(latency + 800)
          const landed = here()
          const added = await length() - start
          await forward()
          await wait(latency + 800)
          const ahead = here()
          await back()
          await wait(latency + 800)
          await back()
          await wait(latency + 800)
          const before = here()
          const previous = entries.at(pushed ? -1 : -2)
          const problems = []
          if (landed !== previous) problems.push(`Back landed on ${landed}, not ${previous}`)
          if (added !== pushed) problems.push(`${added - pushed} entries added`)
          if (ahead !== shown) problems.push(`Forward went to ${ahead}, not ${shown}`)
          if (before !== entries.at(pushed ? -2 : -3)) problems.push(`second Back landed on ${before}, not ${entries.at(pushed ? -2 : -3)}`)
          return problems.join('; ') || 'ok'
        }
        const typeBox = (place) => async () => {
          await (await box(place)).click()
          await p.keyboard.type('zq9')
        }
        const typeLabel = async () => {
          const scope = await tasksFilters()
          await scope.getByRole('searchbox', { name: 'label' }).click()
          await p.keyboard.type('zq9')
        }
        // L: type, then follow a sidebar link while the write is pending.
        const leavePending = async (place, act) => {
          const entries = await open(place)
          const start = await length()
          // Motion has its own overlay gate. Here the sidebar must be reachable while the write is pending.
          const disclosed = place in filterNames
          if (disclosed) await p.emulateMedia({ reducedMotion: 'reduce' })
          delay = 220
          await act()
          if (disclosed) await done(place, true)
          await nav('board', disclosed)
          await wait(220 + 800)
          const landed = here()
          await back()
          await wait(220 + 800)
          const returned = here()
          const added = await length() - start
          const problems = []
          if (landed !== '/board') problems.push(`the link landed on ${landed}`)
          if (new URL(base + returned).pathname !== new URL(base + entries.at(-1)).pathname) problems.push(`Back landed on ${returned}`)
          if (added !== 1) problems.push(`${added} entries added, not 1`)
          return problems.join('; ') || 'ok'
        }
        // Measure before typing so locator actionability frames do not shift the timed click past the debounce.
        const typeThenClick = async (box, row, after, dismiss) => {
          await row.scrollIntoViewIfNeeded()
          await box.click()
          const target = await row.elementHandle()
          try {
            const center = await target.evaluate((element) => {
              const { left, top, width, height } = element.getBoundingClientRect()
              return { x: left + width / 2, y: top + height / 2 }
            })
            await p.keyboard.type('ticket')
            const deadline = performance.now() + after
            if (dismiss) {
              await wait(Math.max(0, after - 50))
              await dismiss()
            }
            await wait(Math.max(0, deadline - performance.now()))
            assert.ok(await target.evaluate((element, { x, y }) => element.contains(document.elementFromPoint(x, y)), center), 'the intended row owns the click point')
            await p.mouse.click(center.x, center.y)
          } finally { await target.dispose() }
        }
        // R: type `ticket`, click row 2 `after` ms later.
        const rowClick = async (place, latency, after, row) => {
          const entries = await open(place)
          const start = await length()
          delay = latency
          let origin = entries.at(-1)
          if (place in filterNames) {
            await (await box(place)).click()
            await p.keyboard.type('ticket')
            await wait(after)
            await done(place)
            // Closing the disclosure can carry us past the debounce. Capture the actual entry at the click.
            await p.evaluate(() => window.addEventListener('click', () => {
              window.rowOrigin = location.pathname + location.search
            }, { once: true, capture: true }))
            await row().click()
            origin = await p.evaluate(() => window.rowOrigin)
          } else {
            await typeThenClick(boxes[place](p), row(), after)
          }
          await wait(latency + 1000)
          const url = new URL(base + here())
          const added = await length() - start
          const problems = []
          if (place === 'pages') {
            if (!url.pathname.startsWith('/pages/')) problems.push(`the reader did not open: ${here()}`)
          } else {
            // The phone detail covers the toolbar; the public search shortcut works above it.
            if (place === 'tasks' && touch) {
              await p.keyboard.press('/')
              await boxes.tasks(p).waitFor()
            }
            // The phone artifact preview hides the toolbar. Verify its search value after Back.
            const value = place === 'artifacts' && touch ? null : await (await box(place)).inputValue()
            if (url.searchParams.get('q') !== 'ticket') problems.push(`q=${url.searchParams.get('q')}`)
            const id = url.searchParams.get('id')
            if (place === 'tasks' ? id !== tickets[1].key : !id) problems.push(`unexpected id: ${id}`)
            if (!await p.locator('.detail-panel').count()) problems.push('no panel')
            if (value !== null && value !== 'ticket') problems.push(`box "${value}"`)
          }
          if (added !== 1) problems.push(`${added} entries added, not 1`)
          if (place === 'tasks') await done(place, true)
          await back()
          await wait(latency + 800)
          const left = new URL(base + here())
          const value = await (await box(place)).inputValue().catch(() => 'no box')
          if (place === 'pages') {
            if (left.pathname !== '/pages' || value !== 'ticket') problems.push(`Back showed ${here()} with box "${value}"`)
          } else {
            const q = new URL(base + origin).searchParams.get('q') ?? ''
            if (here() !== origin || value !== q) problems.push(`Back showed ${here()} with box "${value}", not ${origin} with "${q}"`)
          }
          return problems.join('; ') || 'ok'
        }
        // F: type `ticket` at the top level, click the folder `after` ms later.
        const folderClick = async (latency, after) => {
          const entries = await open('artifacts')
          const start = await length()
          const row = p.locator('.list-column a[data-id], .finder [role="option"]').filter({ hasText: folder.name }).first()
          delay = latency
          await p.emulateMedia({ reducedMotion: 'reduce' })
          const search = await box('artifacts')
          if (touch) {
            await search.fill('ticket')
            await p.waitForURL(url => url.searchParams.get('q') === 'ticket')
            await search.press('Escape')
            await p.waitForURL(url => !url.searchParams.has('q'))
            await done('artifacts')
            await row.click()
          } else await typeThenClick(search, row, after, () => done('artifacts', true))
          await wait(latency + 1000)
          const problems = []
          if (here() !== `/artifacts?folder=${folder.id}`) problems.push(`opened ${here()}`)
          const value = await (await box('artifacts')).inputValue().catch(() => 'no box')
          if (value !== '') problems.push(`box "${value}"`)
          if (!await p.getByText(inside.name).count()) problems.push(`the folder's file is not shown`)
          if (await p.getByText('no matches').count()) problems.push('shows no matches')
          const added = await length() - start
          if (added !== 1) problems.push(`${added} entries added, not 1`)
          await back()
          await wait(latency + 800)
          const box2 = await (await box('artifacts')).inputValue().catch(() => 'no box')
          const expectedBack = touch ? entries.at(-1) : `${entries.at(-1)}?q=ticket`
          const expectedBox = touch ? '' : 'ticket'
          if (here() !== expectedBack || box2 !== expectedBox) problems.push(`Back showed ${here()} with box "${box2}", not ${expectedBack} with "${expectedBox}"`)
          return problems.join('; ') || 'ok'
        }
        const rowOf = {
          tasks: () => p.locator('.list-column a[data-id]', { hasText: 'ticket row 2' }),
          activity: () => p.locator('.list-column a[data-id]', { hasText: 'ticket event 2' }),
          artifacts: () => p.locator('.list-column a[data-id], .finder [role="option"]').filter({ hasText: 'ticket file 2.txt' }).first(),
          'artifacts trash': () => p.locator('.list-column [data-id]', { hasText: 'ticket trashed 2.txt' }).first(),
          pages: () => p.locator('a[data-id]', { hasText: 'ticket page 2' }).first(),
        }

        const rows = []
        for (const place of Object.keys(boxes)) for (const latency of [100, 220]) for (const after of [60, 150]) {
          rows.push([`B box ${place} +${latency} back ${after}ms`, () => backPending(place, typeBox(place), latency, after)])
        }
        for (const latency of [100, 220]) for (const after of [60, 150]) {
          rows.push([`B label +${latency} back ${after}ms`, () => backPending('tasks', typeLabel, latency, after)])
        }
        for (const [name, [place, ...steps]] of Object.entries(menus)) {
          const [setup, act] = steps.length === 2 ? steps : [undefined, steps[0]]
          rows.push([`B menu ${name} +220`, () => backPending(place, act, 220, 0, setup)])
        }
        rows.push(['L label +220', () => leavePending('tasks', typeLabel)])
        for (const place of Object.keys(boxes)) rows.push([`L box ${place} +220`, () => leavePending(place, typeBox(place))])
        for (const place of Object.keys(rowOf)) for (const latency of [0, 220]) for (const after of [80, 200]) {
          const name = place === 'artifacts' && !touch ? 'artifacts Finder columns' : place
          rows.push([`R ${name} +${latency} click ${after}ms`, () => rowClick(place, latency, after, rowOf[place])])
        }
        if (touch) rows.push(['F artifacts list folder after clearing search +220', () => folderClick(220)])
        else for (const latency of [0, 220]) for (const after of [80, 200]) {
          rows.push([`F artifacts Finder columns folder +${latency} click ${after}ms`, () => folderClick(latency, after)])
        }

        for (const [name, run] of rows) {
          if (only && !only.test(name)) continue
          const actual = await run().catch((error) => `error: ${error.message.split('\n')[0]}`)
          results.push({ cell, row: name, actual })
          if (actual !== 'ok') failures.push(`${cell} ${name}: ${actual}`)
        }
        await context.close()
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  console.table(results)
  await server.close()
}
assert.equal(failures.join('\n'), '', 'every URL param write lands only on the entry the user sees, and keeps both the search and the opened row')
