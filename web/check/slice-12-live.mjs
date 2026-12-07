// node web/check/slice-12-live.mjs local  # existing web/dist, isolated synthetic writes, active service worker
// SLICE_12_ORIGIN=<authorized origin> node web/check/slice-12-live.mjs live <full sha>  # deployed assets and read-only Pages UI
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdir, readFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { target } from './semantic-target.mjs'
import { safeURL, sameOriginGet, staticType, verifyServedAssets } from './served-assets.mjs'

const web = fileURLToPath(new URL('../', import.meta.url))
const git = (...args) => execFileSync('git', args, { cwd: web, encoding: 'utf8' }).trim()
const [mode, revision, ...extra] = process.argv.slice(2)
const local = mode === 'local'
const configured = process.env.SLICE_12_ORIGIN
const live = configured && URL.parse(configured)
assert.ok(!extra.length && ((local && !revision && !configured) || (mode === 'live' && /^[a-f0-9]{40}$/.test(revision ?? '') &&
  live?.href === `${live?.origin}/` && (live.protocol === 'https:' || live.protocol === 'http:' && live.hostname === '127.0.0.1'))),
'use local without an origin, or live FULL_SHA with an authorized SLICE_12_ORIGIN')
const head = git('rev-parse', 'HEAD')
assert.equal(git('status', '--porcelain'), '', 'gate requires a clean checkout')
git('cat-file', '-e', 'HEAD:web/check/slice-12-live.mjs')
if (!local) assert.equal(head, revision, 'checkout revision mismatch')
console.log(`checkout ${head}`)

const api = '/artifacts/api'
const collection = `${api}/pages`
const created = '2026-01-01T00:00:00Z'
const artifact = { id: 'artifact', name: 'fixture.html', kind: 'html', preview_url: '', raw_url: '/fixture', size: 10, sha256: 'a'.repeat(64), folder_id: null, created_at: created }
const folder = { id: 'folder', name: 'site folder', parent_id: null, created_at: created }
const upload = { name: 'sample.html', mimeType: 'text/html', buffer: Buffer.from('<p>fixture bytes</p>') }
const evidence = join(homedir(), '.zeta/scratch/neenmachine/ux-system/slice-12')
const button = (page, name) => target(page, 'button', name)
const link = (page, name) => target(page, 'link', name)
const heading = (page, name) => target(page, 'heading', name)
const dialog = (page, name) => target(page, 'dialog', name)
const row = (page, title, id) => link(page, `${title} /p/${id}/`)
const click = (page, name) => button(page, name).click()
const visible = locator => locator.waitFor({ state: 'visible' })
const hidden = locator => locator.waitFor({ state: 'hidden' })

function destination(ref, origin) {
  const url = safeURL(ref, origin)
  const id = url.searchParams.get('id')
  assert.ok(url.pathname === '/pages' && (!url.search || /^[\w-]+$/.test(id ?? '') && url.search === `?id=${id}`), 'outside Pages')
  return url.href
}
for (const ref of ['https://elsewhere.invalid/pages', 'http://user@127.0.0.1/pages', '/pages#bad', '/tasks', '/pages?other=1']) {
  assert.throws(() => destination(ref, new URL('http://127.0.0.1/')))
}

function openURL(value, app) {
  const url = URL.parse(value)
  assert.ok(url && url.origin !== app.origin && /^\/p\/[\w-]+\/$/.test(url.pathname) && !url.username && !url.password && !url.search && !url.hash &&
    (url.protocol === 'https:' || local && url.protocol === 'http:' && url.hostname === '127.0.0.1'), 'unsafe published link')
  return url.href
}

async function assertActions(page, app) {
  const open = link(page, 'open live page')
  await visible(open)
  await visible(button(page, 'copy link'))
  assert.equal(await open.getAttribute('target'), '_blank')
  assert.match(await open.getAttribute('rel'), /\bnoopener\b.*\bnoreferrer\b/)
  return openURL(await open.getAttribute('href'), app)
}

