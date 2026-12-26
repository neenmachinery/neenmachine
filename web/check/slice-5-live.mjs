// Local: uv sync --locked; cd web; bun run build; node check/slice-5-live.mjs local
// Live (after review and local proof): SLICE_5_ORIGIN=<origin> node check/slice-5-live.mjs live FULL_SHA
import assert from 'node:assert/strict'
import { spawn, execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { once } from 'node:events'
import { mkdtemp, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const task = '/tasks/api'
const projectPath = `${task}/projects/LIVE`
const artifact = '/artifacts/api'
const files = `${artifact}/files`
const folders = `${artifact}/folders`
const trash = `${artifact}/trash`
const folderList = (folder) => `${files}?folder=${folder}&limit=1`
const projectName = 'live checks (agents)'
const timeout = 5000
const web = fileURLToPath(new URL('../', import.meta.url))
const [mode, revision] = process.argv.slice(2)
const local = mode === 'local'
const configuredOrigin = process.env.SLICE_5_ORIGIN
const target = URL.parse(configuredOrigin ?? '')
const id = (value) => typeof value === 'string' && /^[a-f0-9]{32}$/.test(value)
const list = (items) => ({ items, total: items.length, limit: 50, offset: 0 })
const statusButton = '.tasks-panel .tasks-controls > :first-child button'
const shown = (page, label) => page.locator(statusButton).getByText(label, { exact: true })

async function run() {
  assert.ok((local && !revision && !configuredOrigin) || (mode === 'live' && /^[a-f0-9]{40}$/.test(revision ?? '') &&
    target?.href === `${target?.origin}/` && !target.username && !target.password &&
    (target.protocol === 'https:' || (target.protocol === 'http:' && target.hostname === '127.0.0.1'))),
  'use local with no origin, or live FULL_SHA with SLICE_5_ORIGIN set to an HTTPS or IPv4 loopback origin')
  if (!local) {
    try {
      execFileSync('git', ['cat-file', '-e', 'HEAD:web/check/slice-5-live.mjs'], { cwd: web, stdio: 'ignore' })
      execFileSync('git', ['diff', '--quiet', 'HEAD', '--', 'check/slice-5-live.mjs'], { cwd: web, stdio: 'ignore' })
    } catch { throw new Error('live requires the committed gate') }
    const head = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: web, encoding: 'utf8' }).trim()
    assert.ok(head === revision, 'live requires checkout HEAD to match the expected revision')
  }
  const processes = []
  const storage = local ? await mkdtemp(join(web, 'node_modules', '.nm-slice-5-')) : undefined
  let server
  try {
    const upstream = local ? {
      tasks: await service('tasks', storage, processes),
      artifacts: await service('artifacts', storage, processes),
    } : null
    if (local) server = await preview({ root: web, preview: { host: '127.0.0.1', port: 0 } })
    const origin = local ? `http://127.0.0.1:${server.httpServer.address().port}` : target.origin
    const api = async (path, method = 'GET', body) => {
      const endpoint = upstream?.[path.split('/')[1]] ?? origin
      try {
        return await fetch(`${endpoint}${path}`, { method, redirect: 'error', cache: 'no-store',
          signal: AbortSignal.timeout(timeout), headers: body instanceof FormData || body === undefined ? {} : { 'Content-Type': 'application/json' },
          body: body instanceof FormData || body === undefined ? body : JSON.stringify(body) })
      } catch { throw new Error(`${method}: fixture transport failed`) }
    }
    const json = async (path, method, body) => {
      const res = await api(path, method, body)
      assert.ok(res.ok, `${method ?? 'GET'}: fixture returned HTTP ${res.status}`)
      try { return await res.json() } catch { throw new Error('fixture response is not JSON') }
    }
    if (local) {
      const project = await json(`${task}/projects`, 'POST', { key: 'LIVE', name: projectName })
      await json(projectPath, 'PATCH', { archived: true, version: project.version })
      console.log(`local checkout: ${execFileSync('git', ['rev-parse', 'HEAD'], { cwd: web, encoding: 'utf8' }).trim()}`)
      await checkAmbiguousRoot(api, json)
    } else {
      const snapshot = await json('/api/services')
      assert.ok(!snapshot.error && (snapshot.revision === revision || snapshot.revision === revision.slice(0, 7)), 'live revision mismatch')
      console.log(`live revision: ${revision} (server: ${snapshot.revision})`)
    }
    for (const engine of [chromium, webkit]) {
      const browser = await engine.launch()
      try {
        for (const [width, height] of [[390, 844], [1440, 900]]) {
          for (const colorScheme of ['light', 'dark']) {
            const cell = `${engine.name()} ${width} ${colorScheme}`
            await runCell(browser, { viewport: { width, height }, colorScheme }, origin, api, json, cell)
          }
        }
      } finally { await browser.close() }
    }
  } finally {
    try { await server?.close() } finally {
      await Promise.all(processes.map(async (child) => {
        if (!child.pid || child.exitCode !== null || child.signalCode !== null) return
        const done = once(child, 'exit', { signal: AbortSignal.timeout(timeout) })
        child.kill()
        await done
      }))
      if (storage) await rm(storage, { recursive: true, force: true })
    }
  }
}

