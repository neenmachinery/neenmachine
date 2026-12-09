// Local: uv sync --locked; cd web; bun run build; node check/slice-16-live.mjs local
// Live (after review and local proof): SLICE_16_ORIGIN=<origin> node check/slice-16-live.mjs live FULL_SHA
// Name reuse after trash, then trash, undo, Trash-view restore and permanent delete on one generated temporary folder; ends with zero residue.
import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { once } from 'node:events'
import { mkdir, mkdtemp, rm } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'
import { artifactNavigationURL } from './artifact-navigation.mjs'
import { verifyServedAssets } from './served-assets.mjs'

const api = '/artifacts/api'
const files = `${api}/files`
const folders = `${api}/folders`
const trash = `${api}/trash`
const filename = 'sample.txt'
const child = 'drafts'
const timeout = 5000
const web = fileURLToPath(new URL('../', import.meta.url))
const [mode, revision, ...extra] = process.argv.slice(2)
const local = mode === 'local'
const configured = process.env.SLICE_16_ORIGIN
const target = URL.parse(configured ?? '')
const id = (value) => typeof value === 'string' && /^[a-f0-9]{32}$/.test(value)

async function run() {
  assert.ok(!extra.length && ((local && !revision && !configured) || (mode === 'live' && /^[a-f0-9]{40}$/.test(revision ?? '') &&
    target?.href === `${target?.origin}/` && !target.username && !target.password &&
    (target.protocol === 'https:' || (target.protocol === 'http:' && target.hostname === '127.0.0.1')))),
  'use local with no origin, or live FULL_SHA with SLICE_16_ORIGIN set to an HTTPS or IPv4 loopback origin')
  const git = (...args) => execFileSync('git', args, { cwd: web, encoding: 'utf8' }).trim()
  git('cat-file', '-e', 'HEAD:web/check/slice-16-live.mjs')
  assert.equal(git('status', '--porcelain', '--', 'check/slice-16-live.mjs'), '', 'run the committed gate')
  const head = git('rev-parse', 'HEAD')
  if (!local) assert.equal(head, revision, 'checkout revision mismatch (no live requests made)')
  console.log(`checkout ${head}`)
  const processes = []
  const storage = local ? await mkdtemp(join(web, 'node_modules', '.nm-slice-16-')) : undefined
  let server
  try {
    const upstream = local ? await service(storage, processes) : null
    if (local) server = await preview({ root: web, preview: { host: '127.0.0.1', port: 0 } })
    const origin = local ? `http://127.0.0.1:${server.httpServer.address().port}` : target.origin
    const request = async (path, method = 'GET', body) => {
      try {
        return await fetch(`${upstream ?? origin}${path}`, { method, redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(timeout), body,
          headers: typeof body === 'string' ? { 'Content-Type': 'application/json' } : {} })
      } catch { throw new Error(`${method}: fixture transport failed`) }
    }
    const json = async (path, method, body) => {
      const res = await request(path, method, body)
      assert.ok(res.ok, `${method ?? 'GET'}: fixture returned HTTP ${res.status}`)
      return res.status === 204 ? null : res.json()
    }
    if (local) await checkAmbiguousRoot(request, json)
    else {
      const snapshot = await json('/api/services')
      assert.ok(!snapshot.error && [revision, revision.slice(0, 7)].includes(snapshot.revision), 'live revision mismatch')
    }
    console.log(`${local ? 'local' : 'live'}: ${await verifyServedAssets(origin)} served assets verified by GET`)
    for (const engine of [chromium, webkit]) {
      const browser = await engine.launch()
      try {
        for (const width of [390, 1440]) for (const colorScheme of ['light', 'dark']) {
          await runCell(browser, { viewport: { width, height: width < 700 ? 844 : 900 }, colorScheme, hasTouch: width < 700 },
            origin, request, json, `${engine.name()} ${width} ${colorScheme}`)
        }
      } finally { await browser.close() }
    }
    console.log('PASS 8/8: name freed by trash, trash, undo, Trash restore of two entries in a row, permanent delete; active service worker; zero residue')
  } finally {
    try { await server?.close() } finally {
      await Promise.all(processes.map(async (child) => {
        if (child.exitCode !== null || child.signalCode !== null) return
        const done = once(child, 'exit', { signal: AbortSignal.timeout(timeout) })
        child.kill()
        await done
      }))
      if (storage) await rm(storage, { recursive: true, force: true })
    }
  }
}

