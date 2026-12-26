// After `bun run build`, run `node check/nav-intent.mjs` (ENGINES=<regex>, CASES=<regex> optional).
// Starts and stops its own Vite preview on 127.0.0.1 with mocked APIs, in Chromium and WebKit.
// Shared navigation/history owner check for slice 1 (NM-160 and NM-168):
// 1. Active nav (desktop): during a delayed hop, destination nav is active and old nav is not; commit does not flicker.
// 2. Phone menu (phone touch): opening during an earlier pending hop ignores its settlement; picking a new destination closes it once.
// 3. URL search flush (all 7 surfaces including documents): typing and leaving before 250 ms flushes q and dropped params
//    into the left history entry while preserving native history.state across Back/Forward.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const engineFilter = process.env.ENGINES ? new RegExp(process.env.ENGINES) : null
const caseFilter = process.env.CASES ? new RegExp(process.env.CASES) : null

const now = '2026-12-22T12:00:00Z'
const hex = (n) => n.toString(16).padStart(32, '0')
const author = { name: 'nav', login: null }
const project = {
  id: hex(1), key: 'ZETA', name: 'nav', description: '', archived: false, version: 1,
  ticket_count: 2, open_ticket_count: 2, doc_count: 0, arc_count: 0, created_at: now, updated_at: now,
  created_by: author, updated_by: author,
}
const tickets = [1, 2].map((n) => ({
  id: hex(16 + n), key: `ZETA-${n}`, number: n, title: `nav ticket ${n}`, status: 'todo', priority: 'none',
  labels: [], comment_count: 0, version: 1, created_at: now, updated_at: now,
  project: { id: project.id, key: project.key, name: project.name }, arc: null,
}))
const events = [1, 2].map((i) => ({
  id: i, source: i === 1 ? 'github' : 'neenmachine', kind: i === 1 ? 'pr_opened' : 'artifact_uploaded',
  title: `nav event ${i}`, url: i === 1 ? 'https://github.com/example/project/pull/7' : null, occurred_at: now,
}))
const pr = {
  type: 'github_pr', context: { type: 'pr', number: 7, url: events[0].url, title: 'nav event 1' }, state: 'open',
  author: 'nav', head: 'a', base: 'main', created_at: now, merged_at: null, closed_at: null, labels: [],
  checks: null, reviews: null, conversation: null, problems: {}, files: [], files_truncated: false, body: 'body',
}
const artifactFile = (i) => ({
  id: `nav-file-${i}`, name: `nav file ${i}.txt`, kind: 'text', mime: 'text/plain', size: 7, sha256: '0'.repeat(64),
  created_at: now, folder_id: null,
  raw_url: `/artifacts/api/files/nav-file-${i}/raw`, download_url: `/artifacts/api/files/nav-file-${i}/raw?download=1`,
})
const files = [1, 2].map(artifactFile)
const trashedId = hex(33)
const trashed = [{ id: trashedId, root_type: 'file', root_id: 'gone-1', name: 'nav trashed 1.txt', deleted_at: now, path: [], folders: 0, files: 1, size: 3 }]
const published = {
  id: hex(49), title: 'nav page needle 1', url: 'https://pages.invalid/1/', updated_at: now, version: 1, size: 1, file_count: 1,
  subtitle: null, kind: 'lesson', tags: ['math'], duration_sec: null, reading_time_min: null, author: null,
  source_ticket: null, cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null,
}
const documentItem = {
  id: 'doc-nav-1', state: 'ready', review_state: 'reviewed', version: 1, source_kind: 'upload', mime: 'application/pdf',
  ciphertext_size: 128, created_at: now, updated_at: now, deleted_at: null, last_error_code: null,
  has_text: true, display_name: 'Nav Tax Statement 2025', category: 'tax', tags: [], issue_date: '2025-01-15',
  expiry_date: null, tax_year: 2025,
  confirmations: { category: true, issue_date: true, expiry_date: false, tax_year: true },
  reminders_enabled: false, needs_review: false, confidence: 0.95, page_count: 1, snippet: null,
}