// Real local APIs with private temporary storage; both modes share the same fixture operations.
async function service(name, storage, processes) {
  const child = spawn('../.venv/bin/uvicorn', [`nm_svc_${name}.app:app`, '--host', '127.0.0.1', '--port', '0', '--no-access-log'], {
    cwd: web, stdio: ['ignore', 'ignore', 'pipe'], env: { PATH: process.env.PATH, NM_HOME: storage,
      NM_DATA_DIR: storage, NM_ARTIFACTS_DIR: join(storage, 'blobs'), NM_PAGES_ORIGIN: 'https://pages.invalid:10000', NM_ALLOWED_LOGINS: '' },
  })
  processes.push(child)
  const ready = Promise.withResolvers()
  child.once('error', () => ready.reject(new Error(`${name}: cannot launch local API; run uv sync --locked`)))
  child.once('exit', () => ready.reject(new Error(`${name}: local API exited`)))
  const log = createInterface({ input: child.stderr })
  log.on('line', (line) => {
    const match = line.match(/Uvicorn running on (http:\/\/127\.0\.0\.1:\d+)/)
    if (match) ready.resolve(match[1])
  })
  const deadline = setTimeout(() => ready.reject(new Error(`${name}: local API did not start`)), timeout)
  try { return await ready.promise } finally { clearTimeout(deadline) }
}