// The real artifacts API on private temporary storage.
async function service(storage, processes) {
  const child = spawn('../.venv/bin/uvicorn', ['nm_svc_artifacts.app:app', '--host', '127.0.0.1', '--port', '0', '--no-access-log'], {
    cwd: web, stdio: ['ignore', 'ignore', 'pipe'], env: { PATH: process.env.PATH, NM_HOME: storage,
      NM_DATA_DIR: storage, NM_ARTIFACTS_DIR: join(storage, 'blobs'), NM_PAGES_ORIGIN: 'https://pages.invalid:10000', NM_ALLOWED_LOGINS: '' },
  })
  processes.push(child)
  const ready = Promise.withResolvers()
  child.once('error', () => ready.reject(new Error('cannot launch the local artifacts API; run uv sync --locked')))
  child.once('exit', () => ready.reject(new Error('local artifacts API exited')))
  createInterface({ input: child.stderr }).on('line', (line) => {
    const match = line.match(/Uvicorn running on (http:\/\/127\.0\.0\.1:\d+)/)
    if (match) ready.resolve(match[1])
  })
  const deadline = setTimeout(() => ready.reject(new Error('local artifacts API did not start')), timeout)
  try { return await ready.promise } finally { clearTimeout(deadline) }
}

// Only after an ambiguous root create: one exact name at the top level is ours; more is refused. Other rows stay in memory.
export function exactRoot(rows, name) {
  const matches = rows.filter((row) => row.name === name && row.parent_id === null)
  assert.ok(matches.length <= 1, 'multiple exact fixture names; refusing cleanup')
  assert.ok(!matches.length || id(matches[0].id), 'invalid fixture ID; refusing cleanup')
  return matches[0]?.id
}

// The owned-id ledger. Every mutation proves ownership first; cleanup leaves nothing active or in Trash.
function fixture(request, json, name) {
  const ledger = { root: undefined, file: undefined, children: new Set(), batches: new Set() }
  let recoverRoot = false
  const ownedEntries = async () => {
    const found = []
    for (const q of [name, filename, child]) {
      const data = await json(`${trash}?q=${encodeURIComponent(q)}&limit=200`)
      found.push(...data.items.filter((entry) => (entry.root_id === ledger.root && entry.root_type === 'folder' && entry.name === name) ||
        (entry.root_id === ledger.file && entry.root_type === 'file' && entry.name === filename) ||
        (ledger.children.has(entry.root_id) && entry.root_type === 'folder' && entry.name === child)))
    }
    return [...new Map(found.map((entry) => [entry.id, entry])).values()]
  }
  const rootActive = async () => {
    const res = await request(`${files}?folder=${ledger.root}&limit=1`)
    if (res.status === 404) return false
    const data = await res.json()
    assert.ok(res.ok && data.path.length === 1 && data.path[0].id === ledger.root && data.path[0].name === name, 'root ownership check failed')
    return true
  }
  return {
    ledger, name,
    async create() {
      try {
        const root = await json(folders, 'POST', JSON.stringify({ name }))
        assert.ok(id(root.id) && root.name === name && root.parent_id === null, 'invalid created root')
        ledger.root = root.id
      } catch (error) {
        recoverRoot = true
        throw error
      }
      assert.ok(await rootActive())
      const upload = new FormData()
      upload.append('file', new Blob(['slice-16\n'], { type: 'text/plain' }), filename)
      const file = await json(`${files}?folder=${ledger.root}`, 'POST', upload).catch(async (error) => {
        // An ambiguous upload is found inside the owned root by exact name.
        const data = await json(`${files}?folder=${ledger.root}&limit=2&q=${filename}`)
        const match = data.items.filter((item) => item.name === filename && item.folder_id === ledger.root)
        assert.ok(match.length <= 1, 'multiple fixture uploads; refusing cleanup')
        ledger.file = match[0]?.id
        throw error
      })
      assert.ok(id(file.id) && file.name === filename && file.folder_id === ledger.root, 'invalid uploaded fixture')
      ledger.file = file.id
    },
    async file() {
      const res = await request(`${files}/${ledger.file}`)
      if (res.status === 404) return null
      const file = await res.json()
      assert.ok(file.id === ledger.file && file.name === filename, 'file ownership check failed')
      return file
    },
    rootActive, ownedEntries,
    // A trashed folder frees its name: delete, recreate the same name, then remove both.
    async recreateChild() {
      const body = JSON.stringify({ name: child, parent_id: ledger.root })
      const create = async () => {
        const res = await request(folders, 'POST', body)
        assert.equal(res.status, 201, `child create returned HTTP ${res.status}`)
        const row = await res.json()
        assert.ok(id(row.id) && row.name === child && row.parent_id === ledger.root, 'invalid child folder')
        ledger.children.add(row.id)
        return row
      }
      const first = await create()
      const entries = [await json(`${folders}/${first.id}`, 'DELETE')]
      const second = await create()
      assert.equal((await request(folders, 'POST', body)).status, 409, 'an active duplicate name was accepted')
      entries.push(await json(`${folders}/${second.id}`, 'DELETE'))
      for (const entry of entries) {
        assert.ok(ledger.children.has(entry.root_id) && entry.name === child, 'unexpected child trash entry')
        assert.equal((await request(`${trash}/${entry.id}`, 'DELETE')).status, 204, 'child purge failed')
      }
    },
    async cleanup() {
      if (recoverRoot && !ledger.root) {
        const data = await json(`${files}?folder=&limit=1&q=${encodeURIComponent(name)}`)
        ledger.root = exactRoot(data.folders, name)
        if (!ledger.root) return
      }
      if (!ledger.root) return
      if (await rootActive()) {
        const entry = await json(`${folders}/${ledger.root}`, 'DELETE')
        assert.ok(entry.root_id === ledger.root && entry.name === name, 'unexpected trash entry')
      }
      // Nested file batches go before the folder batch that holds them.
      const entries = (await ownedEntries()).sort((a, b) => a.deleted_at.localeCompare(b.deleted_at))
      for (const entry of entries) {
        const res = await request(`${trash}/${entry.id}`, 'DELETE')
        assert.ok(res.status === 204 || res.status === 404, `fixture purge returned HTTP ${res.status}`)
      }
      assert.ok(!(await rootActive()) && (!ledger.file || (await this.file()) === null), 'fixture still active')
      assert.deepEqual(await ownedEntries(), [], 'fixture still in trash')
    },
  }
}

