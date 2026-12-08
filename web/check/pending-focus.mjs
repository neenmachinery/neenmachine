// After `bun run build`, run `node check/pending-focus.mjs [shots-dir]`. Starts and stops its own Vite preview.
// A slow route shows the pending skeleton, which hides the current page. Focus inside that page moves to the
// skeleton's heading, then to the new page's heading on commit; focus outside the page (shell, nav) stays put.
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
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`

// The focused element, named by tag, nearest region and text.
const focused = () => {
  const el = document.activeElement
  if (!el || el === document.body) return 'body'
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
          if (route.request().method() !== 'GET') return route.abort()
          if (pathname === '/api/services') return route.fulfill({ json: services })
          if (slow) await new Promise((resolve) => setTimeout(resolve, loader))
          return route.fulfill({ json: pathname === '/tasks/api/changes' ? { items: [], next_cursor: 0, has_more: false } : empty })
        })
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