async function runCell(browser, options, origin, api, json, cell) {
  let phase = 'ticket setup'
  const failures = []
  let proof
  const context = await browser.newContext({ ...options, serviceWorkers: 'allow' })
  context.setDefaultTimeout(timeout)
  const nonce = `s5-${randomUUID().replaceAll('-', '').slice(0, 24)}`
  const verifiedProject = async () => {
    const p = await json(projectPath)
    assert.ok(id(p.id) && p.key === 'LIVE' && p.name === projectName && p.archived === true, 'dedicated project missing or not archived')
    return p
  }
  let hold
  const arm = (expected) => {
    const gate = Promise.withResolvers()
    const deadline = setTimeout(() => gate.resolve('expired'), timeout)
    hold = { ...expected, promise: gate.promise, resolve(action) { clearTimeout(deadline); gate.resolve(action) } }
    return hold
  }
  const writes = new Set()
  const assets = artifactFixture(api, json, nonce)
  let violations = 0
  let pageErrors = 0
  try {
    const project = await verifiedProject()
    const ticket = await json(`${projectPath}/tickets`, 'POST', { title: nonce, status: 'todo' })
    assert.ok(id(ticket.id) && /^LIVE-[1-9]\d*$/.test(ticket.key), 'invalid owned ticket')
    const ticketPath = `${task}/tickets/${ticket.key}`
    const ownedTicket = async () => {
      const p = await verifiedProject()
      const t = await json(ticketPath)
      assert.ok(p.id === project.id && t.id === ticket.id && t.key === ticket.key && t.title === nonce &&
        t.project?.id === p.id && t.project.key === 'LIVE' && t.project.name === projectName, 'ticket ownership check failed')
      return t
    }
    await ownedTicket()
    // All API requests for these journeys use the checked bridge below. Do not let
    // a direct browser API request bypass it (e.g. a regression from fetch to XHR).
    await context.route(/\/api(?:\/|\?|$)/, (route) => { violations++; return route.abort() })
    // No broad live lists: supply the verified project and read only the owned ticket.
    await context.exposeBinding('slice5Api', async (_source, path, method, body) => {
      const handle = async () => {
        const url = new URL(path, origin)
        assert.ok(url.origin === origin, 'cross-origin fixture request')
        const key = url.pathname
        if (method === 'GET') {
          if (key === `${task}/projects`) return { json: list([project]) }
          if (key === `${task}/tickets` && url.searchParams.get('project') === 'LIVE') return { json: list([await ownedTicket()]) }
          if ([`${ticketPath}/comments`, `${projectPath}/arcs`].includes(key)) return { json: list([]) }
          if (key === ticketPath) return { json: await ownedTicket() }
        }
        if (method === 'GET' && key.startsWith(`${artifact}/`)) return assets.read(url)
        assert.ok(method === 'PATCH' && !url.search && (key === ticketPath || key === assets.filePath), 'unexpected fixture request')
        const pending = hold
        assert.ok(pending && !pending.used, 'write outside armed check')
        pending.used = true
        const action = await pending.promise
        if (action === 'stop') return { offline: true }
        assert.ok(action === 'send' || action === 'refuse' || action === 'offline', 'held write expired')
        const change = JSON.parse(body)
        if (key === assets.filePath) return assets.move(change, pending, action)
        const current = await ownedTicket()
        assert.ok(pending.status && Object.keys(change).length === 2 && change.version === current.version && change.status === pending.status, 'unexpected ticket payload')
        if (action === 'offline') return { offline: true }
        if (action === 'refuse') return { status: 422, json: { code: 'invalid_request', detail: 'slice-5 refusal' } }
        const response = await api(ticketPath, 'PATCH', change)
        return { status: response.status, json: await response.json() }
      }
      const request = handle()
      if (method === 'PATCH') writes.add(request)
      try { return await request } catch { violations++; return { offline: true } } finally { writes.delete(request) }
    })
    await context.addInitScript(() => {
      const native = window.fetch.bind(window)
      window.fetch = async (input, init) => {
        const req = new Request(input, init)
        const url = new URL(req.url)
        if (req.method === 'GET' && url.origin === location.origin && !/\/api(?:\/|$)/.test(url.pathname)) return native(req)
        const result = await window.slice5Api(url.href, req.method, req.body ? await req.text() : undefined)
        if (result.offline) throw new TypeError('fixture write not dispatched')
        if (result.text !== undefined) return new Response(result.text)
        return Response.json(result.json, { status: result.status ?? 200 })
      }
    })
    const ticketUrl = `${origin}/tasks?project=LIVE&id=${ticket.key}`
    const page = await context.newPage()
    const stale = await context.newPage()
    for (const tab of [page, stale]) {
      tab.on('pageerror', () => { pageErrors++ })
      await tab.goto(ticketUrl)
      await controlled(tab)
      await shown(tab, 'todo').waitFor()
    }
    phase = 'ticket optimistic status'
    arm({ status: 'in_progress' })
    const ms = await changeStatus(page, 'in progress')
    assert.ok((await ownedTicket()).status === 'todo', 'ticket was dispatched while held')
    assert.ok(await page.locator(statusButton).evaluate((node) => document.activeElement === node), 'status lost focus')
    hold.resolve('send')
    // The other tab must render the committed value, not the first tab's private overlay.
    // Drain the fixture write before triggering the other tab’s focus refresh.
    await Promise.all(writes)
    phase = 'ticket convergence'
    await stale.evaluate(() => window.dispatchEvent(new Event('focus')))
    await shown(stale, 'in progress').waitFor()
    await shown(page, 'in progress').waitFor()
    phase = 'ticket refusal'
    arm({ status: 'todo' })
    const refusedMs = await changeStatus(page, 'todo')
    hold.resolve('refuse')
    await page.getByText('slice-5 refusal', { exact: true }).waitFor()
    await shown(page, 'in progress').waitFor()
    phase = 'ticket offline'
    arm({ status: 'todo' })
    const offlineMs = await changeStatus(page, 'todo')
    hold.resolve('offline')
    await page.getByText('write not confirmed. current state refreshed.', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'retry', exact: true }).waitFor()
    await shown(page, 'in progress').waitFor()
    assert.ok((await ownedTicket()).status === 'in_progress', 'rejected write changed stored status')
    await stale.close()
    phase = 'artifact setup'
    await assets.create()
    phase = 'artifact move and Sonner'
    const artifactMs = await checkArtifacts(page, origin, assets, (destination) => arm({ destination }),
      () => Promise.all(writes), options.viewport.width)
    assert.ok(violations === 0 && pageErrors === 0, 'fixture or browser error')
    proof = `PASS ${cell}: controlled /sw.js in both tabs; ticket ${ms.toFixed(2)} ms, refusal ${refusedMs.toFixed(2)} ms, offline ${offlineMs.toFixed(2)} ms; artifact ${artifactMs.toFixed(2)} ms; artifact cleanup verified`
  } catch (error) {
    // Do not print Playwright call logs or response bodies: they can contain private URLs.
    failures.push(`${phase} failed (${error.name === 'AssertionError' ? error.message : error.name})`)
  } finally {
    hold?.resolve('stop')
    await context.close().catch(() => { failures.push('browser context close failed') })
    await Promise.allSettled(writes)
    await assets.cleanup().catch((error) => {
      failures.push(`artifact cleanup failed for generated fixture ${nonce} (${error.name === 'AssertionError' ? error.message : error.name})`)
    })
  }
  if (failures.length) throw new Error(`${cell}: ${failures.join('; ')}`)
  console.log(proof)
}