async function liveRead() {
  const snapshot = await sameOriginGet(new URL('/api/services', live))
  assert.equal(snapshot.status, 200)
  const facts = await snapshot.json()
  assert.ok(!facts.error && /^[a-f0-9]{7,40}$/.test(facts.revision) && revision.startsWith(facts.revision), 'served revision mismatch')
  console.log(`live revision ${facts.revision}; ${await verifyServedAssets(live)} verified assets`)
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      const context = await browser.newContext({ serviceWorkers: 'block' })
      const denied = []
      await context.routeWebSocket('**/*', socket => { denied.push('websocket'); socket.close() })
      await context.route('**/*', async route => {
        const url = new URL(route.request().url())
        if (url.origin !== live.origin) return route.abort() // don't load published content
        if (route.request().method() !== 'GET') { denied.push('unexpected method'); return route.abort() }
        const result = await sameOriginGet(url)
        const headers = Object.fromEntries(result.headers)
        delete headers['content-encoding']
        delete headers['content-length']
        await route.fulfill({ status: result.status, headers, body: Buffer.from(await result.arrayBuffer()) })
      })
      const page = await context.newPage()
      page.setDefaultTimeout(5000)
      page.on('pageerror', () => denied.push('runtime error'))
      assert.equal((await page.goto(destination('/pages', live)))?.status(), 200)
      const main = page.getByRole('main')
      await visible(heading(main, 'pages'))
      await visible(button(main, 'publish page'))
      const rows = main.getByRole('list').getByRole('link')
      await rows.first().or(main.getByText(/no published pages yet/)).waitFor()
      if (await rows.count()) {
        await rows.first().click()
        await assertActions(main, live)
        console.log(`PASS ${engine.name()} Pages shell and safe open/copy UI; no capability opened or copied`)
      } else console.log(`PASS ${engine.name()} Pages empty shell; no existing publication to verify open/copy UI`)
      assert.deepEqual(denied, [])
    } finally { await browser.close() }
  }
}

async function listen(handler) {
  const server = createServer((req, res) => void handler(req, res).catch(() => res.writeHead(500).end()))
  await new Promise((ok, fail) => server.once('error', fail).listen(0, '127.0.0.1', ok))
  return { origin: new URL(`http://127.0.0.1:${server.address().port}/`), close: () => { server.close(); server.closeAllConnections() } }
}

const publish = (preview, id, title, n = 0) => ({ id, title, url: new URL(`/p/${id}/`, preview).href,
  size: 10 + n, file_count: 1, updated_at: new Date(Date.parse(created) + n * 1000).toISOString() })

function fixture(preview) {
  return { pages: [publish(preview, 'a', 'first fixture'), publish(preview, 'b', 'second fixture')], reads: 0, writes: [],
    readError: false, outcome: '', held: null, errors: [], step: 'startup' }
}

async function serve(req, res, state, preview) {
  const url = new URL(req.url, 'http://127.0.0.1')
  const route = url.pathname
  const json = (value, status = 200) => res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' }).end(JSON.stringify(value))
  if (req.method === 'GET') {
    if (route === collection) {
      state.reads++
      if (state.readError) return json({}, 503)
      return json(state.pages)
    }
    if (route === `${api}/limits`) return json({ max_bytes: 2000 })
    if (route === `${api}/files`) {
      const child = url.searchParams.get('folder') === folder.id
      return json(child ? { folders: [], path: [folder], items: [], total: 0 } : { folders: [folder], path: [], items: [artifact], total: 1 })
    }
    if (route === '/' || ['/pages', '/artifacts', '/index.html', '/sw.js', '/manifest.webmanifest'].includes(route) || /^\/(assets|pwa)\/[\w.-]+$/.test(route)) {
      const path = ['/', '/pages', '/artifacts'].includes(route) ? '/index.html' : route
      return res.writeHead(200, { 'Content-Type': staticType(path) }).end(await readFile(join(web, 'dist', path)))
    }
  } else if (route === collection || route.startsWith(`${collection}/`)) {
    return serveWrite(req, res, route, state, preview, json)
  }
  state.errors.push(`${req.method} ${route}`)
  return json({}, 403)
}

