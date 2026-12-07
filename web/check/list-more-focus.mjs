// Local browser check against a built Vite preview (see header-width.mjs for Playwright setup):
// node web/check/list-more-focus.mjs http://localhost:4173
// Each load-more list has three pages. Per list: a failed load keeps focus on its retry; a double press while busy
// sends one request; each load (middle page, then last page) moves focus to the first new row, never to the body.
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const per = 3
const at = (n) => new Date(Date.UTC(2026, 11, 7, 12, 0) - n * 60_000).toISOString()
const author = { name: 'ux test', login: null }
const project = (n) => ({
  id: n.toString(16).padStart(32, '0'), key: `UX${n}`, name: `project ${n}`, description: '', archived: false, version: 1,
  ticket_count: 0, open_ticket_count: 0, doc_count: 0, arc_count: 0,
  created_at: at(n), updated_at: at(n), created_by: author, updated_by: author,
})
const event = (n) => ({ id: n + 1, source: 'github', kind: 'pr_opened', title: `event ${n}`, url: null, scope: null, actor: null, occurred_at: at(n) })
const board = (n) => ({ id: `board-${n}`, title: `board ${n}`, revision: 1, updated_at: at(n) })
const range = (start) => Array.from({ length: per }, (_, i) => start + i)

// `page(url)` answers a list request with its page index (0-2) and body. `row(n)` is the focused row's identity.
const lists = {
  tasks: {
    path: '/tasks?view=projects', button: /^show more/, list: '/tasks/api/projects',
    page(url) {
      const offset = Number(url.searchParams.get('offset') ?? 0)
      return [offset / per, { items: range(offset).map(project), total: per * 3, limit: 50, offset }]
    },
    row: (n) => `UX${n}`,
  },
  activity: {
    path: '/activity', button: 'show older', list: '/activity/api/events',
    page(url) {
      const index = Number(url.searchParams.get('before') ?? 0)
      return [index, { events: range(index * per).map(event), next: index < 2 ? String(index + 1) : null }]
    },
    row: (n) => String(n + 1),
  },
  boards: {
    path: '/board', button: 'older boards', list: '/board/api/boards',
    page(url) {
      const offset = Number(url.searchParams.get('offset') ?? 0)
      return [offset / per, { items: range(offset).map(board), total: per * 3, limit: 50, offset }]
    },
    row: (n) => `/board/board-${n}`,
  },
}
const fixtures = {
  '/api/services': { services: [] },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
  '/activity/api/sources': {
    sources: ['github', 'linear', 'neenmachine'].map(name => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: ['pr_opened'], linear: [], neenmachine: [] },
  },
}

const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [name, spec] of Object.entries(lists)) {
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
      const later = [] // list requests after the first page
      let fail = false
      let hold = null
      await page.route('**/api/**', async route => {
        const request = route.request()
        if (request.method() !== 'GET') return route.abort()
        const url = new URL(request.url())
        if (url.pathname !== spec.list) return route.fulfill({ json: fixtures[url.pathname] ?? {} })
        const [index, json] = spec.page(url)
        if (index === 0) return route.fulfill({ json })
        later.push(index)
        if (fail) return route.fulfill({ status: 503, json: { detail: 'unavailable' } })
        if (hold) await hold
        return route.fulfill({ json })
      })
      const focus = () => page.evaluate(async () => {
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        const active = document.activeElement
        return active === document.body ? 'BODY' : active.dataset.id ?? active.getAttribute('href') ?? active.textContent.trim()
      })
      const check = (label, actual, expected) => {
        if (actual !== expected) failures.push(`${engine} ${name} ${label}: expected ${expected}, got ${actual}`)
      }
      try {
        await page.goto(base + spec.path)
        const more = page.getByRole('button', { name: spec.button })
        await more.focus()

        fail = true
        await page.keyboard.press('Enter')
        await page.getByRole('button', { name: 'retry', exact: true }).waitFor()
        check('failure: focus', await focus(), 'retry')
        check('failure: requests', later.length, 1)

        fail = false
        let release
        hold = new Promise(resolve => { release = resolve })
        await page.keyboard.press('Enter')
        await page.waitForFunction(() => document.activeElement?.getAttribute('aria-disabled') === 'true')
        await page.keyboard.press('Enter')
        check('busy: requests', later.length, 2)
        release()
        hold = null
        await page.waitForFunction(() => document.activeElement?.getAttribute('aria-disabled') !== 'true')
        check('middle page: focus', await focus(), spec.row(per))
        check('middle page: requests', later.length, 2)

        await more.focus()
        await page.keyboard.press('Enter')
        await more.waitFor({ state: 'detached' })
        check('last page: focus', await focus(), spec.row(per * 2))
        check('last page: requests', later.length, 3)
      } catch (error) {
        failures.push(`${engine} ${name}: ${error.message.split('\n')[0]}`)
      } finally {
        await page.close()
      }
    }
  } finally {
    await browser.close()
  }
}
assert.equal(failures.join('\n'), '', 'each load-more list keeps focus off the body and moves it to the first new row')
console.log('list-more focus: tasks, activity, boards pass in chromium and webkit')