const fixtures = {
  '/api/services': { checked_at: now, revision: 'fixture', error: null, storage: null, services: [] },
  '/board/api/boards': { items: [{ id: hex(90), title: 'nav board', revision: 0, updated_at: now }], total: 1, limit: 50, offset: 0 },
  '/activity/api/sources': {
    sources: ['github', 'linear', 'neenmachine'].map((name) => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: ['pr_opened'], linear: [], neenmachine: ['artifact_uploaded'] },
  },
  '/activity/api/events': { events, next: null },
  '/activity/api/events/1/detail': { event: events[0], detail: pr, error: null },
  '/artifacts/api/files': { path: [], folders: [], folder_total: 0, items: files, total: files.length },
  ...Object.fromEntries(files.map((row) => [`/artifacts/api/files/${row.id}`, row])),
  '/artifacts/api/trash': { items: trashed, total: trashed.length },
  '/artifacts/api/limits': { max_bytes: 1048576 },
  '/artifacts/api/pages': [published],
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  '/documents/healthz': { status: 'ok', readiness: 'ready' },
  '/documents/api/documents': { items: [documentItem], limit: 50, has_more: false, next_cursor: null, candidates_truncated: false },
  '/tasks/api/projects': { items: [project], total: 1, limit: 50, offset: 0 },
  '/tasks/api/tickets': { items: tickets, next_cursor: null, has_more: false },
  ...Object.fromEntries(tickets.map((ticket) => [`/tasks/api/tickets/${ticket.key}`, ticket])),
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
  '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
}
const empty = { items: [], next_cursor: null, has_more: false, total: 0, limit: 50, offset: 0 }

const surfaces = [
  {
    name: 'activity',
    start: '/activity?id=1&tab=files',
    typed: '  needle  ',
    expectedUrl: '/activity?q=needle',
    expectedBox: 'needle',
    ready: (p) => p.getByRole('searchbox', { name: 'search titles' }),
    box: async (p) => p.getByRole('searchbox', { name: 'search titles' }),
  },
  {
    name: 'artifacts',
    start: '/artifacts?id=nav-file-1',
    typed: 'needle',
    expectedUrl: '/artifacts?q=needle',
    expectedBox: 'needle',
    ready: (p) => p.getByText('nav file 1.txt').first(),
    box: async (p) => {
      const dialog = p.getByRole('dialog', { name: 'filter artifacts' })
      if (!await dialog.isVisible()) await p.getByRole('button', { name: /^filters/ }).click()
      await dialog.waitFor()
      return dialog.getByRole('searchbox')
    },
  },
  {
    name: 'artifacts trash',
    start: `/artifacts?view=trash&id=${trashedId}`,
    typed: 'needle',
    expectedUrl: '/artifacts?view=trash&q=needle',
    expectedBox: 'needle',
    ready: (p) => p.getByText('nav trashed 1.txt').first(),
    box: async (p) => p.locator('main input[type="search"]').first(),
  },
  {
    name: 'documents',
    start: '/documents?category=tax',
    typed: '  needle  ',
    expectedUrl: '/documents?category=tax&q=needle',
    expectedBox: 'needle',
    ready: (p) => p.getByRole('searchbox', { name: 'Search documents' }),
    box: async (p) => p.getByRole('searchbox', { name: 'Search documents' }),
  },
  {
    name: 'pages',
    start: '/pages?kind=lesson',
    typed: 'needle',
    expectedUrl: '/pages?kind=lesson&q=needle',
    expectedBox: 'needle',
    ready: (p) => p.getByText('nav page needle 1').first(),
    box: async (p) => {
      const dialog = p.getByRole('dialog', { name: 'filter pages' })
      if (!await dialog.isVisible()) await p.getByRole('button', { name: /^filters/ }).click()
      await dialog.waitFor()
      return dialog.getByRole('searchbox')
    },
  },
  {
    name: 'tasks',
    start: '/tasks?view=active&id=ZETA-1',
    typed: 'needle',
    expectedUrl: '/tasks?view=active&q=needle',
    expectedBox: 'needle',
    ready: (p) => p.getByText('nav ticket 1').first(),
    box: async (p) => {
      const dialog = p.getByRole('dialog', { name: 'filter tickets' })
      if (!await dialog.isVisible()) await p.getByRole('button', { name: /^filters/ }).click()
      await dialog.waitFor()
      return dialog.getByRole('searchbox', { name: 'search tickets' })
    },
  },
  {
    name: 'tasks trash',
    start: '/tasks?view=trash',
    typed: 'needle',
    expectedUrl: '/tasks?view=trash&q=needle',
    expectedBox: 'needle',
    ready: (p) => p.getByRole('searchbox', { name: 'search Trash' }),
    box: async (p) => p.getByRole('searchbox', { name: 'search Trash' }),
  },
]

const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
const results = []
const failures = []

function waitForGate(promise, label) {
  const timeoutMs = 10_000
  let timer
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`timed out after ${timeoutMs}ms waiting for ${label}`)), timeoutMs)
    }),
  ]).finally(() => clearTimeout(timer))
}