async function serveWrite(req, res, route, state, preview, json) {
  const [, change, source] = route.slice(collection.length).split('/')
  const selection = req.method === 'POST' ? change : source
  const previous = state.pages.find(item => item.id === change)
  assert.ok(req.method === 'POST' && !source || previous && ['PUT', 'DELETE'].includes(req.method))
  const request = new Request('http://127.0.0.1/', { method: req.method, headers: req.headers, body: req, duplex: 'half' })
  const fields = req.method === 'DELETE' ? {} : selection ? await request.json() : Object.fromEntries(await request.formData())
  if (selection === 'from-artifact') assert.equal(fields.artifact_id, artifact.id)
  else if (selection === 'from-folder') assert.equal(fields.folder_id, folder.id)
  else if (req.method !== 'DELETE') assert.equal(fields.file.name, upload.name)
  state.writes.push(req.method)
  const n = state.writes.length
  const result = publish(preview, previous?.id ?? `new-${n}`, previous?.title ?? fields.title, n)
  const outcome = state.outcome
  state.outcome = ''
  if (state.held) await Promise.race([state.held.promise, new Promise((_, fail) => {
    res.once('close', () => fail(new Error('held request disconnected')))
  })])
  if (outcome === 'refuse') return json({ detail: 'fixture refused' }, 422)
  if (outcome === 'conflict') {
    state.pages = [result, ...state.pages.filter(item => item.id !== result.id)]
    return json({ detail: 'fixture version conflict' }, 409)
  }
  if (req.method === 'DELETE') {
    state.pages = state.pages.filter(item => item.id !== change)
    return res.writeHead(204).end()
  }
  state.pages = [result, ...state.pages.filter(item => item.id !== result.id)]
  return outcome === 'unknown' ? json({}, 502) : json(result, req.method === 'POST' ? 201 : 200)
}

async function localMatrix() {
  let state
  const preview = await listen(async (req, res) => {
    assert.ok(['HEAD', 'GET'].includes(req.method) && /^\/p\/[\w-]+\/$/.test(req.url))
    res.writeHead(200, { 'Content-Type': 'text/html', 'Cache-Control': 'no-store' }).end(`<p id="test">preview loading</p><script>
    try { parent.document.body.dataset.unisolated = 'yes' } catch { document.getElementById('test').textContent = 'preview script ran in isolation' }
    </script>`)
  })
  const server = await listen((req, res) => serve(req, res, state, preview.origin))
  try {
    console.log(`local: ${await verifyServedAssets(server.origin)} production assets verified`)
    await mkdir(evidence, { recursive: true })
    for (const engine of [chromium, webkit]) {
      const browser = await engine.launch()
      try {
        for (const width of [320, 390, 1440]) for (const colorScheme of ['light', 'dark']) {
          state = fixture(preview.origin)
          const name = `${engine.name()}-${width}-${colorScheme}`
          const context = await browser.newContext({ viewport: { width, height: 800 }, colorScheme, reducedMotion: 'reduce', hasTouch: width < 700 })
          await context.route(url => ![server.origin.origin, preview.origin.origin].includes(url.origin), route => {
            state.errors.push('unexpected browser origin'); return route.abort()
          })
          const page = await context.newPage()
          page.on('pageerror', error => state.errors.push(error.message))
          page.setDefaultTimeout(5000)
          try {
            await cell(page, server.origin, state, name)
            assert.deepEqual(state.errors, [])
            console.log(`PASS ${name} reduced motion`)
          } catch (error) {
            console.error(name, state.step, state.errors)
            await page.screenshot({ path: join(evidence, `${name}-failed.png`), timeout: 2000 }).catch(() => {})
            throw error
          } finally { state.held?.resolve(); await context.close() }
        }
      } finally { await browser.close() }
    }
  } finally { server.close(); preview.close() }
}

async function choose(scope, label, option) {
  await (typeof label === 'string' ? target(scope, 'combobox', label) : scope.getByRole('combobox', { name: label })).click()
  await target(scope.page(), 'option', option).click()
}

async function addFile(page, wizard) {
  const chooser = page.waitForEvent('filechooser')
  await click(wizard, 'choose an HTML or ZIP file')
  await (await chooser).setFiles(upload)
  await visible(wizard.getByRole('status').filter({ hasText: 'sample.htmlselected' }))
}

async function start(page, action, kind) {
  await click(page, action === 'publish page' ? action : 'replace…')
  const wizard = dialog(page, action)
  await choose(wizard, /source kind/, kind)
  await click(wizard, 'continue')
  await visible(heading(wizard, 'choose the source'))
  return wizard
}

