// Run only against the built app, never the dev server.

// bunx vite preview --host 127.0.0.1 --port 4186 --strictPort
// node check/slice-6-live.mjs local http://127.0.0.1:4186
// node check/slice-6-live.mjs live "$ORIGIN" "$EXPECTED_FULL_SHA"
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'

const [mode, value, expected, ...extra] = process.argv.slice(2)
const origin = new URL(value)
assert.equal(value, origin.origin, 'pass an origin, without credentials or path')
assert.ok(!extra.length && (mode === 'local' && !expected && origin.protocol === 'http:' && origin.hostname === '127.0.0.1' ||
  mode === 'live' && origin.protocol === 'https:' && /^[0-9a-f]{40}$/.test(expected ?? '')), 'usage: {local|live} ORIGIN [FULL_SHA]')
const web = fileURLToPath(new URL('..', import.meta.url))
const git = (...args) => execFileSync('git', args, { encoding: 'utf8', cwd: web }).trim()
assert.equal(git('cat-file', '-t', 'HEAD:web/check/slice-6-live.mjs'), 'blob', 'run the committed gate')
assert.equal(git('status', '--porcelain'), '', 'the checkout must be clean before any request')
const head = git('rev-parse', 'HEAD')
if (mode === 'live') {
  assert.equal(head, expected, 'checkout HEAD must equal the expected full revision before any request')
  const response = await fetch(new URL('/api/services', origin), { redirect: 'error', signal: AbortSignal.timeout(5000) })
  assert.ok(response.ok, 'cannot verify deployed revision')
  const { revision, error } = await response.json()
  assert.ok(!error && (revision === expected || revision === expected.slice(0, 7)), 'deployed revision mismatch')
}
console.log(`${mode}: ${head}`)

const timestamp = new Date().toISOString()
const file = { id: 'slice6fixture', name: 'slice-6 fixture.bin', kind: 'other', size: 8, sha256: '0'.repeat(64),
  created_at: timestamp, folder_id: null, raw_url: '/artifacts/api/fixtures/raw', download_url: '/artifacts/api/fixtures/raw' }
const paged = { items: [], offset: 0, limit: 50, total: 0, next_cursor: null }
const api = new Map([
  ['/api/services', { revision: head, checked_at: timestamp, storage: {}, services: [
    { name: 'slice-6 fixture service', route: '/hello', health: { state: 'up', latency_ms: 2, detail: null }, schedule: [] },
  ] }],
  ['/hello/api/status', { server_time: timestamp, last_run: null }],
  ['/artifacts/api/pages', []],
  ['/artifacts/api/limits', { max_bytes: 1024 }],
  ['/artifacts/api/files', { folders: [], path: [], items: [file], total: 1 }],
  [`/artifacts/api/files/${file.id}`, file],
  ['/relay/api/admin/messages', paged],
  ['/tasks/api/projects', paged],
  ['/tasks/api/tickets', paged],
])

