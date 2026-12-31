// Local browser check. Run against a built Vite preview using an existing Playwright installation:
// PLAYWRIGHT=/path/to/playwright/index.js node web/check/header-width.mjs http://localhost:4173
import assert from 'node:assert/strict'
import { join } from 'node:path'
import { mkdir } from 'node:fs/promises'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const shots = process.env.SHOTS
if (shots) await mkdir(shots, { recursive: true })
const path = ['alpha-planning', 'bravo-drafts', 'charlie-notes', 'delta-legal', 'echo-final-approval'].map((suffix, i) => ({
  id: `folder-${i + 1}`, name: `uxtest-shared-workspace-for-polish-round-nine-${suffix}`,
}))
const file = {
  id: 'sample', name: 'review.txt', kind: 'text', mime: 'text/plain', size: 12, sha256: '0'.repeat(64),
  created_at: '2026-12-02T06:00:00Z', folder_id: path.at(-1).id, folder_path: path,
  raw_url: '/artifacts/api/files/sample/raw', download_url: '/artifacts/api/files/sample/raw?download=1',
}
const event = { id: 1, source: 'neenmachine', kind: 'artifact_uploaded', title: 'uploaded review.txt', url: null, occurred_at: file.created_at }
const fixtures = {
  '/api/services': { checked_at: file.created_at, revision: 'fixture', error: null, storage: null, services: [] },
  '/artifacts/api/limits': { max_bytes: 1048576 },
  '/activity/api/sources': {
    sources: ['github', 'linear', 'neenmachine', 'slack', 'email', 'calendar'].map(name => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: [], linear: [], neenmachine: ['artifact_uploaded'], slack: [], email: [], calendar: [] },
  },
  '/activity/api/events': { events: [event], next: null },
  '/activity/api/events/1/detail': { event, error: null, detail: { type: 'neenmachine', artifact_id: file.id } },
  '/artifacts/api/files/sample': file,
}
async function stub(route) {
  if (route.request().method() !== 'GET') return route.abort()
  const url = new URL(route.request().url())
  if (url.pathname === file.raw_url) return route.fulfill({ body: 'sample text\n', contentType: 'text/plain' })
  if (url.pathname === '/artifacts/api/files') {
    const depth = path.findIndex(({ id }) => id === url.searchParams.get('folder')) + 1
    return route.fulfill({ json: { path: path.slice(0, depth), folders: [], items: [file], total: 1 } })
  }
  return route.fulfill({ json: fixtures[url.pathname] ?? {} })
}

// Header table: the fine-pointer transition, the touch wrap, and more/less room on both sides.
const widths = [[390, 844, true], [900, 1200, true], [1024, 768, true], [1112, 834, true],
  [1180, 820, true], [1280, 900, false], [1440, 900, false], [1600, 900, false], [1920, 900, false]]
const failures = []
function check(name, fn) {
  try { fn(); console.log(`ok ${name}`) }
  catch (error) {
    if (error.code !== 'ERR_ASSERTION') throw error
    failures.push(name); console.log(`FAIL ${name}: ${error.message}`)
  }
}

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [width, height, hasTouch] of widths) {
      const context = await browser.newContext({ viewport: { width, height }, hasTouch, serviceWorkers: 'block' })
      const page = await context.newPage()
      try {
        await context.route('**/api/**', stub)
        if ([390, 1440, 1920].includes(width)) {
          await page.goto(base)
          const header = page.locator('main header').filter({ has: page.getByRole('heading', { name: 'Home', exact: true }) })
          const title = header.getByRole('heading')
          const action = header.getByRole('button', { name: 'Refresh', exact: true })
          await action.waitFor({ timeout: 5000 })
          await page.evaluate(() => document.fonts.ready)
          const type = await title.evaluate(el => {
            const { fontFamily, fontSize, lineHeight, letterSpacing } = getComputedStyle(el)
            return [fontFamily, parseFloat(fontSize), parseFloat(lineHeight), parseFloat(letterSpacing)]
          })
          const [h, a] = await Promise.all([title.boundingBox(), action.boundingBox()])
          check(`${engine} ${width} PageHeader`, () => {
            const size = width === 390 ? 21 : 26
            const target = width === 390 ? 44 : 40
            assert.match(type[0], /^"?Community Sans"?, "?Ioskeley Mono"?,/)
            assert.equal(type[1], size)
            assert.equal(type[2], width === 390 ? 23 : 28)
            assert.ok(Math.abs(type[3] + size * 0.01) < 0.001, `tracking is ${type[3]}px`)
            assert.ok(a.width >= target && a.height >= target && a.x >= h.x + h.width && a.x + a.width <= width)
            assert.ok(Math.abs(h.y + h.height / 2 - a.y - a.height / 2) <= 1, 'action centers on the first title line')
          })
        }
        for (const depth of [1, 3, 5]) {
          await page.goto(`${base}/artifacts?folder=${path[depth - 1].id}`)
          const current = page.locator('.crumbs').getByRole('link', { name: path[depth - 1].name, exact: true })
          await current.waitFor()
          const data = await current.evaluate(el => {
            const header = el.closest('.artifact-toolbar'), crumbs = el.closest('.crumbs')
            const visible = a => a.getClientRects().length && getComputedStyle(a).visibility === 'visible'
            return {
              current: [el.clientWidth, el.scrollWidth],
              labels: [...crumbs.querySelectorAll('a:not([aria-current])')].filter(visible)
                .filter(a => a.scrollWidth > a.clientWidth + 1).map(a => a.textContent),
              controls: [...header.querySelectorAll('a, button, input:not([type=file])')].filter(visible).flatMap(a => {
                const r = a.getBoundingClientRect(), hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)
                return a.contains(hit) ? [] : [a.getAttribute('aria-label') ?? a.textContent]
              }),
            }
          })
          check(`${engine} ${width} ${hasTouch ? 'touch' : 'fine'} depth ${depth}`, () => {
            if (width === 1280) assert.ok(data.current[0] + 1 >= data.current[1], `current label clips: box ${data.current[0]}px, text ${data.current[1]}px`)
            assert.deepEqual(data.labels, [], 'visible parents must be whole labels')
            assert.deepEqual(data.controls, [], 'visible header controls must be hit-testable')
          })
          if (shots && engine === 'chromium' && depth === 5 && [1024, 1280].includes(width)) {
            await page.locator('.artifact-toolbar').screenshot({ path: join(shots, `nm-ux-r9-header-${width}.png`) })
          }
        }
        if (![390, 900].includes(width)) continue
        await page.goto(`${base}/activity?id=1`)
        const where = page.locator('.event-detail p').filter({ has: page.getByRole('link', { name: path.at(-1).name, exact: true }) })
        await where.getByRole('link', { name: path.at(-1).name }).waitFor()
        const data = await where.evaluate(el => {
          const links = [...el.querySelectorAll('a')], start = links[0].getClientRects()[0], end = links.at(-1).getClientRects()[0]
          return { inset: Math.round(start.left - el.getBoundingClientRect().left), rowDelta: Math.round(end.top - start.top) }
        })
        check(`${engine} ${width} touch activity path`, () => {
          assert.ok(data.inset >= -1 && data.rowDelta > 0, `path must start inside its column and wrap: ${JSON.stringify(data)}`)
        })
        if (shots && engine === 'chromium') await where.screenshot({ path: join(shots, `nm-ux-r9-activity-${width}.png`) })
      } finally { await context.close() }
    }
  } finally { await browser.close() }
}
assert.deepEqual(failures, [], `${failures.length} browser rows failed`)
