// After `bun run build`, run `SHOTS=<dir> node check/pending-focus.mjs` (SHOTS optional). Starts and stops its own Vite preview.
// One table of where focus lands: path x condition x expected focus, in Chromium and WebKit, desktop and phone.
// The shell owns landing: the opener, else the page's [data-landing], else its h1, never a skeleton. A slow route shows
// the pending skeleton, which holds focus from the hidden page until commit. After commit the shell moves focus on to
// a later landing (the board's canvas) only while nobody has acted, and never out of an open palette, dialog or menu.
import assert from 'node:assert/strict'
import { mkdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500

const shots = process.env.SHOTS
if (shots) mkdirSync(shots, { recursive: true })
const loader = 800
const now = '2026-12-07T12:00:00Z'
const services = {
  checked_at: now, revision: 'fixture', error: null, storage: null,
  services: [{ name: 'tasks', route: '/tasks', health: { state: 'up', latency_ms: 1, detail: null }, schedule: [] }],
}
const empty = { items: [], next_cursor: null, has_more: false, total: 0, limit: 50, offset: 0, events: [], next: null, sources: [], kinds: {} }
const board = 'a'.repeat(32)
const file = { id: 'b'.repeat(32), name: 'focus.txt', kind: 'text', size: 3, sha256: 'c'.repeat(64), content_type: 'text/plain',
  folder_id: null, folder_path: [], created_at: now, updated_at: now }
const boardTitle = 'focus board'
const presence = { presence_id: 'focus', actor: { kind: 'human', name: 'focus', login: null }, connected: false, status: 'editing', focus: [], target: null }
const project = { id: '1'.repeat(32), key: 'ZETA', name: 'focus', description: '', archived: false, version: 1,
  ticket_count: 3, open_ticket_count: 3, doc_count: 0, arc_count: 0, created_at: now, updated_at: now,
  created_by: { name: 'focus', login: null }, updated_by: { name: 'focus', login: null } }
const tickets = Array.from({ length: 3 }, (_, index) => ({
  id: index.toString(16).padStart(32, '0'), key: `ZETA-${index + 1}`, number: index + 1, title: `focus ticket ${index + 1}`,
  status: 'todo', priority: 'none', labels: [], comment_count: 0, version: 1, created_at: now, updated_at: now,
  project: { id: project.id, key: project.key, name: project.name }, arc: null,
}))
const published = { id: 'e'.repeat(32), title: 'focus page', url: 'https://pages.invalid/focus/', updated_at: now, size: 1, file_count: 1, version: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null }
const events = (length) => Array.from({ length }, (_, i) => ({ id: i + 1, source: 'neenmachine', kind: 'artifact_uploaded', title: `uploaded focus-${i + 1}.txt`, url: null, occurred_at: now }))
const fixtures = {
  '/artifacts/api/pages': [published],
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  [`/artifacts/api/files/${file.id}`]: { ...file, raw_url: `/artifacts/api/files/${file.id}/raw` },
  '/board/api/boards': { items: [{ id: board, title: boardTitle, revision: 0, updated_at: now }], total: 1, limit: 50, offset: 0 },
  [`/board/api/boards/${board}/scene`]: { id: board, title: boardTitle, revision: 0, cursor: 0, updated_at: now, elements: [], tombstones: [], presence: [] },
  [`/board/api/boards/${board}/presence`]: { presence_id: 'focus', cursor: 0, presence },
  [`/board/api/boards/${board}/presence/focus`]: {},
  '/activity/api/sources': {
    sources: ['github', 'linear', 'neenmachine', 'slack', 'email', 'calendar'].map((name) => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: [], linear: [], neenmachine: ['artifact_uploaded'], slack: [], email: [], calendar: [] },
  },
  '/activity/api/events': { events: events(5), next: null },
  '/tasks/api/projects': { items: [project], total: 1, limit: 50, offset: 0 },
  '/tasks/api/tickets': { items: tickets, next_cursor: null, has_more: false },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
}
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`

// The focused element, named by tag, nearest region and text; `ring` marks a visible focus ring.
const focused = () => {
  const el = document.activeElement
  if (!el || el === document.body) return 'body'
  if (el.matches('.excalidraw')) return 'page canvas'
  const where = el.closest('.dialog') ? 'dialog' : el.closest('.skeleton-page.route-pending') ? 'skeleton' : el.closest('.content') ? 'page' : 'shell'
  const ring = el.matches(':focus-visible') && el.tagName !== 'H1' && el.closest('.content') ? ' ring' : ''
  const label = el.cloneNode(true)
  label.querySelectorAll('[aria-hidden="true"]').forEach(node => node.remove())
  return `${where} ${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? label.textContent).trim()}"${ring}`
}