async function check(browser, width, colorScheme) {
  const phone = width < 700
  const context = await browser.newContext({ viewport: { width, height: phone ? 844 : 900 }, isMobile: phone,
    hasTouch: phone, colorScheme, reducedMotion: 'reduce', serviceWorkers: 'allow' })
  const holds = new Map(), hits = new Map(), violations = [], exceptions = []
  const hold = (key) => {
    const { promise, resolve } = Promise.withResolvers()
    assert.ok(!holds.has(key), `already holding ${key}`)
    holds.set(key, { promise, release: () => { holds.delete(key); resolve() } })
    return holds.get(key).release
  }
  const count = (key) => hits.get(key) ?? 0
  try {
    // No live data besides the revision read. Hold real static assets; fulfill only browser-local GET fixtures.
    await context.route('**/*', async (route) => {
      const request = route.request()
      const url = new URL(request.url())
      if (request.method() !== 'GET' || url.origin !== origin.origin) {
        violations.push(request.method())
        return route.abort()
      }
      const { pathname } = url
      const key = /^\/assets\/(dashboard|relay|pages|tasks)-.*\.js$/.exec(pathname)?.[1] ?? pathname
      await holds.get(key)?.promise
      if (/(^|\/)api(\/|$)/.test(pathname)) {
        violations.push('API request escaped the fixture')
        return route.abort()
      }
      return route.continue()
    })
    // WebKit can fail an intercepted fetch before dispatch with an active worker.
    // As in the slice-5 gate, bridge API fixtures only; hashed chunks and SW are real.
    await context.exposeBinding('slice6Read', async (_source, path) => {
      hits.set(path, count(path) + 1)
      await holds.get(path)?.promise
      return api.get(path)
    })
    await context.addInitScript(() => {
      const fetchStatic = window.fetch.bind(window)
      window.fetch = async (input, init) => {
        const request = new Request(input, init)
        const url = new URL(request.url)
        if (request.method !== 'GET' || url.origin !== location.origin) throw new Error('slice-6 gate permits only same-origin GET')
        if (!/(^|\/)api(\/|$)/.test(url.pathname)) return fetchStatic(request, { redirect: 'error' })
        if (!navigator.onLine) throw new TypeError('fixture offline')
        request.signal.throwIfAborted()
        const read = window.slice6Read(url.pathname)
        if (url.pathname === '/artifacts/api/files/slice6fixture') window.slice6MetadataObserved = true
        const payload = await read
        request.signal.throwIfAborted()
        return payload === undefined ? Response.json({}, { status: 404 }) : Response.json(payload)
      }
    })
    const page = await context.newPage()
    page.setDefaultTimeout(4000)
    page.on('pageerror', (error) => exceptions.push(error.message))
    page.on('request', (request) => {
      const module = /^\/assets\/(dashboard|relay)-.*\.js$/.exec(new URL(request.url()).pathname)?.[1]
      if (module) hits.set(module, count(module) + 1)
    })
    const nav = (name) => page.locator('#site-nav').getByRole('link', { name, exact: true })
    const brand = page.locator('.brand')
    const go = async (name, keyboard = false) => {
      if (name === 'home') { await brand.click(); return }
      if (phone) await page.getByRole('button', { name: 'open menu' }).click()
      if (keyboard) await nav(name).press('Enter')
      else await nav(name).click()
    }
    const heading = (name) => page.getByRole('heading', { name, exact: true, level: 1 })
    const shape = (name) => page.locator(`.skeleton-body[data-shape="${name}"]:visible`)
    const geometry = async (name, kind) => {
      const body = shape(kind)
      await body.waitFor()
      await heading(name).waitFor()
      await brand.waitFor()
      const facts = await body.evaluate((el) => {
        const rows = [...el.querySelectorAll('.skeleton-row')]
        const box = el.getBoundingClientRect()
        const css = getComputedStyle(el)
        const count = el.closest('main').querySelectorAll('[role=status]').length
        return { hidden: el.getAttribute('aria-hidden'), rows: rows.length, count,
          height: rows[0].getBoundingClientRect().height,
          expectedHeight: parseFloat(css.getPropertyValue(el.dataset.layout === 'columns' ? '--control' : '--row-height')) + (el.dataset.shape === 'chat' ? 12 : 0),
          themed: getComputedStyle(rows[0].querySelector('i')).backgroundColor === getComputedStyle(el.closest('main').querySelector('header')).borderBottomColor,
          motion: [el, ...el.querySelectorAll('*')].some((node) => getComputedStyle(node).animationName !== 'none'),
          controls: el.querySelectorAll('a,button,input,select,textarea,[tabindex]').length,
          fits: box.width > 0 && box.right <= innerWidth && document.documentElement.scrollWidth === innerWidth,
          layout: el.dataset.layout, header: el.closest('main').querySelector('header').getBoundingClientRect().toJSON(),
        }
      })
      assert.deepEqual({ ...facts, header: undefined }, { hidden: 'true', rows: 8, count: 1,
        height: facts.expectedHeight, expectedHeight: facts.expectedHeight, themed: true, motion: false, controls: 0, fits: true,
        layout: kind === 'finder' && !phone ? 'columns' : 'list', header: undefined }, `${name} skeleton geometry`)
      return facts.header
    }
    const visible = async (loc) => loc.waitFor()
    const row = page.getByText('slice-6 fixture service', { exact: true })
    const homeRead = hold('/api/services')
    // Cold document hydration plus the transition from the Home module to the held Query read.
    const homeModule = hold('dashboard')
    await page.goto(`${origin.origin}/`, { waitUntil: 'domcontentloaded' })
    const homeHeader = await geometry('home', 'home')
    await page.waitForFunction(() => navigator.serviceWorker.controller?.state === 'activated')
    homeModule()
    try { await visible(page.getByRole('button', { name: 'checking…' })) }
    catch (error) {
      throw new Error(`Home did not reach its Query pending state: ${await page.locator('main').innerText()}; reads=${count('/api/services')}; module=${count('dashboard')}`, { cause: error })
    }
    assert.deepEqual(await geometry('home', 'home'), homeHeader)
    homeRead()
    await visible(row)

    // Drive exactly 79/80 ms in the browser while real network dispatch is held outside its clock.
    const at = new Date('2030-01-01T00:00:00Z')
    await page.clock.install({ time: at })
    await page.clock.pauseAt(new Date(+at + 1000))
    const events = async (name, enter) => page.evaluate(([target, enter]) => {
      const link = document.querySelector(`#site-nav a[href="/${target}"]`)
      link.dispatchEvent(new PointerEvent(enter ? 'pointerover' : 'pointerout', { bubbles: true, pointerType: 'mouse' }))
    }, [name, enter])
    const relayModule = hold('relay')
    const relayRead = hold('/relay/api/admin/messages')
    await events('relay', true)
    await page.clock.runFor(79)
    assert.equal(count('relay'), 0, 'no request before 80 ms')
    await events('relay', false)
    await page.clock.runFor(80)
    assert.equal(count('relay'), 0, 'leave before deadline must not request the module')
    if (phone) await page.evaluate(() => document.querySelector('.menu-button').click())
    if (phone) await page.clock.runFor(16)
    await nav('relay').waitFor()
    assert.equal(await page.locator('#site-nav a[href="/"]:visible').count(), 0, 'Home must not appear in #site-nav; the brand is the only Home link')
    await page.evaluate(() => document.querySelector('#site-nav a[href="/relay"]').focus())
    await events('relay', true)
    await page.clock.runFor(79)
    await events('relay', false)
    const started = page.waitForRequest((req) => /\/assets\/relay-.*\.js$/.test(req.url()))
    await page.clock.runFor(1)
    await started
    await page.clock.resume()
    // Observe the first visible paint, even if WebKit dispatches a chunk outside interception.
    const paint = page.evaluate(() => new Promise((resolve) => {
      document.addEventListener('click', () => {
        const start = performance.now()
        const frame = () => {
          const skeleton = document.querySelector('[data-shape="chat"]')
          if (skeleton?.getBoundingClientRect().width) resolve(performance.now() - start)
          else if (performance.now() - start < 1000) requestAnimationFrame(frame)
          else resolve(Infinity)
        }
        requestAnimationFrame(frame)
      }, { once: true, capture: true })
    }))
    await page.keyboard.press('Enter')
    await geometry('relay', 'chat')
    const relayPaint = await paint
    assert.ok(relayPaint < 100, `pending route painted in ${relayPaint} ms`)
    relayModule()
    await visible(page.getByRole('button', { name: 'messages', exact: true }))
    await geometry('relay', 'chat')
    assert.equal(await heading('relay').evaluate((el) => document.activeElement === el), true, 'keyboard focuses completed destination heading')
    relayRead()
    await shape('chat').waitFor({ state: 'hidden' })
    assert.equal(count('relay'), 1, 'navigation reuses the started import after blur')

    // History revisits Home while offline: its module and existing Query snapshot are both resident.
    await context.setOffline(true)
    await page.goBack()
    await visible(row)
    assert.equal(await shape('home').count(), 0)
    assert.equal(count('dashboard'), 1)
    await context.setOffline(false)
    await page.goForward()
    await heading('relay').waitFor()
    assert.equal(count('relay'), 1)

    // Hold loader/query data independently from imports; these routes must have the same geometry at both stages.
    const listRead = hold('/artifacts/api/pages')
    await go('pages')
    await geometry('pages', 'list-detail')
    listRead()
    await shape('list-detail').waitFor({ state: 'hidden' })
    const limits = hold('/artifacts/api/limits')
    const files = hold('/artifacts/api/files')
    await go('artifacts', true)
    const artifactHeader = await geometry('artifacts', 'finder')
    limits()
    await page.waitForFunction(() => !document.querySelector('.route-pending'))
    assert.deepEqual(await geometry('artifacts', 'finder'), artifactHeader)
    files()
    await visible(page.getByText(file.name, { exact: true }))
    await page.waitForFunction(() => document.activeElement === document.querySelector('main.artifacts:not(.skeleton-page) h1'))
    if (phone) {
      const metadata = `/artifacts/api/files/${file.id}`
      const detail = page.getByRole('link', { name: file.name, exact: true })
      const detailRead = hold(metadata)
      await detail.focus()
      await detail.evaluate((el) => el.dispatchEvent(new PointerEvent('pointerover', { bubbles: true, pointerType: 'mouse' })))
      await page.waitForFunction(() => window.slice6MetadataObserved === true)
      assert.equal(count('/artifacts/api/fixtures/raw'), 0, 'row intent fetches metadata, not a preview')
      await detail.press('Enter')
      await visible(page.locator('.detail-panel').getByRole('heading', { name: file.name }))
      assert.equal(count(metadata), 1, 'selection uses the same pending metadata read')
      detailRead()
      await page.getByRole('button', { name: 'close preview' }).click()
    }
    const projects = hold('/tasks/api/projects')
    await go('tasks')
    await geometry('tasks', 'tasks')
    projects()
    await shape('tasks').waitFor({ state: 'hidden' })
    if (phone) {
      // A row that leaves the tree with its pointer observer still active loses its timer.
      const metadata = `/artifacts/api/files/${file.id}`
      await go('artifacts')
      await visible(page.getByText(file.name, { exact: true }))
      await page.clock.pauseAt(new Date(await page.evaluate(() => Date.now()) + 1000))
      const before = count(metadata)
      await page.evaluate((id) => {
        document.querySelector(`[data-id="${id}"]`).dispatchEvent(new PointerEvent('pointerover', { bubbles: true, pointerType: 'mouse' }))
        // Strip view-transition scheduling from the unmount check, not the real navigation tests.
        document.startViewTransition = undefined
        document.querySelector('.brand').click()
      }, file.id)
      await page.locator(`[data-id="${file.id}"]`).waitFor({ state: 'detached' })
      await page.clock.runFor(80)
      await page.clock.resume()
      assert.equal(count(metadata), before, 'row unmount clears pending intent without leave or blur')
    }
    // A new document on a non-Home route has no resident Home module to mask lost brand intent.
    await page.goto(`${origin.origin}/hello`)
    await heading('hello').waitFor()
    await page.waitForFunction(() => navigator.serviceWorker.controller?.state === 'activated')
    assert.equal(await brand.getAttribute('href'), '/')
    const homePrefetch = page.waitForRequest((req) => /\/assets\/dashboard-.*\.js$/.test(req.url()))
    await brand.focus()
    await homePrefetch
    assert.equal(new URL(page.url()).pathname, '/hello', 'brand focus prefetches Home without navigating')
    await page.getByRole('button', { name: 'go to a page or search' }).click()
    await page.getByRole('option', { name: /^home\b/i }).click()
    await page.waitForURL(`${origin.origin}/`)
    await visible(row)
    assert.deepEqual(violations, [], 'browser attempted an off-origin request or a write')
    assert.deepEqual(exceptions, [], 'uncaught browser error')
    return relayPaint.toFixed(1)
  } finally {
    for (const entry of holds.values()) entry.release()
    await context.close()
  }
}

const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of [390, 1440, 320]) for (const color of ['light', 'dark']) {
      const label = `${engine}/${width}/${color}`
      try { console.log(`${label}: PASS; relay skeleton ${await check(browser, width, color)} ms; SW active`) }
      catch (error) { failures.push(label); console.error(`${label}: ${error.stack}`) }
    }
  } finally { await browser.close() }
}
assert.deepEqual(failures, [])
