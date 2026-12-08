// After `bun run build`, run `node check/pending-focus.mjs [shots-dir]`. Starts and stops its own Vite preview.
// A slow route shows the pending skeleton, which hides the current page. Focus inside that page moves to the
// skeleton's heading, then to the new page's heading on commit; focus outside the page (shell, nav) stays put.
// The palette's close returns focus to its opener, a pick does not; Back/Forward end on the page heading, and a board
// lands on its canvas once the scene loads, unless a key or press came first.
import assert from 'node:assert/strict'
import { mkdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const shots = process.argv[2]
if (shots) mkdirSync(shots, { recursive: true })
const loader = 800
const services = {
  checked_at: '2026-12-07T12:00:00Z', revision: 'fixture', error: null, storage: null,
  services: [{ name: 'tasks', route: '/tasks', health: { state: 'up', latency_ms: 1, detail: null }, schedule: [] }],
}
const empty = { items: [], next_cursor: null, has_more: false, total: 0, limit: 50, offset: 0, events: [], next: null, sources: [], kinds: {} }
const now = '2026-12-07T12:00:00Z'
const board = 'a'.repeat(32)
const boardTitle = 'focus board'
const presence = { presence_id: 'focus', actor: { kind: 'human', name: 'focus', login: null }, connected: false, status: 'editing', focus: [], target: null }
const boards = {
  '/board/api/boards': { items: [{ id: board, title: boardTitle, revision: 0, updated_at: now }], total: 1, limit: 50, offset: 0 },
  [`/board/api/boards/${board}/scene`]: { id: board, title: boardTitle, revision: 0, cursor: 0, updated_at: now, elements: [], tombstones: [], presence: [] },
  [`/board/api/boards/${board}/presence`]: { presence_id: 'focus', cursor: 0, presence },
  [`/board/api/boards/${board}/presence/focus`]: {},
}
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`

// The focused element, named by tag, nearest region and text.
const focused = () => {
  const el = document.activeElement
  if (!el || el === document.body) return 'body'
  if (el.matches('.excalidraw')) return 'page canvas'
  const where = el.closest('.skeleton-page.route-pending') ? 'skeleton' : el.closest('.content') ? 'page' : 'shell'
  return `${where} ${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? el.textContent).trim()}"`
}