async function draftHistory(page, app) {
  await row(page, 'first fixture', 'a').click()
  await visible(heading(page, 'first fixture'))
  const wizard = dialog(page, 'replace page')
  const opener = button(page, 'replace…')
  await opener.click()
  await visible(wizard)
  await page.evaluate(() => history.back())
  await hidden(wizard)
  await opener.and(page.locator(':focus')).waitFor()
  assert.equal(page.url(), destination('/pages?id=a', app))
  await start(page, 'replace page', 'upload file')
  await addFile(page, wizard)
  const leave = dialog(page, 'leave this draft?')
  await page.evaluate(() => history.back())
  await visible(leave)
  await click(leave, 'keep editing')
  await hidden(leave)
  assert.equal(page.url(), destination('/pages?id=a', app))
  await page.evaluate(() => history.back())
  await click(leave, 'leave and keep draft')
  await hidden(wizard)
  await visible(row(page, 'first fixture', 'a'))

  const fresh = await start(page, 'publish page', 'upload file')
  await page.evaluate(() => history.forward())
  await click(leave, 'discard and leave')
  await hidden(fresh)
  await visible(heading(page, 'first fixture'))
  assert.equal(page.url(), destination('/pages?id=a', app))
  await click(page, 'replace…')
  await visible(wizard.getByText(/reselect sample.html/))
  await click(wizard, 'close and keep draft')
  await hidden(wizard)
  await click(page, 'back to pages')
}

async function publishUpload(page, state, name) {
  let wizard = await start(page, 'publish page', 'upload file')
  await addFile(page, wizard)
  await click(wizard, 'continue')
  await target(wizard, 'textbox', 'title').fill('upload fixture')
  await link(wizard, 'view artifacts').click()
  const leave = dialog(page, 'leave this draft?')
  await visible(leave)
  await click(leave, 'keep editing')
  await hidden(leave)
  const unloaded = page.waitForEvent('dialog', { predicate: prompt => prompt.type() === 'beforeunload' })
  const reload = page.reload()
  await (await unloaded).accept()
  await reload
  await click(page, 'publish page')
  wizard = dialog(page, 'publish page')
  await visible(wizard.getByText(/reselect sample.html.*draft saved its name, not the file/))
  assert.ok(await button(wizard, 'continue').isDisabled())
  assert.equal(await wizard.locator('input[type=file]').isVisible(), false)
  await addFile(page, wizard)
  await click(wizard, 'continue')
  assert.equal(await target(wizard, 'textbox', 'title').inputValue(), 'upload fixture')
  await page.screenshot({ path: join(evidence, `${name}-publish.png`) })
  state.outcome = 'refuse'
  const held = state.held = Promise.withResolvers()
  try {
    await click(wizard, 'publish page')
    await visible(button(wizard, 'publishing…'))
    assert.ok(await button(wizard, 'publishing…').isDisabled())
  } finally { state.held = null; held.resolve() }
  await visible(wizard.getByRole('alert').filter({ hasText: 'fixture refused your draft is kept.' }))
  assert.equal(await target(wizard, 'textbox', 'title').inputValue(), 'upload fixture')
  await click(wizard, 'publish page')
  await visible(heading(page, 'upload fixture'))
  await click(page, 'back to pages')
  const newDraft = dialog(page, 'publish page')
  await click(page, 'publish page')
  await visible(heading(newDraft, 'choose the source kind'))
  await click(newDraft, 'cancel')
  await hidden(newDraft)
}

async function publishFrom(page, kind) {
  const wizard = await start(page, 'publish page', kind)
  if (kind === 'artifact') await choose(wizard, 'artifact file', 'fixture.html')
  else {
    await choose(wizard, 'browse folders', 'site folder')
    await click(wizard, 'use this folder')
  }
  await click(wizard, 'continue')
  const title = `${kind} fixture`
  await target(wizard, 'textbox', 'title').fill(title)
  await click(wizard, 'publish page')
  await visible(heading(page, title))
  await click(page, 'back to pages')
}