async function runCell(browser, options, origin, request, json, cell) {
  const context = await browser.newContext({ ...options, serviceWorkers: 'allow' })
  context.setDefaultTimeout(timeout)
  const assets = fixture(request, json, `s16-trash-gate-${randomBytes(12).toString('hex')}`)
  const { ledger, name } = assets
  const failures = []
  let violations = 0, pageErrors = 0, step = 'setup'
  try {
    await assets.create()
    step = 'delete then recreate the same folder name'
    await assets.recreateChild()
    step = 'setup'
    // Every browser API request goes through this checked bridge; unrelated rows never reach the page.
    await context.route(/\/api(?:\/|\?|$)/, (route) => { violations++; return route.abort() })
    await context.exposeBinding('slice16Api', async (_source, href, method, body) => {
      try {
        const url = new URL(href)
        assert.ok(url.origin === origin, 'cross-origin request')
        const path = url.pathname
        const pass = async (pathOverride = path + url.search) => {
          const res = await request(pathOverride, method, body)
          return { status: res.status, text: res.status === 204 ? '' : await res.text() }
        }
        if (method === 'GET' && path === `${api}/limits`) return pass()
        if (method === 'GET' && path === files) {
          const folder = url.searchParams.get('folder')
          assert.ok(url.searchParams.get('q') === '' && !url.searchParams.has('everywhere'), 'unexpected listing scope')
          if (folder === '') {
            const active = await assets.rootActive()
            return { status: 200, text: JSON.stringify({ folders: active ? [(await json(`${files}?folder=${ledger.root}&limit=1`)).path[0]]
              .map((root) => ({ ...root, parent_id: null, created_at: '2026-01-01T00:00:00Z' })) : [], path: [], items: [], total: 0,
            limit: Number(url.searchParams.get('limit')), offset: 0 }) }
          }
          assert.ok(folder === ledger.root, 'unexpected folder listing')
          const res = await pass()
          if (res.status === 200) {
            const data = JSON.parse(res.text)
            assert.ok(data.folders.length === 0 && data.items.every((item) => item.id === ledger.file), 'unowned rows in the fixture folder')
          }
          return res
        }
        if (method === 'GET' && (path === `${files}/${ledger.file}` || path === `${files}/${ledger.file}/raw`)) return pass()
        if (method === 'GET' && path === trash) {
          const q = url.searchParams.get('q')
          assert.ok(q === '' && url.searchParams.get('limit') === '200', 'unexpected trash query')
          const items = await assets.ownedEntries()
          return { status: 200, text: JSON.stringify({ items, total: items.length, limit: 200, offset: 0 }) }
        }
        if (method === 'DELETE' && (path === `${files}/${ledger.file}` || path === `${folders}/${ledger.root}`)) {
          assert.ok(path.includes(folders) ? await assets.rootActive() : (await assets.file()) !== null, 'trash target not owned')
          const res = await pass()
          if (res.status === 200) ledger.batches.add(JSON.parse(res.text).id)
          return res
        }
        const batch = path.match(/^\/artifacts\/api\/trash\/([a-f0-9]{32})(\/restore)?$/)
        if (batch && ((method === 'POST' && batch[2]) || (method === 'DELETE' && !batch[2]))) {
          assert.ok((await assets.ownedEntries()).some((entry) => entry.id === batch[1]), 'batch not owned')
          return pass()
        }
        throw new Error('unexpected request')
      } catch {
        violations++
        return { status: 599, text: '{}' }
      }
    })
    await context.addInitScript(() => {
      const native = window.fetch.bind(window)
      window.fetch = async (input, init) => {
        const req = new Request(input, init)
        const url = new URL(req.url)
        if (req.method === 'GET' && url.origin === location.origin && !/\/api(?:\/|$)/.test(url.pathname)) return native(req)
        const result = await window.slice16Api(url.href, req.method, req.body ? await req.text() : undefined)
        if (result.status === 599) throw new TypeError('fixture request refused')
        return new Response(result.status === 204 ? null : result.text, { status: result.status, headers: { 'Content-Type': 'application/json' } })
      }
    })
    const page = await context.newPage()
    page.on('pageerror', () => { pageErrors++ })
    const go = async (ref) => {
      await page.goto(artifactNavigationURL(ref, origin))
      await page.waitForFunction(() => navigator.serviceWorker.controller?.scriptURL === `${location.origin}/sw.js`)
    }
    const text = (value) => page.getByText(value, { exact: true })
    // The Trash panel repeats the restore result; the notice is the one to wait for.
    const toast = (value) => page.locator("[data-sonner-toast]").getByText(value, { exact: true })
    const button = (value) => page.getByRole('button', { name: value, exact: true })
    const fileRow = () => page.getByRole('link', { name: new RegExp(`^${filename.replace('.', '\\.')}`) })
    const folderRow = () => page.getByRole('link', { name: new RegExp(`^${name}`) })
    // Trash sits beside the top-level breadcrumb.
    const openTrash = async () => {
      await go('/artifacts')
      await page.getByRole('link', { name: 'trash', exact: true }).click()
      await page.getByRole('searchbox', { name: 'search trash by name' }).waitFor()
    }
    const trashFileFromPanel = async () => {
      await go(`/artifacts?folder=${ledger.root}&id=${ledger.file}`)
      await button('file actions').click()
      await page.getByRole('menuitem', { name: 'move to trash', exact: true }).click()
      await text(`moved ${filename} to trash.`).waitFor()
      assert.equal(await assets.file(), null, 'file still active after trash')
    }
    // Desktop: the open folder's header menu. Phone: the folder's panel in the top-level list.
    const trashFolderFromMenu = async () => {
      if (options.viewport.width < 700) {
        await go(`/artifacts?id=folder-${ledger.root}`)
        await button('move to trash').click()
      } else {
        await go(`/artifacts?folder=${ledger.root}`)
        await button(`${name} folder actions`).click()
        await page.getByRole('menuitem', { name: 'move to trash', exact: true }).click()
      }
      await text(`moved ${name} to trash.`).waitFor()
      assert.equal(await assets.rootActive(), false, 'folder still active after trash')
    }

    step = 'trash file, undo'
    await trashFileFromPanel()
    assert.ok((await assets.ownedEntries()).some((entry) => entry.root_id === ledger.file), 'file missing from trash')
    await button('undo').click()
    await toast(`restored ${filename}.`).waitFor()
    assert.ok((await assets.file())?.folder_id === ledger.root, 'undo did not restore the file')

    step = 'trash file, restore from Trash'
    await trashFileFromPanel()
    await openTrash()
    await fileRow().click()
    await button('restore').click()
    await toast(`restored ${filename}.`).waitFor()
    await page.getByRole('link', { name: `show in ${name}`, exact: true }).waitFor()
    assert.ok((await assets.file())?.folder_id === ledger.root, 'Trash restore did not restore the file')

    step = 'trash file and folder, restore both from Trash'
    await trashFileFromPanel()
    await trashFolderFromMenu()
    await openTrash()
    await folderRow().click()
    await button('restore').click()
    await toast(`restored ${name}.`).waitFor()
    assert.ok(await assets.rootActive() && (await assets.file()) === null, 'folder restore incomplete')
    // The next entry's panel is its own: no "restoring…" left over from the restored one.
    if (options.viewport.width < 700) await button('back to trash').click()
    await fileRow().click()
    const panel = page.locator('.detail-panel')
    await panel.getByRole('heading', { name: filename, exact: true }).waitFor()
    assert.deepEqual(await panel.locator('.artifact-actions button').evaluateAll((all) => all.map((b) => `${b.textContent}${b.disabled ? ' (disabled)' : ''}`)),
      ['restore', 'delete permanently'], 'next entry after a restore is not ready')
    await button('restore').click()
    await toast(`restored ${filename}.`).waitFor()
    assert.ok((await assets.file())?.folder_id === ledger.root, 'file restore after folder restore incomplete')

    step = 'trash folder, delete permanently'
    await trashFolderFromMenu()
    await openTrash()
    await folderRow().click()
    await button('delete permanently').click()
    const dialog = page.getByRole('dialog', { name: `delete ${name} permanently?` })
    await dialog.getByRole('button', { name: 'delete permanently', exact: true }).click()
    await text(`deleted ${name} permanently.`).waitFor()
    await page.getByText('trash is empty', { exact: true }).waitFor()
    assert.ok(!(await assets.rootActive()) && (await assets.file()) === null, 'permanent delete left active rows')
    assert.deepEqual(await assets.ownedEntries(), [], 'permanent delete left trash entries')
    assert.ok(violations === 0 && pageErrors === 0, `${violations} bridge violations, ${pageErrors} page errors`)
  } catch (error) {
    // Never print call logs or response bodies: they can name unrelated artifacts.
    failures.push(`${step} failed (${error.name === 'AssertionError' ? error.message : error.name})`)
    if (local) {
      const evidence = join(homedir(), '.zeta/scratch/neenmachine/ux-system/slice-16/failures')
      await mkdir(evidence, { recursive: true })
      await context.pages()[0]?.screenshot({ path: join(evidence, `${cell.replaceAll(' ', '-')}.png`) }).catch(() => {})
      console.error(error.message.split('\n').slice(0, 3).join(' | '))
    }
  } finally {
    await context.close().catch(() => failures.push('browser context close failed'))
    await assets.cleanup().catch((error) => failures.push(`cleanup failed for ${name} (${error.message})`))
  }
  if (failures.length) throw new Error(`${cell}: ${failures.join('; ')}`)
  console.log(`PASS ${cell}: name reuse, undo, Trash restore of file, then folder and file in a row, permanent delete; zero residue for ${name}`)
}