const controlled = (page) => page.waitForFunction(() => navigator.serviceWorker.controller?.scriptURL === `${location.origin}/sw.js`)

async function changeStatus(page, label) {
  await page.locator(statusButton).click()
  const option = page.getByRole('option', { name: label, exact: true })
  return visibleChange(option, `${statusButton} .filter-value`, label, '.tasks-panel')
}

async function visibleChange(trigger, selector, label, scope) {
  await trigger.waitFor()
  const elapsed = await trigger.evaluate((node, { selector, label, scope }) => new Promise((resolve) => {
    const normalize = (text) => text.trim().replace(/\s+/g, ' ')
    const start = performance.now()
    const finish = (ms) => { observer.disconnect(); clearTimeout(deadline); resolve(ms) }
    const check = () => {
      if ([...document.querySelectorAll(selector)].some((control) => control.getClientRects().length &&
        getComputedStyle(control).visibility === 'visible' &&
        (normalize(control.innerText) === label || control.getAttribute('aria-label') === `up to ${label}`))) {
        finish(performance.now() - start)
      }
    }
    // Observe the containing tree; an update may replace the trigger instead of editing its text.
    const observer = new MutationObserver(check)
    observer.observe(document.querySelector(scope), { subtree: true, childList: true, characterData: true, attributes: true })
    const deadline = setTimeout(() => finish(null), 100)
    node.click()
    check()
  }), { selector, label, scope })
  assert.ok(elapsed !== null && elapsed < 100, `visible value did not update in <100 ms (${elapsed ?? 'no sample'})`)
  return elapsed
}

function exactOwned(items, name, parent, parentField) {
  const matches = items.filter((item) => item.name === name && item[parentField] === parent)
  assert.ok(matches.length <= 1, 'multiple exact fixture names; refusing cleanup')
  assert.ok(!matches.length || id(matches[0].id), 'invalid fixture ID; refusing cleanup')
  return matches[0]
}

