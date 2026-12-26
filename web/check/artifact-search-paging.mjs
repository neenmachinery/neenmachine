// Local browser check against a built Vite preview (see header-width.mjs for Playwright setup):
// node web/check/artifact-search-paging.mjs http://localhost:4173
// A search everywhere with more matching folders than one page (59 folders, 120 files, pages of 50):
// the Folders group counts every matching folder, not the loaded ones, and a deep link to a file of the first page
// shows that file's row current and in view, so ArrowUp selects the file above it; a deep link to a folder of a later page
// shows it too, one to a loaded folder loads nothing more, and scrolling only appends rows below the reader.
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const at = '2026-12-02T06:00:00Z'
const pad = (n) => String(n).padStart(3, '0')
const folders = Array.from({ length: 59 }, (_, n) => ({ id: `f${pad(n)}`, name: `tmp folder ${pad(n)}`, parent_id: null, created_at: at, folder_path: [] }))
const files = Array.from({ length: 120 }, (_, n) => ({
  id: `file-${pad(n)}`, name: `tmp file ${pad(n)}.txt`, kind: 'text', mime: 'text/plain', size: 3, sha256: '0'.repeat(64),
  created_at: at, folder_id: null, folder_path: [], raw_url: `/artifacts/api/files/file-${pad(n)}/raw`, download_url: `/artifacts/api/files/file-${pad(n)}/raw?download=1`,
}))
const fixtures = {
  '/api/services': { checked_at: at, revision: 'fixture', error: null, storage: null, services: [] },
  '/artifacts/api/limits': { max_bytes: 1048576 },
}
let requests = 0
async function stub(route) {
  if (route.request().method() !== 'GET') return route.abort()
  const url = new URL(route.request().url())
  const file = files.find(({ id }) => url.pathname.startsWith(`/artifacts/api/files/${id}`))
  if (file && url.pathname.endsWith('/raw')) return route.fulfill({ body: 'tmp', contentType: 'text/plain' })
  if (file) return route.fulfill({ json: file })
  if (url.pathname === '/artifacts/api/files') {
    requests++
    const offset = Number(url.searchParams.get('offset') ?? 0), limit = Number(url.searchParams.get('limit') ?? 50)
    return route.fulfill({ json: { path: [], folders: folders.slice(offset, offset + limit), folder_total: folders.length,
      items: files.slice(offset, offset + limit), total: files.length } })
  }
  return route.fulfill({ json: fixtures[url.pathname] ?? {} })
}

const failures = []
function check(name, fn) {
  try { fn(); console.log(`ok ${name}`) }
  catch (error) {
    if (error.code !== 'ERR_ASSERTION') throw error
    failures.push(name); console.log(`FAIL ${name}: ${error.message}`)
  }
}

const target = files[3].id
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [width, height] of [[1440, 900], [390, 844]]) {
      const context = await browser.newContext({ viewport: { width, height }, serviceWorkers: 'block', reducedMotion: 'reduce' })
      const page = await context.newPage()
      try {
        await context.route('**/api/**', stub)
        await page.goto(`${base}/artifacts?q=tmp&everywhere=1`)
        await page.locator('.list-column li [data-id="folder-f000"]').waitFor()
        const header = await page.locator('.list-column h2.group-label').first().textContent()
        check(`${engine} ${width} folders group counts every match`, () => assert.equal(header?.trim(), 'folders 59'))

        if (width === 1440) {
          const ids = () => page.evaluate(() => [...document.querySelectorAll('.list-column li [data-id]')].map((row) => row.dataset.id))
          const before = await ids()
          const scroller = page.locator('.list-column')
          for (let i = 0; i < 20 && (await ids()).length < folders.length + files.length; i++) {
            await scroller.evaluate((el) => { el.scrollTop = el.scrollHeight })
            await page.waitForTimeout(200)
          }
          const after = await ids()
          check(`${engine} ${width} scroll only appends rows`, () => {
            assert.deepEqual(after.slice(0, before.length), before)
            assert.deepEqual(after, [...folders.map(({ id }) => `folder-${id}`), ...files.map(({ id }) => id)])
          })
        }

        const open = async (id) => {
          requests = 0
          await page.goto(`${base}/artifacts?q=tmp&everywhere=1&id=${id}`)
          await page.locator('.list-column li [data-id="folder-f000"]').waitFor({ state: 'attached' })
          await page.waitForTimeout(1000)
          return page.evaluate((id) => {
            const row = document.querySelector(`.list-column li [data-id="${id}"]`)
            const box = row?.getBoundingClientRect(), list = document.querySelector('.list-column')?.getBoundingClientRect()
            return { present: !!row, current: !!row?.closest('[data-current]'), inView: !!box && !!list && box.top >= list.top && box.bottom <= list.bottom }
          }, id)
        }
        const shown = { present: true, current: true, inView: true }
        const laterFolder = await open('folder-f055')
        check(`${engine} ${width} deep link: folder of a later page is present, current, and in view`, () => assert.deepEqual(laterFolder, shown))
        const loadedFolder = await open('folder-f010')
        check(`${engine} ${width} deep link: a loaded folder loads one page`, () => {
          assert.deepEqual(loadedFolder, shown)
          assert.equal(requests, 1)
        })
        const state = await open(target)
        check(`${engine} ${width} deep link: selected file row is present, current, and in view`, () => assert.deepEqual(state, shown))
        if (width !== 1440) continue
        await page.keyboard.press('ArrowUp')
        await page.waitForTimeout(300)
        const id = await page.evaluate(() => new URLSearchParams(location.search).get('id'))
        check(`${engine} ${width} deep link: ArrowUp selects the file above`, () => assert.equal(id, files[2].id))
      } finally {
        await context.close()
      }
    }
  } finally {
    await browser.close()
  }
}
if (failures.length) {
  console.log(`${failures.length} failed`)
  process.exit(1)
}