// Lose the root create response after 0, 1 or 2 matching commits; recovery deletes only one exact match.
async function checkAmbiguousRoot(request, json) {
  for (const count of [0, 1, 2]) {
    const name = `s16-ambiguous-${count}-${randomBytes(6).toString('hex')}`
    let committed
    const lossy = async (path, method, body) => {
      if (method === 'POST' && path === folders) {
        if (count) committed = (await json(path, method, body)).id
        throw new Error('injected lost root create response')
      }
      const data = await json(path, method, body)
      if (method === undefined && path.startsWith(`${files}?folder=&`)) {
        data.folders.push({ id: 'a'.repeat(32), name: `${name}-unrelated`, parent_id: null }, { id: 'b'.repeat(32), name, parent_id: 'c'.repeat(32) })
        if (count > 1) data.folders.push({ id: 'd'.repeat(32), name, parent_id: null })
      }
      return data
    }
    const assets = fixture(request, lossy, name)
    await assert.rejects(assets.create(), /injected lost root create response/)
    assert.equal(assets.ledger.root, undefined, 'ownership guessed before cleanup')
    if (count > 1) {
      await assert.rejects(assets.cleanup(), /multiple exact fixture names; refusing cleanup/)
      assert.equal((await request(`${files}?folder=${committed}&limit=1`)).status, 200, 'refused cleanup changed the root')
      const own = fixture(request, json, name)
      own.ledger.root = committed
      await own.cleanup()
    } else {
      await assets.cleanup()
      assert.equal(assets.ledger.root, committed, 'recovered the wrong root')
    }
    if (committed) assert.equal((await request(`${files}?folder=${committed}&limit=1`)).status, 404, 'recovered root still active')
  }
  console.log('PASS ambiguous root: 0 nothing deleted; 1 exact match trashed and purged; >1 refused without change')
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  await run().catch((error) => { console.error(error.message); process.exitCode = 1 })
}