function artifactFixture(api, json, name) {
  const childName = 'dest'
  const filename = 'sample.txt'
  let root, child, file
  let findRootOnCleanup = false
  const rootMatch = async () => exactOwned((await json(`${folderList('')}&q=${name}`)).folders, name, null, 'parent_id')
  const canOwnFolder = (f, id, name, parent) => f?.id === id && f.name === name && f.parent_id === parent
  const ownsFolder = async (folder) => {
    assert.ok(folder === root || folder === child, 'folder not in fixture ledger')
    const data = await json(folderList(folder))
    assert.ok(data.path[0]?.id === root && data.path[0]?.name === name && data.path.length === (folder === root ? 1 : 2) &&
      (folder === root || (data.path[1]?.id === child && data.path[1]?.name === childName)), 'folder ownership check failed')
    return data
  }
  const ownsFile = async (f) => {
    assert.ok(f.id === file && f.name === filename && (f.folder_id === root || f.folder_id === child), 'file ownership check failed')
    await ownsFolder(f.folder_id)
    return f
  }
  const createOwned = async (create, check, remember, recover) => {
    try {
      const result = await create()
      assert.ok(id(result.id) && check(result), 'invalid created fixture identity')
      remember(result.id)
    } catch (error) {
      const found = await recover()
      if (found) remember(found.id)
      throw error
    }
  }
  // DELETE moves to Trash, so the fixture's own Trash entry, found by exact root ID, is deleted permanently too.
  async function remove(path, verifyPath, verifyOwnership, type, item, itemName) {
    let returned
    if ((await api(verifyPath)).status !== 404) {
      await verifyOwnership()
      // Even if DELETE loses its response, verify absence by exact ID.
      returned = await api(path, 'DELETE').then((res) => res.ok ? res.json() : undefined).catch(() => undefined)
      assert.ok((await api(verifyPath)).status === 404, 'fixture deletion not verified')
    }
    const owned = async () => {
      const data = await json(`${trash}?q=${encodeURIComponent(itemName)}&limit=200`)
      assert.ok(data.total === data.items.length, 'too many trash matches; refusing cleanup')
      const found = data.items.filter((entry) => entry.root_id === item)
      assert.ok(found.length <= 1 && found.every((entry) => id(entry.id) && entry.root_type === type && entry.name === itemName) &&
        (!returned || found.every((entry) => entry.id === returned.id)), 'trash ownership check failed')
      return found
    }
    for (const entry of await owned()) await api(`${trash}/${entry.id}`, 'DELETE').catch(() => {})
    assert.ok(!(await owned()).length, 'fixture trash residue')
  }
  return {
    get root() { return root }, get child() { return child }, get name() { return name }, childName, filename,
    get filePath() { return file && `${files}/${file}` },
    async create() {
      await createOwned(() => json(folders, 'POST', { name }), (f) => f.name === name && f.parent_id === null,
        (value) => { root = value }, () => { findRootOnCleanup = true })
      await ownsFolder(root)
      await createOwned(() => json(folders, 'POST', { name: childName, parent_id: root }), (f) => f.name === childName && f.parent_id === root,
        (value) => { child = value }, async () => exactOwned((await ownsFolder(root)).folders, childName, root, 'parent_id'))
      await ownsFolder(root)
      const upload = new FormData()
      upload.append('file', new Blob(['slice-5\n'], { type: 'text/plain' }), filename)
      await createOwned(() => json(`${files}?folder=${root}`, 'POST', upload), (f) => f.name === filename && f.folder_id === root,
        (value) => { file = value }, async () => exactOwned((await json(`${files}?folder=${root}&limit=2&q=${filename}`)).items, filename, root, 'folder_id'))
    },
    async file() { return ownsFile(await json(this.filePath)) },
    async read(url) {
      const key = url.pathname
      if (key === `${artifact}/limits`) return { json: await json(key) }
      if (file && key === this.filePath) return { json: await this.file() }
      if (file && key === `${this.filePath}/raw`) {
        await this.file()
        const raw = await api(key)
        assert.ok(raw.ok, 'fixture preview read failed')
        return { text: await raw.text() }
      }
      assert.ok(key === files && root, 'unexpected artifact read')
      const { folder, q, limit, offset } = Object.fromEntries(url.searchParams)
      assert.ok(url.searchParams.size === 4 && q === '' && offset === '0' && (limit === '1' || limit === '50'), 'unexpected listing scope')
      // Finder's ancestor column needs a root listing, but its only authorized row is our folder.
      if (folder === '') return { json: { ...list([]), folders: [{ ...(await ownsFolder(root)).path[0], parent_id: null }], folder_total: 1, path: [] } }
      assert.ok(folder === root || folder === child, 'unexpected folder listing')
      const data = await json(`${files}?folder=${folder}&limit=${limit}&offset=${offset}`)
      const filteredItems = data.items.filter((f) => f.id === file && f.name === filename && (f.folder_id === root || f.folder_id === child))
      assert.ok(data.items.length === filteredItems.length && data.folders.every((f) => canOwnFolder(f, child, childName, root)), 'unexpected content in owned folder')
      return { json: data }
    },
    async move(change, pending, action) {
      const destination = change.folder_id
      assert.ok(Object.keys(change).length === 1 && (destination === root || destination === child) && destination === pending.destination, 'unexpected file move')
      await this.file()
      await ownsFolder(destination)
      if (action === 'offline') return { offline: true }
      const response = await api(this.filePath, 'PATCH', change)
      return { status: response.status, json: await response.json() }
    },
    async cleanup() {
      if (findRootOnCleanup) {
        root = (await rootMatch())?.id
        if (!root) return
      }
      if (file) await remove(this.filePath, this.filePath, () => this.file(), 'file', file, filename)
      if (child) await remove(`${folders}/${child}`, folderList(child), () => ownsFolder(child), 'folder', child, childName)
      if (root) await remove(`${folders}/${root}`, folderList(root), () => ownsFolder(root), 'folder', root, name)
      if (findRootOnCleanup) assert.ok(!(await rootMatch()), 'ambiguous root fixture still present')
    },
  }
}