const results = []
const failures = []
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) {
        const touch = width < 700
        // A fresh context per row: WebKit keeps page chunks in memory across loads, which would skip the slow load.
        for (let index = 0; ; index++) {
          const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          let slow = false
          let delay = loader
          let long = false
          await context.route('**/api/**', async (route) => {
            const { pathname } = new URL(route.request().url())
            // The open board's presence is its only write.
            if (route.request().method() !== 'GET' && !pathname.startsWith(`/board/api/boards/${board}/presence`)) return route.abort()
            if (pathname === '/api/services') return route.fulfill({ json: services })
            if (slow) await new Promise((resolve) => setTimeout(resolve, delay))
            if (long && pathname === '/activity/api/events') return route.fulfill({ json: { events: events(80), next: null } })
            return route.fulfill({ json: fixtures[pathname] ?? empty })
          })
          await context.route(published.url, (route) => route.fulfill({ contentType: 'text/html', body: '<p>focus page</p>' }))
          // A cold page chunk is what makes a route without a loader (the board editor) show the skeleton.
          await context.route('**/assets/*.js', async (route) => {
            if (slow) await new Promise((resolve) => setTimeout(resolve, delay))
            return route.continue()
          })
          // The board's live stream: one snapshot, then open until the page leaves.
          await context.addInitScript(({ board, title }) => {
            const fetchRequest = window.fetch
            window.fetch = (url, options) => {
              if (!String(url).startsWith(`/board/api/boards/${board}/watch?`)) return fetchRequest(url, options)
              return Promise.resolve(new Response(new ReadableStream({ start(controller) {
                controller.enqueue(new TextEncoder().encode(`event: snapshot\ndata: ${JSON.stringify({ cursor: 0, title, presence: [] })}\n\n`))
                options.signal.addEventListener('abort', () => controller.close(), { once: true })
              } }), { headers: { 'Content-Type': 'text/event-stream' } }))
            }
          }, { board, title: boardTitle })
          await context.addInitScript(`window.focused = ${focused}`)
          const page = await context.newPage()
          const label = `${engine.name()} ${width}${touch ? ' touch' : ''}`
          const palette = page.getByRole('dialog', { name: 'go to a page or search' })
          const input = page.getByRole('combobox', { name: 'page or search text' })
          const skeleton = page.locator('.skeleton-page.route-pending')
          const canvas = page.locator('.board-editor .excalidraw')
          const focus = () => page.evaluate(() => window.focused())
          const settle = async (expected, ms = 300) => {
            await page.waitForFunction((source) => new RegExp(source).test(window.focused()), expected.source, { timeout: 3000 }).catch(() => {})
            await page.waitForTimeout(ms)
            return focus()
          }
          // The focused element with a ring only where one is drawn (focus-visible and an outline), headings included.
          const ringed = async (expected, ms) => {
            await settle(expected, ms)
            return page.evaluate(() => {
              const el = document.activeElement
              const drawn = el.matches(':focus-visible') && getComputedStyle(el).outlineStyle !== 'none'
              return `${window.focused().replace(/ ring$/, '')}${drawn ? ' ring' : ''}`
            })
          }
          const load = async (path, ready = page.locator('.content main h1').first()) => {
            slow = false
            await page.goto(base + path)
            await ready.waitFor()
          }
          const pressPalette = async () => {
            await page.keyboard.press(await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
            await input.and(page.locator(':focus')).waitFor()
          }
          const closePalette = async (how) => {
            if (how === 'escape') await page.keyboard.press('Escape')
            else {
              // An outside press inside the Dialog's double-press window after it opens does not close it.
              await page.waitForTimeout(doublePress + 100)
              await page.mouse.click(4, touch ? 840 : 896)
            }
            await palette.waitFor({ state: 'detached', timeout: 1500 }).catch(() => {})
            return palette.count().then((open) => open ? 'palette still open' : null)
          }
          const tool = () => page.locator('.excalidraw input[name="editor-current-shape"]:checked').getAttribute('data-testid', { timeout: 1000 }).catch(() => 'none')
          // Open the board from the list on a slow load; returns once its pending skeleton shows.
          // The list prefetches the editor chunk as its row shows, so the list loads slow too.
          const openBoardSlow = async () => {
            slow = true
            await page.goto(base + '/board')
            await page.getByRole('link', { name: boardTitle }).focus({ timeout: 10000 })
            await page.keyboard.press('Enter')
            await skeleton.waitFor()
          }
          // Each row returns the focus it observed; a row may also return a list of [what, actual, expected] checks.
          const rows = [
            ['/?id=tasks', 'palette escape, live opener', /^page a "open \/tasks"( ring)?$/, async () => {
              await load('/?id=tasks')
              await page.getByRole('link', { name: 'open /tasks' }).focus()
              await pressPalette()
              return await closePalette('escape') ?? settle(/^page a "open \/tasks"( ring)?$/)
            }],
            ['/?id=tasks', 'palette outside press, live opener', /^page a "open \/tasks"( ring)?$/, async () => {
              await load('/?id=tasks')
              await page.getByRole('link', { name: 'open /tasks' }).focus()
              await pressPalette()
              return await closePalette('outside') ?? settle(/^page a "open \/tasks"( ring)?$/)
            }],
            ['/tasks', 'palette escape, no opener', /^page h1 "Tasks"$/, async () => {
              await load('/tasks', page.getByText('focus ticket 1'))
              await page.evaluate(() => document.activeElement?.blur())
              await pressPalette()
              return await closePalette('escape') ?? settle(/^page h1 "Tasks"$/)
            }],
            ['/tasks', 'palette escape over an open menu', /^page button "view: active"( ring)?$/, async () => {
              await load('/tasks', page.getByText('focus ticket 1'))
              await page.locator('[data-task-view-trigger]').focus()
              await page.keyboard.press('Enter')
              await page.getByRole('menu', { name: 'ticket views' }).waitFor()
              await pressPalette()
              return await closePalette('escape') ?? settle(/^page button "view: active"( ring)?$/)
            }],
            ['/activity', 'palette escape, tooltip open on another trigger', /^shell a "tasks"$/, async () => {
              await load('/activity')
              await page.locator('#site-nav').getByRole('link', { name: 'tasks', exact: true }).focus()
              await page.getByRole('button', { name: 'go to a page or search' }).hover()
              await page.getByRole('tooltip').waitFor()
              await pressPalette()
              return await closePalette('escape') ?? settle(/^shell a "tasks"$/)
            }, { desktop: true }],
            [`/board/${board}`, 'palette escape, loaded board, no opener', /^page canvas$/, async () => {
              await load(`/board/${board}`, canvas)
              await page.evaluate(() => document.activeElement?.blur())
              await pressPalette()
              return await closePalette('escape') ?? settle(/^page canvas$/)
            }],
            [`/board/${board}`, 'palette escape, loading board (title shown, canvas not yet)', /^page h1 "focus board"$/, async () => {
              slow = true
              await page.goto(`${base}/board/${board}`)
              await page.getByRole('heading', { name: boardTitle }).waitFor()
              if (await canvas.count()) return 'canvas mounted before the palette opened'
              await pressPalette()
              // No ring on the rename button; the canvas that mounts later does not take focus from the user.
              return await closePalette('escape') ?? (await canvas.waitFor({ timeout: 15000 }), settle(/^page h1 "focus board"$/, 800))
            }],
            ['/?id=tasks', 'palette pick, fast', /^page h1 "activity"$/, async () => {
              await load('/?id=tasks')
              await page.getByRole('link', { name: 'open /tasks' }).focus()
              await pressPalette()
              await page.keyboard.type('activity')
              await page.getByRole('option', { name: /^activity/ }).waitFor()
              await page.keyboard.press('Enter')
              await page.waitForURL('**/activity')
              return settle(/^page h1 "activity"$/)
            }],
            ['/?id=tasks', 'palette pick, slow', /^skeleton h1 "activity" -> page h1 "activity"$/, async () => {
              await load('/?id=tasks')
              await page.getByRole('link', { name: 'open /tasks' }).focus()
              await pressPalette()
              await page.keyboard.type('activity')
              await page.getByRole('option', { name: /^activity/ }).waitFor()
              slow = true
              await page.keyboard.press('Enter')
              await skeleton.waitFor()
              const during = await focus()
              await skeleton.waitFor({ state: 'detached' })
              return `${during} -> ${await settle(/^page h1 "activity"$/)}`
            }],
            ['/board', 'palette pick, slow, second Enter', /^page h1 "activity" at \/activity$/, async () => {
              // The second Enter lands between the palette's exit and the skeleton; it must not open the old row.
              await load('/board', page.getByRole('link', { name: boardTitle }))
              slow = true
              await page.getByRole('link', { name: boardTitle }).focus()
              await pressPalette()
              await page.keyboard.type('activity')
              await page.getByRole('option', { name: /^activity/ }).waitFor()
              await page.keyboard.press('Enter')
              await page.waitForTimeout(100)
              await page.keyboard.press('Enter')
              await page.waitForURL('**/activity').catch(() => {})
              return `${await settle(/^page h1 "activity"$/, 1500)} at ${new URL(page.url()).pathname}`
            }],
            ['/ -> /activity', 'route commit, fast (nav link)', /^page h1 "activity"$/, async () => {
              await load('/')
              await page.locator('#site-nav a[href="/activity"]').evaluate((link) => link.click())
              await page.waitForURL('**/activity')
              return settle(/^page h1 "activity"$/)
            }],
            ['/?id=tasks -> /tasks', 'route commit, slow, focus in the page', /^skeleton h1 "tasks" -> page h1 "Tasks"$/, async () => {
              await load('/?id=tasks')
              slow = true
              await page.getByRole('link', { name: 'open /tasks' }).focus()
              await page.keyboard.press('Enter')
              await skeleton.waitFor()
              const during = await focus()
              if (shots) await page.screenshot({ path: `${shots}/${engine.name()}-${width}-slow-commit-pending.png` })
              await skeleton.waitFor({ state: 'detached' })
              return `${during} -> ${await settle(/^page h1 "Tasks"$/)}`
            }],
            ['/?id=tasks -> /activity', 'route commit, slow, retarget', /^skeleton h1 "activity" -> page h1 "activity"$/, async () => {
              await load('/?id=tasks')
              slow = true
              await page.getByRole('link', { name: 'open /tasks' }).focus()
              await page.keyboard.press('Enter')
              await skeleton.waitFor()
              await page.locator('#site-nav a[href="/activity"]').evaluate((link) => link.click())
              await page.locator('.skeleton-page.route-pending h1', { hasText: 'activity' }).waitFor()
              const during = await focus()
              await skeleton.waitFor({ state: 'detached' })
              return `${during} -> ${await settle(/^page h1 "activity"$/)}`
            }],
            ['/ -> /activity', 'route commit, slow, focus in the shell', touch ? /^shell button "go to a page or search"$/ : /^shell a "activity"$/, async () => {
              await load('/')
              slow = true
              if (touch) await page.getByRole('button', { name: 'go to a page or search' }).focus()
              else await page.locator('#site-nav').getByRole('link', { name: 'activity', exact: true }).focus()
              await page.locator('#site-nav a[href="/activity"]').evaluate((link) => link.click())
              await skeleton.waitFor()
              return focus()
            }],
            // Back over a slow load (the pending skeleton shows, then holds its minimum): the list restores its scroll and
            // focuses the selected row, as on a fast Back. The page must not mount hidden under the skeleton.
            ...[200, 300].map((ms) => ['/activity?id=60 <- /tasks', `Back restores the list scroll and selected row, ${ms} ms load`,
              /^scroll kept, page a ".*focus-60\.txt.*"$/, async () => {
                long = true
                await load('/activity', page.getByText('focus-60.txt'))
                await page.locator('.content a[data-id="60"]').click()
                await page.waitForURL('**/activity?id=60')
                const saved = await page.evaluate(() => document.querySelector('.list-column').scrollTop)
                await page.locator('#site-nav a[href="/tasks"]').evaluate((link) => link.click())
                await page.getByText('focus ticket 1').waitFor()
                slow = true
                delay = ms
                await page.goBack()
                await page.waitForURL('**/activity?id=60')
                const row = (await settle(/^page a ".*focus-60/)).replace(/ ring$/, '')
                const top = await page.evaluate(() => document.querySelector('.list-column').scrollTop)
                return `${saved > 0 && top === saved ? 'scroll kept' : `scroll ${saved} -> ${top}`}, ${row}`
              }]),
            ['/activity <- /tasks', 'Back, no row to restore', /^page h1 "Tasks" -> page h1 "activity" -> page h1 "Tasks"$/, async () => {
              await load('/activity')
              await page.locator('#site-nav a[href="/tasks"]').evaluate((link) => link.click())
              await page.waitForURL('**/tasks')
              const push = await settle(/^page h1 "Tasks"$/)
              slow = true
              await page.goBack()
              const back = await settle(/^page h1 "activity"$/)
              slow = false
              await page.goForward()
              return `${push} -> ${back} -> ${await settle(/^page h1 "Tasks"$/)}`
            }],
            ['/activity?id=1 <- /tasks', 'Back restores the selected row', /^page a ".*focus-1\.txt.*"$/, async () => {
            await load('/activity')
            await page.locator('.content a[data-id="1"]').click()
            await page.waitForURL('**/activity?id=1')
            await page.locator('#site-nav a[href="/tasks"]').evaluate((link) => link.click())
            await page.getByText('focus ticket 1').waitFor()
            await page.goBack()
            await page.waitForURL('**/activity?id=1')
            return (await settle(/^page a ".*focus-1/)).replace(/ ring$/, '')
          }],
          ['/board -> board', 'open from the list, slow', /^skeleton h1 "board" -> page canvas, r = toolbar-rectangle$/, async () => {
              await openBoardSlow()
              const during = await focus()
              await canvas.waitFor({ timeout: 15000 })
              const after = await settle(/^page canvas$/, 800)
              await page.keyboard.press('r')
              return `${during} -> ${after}, r = ${await tool()}`
            }],
            ['/board -> board', 'palette opened before commit, typing across the mount, Escape', /^dialog input .* = artifacts search, escape -> page canvas, r = toolbar-rectangle$/, async () => {
              // The live regression: the board's title and canvas mount behind the open palette.
              await openBoardSlow()
              await pressPalette()
              await page.keyboard.type('artifacts sea')
              await canvas.waitFor({ timeout: 15000 })
              await page.waitForTimeout(1000)
              await page.keyboard.type('rch')
              const typed = `${await focus()} = ${await page.evaluate(() => document.activeElement?.value)}`
              if (shots) await page.screenshot({ path: `${shots}/${engine.name()}-${width}-palette-across-board-mount.png` })
              const open = await closePalette('escape')
              if (open) return `${typed}, escape -> ${open} (${await focus()})`
              const after = await settle(/^page canvas$/)
              await page.keyboard.press('r')
              return `${typed}, escape -> ${after}, r = ${await tool()}`
            }],
            ['/board -> board', 'Shift+Tab during the load keeps focus', /^kept$/, async () => {
              // Shift+Tab goes from the heading to the shell; Tab has no control after it while the board loads.
              await openBoardSlow()
              await page.locator('.board-loading').waitFor()
              await page.keyboard.press('Shift+Tab')
              const tabbed = await focus()
              if (tabbed === 'body') return 'Shift+Tab left focus on the body'
              await canvas.waitFor({ timeout: 15000 })
              await page.waitForTimeout(800)
              const after = await focus()
              return after === tabbed ? 'kept' : `${tabbed} -> ${after}`
            }, { desktop: true }],
            ['/board -> board', 'press on the loading area (focus on the body) lands on the canvas', /^body -> page canvas$/, async () => {
              await openBoardSlow()
              await page.locator('.board-loading').click()
              const pressed = await focus()
              await canvas.waitFor({ timeout: 15000 })
              return `${pressed} -> ${await settle(/^page canvas$/, 800)}`
            }],
            ['/activity -> file', 'palette opened during a slow file load, typing across the load, Escape', /^dialog input .* = activity, escape -> page h1 "focus\.txt"( ring)?$/, async () => {
              // The file page used to focus its name when the file loaded, behind the open palette.
              await load('/activity')
              slow = true
              await page.evaluate((url) => { history.pushState({}, '', url); dispatchEvent(new PopStateEvent('popstate')) }, `/artifacts/${file.id}`)
              await page.waitForTimeout(300)
              await pressPalette()
              await page.keyboard.type('act')
              await page.locator('.artifact-name').waitFor({ timeout: 15000 })
              await page.waitForTimeout(800)
              await page.keyboard.type('ivity')
              const typed = `${await focus()} = ${await page.evaluate(() => document.activeElement?.value)}`
              return `${typed}, escape -> ${await closePalette('escape') ?? await settle(/^page h1 "focus\.txt"/)}`
            }],
            ['/pages -> reader', 'open a page, Back, Forward, reload', /^page button "back to pages" -> page a ".*focus page.*" -> page button "back to pages" -> page button "back to pages"$/, async () => {
              await load('/pages', page.locator('.content a[data-id]'))
              await page.locator('.content a[data-id]').click()
              await page.waitForURL(`**/pages/${published.id}`)
              const open = await settle(/^page button "back to pages"$/)
              await page.goBack()
              const back = (await settle(/^page a .*focus page/)).replace(/ ring$/, '')
              await page.goForward()
              const forward = await settle(/^page button "back to pages"$/)
              await page.reload()
              return `${open} -> ${back} -> ${forward} -> ${await settle(/^page button "back to pages"$/)}`
            }],
            ['/pages <- reader', 'reload, palette opened during the slow load, typing across the load, Escape', /^dialog input .* = activity, escape -> page h1 "pages"$/, async () => {
              // Back from the reader leaves the row to focus in history state; a reload keeps it.
              await load('/pages', page.locator('.content a[data-id]'))
              await page.locator('.content a[data-id]').click()
              await page.waitForURL(`**/pages/${published.id}`)
              await page.goBack()
              await settle(/^page a .*focus page/)
              slow = true
              await page.reload({ waitUntil: 'commit' })
              await page.locator('.content main h1').first().waitFor()
              await pressPalette()
              await page.keyboard.type('act')
              await page.locator('.content a[data-id]').waitFor({ timeout: 15000 })
              await page.waitForTimeout(800)
              await page.keyboard.type('ivity')
              const typed = `${await focus()} = ${await page.evaluate(() => document.activeElement?.value)}`
              return `${typed}, escape -> ${await closePalette('escape') ?? await settle(/^page h1 "pages"$/)}`
            }],
            [`/board/${board}`, 'direct load, r', /^page canvas, r = toolbar-rectangle$/, async () => {
              await load(`/board/${board}`, canvas)
              const after = await settle(/^page canvas$/)
              await page.keyboard.press('r')
              return `${after}, r = ${await tool()}`
            }],
            // The landing's ring: drawn after a key, never after a press or on load. The reader lands on its back control,
            // which comes before its heading, so the first key acts on it.
            ['/activity', 'first load: no ring', /^page h1 "activity"$/, async () => {
              await load('/activity')
              return ringed(/^page h1 "activity"/)
            }],
            ['/ -> /activity', 'keyboard nav: ring on the heading', /^page h1 "activity" ring$/, async () => {
              await load('/')
              await page.locator('#site-nav').getByRole('link', { name: 'activity', exact: true }).press('Enter')
              await page.waitForURL('**/activity')
              return ringed(/^page h1 "activity"/)
            }, { desktop: true }],
            ['/ -> /activity', 'pointer nav: no ring', /^page h1 "activity"$/, async () => {
              await load('/')
              await page.locator('#site-nav').getByRole('link', { name: 'activity', exact: true }).click()
              await page.waitForURL('**/activity')
              return ringed(/^page h1 "activity"/)
            }, { desktop: true }],
            ['/pages -> reader', 'keyboard open: ring on the back control, the first control', /^page button "back to pages" ring, first control$/, async () => {
              await load('/pages', page.locator('.content a[data-id]'))
              await page.locator('.content a[data-id]').press('Enter')
              await page.waitForURL(`**/pages/${published.id}`)
              const landed = await ringed(/^page button "back to pages"/)
              // Nothing focusable comes before the landing in the reader.
              const first = await page.evaluate(() => {
                const landing = document.activeElement
                const before = [...document.querySelectorAll('.content main a[href], .content main button, .content main [tabindex]')]
                  .filter((el) => el.tabIndex >= 0 && el.compareDocumentPosition(landing) & Node.DOCUMENT_POSITION_FOLLOWING)
                return before.length ? `skips ${before.map((el) => el.getAttribute('aria-label') ?? el.textContent).join(', ')}` : 'first control'
              })
              return `${landed}, ${first}`
            }],
            ['/pages -> reader', 'pointer open: no ring', /^page button "back to pages"$/, async () => {
              await load('/pages', page.locator('.content a[data-id]'))
              await page.locator('.content a[data-id]').click()
              await page.waitForURL(`**/pages/${published.id}`)
              return ringed(/^page button "back to pages"/)
            }],
            // A key or press that leaves focus on the body does not stop the landing.
            ['/pages/<id>', 'key on the body during a slow list load', /^page button "back to pages" ring$/, async () => {
              const loaded = Promise.withResolvers()
              let timer
              await page.route('**/artifacts/api/pages', async route => {
                timer = setTimeout(loaded.resolve, 8000)
                await loaded.promise
                clearTimeout(timer)
                await route.fulfill({ json: [published] })
              })
              try {
                await page.goto(`${base}/pages/${published.id}`, { waitUntil: 'domcontentloaded' })
                await page.getByText('loading page…').waitFor()
                await page.evaluate(() => document.activeElement?.blur())
                await page.keyboard.press('Shift')
              } finally {
                loaded.resolve()
              }
              await page.getByRole('heading', { name: 'focus page' }).waitFor({ timeout: 15000 })
              return ringed(/^page button "back to pages"/, 800)
            }],
            ['/board -> board', 'key on the body during the load', /^page canvas$/, async () => {
              await openBoardSlow()
              await page.locator('.board-loading').waitFor()
              await page.evaluate(() => document.activeElement?.blur())
              await page.keyboard.press('Shift')
              await canvas.waitFor({ timeout: 15000 })
              return settle(/^page canvas$/, 800)
            }],
            // On a ready page the first press ends the landing: a press that selects plain text leaves focus on the body,
            // and a later change in the page (a refetch, a live row) must not take focus or the selection.
            ['/activity', 'ready page: select plain text, then the page changes', /^body sel="\S.*" -> body sel="\S.*" same$/, async () => {
              await load('/activity', page.getByText('focus-1.txt'))
              await settle(/^page h1 "activity"$/)
              const text = await page.evaluateHandle(() => [...document.querySelectorAll('.content main *')].find((el) => !el.children.length
                && el.checkVisibility() && el.textContent.trim().length > 3 && !el.closest('a, button, input, label, h1, [tabindex], [role=option], [role=row]')))
              const box = await text.asElement().boundingBox()
              await page.mouse.click(box.x + 2, box.y + box.height / 2, { clickCount: 3 })
              const state = () => page.evaluate(() => `${window.focused()} sel="${getSelection().toString().trim()}"`)
              const pressed = await state()
              await page.evaluate(() => document.querySelector('.content main').append(document.createElement('span')))
              await page.waitForTimeout(300)
              const after = await state()
              return `${pressed} -> ${after}${after === pressed ? ' same' : ''}`
            }, { desktop: true }], // The phone layout shows no plain text on /activity.
            // The pending hold's data strategy commits a hop without a loader a tick late: a search box must not take
            // its text straight from the URL, or keys land at the end and fast keys are lost.
            ['/tasks?view=trash', 'search: edit in the middle, then type fast', /^abXYcd caret 4 \| quick brown fox q=quick brown fox$/, async () => {
              await load('/tasks?view=trash')
              const box = page.getByRole('searchbox', { name: 'search Trash' })
              await box.click()
              await page.keyboard.type('abcd', { delay: 30 })
              await page.keyboard.press('ArrowLeft')
              await page.keyboard.press('ArrowLeft')
              await page.keyboard.type('XY', { delay: 30 })
              await page.waitForTimeout(100)
              const middle = await box.evaluate((el) => `${el.value} caret ${el.selectionStart}`)
              await box.fill('')
              await page.keyboard.type('quick brown fox')
              await page.waitForTimeout(400)
              return `${middle} | ${await box.inputValue()} q=${new URL(page.url()).searchParams.get('q')}`
            }],
            // Back pressed before the search's debounced URL write: the write lands while Back is still loading and must
            // not replace the entry Back moved to.
            ['/tasks?view=active -> trash', 'search: type, Back within 150 ms on a slow load', /^\+100: \/tasks\?view=active, left Trash, Back again \/pages \| \+220: \/tasks\?view=active, left Trash, Back again \/pages$/, async () => {
              const runs = []
              for (const latency of [100, 220]) {
                await load('/pages')
                await load('/tasks?view=active', page.getByText('focus ticket 1'))
                slow = true
                delay = latency
                await page.locator('[data-task-view-trigger]').click()
                await page.getByRole('menuitem', { name: 'trash', exact: true }).click()
                const box = page.getByRole('searchbox', { name: 'search Trash' })
                await box.click()
                await page.keyboard.type('theta')
                await page.waitForTimeout(150)
                await page.evaluate(() => history.back())
                await page.waitForTimeout(latency + 800)
                const back = new URL(page.url())
                const left = await box.count() ? 'still in Trash' : 'left Trash'
                await page.evaluate(() => history.back())
                await page.waitForURL((url) => url.href !== back.href).catch(() => {})
                runs.push(`+${latency}: ${back.pathname}${back.search}, ${left}, Back again ${new URL(page.url()).pathname}`)
                slow = false
              }
              return runs.join(' | ')
            }],
          ]
          if (index === rows.length) {
            await context.close()
            break
          }
          const [path, condition, expected, act, { desktop = false } = {}] = rows[index]
          if (!(desktop && touch)) {
            const actual = await act().catch((error) => `error: ${error.message.split('\n').slice(0, 3).join(' ')}`)
            const ok = expected.test(actual)
            results.push({ case: label, path, condition, expected: expected.source, actual, ok })
            if (!ok) failures.push(`${label} ${path} ${condition}: ${actual}`)
          }
          await context.close()
        }
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  console.table(results.map(({ case: where, path, condition, actual, ok }) => ({ where, path, condition, actual, ok })))
  await server.close()
}
assert.equal(failures.join('\n'), '', 'focus lands on the opener, the page landing or the h1, and never moves out of an open palette or after the user acts')