async function installRoutes(context, options = {}) {
  await context.route('**/*', async (route) => {
    const url = new URL(route.request().url())
    const { pathname } = url
    if (!pathname.includes('/api/') && pathname !== '/documents/healthz') return route.continue()
    if (route.request().method() !== 'GET') return route.abort()
    if (options.onRequest) await options.onRequest(pathname)
    return route.fulfill({ json: fixtures[pathname] ?? empty })
  })
}

try {
  for (const engine of [chromium, webkit]) {
    if (engineFilter && !engineFilter.test(engine.name())) continue
    const browser = await engine.launch()
    try {
      const cases = [
        ['desktop active nav tracks pending destination without commit flicker (NM-168)', async () => {
          const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          let boardStarted = null
          let boardGate = null
          await installRoutes(context, {
            async onRequest(pathname) {
              if (pathname === '/board/api/boards' && boardGate) {
                boardStarted?.resolve()
                await boardGate.promise
              }
            },
          })
          try {
            const page = await context.newPage()
            await page.goto(base + '/')
            await page.locator('.content main h1').first().waitFor()
            const activeHrefs = () => page.evaluate(() => [...document.querySelectorAll('#site-nav a[aria-current="page"]')].map((a) => a.getAttribute('href')))
            assert.deepEqual(await activeHrefs(), ['/'], 'home is active before navigation')

            boardStarted = Promise.withResolvers()
            boardGate = Promise.withResolvers()
            await page.locator('#site-nav a[href="/board"]').click()
            await waitForGate(boardStarted.promise, '/board/api/boards request to start')
            assert.equal(new URL(page.url()).pathname, '/', 'route is still pending on home')
            assert.deepEqual(await activeHrefs(), ['/board'], 'pending destination nav is active and old nav is inactive')

            // Watch #site-nav aria-current mutations across commit to prove zero flicker.
            await page.evaluate(() => {
              window.__navTransitions = []
              const nav = document.querySelector('#site-nav')
              const read = () => [...nav.querySelectorAll('a[aria-current="page"]')].map((a) => a.getAttribute('href'))
              window.__navTransitions.push(read())
              window.__navObserver = new MutationObserver(() => window.__navTransitions.push(read()))
              window.__navObserver.observe(nav, { subtree: true, attributes: true, attributeFilter: ['aria-current'] })
            })
            boardGate.resolve()
            boardGate = null
            await page.waitForURL('**/board')
            await page.getByRole('heading', { name: 'board', level: 1 }).waitFor()
            await page.locator('.skeleton-page.route-pending').waitFor({ state: 'detached' })
            await page.waitForTimeout(150)
            const transitions = await page.evaluate(() => {
              window.__navObserver?.disconnect()
              return window.__navTransitions
            })
            assert.ok(transitions.every((hrefs) => hrefs.length === 1 && hrefs[0] === '/board'), `commit flickered active nav: ${JSON.stringify(transitions)}`)
            assert.equal(await page.evaluate(() => document.activeElement?.matches('.content main h1') ?? false), true, 'slow route commit lands focus on the destination heading')
          } finally {
            boardGate?.resolve()
            await context.close()
          }
        }],
        ['phone menu ignores settlement predating its open and closes once on new pick (NM-168)', async () => {
          const context = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          let boardStarted = null
          let boardGate = null
          await installRoutes(context, {
            async onRequest(pathname) {
              if (pathname === '/board/api/boards' && boardGate) {
                boardStarted?.resolve()
                await boardGate.promise
              }
            },
          })
          try {
            const page = await context.newPage()
            await page.emulateMedia({ reducedMotion: 'reduce' })
            await page.goto(base + '/')
            await page.locator('.content main h1').first().waitFor()

            // Start a delayed hop to /board from the phone menu.
            boardStarted = Promise.withResolvers()
            boardGate = Promise.withResolvers()
            await page.getByRole('button', { name: 'open menu' }).click()
            const menu = page.locator('.site-menu')
            await menu.waitFor({ state: 'visible' })
            await menu.getByRole('link', { name: 'board', exact: true }).click()
            await menu.waitFor({ state: 'detached' })
            await waitForGate(boardStarted.promise, '/board/api/boards request to start')
            assert.equal(new URL(page.url()).pathname, '/', 'board hop is pending before reopening menu')

            // Open the phone menu while /board is still pending.
            await page.getByRole('button', { name: 'open menu' }).click()
            await menu.waitFor({ state: 'visible' })

            // Count menu close transitions from here on.
            await page.evaluate(() => {
              window.__menuCloses = 0
              let wasOpen = Boolean(document.querySelector('.site-menu[data-open]'))
              window.__menuObserver = new MutationObserver(() => {
                const isOpen = Boolean(document.querySelector('.site-menu[data-open]'))
                if (wasOpen && !isOpen) window.__menuCloses += 1
                wasOpen = isOpen
              })
              window.__menuObserver.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['data-open'] })
            })

            // Settle the earlier /board hop: menu must stay open.
            boardGate.resolve()
            boardGate = null
            await page.waitForURL('**/board')
            await page.waitForTimeout(300)
            assert.equal(await menu.isVisible(), true, 'settlement of earlier pending hop must not close phone menu')
            assert.equal(await page.evaluate(() => window.__menuCloses), 0, 'phone menu recorded a close during earlier settlement')
            const settledActive = await menu.evaluate((node) => [...node.querySelectorAll('a[aria-current="page"]')].map((a) => a.getAttribute('href')))
            assert.deepEqual(settledActive, ['/board'], 'phone menu highlights settled destination')

            // Choosing a new destination inside the menu closes it once and navigates.
            await menu.getByRole('link', { name: 'activity', exact: true }).click()
            await menu.waitFor({ state: 'detached' })
            await page.waitForURL('**/activity')
            await page.getByRole('heading', { name: 'activity', level: 1 }).waitFor()
            await page.waitForTimeout(150)
            const closes = await page.evaluate(() => {
              window.__menuObserver?.disconnect()
              return window.__menuCloses
            })
            assert.equal(closes, 1, `expected phone menu to close once on new destination, got ${closes}`)
            assert.equal(await page.evaluate(() => document.activeElement?.matches('.content main h1') ?? false), true, 'phone menu selection lands focus on the new page heading')
          } finally {
            boardGate?.resolve()
            await context.close()
          }
        }],
        ...surfaces.map((surface) => [
          `search flush preserves old entry on ${surface.name} when leaving inside 250ms (NM-160)`,
          async () => {
            const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
            context.setDefaultTimeout(5000)
            let boardDelay = 0
            await installRoutes(context, {
              async onRequest(pathname) {
                if (pathname === '/board/api/boards' && boardDelay) {
                  await new Promise((resolve) => setTimeout(resolve, boardDelay))
                }
              },
            })
            try {
              const page = await context.newPage()
              await page.goto(base + surface.start)
              await surface.ready(page).waitFor()
              const search = await surface.box(page)
              await search.waitFor()
              const entriesBefore = await page.evaluate(() => history.length)
              const stateBefore = await page.evaluate(() => history.state)
              boardDelay = 60
              await search.fill(surface.typed)
              // Confirm the 250 ms debounce has not written q before leaving.
              assert.notEqual(new URL(page.url()).searchParams.get('q'), surface.expectedBox, `${surface.name}: debounce already wrote before departure`)
              await page.locator('#site-nav a[href="/board"]').evaluate((link) => link.click())
              await page.waitForURL('**/board')
              await page.getByRole('heading', { name: 'board', level: 1 }).waitFor()
              const entriesAfter = await page.evaluate(() => history.length)
              assert.equal(entriesAfter, entriesBefore + 1, `${surface.name}: expected 1 history entry added, got ${entriesAfter - entriesBefore}`)

              // Back restores the flushed query, dropped params, and native history.state.
              boardDelay = 0
              await page.goBack()
              await page.waitForURL((url) => url.pathname !== '/board')
              await surface.ready(page).waitFor()
              const returned = new URL(page.url())
              assert.equal(returned.pathname + returned.search, surface.expectedUrl, `${surface.name}: Back URL mismatch`)
              const stateAfter = await page.evaluate(() => history.state)
              assert.deepEqual(stateAfter, stateBefore, `${surface.name}: native history.state was not preserved`)
              const returnedBox = await surface.box(page)
              assert.equal(await returnedBox.inputValue(), surface.expectedBox, `${surface.name}: search box value mismatch after Back`)

              // Forward returns to /board, and Back returns again to the flushed entry.
              await page.goForward()
              await page.waitForURL('**/board')
              await page.goBack()
              await page.waitForURL((url) => url.pathname !== '/board')
              const returnedAgain = new URL(page.url())
              assert.equal(returnedAgain.pathname + returnedAgain.search, surface.expectedUrl, `${surface.name}: second Back URL mismatch`)
            } finally {
              await context.close()
            }
          },
        ]),
      ]

      for (const [name, run] of cases) {
        if (caseFilter && !caseFilter.test(name)) continue
        let status = 'ok'
        try {
          await run()
        } catch (error) {
          status = `FAIL: ${error.message.split('\n')[0]}`
          failures.push(`${engine.name()} | ${name} | ${status}`)
        }
        results.push({ engine: engine.name(), case: name, status })
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  console.table(results)
  await server.close()
}

assert.equal(failures.join('\n'), '', 'shared navigation intent and old-entry search flush must pass across Chromium and WebKit')
