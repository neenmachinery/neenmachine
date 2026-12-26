// node web/check/slice-11-live.mjs local  # production build, synthetic artifacts, active SW
// SLICE_11_ORIGIN=<authorized origin> node web/check/slice-11-live.mjs live <full sha>  # deployed assets and read-only artifacts shell
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { artifactNavigationURL, waitForArtifactFolder } from './artifact-navigation.mjs'
import { unhandledFixtureRequest } from './fixture-request.mjs'
import { target } from './semantic-target.mjs'
import { sameOriginGet, staticType, verifyServedAssets } from './served-assets.mjs'

const web = fileURLToPath(new URL('../', import.meta.url))
const git = (...args) => execFileSync('git', args, { cwd: web, encoding: 'utf8' }).trim()
const [mode, revision, ...extra] = process.argv.slice(2)
const local = mode === 'local'
const configured = process.env.SLICE_11_ORIGIN
const live = configured && URL.parse(configured)
assert.ok(!extra.length && ((local && !revision && !configured) || (mode === 'live' && /^[a-f0-9]{40}$/.test(revision ?? '') &&
  live?.href === `${live?.origin}/` && (live.protocol === 'https:' || (live.protocol === 'http:' && live.hostname === '127.0.0.1')))),
'use local without an origin, or live FULL_SHA with an authorized SLICE_11_ORIGIN')
const head = git('rev-parse', 'HEAD')
assert.equal(git('status', '--porcelain'), '', 'gate requires a clean checkout')
git('cat-file', '-e', 'HEAD:web/check/slice-11-live.mjs')
if (!local) assert.equal(head, revision, 'checkout revision mismatch (no live requests made)')
console.log(`checkout ${head}`)

const api = '/artifacts/api'
const created_at = '2025-01-01T00:00:00Z'
const name = (n) => `test-${String(n).padStart(4, '0')}.zip`
const fixtureSize = 8
const file = (id, filename, folder_id = null) => ({ id, name: filename, kind: 'other', size: fixtureSize, mime: 'application/zip',
  sha256: 'a'.repeat(64), created_at, folder_id, raw_url: `${api}/files/${id}/raw`, download_url: `${api}/files/${id}/raw?download=1` })
const root = Array.from({ length: 1500 }, (_, n) => file(`f${n}`, name(n)))
const rootPath = '/artifacts'
const childPath = '/artifacts?folder=child'
const child = { id: 'child', name: 'test folder', parent_id: null, created_at }
const fresh = () => ({ step: 'verify assets', requests: [], failures: 0, uploads: 0, saved: [], held: Promise.withResolvers(), release: undefined })

if (local) await localMatrix()
else {
  const response = await fetch(new URL('/api/services', live), { method: 'GET', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(5000) })
  assert.equal(response.status, 200, 'cannot verify server revision')
  const snapshot = await response.json()
  assert.ok(!snapshot.error && [revision, revision.slice(0, 7)].includes(snapshot.revision), 'server revision mismatch')
  console.log(`live revision and ${await verifyServedAssets(live)} deployed assets verified by GET`)
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      const context = await browser.newContext({ serviceWorkers: 'block' })
      const escaped = []
      await guard(context, live.origin, escaped, true)
      const page = await context.newPage()
      page.on('pageerror', () => escaped.push('browser runtime error'))
      page.setDefaultTimeout(5000)
      assert.equal((await page.goto(artifactNavigationURL(rootPath, live)))?.status(), 200)
      const shell = page.locator('main.artifacts-browser')
      await shell.getByRole('heading', { name: 'artifacts', level: 1 }).waitFor()
      await shell.getByRole('searchbox').waitFor()
      await target(shell, 'button', 'upload').waitFor()
      assert.deepEqual(escaped, [])
      console.log(`PASS ${engine.name()} deployed artifacts shell only (read-only)`)
    } finally { await browser.close() }
  }
}