async function manage(page, app, state, name) {
  const first = heading(page, 'first fixture')
  await row(page, 'first fixture', 'a').click()
  await visible(first)
  const url = await assertActions(page, app)
  const frame = page.locator('iframe[title="first fixture interactive preview"]')
  await visible(frame)
  assert.equal(await frame.getAttribute('sandbox'), 'allow-scripts')
  await visible(frame.contentFrame().getByText('preview script ran in isolation'))
  assert.equal(await page.locator('body').getAttribute('data-unisolated'), null)
  await click(page, 'copy link')
  await visible(page.getByText('copied.', { exact: true }))
  assert.equal(await page.evaluate(() => window.fixtureClipboard), url)
  const bounds = await link(page, 'open live page').boundingBox()
  assert.ok(bounds.height >= (page.viewportSize().width < 700 ? 44 : 40))
  assert.ok(bounds.y + bounds.height <= (await frame.boundingBox()).y)
  await page.screenshot({ path: join(evidence, `${name}-detail.png`) })

  await click(page, 'replace…')
  const replace = dialog(page, 'replace page')
  await visible(replace.getByText(/reselect sample.html/))
  await addFile(page, replace)
  state.outcome = 'conflict'
  await click(replace, 'replace page')
  await visible(replace.getByRole('alert').filter({ hasText: /server conflict.*draft is kept/ }))
  await visible(replace.getByText(/its server version differs/))
  await click(replace, 'apply saved draft')
  await click(replace, 'replace page')
  await hidden(replace)
  await visible(page.getByText('page replaced. the published link is unchanged.'))
  assert.equal(await assertActions(page, app), url)
  assert.equal(page.url(), destination('/pages?id=a', app))

  // A committed gateway failure refreshes the row without claiming success or enabling blind retry.
  const retry = await start(page, 'replace page', 'upload file')
  await addFile(page, retry)
  state.outcome = 'unknown'
  await click(retry, 'replace page')
  await visible(retry.getByRole('alert').filter({ hasText: /status unknown.*your draft is kept/ }))
  await click(retry, 'close and keep draft')
  await hidden(retry)
  await click(page, 'replace…')
  await visible(retry.getByRole('alert').filter({ hasText: /status unknown.*your draft is kept/ }))
  assert.ok(await button(retry, 'replace page').count() === 0 || await button(retry, 'replace page').isDisabled())
  await click(retry, 'discard draft')
  await click(retry, 'cancel')
  await hidden(retry)
  assert.equal(await assertActions(page, app), url)

  await click(page, 'revoke…')
  const revoke = dialog(page, 'revoke first fixture?')
  await visible(revoke.getByText(/revocation is irreversible/))
  await button(revoke, 'cancel').and(page.locator(':focus')).waitFor()
  await click(revoke, 'revoke page')
  await hidden(first)
  await hidden(row(page, 'first fixture', 'a'))
  await button(page, 'publish page').and(page.locator(':focus')).waitFor()
  assert.deepEqual(state.writes, ['POST', 'POST', 'POST', 'POST', 'PUT', 'PUT', 'PUT', 'DELETE'])
}

async function fourStates(page, app, state) {
  const search = target(page, 'searchbox', 'search pages')
  await search.fill('missing term')
  await visible(page.getByText('no matching pages.'))
  await click(page.locator('.empty-state'), 'clear search')
  await visible(row(page, 'second fixture', 'b'))
  await page.context().setOffline(true)
  await visible(page.getByText(/offline.*showing saved results/))
  assert.ok(await button(page, 'publish page').isDisabled())
  await row(page, 'second fixture', 'b').click()
  await visible(heading(page, 'second fixture'))
  assert.ok(await button(page, 'replace…').isDisabled())
  await click(page, 'back to pages')
  state.readError = true
  await page.context().setOffline(false)
  await visible(page.getByRole('alert').filter({ hasText: /could not refresh pages/ }))
  await visible(row(page, 'second fixture', 'b'))
  state.readError = false
  state.pages = []
  await click(page, 'retry pages')
  await visible(page.getByText(/no published pages yet/))
  await visible(button(page, 'publish page'))
  state.readError = true
  await page.goto(destination('/pages', app))
  await visible(page.getByRole('alert').filter({ hasText: /could not load pages/ }))
  state.readError = false
  await click(page, 'retry pages')
  await visible(page.getByText(/no published pages yet/))
}

async function cell(page, app, state, name) {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.fixtureClipboard = text } } })
  })
  assert.equal((await page.goto(destination('/pages', app)))?.status(), 200)
  await page.waitForFunction(() => !!navigator.serviceWorker.controller)
  await visible(row(page, 'first fixture', 'a'))
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), page.viewportSize().width)
  state.step = 'dirty back and forward, leave and keep, per-entity drafts'
  await draftHistory(page, app)
  state.step = 'upload, route link, reload, file reselection, refusal and success cleanup'
  await publishUpload(page, state, name)
  state.step = 'artifact and folder sources'
  await publishFrom(page, 'artifact')
  await publishFrom(page, 'folder')
  state.step = 'open/copy and isolation; conflict, replace, unknown, revoke and focus'
  await manage(page, app, state, name)
  state.step = 'filtered empty, offline stale, error stale and cold, true empty'
  await fourStates(page, app, state)
}

if (local) await localMatrix()
else await liveRead()