async function checkArtifacts(page, origin, assets, arm, settle, width) {
  const { root, child, childName, name, filename } = assets
  const artifactUrl = `${origin}/artifacts/${assets.filePath.split('/').at(-1)}`
  const fileRow = (column) => column.getByRole('option').filter({ has: page.getByText(filename, { exact: true }) })
  const move = async () => {
    await page.getByRole('button', { name: 'file actions', exact: true }).click()
    await page.getByRole('menuitem', { name: 'move to folder', exact: true }).click()
  }
  const crumbSelector = `.crumbs a[href="/artifacts?folder=${child}"]:not(.crumb.dots:not(.up) a)`
  const crumb = page.locator(crumbSelector).filter({ visible: true })
  const toast = page.locator('[data-sonner-toast]')
  const undo = page.getByRole('button', { name: 'undo', exact: true })
  await page.goto(artifactUrl)
  await controlled(page)
  await page.evaluate(() => { Object.defineProperty(navigator.clipboard, 'writeText', { value: async () => {} }) })
  await move()
  await page.getByRole('button', { name: childName, exact: true }).click()
  const held = arm(child)
  const elapsed = await visibleChange(page.getByRole('button', { name: `move to ${childName}`, exact: true }), crumbSelector, childName, 'body')
  await crumb.waitFor()
  assert.ok((await assets.file()).folder_id === root, 'file moved while held')
  held.resolve('send')
  await undo.waitFor()
  assert.ok((await assets.file()).folder_id === child, 'move did not converge')
  assert.ok(!(await undo.evaluate((node) => document.activeElement === node)), 'toast stole focus')

  await page.getByText('use curl', { exact: true }).click()
  const copy = page.getByRole('button', { name: 'copy', exact: true })
  await copy.click()
  await copy.click()
  await page.waitForFunction(() => document.querySelectorAll('[data-sonner-toast]').length === 3)
  assert.ok(await toast.filter({ visible: true }).count() === 2, 'Sonner should show only two toasts at rest')

  await move()
  await page.getByRole('button', { name: 'up one folder' }).click()
  arm(root).resolve('send')
  await page.getByRole('button', { name: `move to ${name}`, exact: true }).click()
  await page.getByText(`moved ${filename} to ${name}.`, { exact: true }).waitFor({ state: 'attached' })
  await page.getByText(`moved ${filename} to ${childName}.`, { exact: true }).waitFor({ state: 'detached' })
  await page.mouse.move(width - 1, 1)
  await undo.waitFor()
  assert.ok(await page.getByRole('button', { name: 'undo', exact: true, includeHidden: true }).count() === 1, 'move toasts did not coalesce')
  await undo.hover()
  await page.clock.install()
  await page.clock.fastForward(6100)
  assert.ok(await undo.isVisible(), 'hover did not pause undo')
  await undo.focus()
  await page.mouse.move(width - 1, 1)
  await page.clock.fastForward(6100)
  assert.ok(await undo.isVisible(), 'keyboard focus did not pause undo')
  arm(child).resolve('send')
  await undo.click()
  await crumb.waitFor()
  await settle()
  assert.ok((await assets.file()).folder_id === child, 'undo did not converge')
  // Finder independently checks the committed membership on desktop.
  if (width === 1440) {
    await page.goto(`${origin}/artifacts?folder=${child}`)
    await controlled(page)
    const source = page.getByRole('listbox', { name: childName, exact: true })
    const destination = page.getByRole('listbox', { name, exact: true })
    const row = fileRow(source)
    await row.waitFor()
    assert.ok(await row.getAttribute('aria-selected') === 'false', 'drag fixture was selected')
    const drag = arm(root)
    const transfer = await page.evaluateHandle(() => new DataTransfer())
    await row.dispatchEvent('dragstart', { dataTransfer: transfer })
    const target = page.getByRole('listbox', { name: 'artifacts', exact: true }).getByRole('option', { name, exact: true })
    await target.dispatchEvent('drop', { dataTransfer: transfer })
    await row.waitFor({ state: 'detached', timeout: 1000 })
    await fileRow(destination).waitFor({ timeout: 1000 })
    assert.ok((await assets.file()).folder_id === child, 'drag dispatched while held')
    drag.resolve('send')
    await page.getByText(`moved ${filename} to ${name}.`, { exact: true }).waitFor()
    assert.ok((await assets.file()).folder_id === root && !new URL(page.url()).searchParams.has('id'), 'drag did not converge without selection')
  }
  return elapsed
}