async function guard(context, origin, escaped, readOnly = false) {
  await context.routeWebSocket('**/*', (socket) => { escaped.push('websocket'); socket.close() })
  await context.route((url) => readOnly || url.origin !== origin, async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== origin || (request.method() !== 'GET' && (readOnly || request.method() !== 'POST' || url.pathname !== `${api}/files`))) {
      escaped.push('unexpected origin or method')
      return route.abort()
    }
    try {
      const res = await sameOriginGet(url)
      const headers = Object.fromEntries(res.headers)
      delete headers['content-encoding']
      delete headers['content-length']
      await route.fulfill({ status: res.status, headers, body: Buffer.from(await res.arrayBuffer()) })
    } catch {
      escaped.push('same-origin GET failed')
      await route.abort()
    }
  })
}

async function localMatrix() {
  const { build } = await import('vite')
  const outDir = await mkdtemp(join(web, 'node_modules', '.slice-11-'))
  const escaped = []
  let state = fresh(), server
  try {
    await build({ root: web, logLevel: 'error', build: { outDir } })
    server = createServer(async (req, res) => {
      const url = new URL(req.url, 'http://127.0.0.1')
      const path = url.pathname
      const json = (body, status = 200) => res.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(body))
      const unhandled = (status) => {
        escaped.push(unhandledFixtureRequest(req.method, url, state))
        return json({}, status)
      }
      const exact = (route) => req.method === 'GET' && path === route
      if (exact(`${api}/limits`)) return json({ max_bytes: 2_000_000 })
      if (exact(`${api}/files`)) {
        const offset = Number(url.searchParams.get('offset')), limit = Number(url.searchParams.get('limit'))
        const folder = url.searchParams.get('folder'), q = url.searchParams.get('q')
        const all = url.searchParams.get('everywhere') === '1'
        if (![50, 1].includes(limit) || !Number.isInteger(offset) || offset < 0 || !['', 'child'].includes(folder) || q === null) {
          return unhandled(400)
        }
        state.requests.push({ folder, q, offset, limit })
        if (offset === 50 && !q && !folder && state.failures++ === 0) return json({}, 503)
        const items = [...state.saved, ...root].filter((row) => (all || (row.folder_id ?? '') === folder) && row.name.includes(q))
        return json({ folders: folder || all ? [] : [child], folder_total: folder || all ? 0 : 1, path: folder ? [child] : [], items: items.slice(offset, offset + limit), total: items.length, offset, limit })
      }
      if (req.method === 'POST' && path === `${api}/files` && url.searchParams.get('folder') === 'child') {
        const number = ++state.uploads
        const owner = state
        req.resume()
        if (number === 1) { owner.release = () => json({ detail: 'fixture upload refused' }, 409); owner.held.resolve(); return }
        const saved = file(`upload-${number}`, 'same.zip', 'child')
        owner.saved.unshift(saved)
        return json(saved, 201)
      }
      if (req.method === 'GET' && path.startsWith(`${api}/files/`)) {
        const item = [...state.saved, ...root].find(({ id }) => id === path.split('/').at(-1))
        if (item) return json(item)
      }
      if (req.method !== 'GET' || path.includes('/api/') || path.startsWith('/api')) {
        return unhandled(403)
      }
      const asset = ['/artifacts', '/'].includes(path) ? '/index.html' : path
      try {
        const bytes = await readFile(join(outDir, asset))
        res.writeHead(200, { 'Content-Type': staticType(asset), 'Content-Security-Policy': "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'none'" }).end(bytes)
      } catch { return unhandled(404) }
    })
    await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve))
    const origin = `http://127.0.0.1:${server.address().port}`
    console.log(`local: ${await verifyServedAssets(origin)} assets verified`)
    for (const engine of [chromium, webkit]) {
      const browser = await engine.launch()
      try {
        for (const width of [320, 390, 1440]) for (const colorScheme of ['light', 'dark']) {
          state = fresh()
          const label = `${engine.name()} ${width} ${colorScheme} reduced motion`
          console.log(`run ${label}`)
          const context = await browser.newContext({ viewport: { width, height: 800 }, colorScheme, reducedMotion: 'reduce', hasTouch: width < 700 })
          try {
            await cell(context, origin, escaped, state, width < 700)
            assert.deepEqual(escaped, [], 'no escaped requests or browser runtime errors')
          }
          catch (error) {
            console.error(JSON.stringify({ step: state.step, offsets: state.requests.map(({ offset }) => offset), posts: state.uploads, escaped }))
            await saveFailure(context.pages()[0]).catch((err) => console.error('could not save fixture evidence:', err.message))
            throw error
          }
          finally { state.release?.(); await context.close() }
        }
      } finally { await browser.close() }
    }
    console.log('PASS 12/12, active service worker; 1,500 synthetic files; no virtualization claim')
  } finally {
    if (server?.listening) await new Promise((resolve) => { server.close(resolve); server.closeAllConnections() })
    await rm(outDir, { recursive: true, force: true })
  }
}

