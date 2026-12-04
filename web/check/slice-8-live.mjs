// node web/check/slice-8-live.mjs local
// SLICE_8_ORIGIN=<authorized origin> node web/check/slice-8-live.mjs live <full sha>
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { extname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { build } from 'vite'

// On macOS Chromium, Control-click opens the context menu instead of dispatching click.
const toggleModifier = process.platform === 'darwin' ? 'Meta' : 'Control'
const web = fileURLToPath(new URL('../', import.meta.url))
const git = (...args) => execFileSync('git', args, { cwd: web, encoding: 'utf8' }).trim()
const [mode, revision, ...extra] = process.argv.slice(2)
const local = mode === 'local'
const configured = process.env.SLICE_8_ORIGIN
const live = configured && URL.parse(configured)
assert.ok(extra.length === 0 && ((local && !revision && !configured) || (mode === 'live' && /^[a-f0-9]{40}$/.test(revision ?? '') &&
  live && live.href === `${live.origin}/` && (live.protocol === 'https:' || (live.protocol === 'http:' && live.hostname === '127.0.0.1')))),
'use local without an origin, or live FULL_SHA with an authorized SLICE_8_ORIGIN')
const head = git('rev-parse', 'HEAD')
assert.equal(git('status', '--porcelain'), '', 'gate requires a clean checkout')
git('cat-file', '-e', 'HEAD:web/check/slice-8-live.mjs')
if (!local) assert.equal(head, revision, 'checkout revision mismatch (no live requests made)')
console.log(`checkout ${head}`)

async function get(path) {
  const response = await fetch(new URL(path, live), { method: 'GET', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(5000) })
  assert.ok(response.ok, `live GET ${path} returned ${response.status}`)
  return response
}

const temp = await mkdtemp(join(web, 'node_modules', '.slice-8-'))
const harness = '/check/slice-8-harness.html'
let server
try {
  if (!local) {
    const snapshot = await (await get('/api/services')).json()
    assert.ok(!snapshot.error && [revision, revision.slice(0, 7)].includes(snapshot.revision), 'server revision mismatch')
    // No production route ever serves the harness. Verify production assets, then exercise the same source in an isolated build.
    const app = join(temp, 'app')
    await build({ root: web, logLevel: 'error', build: { outDir: app } })
    const assets = (await readdir(join(app, 'assets'))).filter((name) => /^(entry-|ListDetail-)|\.css$/.test(name))
    assert.equal(assets.filter((name) => name.startsWith('ListDetail-')).length, 1)
    for (const path of ['/sw.js', ...assets.map((name) => `/assets/${name}`)]) {
      assert.ok(Buffer.from(await (await get(path)).arrayBuffer()).equals(await readFile(join(app, path))), `live bytes differ: ${path}`)
    }
    console.log('live revision and production assets verified by GET')
  }
  const outDir = join(temp, 'harness')
  await build({ root: web, logLevel: 'error', build: { outDir, rolldownOptions: { input: join(web, harness) } } })
  const paths = new Map()
  for (const dir of ['assets', 'pwa']) for (const name of await readdir(join(outDir, dir))) {
    paths.set(`/${dir}/${name}`, await readFile(join(outDir, dir, name)))
  }
  for (const path of [harness, '/sw.js']) paths.set(path, await readFile(join(outDir, path)))
  const escaped = []
  const types = { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.png': 'image/png' }
  server = createServer((req, res) => {
    const path = req.url.split('?')[0]
    if (req.method !== 'GET' || !paths.has(path)) {
      escaped.push(`${req.method} ${path}`)
      res.writeHead(403).end()
      return
    }
    res.writeHead(200, { 'Content-Type': types[extname(path)] ?? 'application/octet-stream',
      'Content-Security-Policy': `default-src 'self'; connect-src ${path === '/sw.js' ? "'self'" : "'none'"}; style-src 'self' 'unsafe-inline'; form-action 'none'` })
    res.end(paths.get(path))
  })
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve))
  const origin = `http://127.0.0.1:${server.address().port}`
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [320, 390, 1440]) for (const colorScheme of ['light', 'dark']) {
        const label = `${engine.name()} ${width} ${colorScheme} reduced motion`
        console.log(`run ${label}`)
        await cell(browser, origin, paths, escaped, { viewport: { width, height: 800 }, colorScheme, reducedMotion: 'reduce', hasTouch: width < 700 })
      }
    } finally { await browser.close() }
  }
  assert.deepEqual(escaped, [], 'unexpected network requests')
  console.log('PASS 12/12, active service worker; 50,000 logical matching ids, 80 loaded rows. Deferred slice 7 is not tested.')
} finally {
  if (server?.listening) await new Promise((resolve) => server.close(resolve))
  await rm(temp, { recursive: true, force: true })
}