async function checkAmbiguousRoot(api, json) {
  for (const count of [0, 1, 2]) {
    const name = `s5-ambiguous-${count}`
    const search = `${folderList('')}&q=${name}`
    const lost = new Error('injected lost root create response')
    const trashSearch = `${trash}?q=${name}&limit=200`
    let committed, trashed, lookups = 0, deletes = 0, purges = 0, trashReads = 0, unexpected = false
    const reads = []
    const fixture = artifactFixture(async (path, method = 'GET') => {
      if (count !== 1 || !(method === 'GET' && path === folderList(committed) ||
        method === 'DELETE' && path === `${folders}/${committed}` ||
        method === 'DELETE' && trashed && path === `${trash}/${trashed}`)) {
        unexpected = true // Cleanup may swallow a failed DELETE before verifying absence.
        throw new Error('unexpected ambiguous-root cleanup request')
      }
      const response = await api(path, method)
      if (path === `${folders}/${committed}`) {
        deletes++
        trashed = (await response.clone().json()).id
      } else if (method === 'DELETE') {
        assert.equal(response.status, 204)
        purges++
      } else reads.push(response.status)
      return response
    }, async (path, method = 'GET', body) => {
      if (method === 'POST') {
        assert.ok(path === folders && body?.name === name && Object.keys(body).length === 1,
          'unexpected ambiguous-root create request')
        if (count) committed = (await json(path, method, body)).id
        throw lost
      }
      assert.ok(method === 'GET' && (path === search || count === 1 && (path === folderList(committed) || trashed && path === trashSearch)),
        'unexpected ambiguous-root fixture read')
      const data = await json(path)
      if (path === trashSearch) trashReads++
      if (path !== search) return data
      lookups++
      assert.ok(data.folders.length === (committed && deletes === 0 ? 1 : 0), 'unexpected stored root count')
      // These rows exist only in the response. The local DB enforces unique root names.
      data.folders.push({ id: 'a'.repeat(32), name: `${name}-unrelated-canary`, parent_id: null },
        { id: 'b'.repeat(32), name, parent_id: 'c'.repeat(32) })
      if (count > 1) data.folders.push({ id: 'd'.repeat(32), name, parent_id: null })
      return data
    }, name)

    await assert.rejects(fixture.create(), (error) => error === lost)
    assert.ok(fixture.root === undefined && lookups === 0, 'ambiguous create guessed ownership before cleanup')
    if (count > 1) await assert.rejects(fixture.cleanup(), /multiple exact fixture names; refusing cleanup/)
    else await fixture.cleanup()
    assert.ok(fixture.root === (count === 1 ? committed : undefined) && fixture.child === undefined &&
      fixture.filePath === undefined, 'unexpected entry in ambiguous-root fixture ledger')
    assert.ok(!unexpected, 'cleanup requested a path outside the owned root')
    assert.equal(deletes, count === 1 ? 1 : 0)
    assert.equal(purges, count === 1 ? 1 : 0)
    assert.equal(trashReads, count === 1 ? 2 : 0)
    assert.deepEqual(reads, count === 1 ? [200, 404] : [])
    assert.equal(lookups, count === 1 ? 2 : 1)
    if (count > 1) assert.ok((await api(folderList(committed))).status === 200, 'refused cleanup changed stored root')
  }
  console.log('PASS ambiguous artifact root: 0 no delete; 1 exact delete, 404, and its trash entry deleted permanently; >1 refused without delete')
}

await run().catch((error) => { console.error(error.message); process.exitCode = 1 })