async function saveFailure(page) {
  const base = join(homedir(), '.zeta', 'scratch', 'neenmachine', 'ux-system', 'slice-11')
  await mkdir(base, { recursive: true, mode: 0o700 })
  const dir = await mkdtemp(join(base, 'matrix-failure-'))
  console.error(`local fixture evidence: ${dir}`)
  for (const result of await Promise.allSettled([
    page.content().then((html) => writeFile(join(dir, 'page.html'), html)),
    page.screenshot({ path: join(dir, 'page.png'), timeout: 2000 }),
  ])) if (result.status === 'rejected') console.error('fixture evidence capture failed:', result.reason.message)
}

async function cell(context, origin, escaped, state, phone) {
  state.step = 'load root and activate SW'
  await guard(context, origin, escaped)
  const page = await context.newPage()
  page.on('pageerror', (error) => escaped.push(error.message))
  page.setDefaultTimeout(5000)
  await page.goto(artifactNavigationURL(rootPath, origin))
  await page.waitForFunction(() => !!navigator.serviceWorker.controller)
  const shell = page.locator('main.artifacts-browser')
  const phoneList = shell.locator('.list-column')
  const rootList = phone ? phoneList : target(shell, 'listbox', 'artifacts')
  const childList = phone ? phoneList : target(shell, 'listbox', child.name)
  const fileRow = (list, filename) => phone
    ? target(list, 'link', filename)
    : target(list, 'option', `${filename} ${fixtureSize} B`)
  const row = (n) => fileRow(rootList, name(n))
  const folder = target(rootList, phone ? 'link' : 'option', child.name)
  const uploaded = fileRow(childList, 'same.zip')
  const tail = () => rootList.evaluate((el) => { el.scrollTop = el.scrollHeight })
  await waitForArtifactFolder(page, 'artifacts', rootPath)
  await row(0).waitFor()
  if (!phone) {
    const width = (await rootList.boundingBox()).width
    assert.ok(width >= 360 && width <= 440, `browser width ${width}`)
    await shell.getByText('1,500 files', { exact: false }).waitFor()
  }
  state.step = 'scroll to failed next page'
  await tail()
  await target(rootList, 'button', 'retry').waitFor()
  assert.ok(await row(0).count(), 'failed next page keeps the first rows')
  assert.equal(state.requests.filter(({ offset }) => offset === 50).length, 1)
  state.step = 'retry/load offsets'
  await target(rootList, 'button', 'retry').click()
  await row(99).waitFor()
  await tail()
  await row(149).waitFor()
  assert.equal(state.requests.filter(({ offset }) => offset === 100).length, 1)
  for (let end = 199; end < 1500; end += 50) {
    await tail()
    await row(end).waitFor()
  }
  assert.equal(new Set(state.requests.map(({ offset }) => offset)).size, 30, 'all 30 offsets loaded')
  state.step = 'open child first time'
  await folder.click()
  await waitForArtifactFolder(page, child.name, childPath)
  const upload = target(shell, 'button', 'upload')
  // Under 360px the upload button keeps only its icon and accessible name (the Artifact upload control).
  const narrow = page.viewportSize().width < 360
  assert.ok((await upload.boundingBox()).width >= (phone ? 44 : 40), 'upload meets the pointer target')
  assert.equal(await upload.getByText('upload', { exact: true }).isVisible(), !narrow, 'upload label shows from 360px')
  if (phone) {
    await shell.getByText('this folder is empty', { exact: true }).waitFor()
    state.step = 'return to root on phone'
    await target(shell, 'link', 'back to artifacts').click()
    await waitForArtifactFolder(page, 'artifacts', rootPath)
    await folder.and(page.locator(':focus')).waitFor()
    state.step = 'reopen child on phone'
    await folder.click()
    await waitForArtifactFolder(page, child.name, childPath)
  }
  const input = shell.locator('input[type=file]')
  const payload = { name: 'same.zip', mimeType: 'application/zip', buffer: Buffer.from('fixture') }
  state.step = 'set input files'
  await input.setInputFiles([payload, payload])
  const uploads = shell.getByRole('list', { name: 'uploads to this folder' })
  await uploads.getByRole('progressbar').first().waitFor({ timeout: 100 })
  await target(uploads, 'button', 'stop transfer').waitFor()
  state.step = 'cancel queued transfer'
  await target(uploads, 'button', 'cancel').press('Enter')
  // Wait for the synthetic server to hold the response; no product success depends on the event.
  state.step = 'wait for held fixture upload'
  const deadline = AbortSignal.timeout(2000)
  await Promise.race([state.held.promise, new Promise((_, reject) => deadline.addEventListener('abort', () => reject(new Error('fixture did not receive the transfer')), { once: true }))])
  assert.ok(state.release, 'fixture must hold the dispatched transfer')
  state.release()
  state.release = undefined
  await uploads.getByText('fixture upload refused').waitFor()
  state.step = 'retry refused transfer'
  await target(uploads, 'button', 'retry').click()
  await uploaded.waitFor()
  await uploads.waitFor({ state: 'hidden' })
  assert.equal(state.uploads, 2, 'canceled queued duplicate never dispatched; explicit refusal retried once')
  state.step = 'open file/actions'
  await uploaded.click()
  await shell.getByRole('heading', { name: 'same.zip', exact: true, level: 2 }).waitFor()
  const actions = target(shell, 'button', 'file actions')
  await actions.click()
  const menu = page.getByRole('menu', { name: 'file actions', exact: true })
  for (const control of ['download', 'publish page', 'move to folder', 'move to trash'].map((label) => target(menu, 'menuitem', label))) {
    await control.waitFor()
    // primitives.css: 40px rows for a fine pointer, 44px for a coarse one.
    assert.ok((await control.boundingBox()).height >= (phone ? 44 : 40), 'action row meets the pointer target')
  }
  state.step = 'close actions'
  await page.keyboard.press('Escape')
  await menu.waitFor({ state: 'hidden' })
  if (phone) {
    assert.equal(await phoneList.isVisible(), false, 'phone shows a single pane')
    state.step = 'back to files on phone'
    await target(shell, 'button', 'back to files').click()
    await uploaded.and(page.locator(':focus')).waitFor()
  } else {
    state.step = 'back to root on desktop'
    await target(shell.locator('.artifact-toolbar'), 'link', 'artifacts').click()
    await waitForArtifactFolder(page, 'artifacts', rootPath)
  }
  state.step = 'search and clear'
  await shell.getByRole('button', { name: /^filters/ }).click()
  const filter = page.getByRole('dialog', { name: 'filter artifacts' })
  const search = target(filter, 'searchbox', phone ? 'search file names in this folder' : 'search all file names')
  await search.fill('no-matching-artifact')
  await filter.getByRole('button', { name: 'done', exact: true }).click()
  await filter.waitFor({ state: 'hidden' })
  await shell.getByText('no matches', { exact: true }).waitFor()
  await target(shell, 'button', 'show all').click()
  const restored = phone ? uploaded : row(0)
  await restored.waitFor()
  state.step = 'go offline'
  await page.evaluate(() => { Object.defineProperty(navigator, 'onLine', { configurable: true, value: false }); window.dispatchEvent(new Event('offline')) })
  await shell.getByText('offline · changes are unavailable.', { exact: true }).first().waitFor()
  assert.equal(await upload.isDisabled(), true)
  assert.ok(await restored.isVisible(), 'offline keeps stale rows')
  assert.equal(await page.evaluate(() => !!navigator.serviceWorker.controller), true)
}