async function cell(browser, origin, paths, escaped, options) {
  const context = await browser.newContext(options)
  try {
    await context.route('**/*', (route) => {
      const req = route.request()
      const url = new URL(req.url())
      if (req.method() === 'GET' && url.origin === origin && paths.has(url.pathname)) return route.continue()
      escaped.push(`${req.method()} ${url.pathname}`)
      return route.abort()
    })
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', (error) => errors.push(error.message))
    page.on('console', (msg) => { if (msg.type() === 'error') errors.push(msg.text()) })
    page.setDefaultTimeout(4000)
    const at = origin + harness
    await page.goto(at)
    try {
      await page.waitForFunction(() => navigator.serviceWorker.controller?.state === 'activated')
    } catch (error) {
      throw new Error(`service worker not active: ${JSON.stringify({ errors, escaped })}`, { cause: error })
    }
    const button = (name) => page.getByRole('button', { name, exact: true })
    const row = (id) => button(`row ${id}`)
    const status = page.getByRole('status')
    const count = (n) => status.filter({ hasText: new RegExp(`^${n} selected$`) }).waitFor()
    const focus = (id) => page.waitForFunction((expected) => document.activeElement?.dataset.id === expected, String(id))
    const selectedIds = () => page.locator('.list-select-row[aria-pressed=true]').evaluateAll((nodes) => nodes.map((node) => node.dataset.id))
    const selected = async (...ids) => assert.deepEqual(await selectedIds(), ids.map(String))
    await count(0)
    assert.equal(await page.locator('.list-select-row').count(), 80)
    await row(2).click()
    await selected(2)
    await row(4).evaluate((node) => node.addEventListener('contextmenu', () => {
      node.dataset.sawContextMenu = 'true'
    }, { once: true }))
    await row(4).click({ button: 'right' })
    assert.equal(await row(4).getAttribute('data-saw-context-menu'), 'true', 'row received contextmenu')
    assert.deepEqual(await selectedIds(), ['2'], 'row contextmenu must not change selection')
    await row(4).click({ modifiers: [toggleModifier] })
    await selected(2, 4)
    await row(4).click({ modifiers: [toggleModifier] })
    await selected(2)
    await row(2).click()
    await row(4).click({ modifiers: ['Shift'] })
    await selected(2, 3, 4)
    await page.keyboard.press('Shift+ArrowDown')
    await focus(5)
    await selected(2, 3, 4, 5)
    await page.keyboard.press('Shift+ArrowUp')
    await focus(4)
    await selected(2, 3, 4)
    await button('change order').click()
    await row(5).click({ modifiers: ['Shift'] })
    await selected(5)
    await button('change order').click()
    await row(4).click({ modifiers: ['Shift'] })
    await selected(4, 3, 2)
    await focus(4)
    await page.keyboard.press(`${toggleModifier}+a`)
    await count(80)
    const matching = button('select all 50,000 matching')
    await matching.waitFor()
    const elapsed = await measure(page, '50,000 selected', () => matching.click())
    await button('inspect count').click()
    await page.getByText('synthetic action received 50000', { exact: true }).waitFor()
    for (const layer of ['menu', 'dialog']) {
      await button(`show ${layer} fixture`).click()
      await page.keyboard.press('Escape')
      await count(0)
      await page.getByRole(layer, { name: `${layer} fixture` }).waitFor()
      await page.keyboard.press('Escape')
      await page.getByRole(layer, { name: `${layer} fixture` }).waitFor({ state: 'hidden' })
      await row(4).click()
    }
    await row(4).press('Enter')
    await page.getByRole('heading', { name: 'detail 4' }).waitFor()
    assert.equal(new URL(page.url()).searchParams.get('id'), '4')
    await page.keyboard.press('Escape')
    await count(0)
    await page.getByRole('heading', { name: 'detail 4' }).waitFor()
    await page.keyboard.press('Escape')
    await page.getByRole('heading', { name: 'detail 4' }).waitFor({ state: 'hidden' })
    if (options.hasTouch) {
      await button('select').tap()
      await row(4).tap()
      await row(5).tap()
      await selected(5, 4)
      for (const target of [button('select'), button('clear'), button('inspect count'), row(4)]) {
        const box = await target.boundingBox()
        assert.ok(box.width >= 44 && box.height >= 44, 'phone target must be 44×44')
      }
    }
    await page.evaluate(() => window.scrollTo(0, 500))
    const geometry = await page.locator('.list-bulk').evaluate((bar) => ({
      sticky: bar.getBoundingClientRect().top,
      scroll: window.scrollY,
      overflow: document.documentElement.scrollWidth > innerWidth,
      native: !!bar.querySelector('select, input, button:not([data-ui="button"])'),
    }))
    assert.ok(geometry.scroll > 0 && geometry.sticky === 0 && !geometry.overflow && !geometry.native, JSON.stringify(geometry))
    await page.goto(`${at}?loaded`)
    await row(1).press(`${toggleModifier}+a`)
    await count(80)
    assert.equal(await matching.count(), 0)
    await page.goto(`${at}?single`)
    await page.getByRole('link', { name: 'row 3', exact: true }).click()
    const detail = (id) => page.getByRole('heading', { name: `detail ${id}`, exact: true })
    await detail(3).waitFor()
    if (options.hasTouch) await page.waitForFunction(() => document.activeElement?.matches('.detail-panel'))
    else await page.locator('.resize-handle').waitFor()
    await page.keyboard.press('j')
    await detail(4).waitFor()
    await page.keyboard.press('ArrowUp')
    await detail(3).waitFor()
    await page.keyboard.press('Enter')
    await page.waitForURL(/#opened-3$/)
    await page.goBack()
    await detail(3).waitFor()
    await button('back to list').click()
    await detail(3).waitFor({ state: 'hidden' })
    if (options.hasTouch) await focus(3)
    await page.goBack()
    await page.getByRole('link', { name: 'row 3', exact: true }).waitFor()
    assert.equal(new URL(page.url()).searchParams.get('id'), null)
    assert.deepEqual(errors, [], 'browser errors')
    assert.deepEqual(escaped, [], 'unexpected network requests')
    console.log(`PASS, all-matching acknowledgement ${elapsed.toFixed(1)} ms`)
  } finally { await context.close() }
}

async function measure(page, expected, action) {
  await page.evaluate((expected) => {
    window.ack = new Promise((resolve) => window.addEventListener('click', () => {
      const start = performance.now()
      const status = document.querySelector('[role=status]')
      const observer = new MutationObserver(() => {
        if (status.textContent !== expected) return
        observer.disconnect()
        clearTimeout(deadline)
        resolve(performance.now() - start)
      })
      const deadline = setTimeout(() => { observer.disconnect(); resolve(Infinity) }, 100)
      observer.observe(status, { childList: true, characterData: true, subtree: true })
    }, { capture: true, once: true } ))
  }, expected)
  await action()
  const elapsed = await page.evaluate(() => window.ack)
  assert.ok(elapsed < 100, `selection acknowledgement exceeded 100 ms: ${elapsed}`)
  return elapsed
}