const results = []
const failures = []
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) {
        const touch = width < 700
        const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch, serviceWorkers: 'block' })
        context.setDefaultTimeout(5000)
        let slow = false
        await context.route('**/api/**', async (route) => {
          const { pathname } = new URL(route.request().url())
          // The open board's presence is its only write.
          if (route.request().method() !== 'GET' && !pathname.startsWith(`/board/api/boards/${board}/presence`)) return route.abort()
          if (pathname === '/api/services') return route.fulfill({ json: services })
          if (slow) await new Promise((resolve) => setTimeout(resolve, loader))
          return route.fulfill({ json: boards[pathname] ?? (pathname === '/tasks/api/changes' ? { items: [], next_cursor: 0, has_more: false } : empty) })
        })
        // A cold page chunk is what makes a route without a loader (the board editor) show the skeleton.
        await context.route('**/assets/*.js', async (route) => {
          if (slow) await new Promise((resolve) => setTimeout(resolve, loader))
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
        const run = async (name, start, act, expectDuring, expectAfter) => {
          slow = false
          await page.goto(base + start)
          await page.locator('.content main h1').first().waitFor()
          slow = true
          const t0 = Date.now()
          await act()
          await page.locator('.skeleton-page.route-pending').waitFor()
          const during = await page.evaluate(focused)
          const skeletonMs = Date.now() - t0
          if (shots) await page.screenshot({ path: `${shots}/${engine.name()}-${width}-${name}-pending.png` })
          await page.locator('.skeleton-page.route-pending').waitFor({ state: 'detached' })
          // The shell may focus the new heading after commit, once the page mounts it.
          if (expectAfter) await page.waitForFunction(() => document.activeElement?.tagName === 'H1').catch(() => {})
          const after = await page.evaluate(focused)
          results.push({ case: `${label} ${name}`, skeletonMs, during, after })
          if (!expectDuring.test(during)) failures.push(`${label} ${name}: focus while the skeleton shows is ${during}`)
          if (expectAfter && !expectAfter.test(after)) failures.push(`${label} ${name}: focus after the route commits is ${after}`)
        }
        // In-page: the service panel's link starts a slow hop to tasks.
        await run('in-page', '/?id=tasks', async () => {
          await page.getByRole('link', { name: 'open /tasks' }).focus()
          await page.keyboard.press('Enter')
        }, /^skeleton h1 "tasks"$/, /^page h1 "tasks"$/)
        // Retarget: a second slow hop starts while the first one's skeleton holds focus. The focused heading names
        // the second destination.
        await run('retarget', '/?id=tasks', async () => {
          await page.getByRole('link', { name: 'open /tasks' }).focus()
          await page.keyboard.press('Enter')
          await page.locator('.skeleton-page.route-pending').waitFor()
          await page.locator('#site-nav a[href="/activity"]').evaluate((link) => link.click())
          await page.locator('.skeleton-page.route-pending h1', { hasText: 'activity' }).waitFor()
        }, /^skeleton h1 "activity"$/, /^page h1 "activity"$/)
        // Outside: a nav link (desktop) or the shell's search button (phone) holds focus during a slow hop to activity.
        await run('outside', '/', async () => {
          if (touch) {
            await page.getByRole('button', { name: 'go to a page or search' }).focus()
            await page.locator('#site-nav a[href="/activity"]').evaluate((link) => link.click())
          } else {
            await page.locator('#site-nav').getByRole('link', { name: 'activity', exact: true }).focus()
            await page.keyboard.press('Enter')
          }
        }, touch ? /^shell button "go to a page or search"$/ : /^shell a "activity"$/)
        // Without a skeleton: the focus that stays once the route and the page have settled.
        const rest = async (name, expected, settle = 300) => {
          await page.waitForFunction((source) => new RegExp(source).test(window.focused()), expected.source, { timeout: 3000 }).catch(() => {})
          await page.waitForTimeout(settle)
          const after = await page.evaluate(() => window.focused())
          results.push({ case: `${label} ${name}`, after })
          if (!expected.test(after)) failures.push(`${label} ${name}: focus is ${after}`)
        }
        const palette = page.getByRole('dialog', { name: 'go to a page or search' })
        const input = page.getByRole('combobox', { name: 'page or search text' })
        const pressPalette = async () => {
          await page.keyboard.press(await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
          await input.and(page.locator(':focus')).waitFor()
        }
        const openPalette = async () => {
          await page.getByRole('link', { name: 'open /tasks' }).focus()
          await pressPalette()
        }
        // The palette's own close returns focus to the element that opened it.
        slow = false
        await page.goto(base + '/?id=tasks')
        await openPalette()
        await page.keyboard.press('Escape')
        await palette.waitFor({ state: 'detached' })
        await rest('palette escape', /^page a "open \/tasks"$/)
        // ⌘K over an open menu closes the menu; the palette's opener is the menu's trigger, not the closed menu's item.
        await page.goto(base + '/tasks')
        await page.locator('[data-task-view-trigger]').focus()
        await page.keyboard.press('Enter')
        await page.getByRole('menu', { name: 'ticket views' }).waitFor()
        await pressPalette()
        await page.keyboard.press('Escape')
        await palette.waitFor({ state: 'detached' })
        await rest('palette escape over a menu', /^page button "view: active"$/)
        // A tooltip's trigger is marked open too, but it is not the opener: the pointer rests on the search button
        // while focus is on a nav link.
        if (!touch) {
          await page.goto(base + '/activity')
          const link = page.locator('#site-nav').getByRole('link', { name: 'tasks', exact: true })
          await link.focus()
          await page.getByRole('button', { name: 'go to a page or search' }).hover()
          await page.getByRole('tooltip').waitFor()
          await pressPalette()
          await page.keyboard.press('Escape')
          await palette.waitFor({ state: 'detached' })
          await rest('palette escape with a tooltip open', /^shell a "tasks"$/)
        }
        // A pick does not hand focus back to its opener on the page it leaves; the skeleton takes it from the body.
        await run('palette pick', '/?id=tasks', async () => {
          await openPalette()
          await page.keyboard.type('activity')
          await page.getByRole('option', { name: /^activity/ }).waitFor()
          await page.keyboard.press('Enter')
        }, /^skeleton h1 "activity"$/, /^page h1 "activity"$/)
        // Back and Forward to another page end on its heading, slow or not.
        slow = false
        await page.goto(base + '/activity')
        await page.locator('#site-nav a[href="/tasks"]').evaluate((link) => link.click())
        await page.waitForURL('**/tasks')
        await rest('push', /^page h1 "tasks"$/)
        slow = true
        await page.goBack()
        await rest('slow back', /^page h1 "activity"$/)
        slow = false
        await page.goForward()
        await rest('forward', /^page h1 "tasks"$/)
        // The board editor's chunk loads on first use; its title and canvas mount after the scene loads.
        await run('slow board', '/board', async () => {
          await page.getByRole('link', { name: boardTitle }).focus()
          await page.keyboard.press('Enter')
        }, /^skeleton h1 "board"$/)
        // Then the shell lands on the editor's title, and the scene load moves focus on to the canvas.
        await page.locator('.board-editor').waitFor()
        await rest('board loaded', /^page canvas$/, 1500)
        // A drawing key right after a direct load reaches the canvas: r picks the rectangle tool.
        slow = false
        await page.goto(`${base}/board/${board}`)
        await page.locator('.board-editor .excalidraw').waitFor()
        await page.keyboard.press('r')
        const tool = await page.locator('.excalidraw input[name="editor-current-shape"]:checked').getAttribute('data-testid').catch(() => 'none')
        results.push({ case: `${label} r after board load`, after: tool })
        if (tool !== 'toolbar-rectangle') failures.push(`${label} r after board load: tool is ${tool}`)
        // A palette opened while the board loads keeps focus and every typed key when the editor mounts.
        slow = false
        await page.goto(base + '/board')
        await page.getByRole('link', { name: boardTitle }).waitFor()
        slow = true
        await page.getByRole('link', { name: boardTitle }).focus()
        await page.keyboard.press('Enter')
        await page.locator('.board-loading').waitFor()
        await pressPalette()
        await page.keyboard.type('artifacts sea')
        await page.locator('.board-editor').waitFor()
        await page.waitForTimeout(1500)
        await page.keyboard.type('rch')
        const typed = await page.evaluate(() => `${document.activeElement?.getAttribute('role') ?? window.focused()} = ${document.activeElement?.value}`)
        results.push({ case: `${label} palette during board load`, after: typed })
        if (typed !== 'combobox = artifacts search') failures.push(`${label} palette during board load: ${typed}`)
        // Its opener (the body) is gone, so Escape lands on the loaded board's canvas, where a drawing key works.
        await page.keyboard.press('Escape')
        await palette.waitFor({ state: 'detached' })
        await rest('palette escape after board load', /^page canvas$/)
        await page.keyboard.press('r')
        const drawn = await page.locator('.excalidraw input[name="editor-current-shape"]:checked').getAttribute('data-testid').catch(() => 'none')
        results.push({ case: `${label} r after palette escape on a board`, after: drawn })
        if (drawn !== 'toolbar-rectangle') failures.push(`${label} r after palette escape on a board: tool is ${drawn}`)
        // A second Enter just after a pick must not open the old page's opener (a board row). Here the palette's exit
        // ends about 30 ms after the pick and the skeleton takes focus at about 180 ms; the Enter lands between them.
        slow = false
        await page.goto(base + '/board')
        slow = true
        await page.getByRole('link', { name: boardTitle }).focus()
        await pressPalette()
        await page.keyboard.type('activity')
        await page.getByRole('option', { name: /^activity/ }).waitFor()
        await page.keyboard.press('Enter')
        await page.waitForTimeout(100)
        await page.keyboard.press('Enter')
        await page.waitForURL('**/activity').catch(() => {})
        await rest('palette pick, second enter', /^page h1 "activity"$/, 1500)
        if (!page.url().endsWith('/activity')) failures.push(`${label} palette pick, second enter: url is ${page.url()}`)
        slow = false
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
assert.equal(failures.join('\n'), '', 'focus in the hidden page moves to the skeleton heading; focus in the shell stays')
