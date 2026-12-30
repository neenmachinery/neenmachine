// Slice 4 manual browser proof; slice 6 release gate. CI integration: /tasks?view=tickets&id=NM-43.
// From repo root: uv sync --locked; (cd web && bun install --frozen-lockfile && bun run --bun build)
// With Caddy and Playwright Chromium + WebKit: node web/check/board-release.mjs [read-only | visual FULL_SHA EMPTY_PRIVATE_DIR]
import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { once } from 'node:events'
import { access, chmod, lstat, mkdtemp, mkdir, readFile, readdir, realpath, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { setTimeout as wait } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { boardBlockedChords } from '../src/shortcuts.ts'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500

const root = fileURLToPath(new URL('../..', import.meta.url))
const [mode, sha, evidenceArg, ...extra] = process.argv.slice(2)
assert(mode === undefined || mode === 'read-only' && !sha || mode === 'visual' && /^[0-9a-f]{40}$/.test(sha) && evidenceArg && !extra.length,
  'usage: node web/check/board-release.mjs [read-only | visual FULL_SHA EMPTY_PRIVATE_DIR]')
const git = (...args) => execFileSync('git', args, { cwd: root, encoding: 'utf8' }).trim()
const evidence = evidenceArg && resolve(evidenceArg)
if (evidence) {
  assert.equal(git('rev-parse', 'HEAD'), sha)
  git('cat-file', '-e', 'HEAD:web/check/board-release.mjs')
  assert.equal(git('status', '--porcelain', '--untracked-files=all'), '', 'commit the candidate before capturing')
  const info = await lstat(evidence)
  assert(info.isDirectory() && (info.mode & 0o777) === 0o700 && info.uid === process.getuid())
  assert.equal(await realpath(evidence), evidence, 'use the resolved private evidence path')
  assert.deepEqual(await readdir(evidence), [], 'use an empty evidence directory')
}
const dist = join(root, 'web/dist')
const python = join(root, '.venv/bin/python')
await Promise.all([access(join(dist, 'index.html')), access(python)])
const host = '127.0.0.1'
const address = port => `${host}:${port}`
const sockets = [createServer(), createServer(), createServer()]
const children = []
const scratch = await mkdtemp(join(tmpdir(), 'board-release-'))
const timeout = 6000

async function launch(cmd, args, env, url) {
  const proc = spawn(cmd, args, { cwd: scratch, env, stdio: ['ignore', 'ignore', 'pipe'] })
  let stderr = ''
  proc.stderr.on('data', data => { stderr = (stderr + data).slice(-8000) })
  const closed = new Promise(resolve => proc.once('close', resolve))
  const failed = new Promise(resolve => proc.once('error', resolve))
  children.push({ proc, closed })
  const deadline = performance.now() + timeout
  while (performance.now() < deadline) {
    const error = await Promise.race([failed, closed.then(code => new Error(`exited ${code}`)), wait(50)])
    if (error) throw new Error(`${cmd}: ${error.message}\n${stderr}`)
    const response = await fetch(url, { signal: AbortSignal.timeout(500) }).catch(() => null)
    if (response?.ok) return
  }
  throw new Error(`${cmd} did not become ready\n${stderr}`)
}

const rect = {
  id: 'mark', type: 'rectangle', x: 100, y: 100, width: 180, height: 110, angle: 0,
  strokeColor: '#1e1e1e', backgroundColor: '#a5d8ff', fillStyle: 'solid', strokeWidth: 2,
  strokeStyle: 'solid', roughness: 0, opacity: 100, groupIds: [], frameId: null,
  roundness: null, seed: 145, boundElements: null, locked: false,
}
const invalidSceneNotice = 'this scene contains unsupported or invalid board elements'
const magicFrame = { ...rect, type: 'magicframe', name: 'Generated frame' }
const imageNotice = 'images are not supported on this board'
const linkNotice = 'links are not supported on this board'
const elbowNotice = 'elbow arrows cannot be created or reshaped on this board'
const canvas = page => page.locator('.excalidraw canvas.interactive').first()
const revision = (page, n) => page.locator(`.board-title[data-revision="${n}"]`).waitFor()
// The editor's trash action lives in its one "board actions" menu; history and the board image show beside the canvas.
const actions = page => page.getByRole('button', { name: 'board actions', exact: true })
const boardAction = async (page, name) => {
  await actions(page).click()
  await page.getByRole('menuitem', { name, exact: true }).click()
}
const feedback = (page, text) => page.getByRole('alert').getByText(text, { exact: true })
const dismiss = page => page.getByRole('button', { name: 'dismiss', exact: true }).click()
const pixels = page => page.locator('.board-canvas canvas.static').evaluateAll(nodes => nodes.map(c => c.toDataURL()))
const rendered = page => page.waitForFunction(() => {
  const canvas = document.querySelector('.board-canvas canvas.static')
  return canvas?.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data.some((v, i) => i % 4 === 3 && v > 0)
}, undefined, { timeout })

async function fixture(origin, elements, title = 'release check board') {
  const request = async (path, body) => {
    const response = await fetch(`${origin}/board/api/boards${path}`, {
      signal: AbortSignal.timeout(timeout),
      ...(body && { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }),
    })
    assert(response.ok, response.ok ? undefined : `${response.status} ${await response.text()}`)
    return response.json()
  }
  const { id } = await request('', { title })
  const apply = operations => request(`/${id}/apply`, { summary: 'peer edit', operations })
  const stored = async () => {
    const { presence: _presence, ...scene } = await request(`/${id}/scene`)
    return scene
  }
  if (elements.length) await apply(elements.map(element => ({ op: 'add', element })))
  return { url: `${origin}/board/${id}`, id, apply, stored }
}

async function readOnlyBoard(browser, origin, denial) {
  const board = await fixture(origin, [rect])
  assert.equal((await board.stored()).revision, 1)
  const page = await browser.newPage({ serviceWorkers: 'block' })
  await page.route('**/*', route => {
    const request = route.request()
    if (new URL(request.url()).origin !== origin) return route.abort()
    if (request.method() === 'GET') return route.continue()
    if (denial === 'forbidden' && request.url().endsWith('/presence')) return route.fulfill({ status: 403, json: { detail: 'presence denied' } })
    return route.abort()
  })
  try {
    await page.goto(board.url)
    assert.equal(await rendered(page).then(() => true, () => false), true,
      `P-06 (${denial}): GET scene revision 1 paints a visible canvas without a successful presence write`)
    await revision(page, 1)
    await page.locator(denial === 'forbidden' ? '.board-connection.resync' : '.board-connection.reconnecting').waitFor({ timeout })
    await rendered(page)
    assert.equal(await page.getByText('read only', { exact: true }).isVisible(), true)
    await actions(page).click()
    assert.equal(await page.getByRole('menuitem', { name: 'move to trash' }).isDisabled(), true)
    await page.keyboard.press('Escape')
  } finally {
    await page.close()
  }
}

async function boardLifecycle(browser, origin) {
  const page = await browser.newPage({ serviceWorkers: 'block' })
  page.setDefaultTimeout(timeout)
  // These writes go only to the disposable scratch board service.
  await page.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort())
  const title = 'board release lifecycle'
  try {
    await page.goto(`${origin}/board`)
    await page.getByLabel('create a board').fill(title)
    await page.getByRole('button', { name: 'create board', exact: true }).click()
    await page.locator('.board-connection.live').waitFor()
    await revision(page, 0)
    const url = page.url()
    await boardAction(page, 'move to trash')
    await page.waitForURL(`${origin}/board`)
    await page.getByRole('link', { name: 'trash', exact: true }).click()
    await page.getByRole('button', { name: `restore ${title}`, exact: true }).click()
    await page.getByRole('button', { name: 'open', exact: true }).click()
    await page.waitForURL(url)
    await page.locator('.board-connection.live').waitFor()
    await revision(page, 0)
    console.log('  list create → editor → trash → restore → same editor')
  } finally {
    await page.close()
  }
}

async function checkBoard(browser, origin, elements, mobile, test) {
  const board = await fixture(origin, elements)
  // WebKit may bypass Playwright routing when the production worker controls the page.
  const page = await browser.newPage({ serviceWorkers: 'block', colorScheme: 'light',
    viewport: mobile ? { width: 390, height: 844 } : { width: 1440, height: 900 },
    isMobile: mobile, hasTouch: mobile })
  page.setDefaultTimeout(timeout)
  page.setDefaultNavigationTimeout(timeout)
  const warnings = []
  page.on('console', message => {
    const text = message.text()
    if (text === 'Permissions policy violation: unload is not allowed in this document.' || text === 'board check: unload registered') warnings.push(text)
  })
  await page.addInitScript(() => {
    // Force the native file-input route before the editor detects picker support.
    delete window.showOpenFilePicker
    const add = window.addEventListener
    window.addEventListener = function (type, ...args) {
      if (type === 'unload') console.info('board check: unload registered')
      return add.call(this, type, ...args)
    }
  })
  try {
    await page.goto(board.url)
    await canvas(page).waitFor()
    await page.locator('.board-connection.live').waitFor()
    await revision(page, elements.length ? 1 : 0)
    if (elements.length) await rendered(page)
    else await page.getByText('empty canvas · choose a tool to start', { exact: true }).waitFor()
    assert.deepEqual(warnings, [], 'board registered a deprecated unload listener or emitted its policy warning')
    await test(page, board)
    assert.deepEqual(warnings, [])
  } finally {
    await page.close()
  }
}

async function unchanged(page, stored, action, text, close = () => dismiss(page)) {
  const scene = await stored()
  const before = await pixels(page)
  const visible = () => page.locator('.board-minimap').innerHTML()
  const marks = await visible()
  assert(before.length)
  const applies = []
  const record = request => { if (request.url().endsWith('/apply')) applies.push(request.url()) }
  page.on('request', record)
  try {
    await action()
    if (text) await feedback(page, text).waitFor()
    assert.deepEqual(await stored(), scene, 'rejection changed the stored scene or revision')
    // The alert changes the canvas viewport height. Compare the drawing after restoring the viewport.
    assert.equal(await visible(), marks, 'blocked action changed visible marks')
    await close()
    if (text) await feedback(page, text).waitFor({ state: 'hidden', timeout: 9000 })
    await page.waitForFunction(expected => {
      const nodes = [...document.querySelectorAll('.board-canvas canvas.static')]
      return nodes.length === expected.length && nodes.every((c, i) => c.toDataURL() === expected[i])
    }, before, { timeout })
    await revision(page, scene.revision)
    assert.deepEqual(await stored(), scene)
    assert.deepEqual(applies, [], 'a blocked action attempted to persist')
  } finally {
    page.off('request', record)
  }
}

async function namedControls(page, state) {
  // Base UI exposes dialog-edge sentinels as buttons to trap VoiceOver focus on WebKit/macOS: /tasks?view=tickets&id=NM-45.
  const guard = '[data-base-ui-focus-guard]'
  const invalid = await page.locator(guard).evaluateAll((nodes, selector) => nodes.filter(node => {
    const sentinel = `span${selector}[data-type="inside"][tabindex="0"]`
    const dialog = '.dialog[role="dialog"][aria-modal="true"][data-base-ui-focusable]'
    const before = node.previousElementSibling
    const after = node.nextElementSibling
    return !node.matches(sentinel) || node.hasChildNodes() ||
      !(after?.matches(dialog) && after.nextElementSibling?.matches(sentinel) ||
        before?.matches(dialog) && before.previousElementSibling?.matches(sentinel))
  }).map(node => node.outerHTML), guard)
  assert.deepEqual(invalid, [], `${state}: only paired Base UI guards immediately flanking a dialog may be excluded`)
  for (const role of ['button', 'link', 'option', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'radio', 'checkbox', 'switch', 'textbox', 'combobox', 'slider', 'spinbutton', 'tab']) {
    const controls = page.getByRole(role).and(page.locator(`:visible:not(${guard})`))
    const named = page.getByRole(role, { name: /\S/ })
    assert.equal(await controls.and(named).count(), await controls.count(), `${state}: every exposed ${role} needs an accessible name`)
  }
}

async function imageSurface(page) {
  const image = page.getByRole('region', { name: 'board image', exact: true })
  await namedControls(page, 'board image idle')
  // A failed render stays retryable at the same revision.
  let failed = 0
  await page.route('**/render.png?*', route => failed++ ? route.fallback() : route.fulfill({ status: 500, body: '' }))
  await image.getByRole('button', { name: 'render board image', exact: true }).click()
  await image.getByRole('alert').waitFor()
  await namedControls(page, 'board image failed')
  const retry = image.getByRole('button')
  const retryName = await retry.textContent()
  await retry.click()
  assert.equal(await image.getByRole('img').waitFor({ timeout: 10_000 }).then(() => true, () => false), true,
    'retry after a failed render must show the board image')
  assert.match(retryName ?? '', /^retry revision \d+$/)
  await page.unroute('**/render.png?*')
  await image.getByRole('link', { name: /download/i }).waitFor()
  await image.getByRole('img').waitFor()
  await namedControls(page, 'board image ready')
}

async function menuMatrix(page, { stored }) {
  const trigger = page.getByTestId('main-menu-trigger')
  assert.equal(await trigger.isVisible(), false, 'Board zen CSS must keep the editor menu out of the user flow')
  assert.equal(await trigger.and(page.getByRole('button', { name: 'main menu', exact: true, includeHidden: true })).count(), 1,
    'main menu button must have an accessible name')
  await namedControls(page, 'board canvas')
  // Dispatch only to audit the otherwise hidden fallback; no product route opens it.
  const open = () => trigger.dispatchEvent('click')
  const menu = page.locator('.excalidraw .dropdown-menu')
  await unchanged(page, stored, async () => {
    await open()
    await menu.getByRole('button', { name: 'Find on canvas', exact: true }).waitFor()
    assert.equal(await menu.getByRole('button').count(), 2, 'only Find and Help are allowed in the editor menu')
    assert.equal(await menu.getByRole('link').count(), 3)
    for (const [name, href] of [['GitHub', 'https://github.com/excalidraw/excalidraw'], ['X', 'https://x.com/excalidraw'], ['Discord', 'https://discord.gg/UexuTaE']]) {
      assert.equal(await menu.getByRole('link', { name, exact: true }).getAttribute('href'), href)
    }
    await namedControls(page, 'editor menu')
    await menu.getByRole('button', { name: 'Help', exact: true }).click()
    const help = page.getByRole('dialog').filter({ has: page.getByRole('heading', { name: 'Help', exact: true }) })
    await help.waitFor()
    await namedControls(page, 'editor help')
    if (await help.getByRole('button', { name: 'Close', exact: true }).count()) await help.getByRole('button', { name: 'Close', exact: true }).click()
    else await page.keyboard.press('Escape')
    await help.waitFor({ state: 'hidden' })
    await open()
    await menu.getByRole('button', { name: 'Find on canvas', exact: true }).click()
    const search = page.getByRole('textbox', { name: 'Find text on canvas...', exact: true })
    await search.fill('no match')
    await namedControls(page, 'editor search')
    await search.press('Escape')
    await search.waitFor({ state: 'hidden' })
  }, undefined, async () => {})
  console.log('  editor fallback: only Find, Help and external links; unchanged; controls named')
}

async function transfer(page, { text, html, uri, file, type = 'paste' }) {
  const { observed, prevented } = await canvas(page).evaluate((target, { text, html, uri, file, type }) => {
    const data = new DataTransfer()
    if (text) data.setData('text/plain', text)
    if (html) data.setData('text/html', html)
    if (uri) data.setData('text/uri-list', uri)
    if (file) data.items.add(new File(['image fixture'], 'fixture.png', { type: 'image/png' }))
    const box = target.getBoundingClientRect()
    const options = { bubbles: true, cancelable: true, composed: true, clientX: box.x + box.width / 2 + 230, clientY: box.y + box.height / 2 }
    const event = type === 'paste'
      ? new ClipboardEvent('paste', { ...options, clipboardData: data })
      : new DragEvent('drop', { ...options, dataTransfer: data })
    let observed = false
    document.addEventListener(type, e => { observed = e === event }, { capture: true, once: true })
    target.dispatchEvent(event)
    return { observed, prevented: event.defaultPrevented }
  }, { text, html, uri, file, type })
  assert(observed && prevented, `${type} did not reach the board transfer handler`)
}

const clip = (...elements) => JSON.stringify({ type: 'excalidraw/clipboard', elements, files: {} })
const pasteURL = 'https://www.youtube.com/watch?v=board-proof'

async function transferAt(page, route, data) {
  const box = await canvas(page).boundingBox()
  const x = box.x + box.width / 2 + 230
  const y = box.y + box.height / 2
  if (route !== 'context menu') {
    await page.mouse.click(x, y)
    await transfer(page, { ...data, type: route === 'drop' ? 'drop' : 'paste' })
    return
  }
  // Substitute clipboard contents only; real clicks exercise the asynchronous read action.
  await page.evaluate(data => {
    window.boardClipboardReads = 0
    const parts = Object.entries({ 'text/plain': data.text, 'text/html': data.html, 'text/uri-list': data.uri, 'image/png': data.file ? 'fixture' : undefined }).filter(([, value]) => value)
    Object.defineProperty(navigator.clipboard, 'read', { configurable: true, value: async () => {
      window.boardClipboardReads++
      return [{ types: parts.map(([mime]) => mime), getType: async mime => new Blob([parts.find(([key]) => key === mime)[1]], { type: mime }) }]
    } })
  }, data)
  await page.mouse.click(x, y, { button: 'right' })
  const menu = page.locator('.context-menu')
  const paste = menu.getByRole('button', { name: /^Paste (?:Cmd|Ctrl)\+V$/ })
  await paste.waitFor()
  await namedControls(page, 'canvas context menu')
  await paste.click()
  assert.equal(await page.evaluate(() => window.boardClipboardReads), 1)
}

async function targetedAdd(page, { id, stored }, action, checkPaint) {
  const before = await stored()
  const beforePixels = await pixels(page)
  const applies = []
  const record = request => { if (request.url().endsWith(`/${id}/apply`)) applies.push(request.postDataJSON()) }
  page.on('request', record)
  try {
    await action()
    await revision(page, before.revision + 1)
    const after = await stored()
    assert.equal(after.revision, before.revision + 1)
    assert.equal(after.elements.length, before.elements.length + 1)
    const { element, revision: elementRevision } = after.elements.at(-1)
    assert.equal(elementRevision, 1)
    assert.deepEqual(after.elements.slice(0, -1), before.elements)
    assert.equal(applies.length, 1)
    assert.deepEqual(applies[0].operations, [{ op: 'add', element }])
    assert(!('link' in element) && !('customData' in element))
    await checkPaint?.(element)
    assert.notDeepEqual(await pixels(page), beforePixels)
    const history = await page.request.get(`${new URL(page.url()).origin}/board/api/boards/${id}/history`)
    assert(history.ok())
    const { items: [latest] } = await history.json()
    assert.equal(latest.board_revision, after.revision)
    assert.deepEqual(latest.touched_ids, [element.id])
    assert.equal(latest.can_undo, true)
    await page.reload()
    await page.locator('.board-connection.live').waitFor()
    await revision(page, after.revision)
    await rendered(page)
    assert.deepEqual(await stored(), after)
    assert.equal(applies.length, 1)
    return element
  } finally {
    page.off('request', record)
  }
}

async function pasteRoutes(browser, origin) {
  let canonical
  for (const route of ['context menu', 'keyboard', 'drop']) {
    await checkBoard(browser, origin, [rect], false, async (page, board) => {
      const { id: _id, x: _x, y: _y, ...element } = await targetedAdd(page, board, () => transferAt(page, route, { text: pasteURL }))
      assert.equal(element.type, 'text')
      assert.equal(element.text, pasteURL)
      assert.equal(element.originalText, pasteURL)
      canonical ??= element
      assert.deepEqual(element, canonical, `${route}: all canonical fields match except id and position`)
      for (const [name, data, notice] of [
        ['HTML anchor', { text: pasteURL, html: `<a href="${pasteURL}">video</a>` }, linkNotice],
        ['URI list', { text: pasteURL, uri: `# address\r\n${pasteURL}` }, linkNotice],
        ['linked mark', { text: clip({ ...rect, link: pasteURL }) }, linkNotice],
        ['embeddable', { text: clip({ ...rect, type: 'embeddable' }) }, linkNotice],
        ['image file', { file: true }, imageNotice],
        ['mixed HTML image', { text: 'text', html: '<p>text<img src="data:image/png;base64,aA=="></p>' }, imageNotice],
        ['elbow', { text: clip({ ...rect, type: 'arrow', elbowed: true, points: [[0, 0], [15, 15]] }) }, elbowNotice],
      ]) {
        await unchanged(page, board.stored, () => transferAt(page, route, data), notice)
        console.log(`  ${route} ${name}: exact unsupported feedback; unchanged`)
      }
      console.log(`  ${route} plain URL: same canonical text as context menu; one targeted add, history, revision, reload`)
    })
  }
}

async function libraryPicker(page) {
  await page.keyboard.press('Meta+f')
  const search = page.getByRole('textbox', { name: 'Find text on canvas...', exact: true })
  await search.waitFor()
  await namedControls(page, 'keyboard Search')
  await page.getByRole('tab', { name: 'Library', exact: true }).click()
  const panel = page.getByRole('tabpanel')
  await panel.waitFor()
  const libraryMenu = panel.getByRole('button', { name: 'Library: Menu', exact: true })
  assert.equal(await libraryMenu.and(panel.getByTestId('dropdown-menu-button')).count(), 1, 'empty Library menu trigger needs its localized name')
  await namedControls(page, 'empty Library')
  await libraryMenu.click()
  await namedControls(page, 'Library menu')
  return async source => {
    const [chooser] = await Promise.all([
      page.waitForEvent('filechooser'),
      page.getByTestId('lib-dropdown--load').click(),
    ])
    await chooser.setFiles({ name: 'fixture.excalidrawlib', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify({
      type: 'excalidrawlib', version: 2, libraryItems: [{ id: 'fixture', status: 'unpublished', created: 1, elements: [source] }],
    })) })
  }
}

const libraryTile = page => page.locator('.library-unit__active .library-unit__dragger').first()

async function rejectedScene(page, board, action, focused, notice = invalidSceneNotice) {
  await unchanged(page, board.stored, action, notice, async () => {
    assert(await focused.evaluate(node => node === document.activeElement),
      `rejection moved focus to ${await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 220))}`)
    await dismiss(page)
    assert(await focused.evaluate(node => node === document.activeElement), 'dismiss did not restore focus')
  })
}

async function sceneIngress(browser, origin) {
  for (const route of ['keyboard', 'context menu', 'drop', 'Library']) {
    await checkBoard(browser, origin, [rect], false, async (page, board) => {
      const load = route === 'Library' ? await libraryPicker(page) : null
      const focused = load ? page.getByRole('button', { name: 'Library: Menu', exact: true }) : page.locator('.board-canvas .excalidraw').first()
      await focused.focus()
      await rejectedScene(page, board,
        () => load ? load(magicFrame) : transferAt(page, route, { text: clip(magicFrame) }), focused)
      if (load) assert.equal(await libraryTile(page).count(), 0, 'a rejected item must not reach the Library')
      console.log(`  ${route} magicframe: exact feedback; unchanged pixels, marks, revision, requests and focus`)
      const invalidStyle = { ...rect, strokeWidth: 7 }
      if (load) await focused.click()
      await rejectedScene(page, board,
        () => load ? load(invalidStyle) : transferAt(page, route, { text: clip(invalidStyle) }), focused)
      console.log(`  ${route} invalid stroke width: exact feedback; unchanged`)
    })
  }
}

async function libraryAdd(page, board) {
  const source = { ...rect, customData: { board: { semanticId: 'fixture', part: 'body' } } }
  const load = await libraryPicker(page)
  await load(source)
  const item = libraryTile(page)
  await item.waitFor()
  assert.equal(await page.getByRole('tabpanel').getByRole('button', { name: 'Library: Menu', exact: true }).count(), 1)
  await namedControls(page, 'populated Library')
  const bounds = ({ x, y, width, height, strokeWidth }) => ({
    left: x - strokeWidth / 2, right: x + width + strokeWidth / 2,
    top: y - strokeWidth / 2, bottom: y + height + strokeWidth / 2,
  })
  const occupied = (await board.stored()).elements.map(({ element }) => bounds(element))
  // Library clicks insert at the viewport center; initial fit centers the occupied scene.
  const centerX = (Math.min(...occupied.map(b => b.left)) + Math.max(...occupied.map(b => b.right))) / 2
  const centerY = (Math.min(...occupied.map(b => b.top)) + Math.max(...occupied.map(b => b.bottom))) / 2
  const expected = bounds({ ...source, x: centerX - source.width / 2, y: centerY - source.height / 2 })
  assert(occupied.every(b => expected.right < b.left || expected.left > b.right || expected.bottom < b.top || expected.top > b.bottom),
    `Library insertion must clear all occupied bounds: ${JSON.stringify({ expected, occupied })}`)

  const zoom = parseInt(await page.getByRole('button', { name: 'reset zoom', exact: true }).innerText(), 10) / 100
  const sample = after => page.locator('.board-canvas canvas.static').evaluate(async (c, { w, h, colors, after }) => {
    // The first callback lets any queued canvas render run; the second is after a paint opportunity.
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const box = c.getBoundingClientRect()
    const left = (box.width - w) / 2
    const top = (box.height - h) / 2
    if (left <= 0 || top <= 0 || box.left + left < 0 || box.top + top < 0 ||
        box.left + left + w > innerWidth || box.top + top + h > innerHeight) {
      throw new Error(`Library paint region must fit inside the canvas and viewport (${after ? 'after' : 'before'} add)`)
    }
    const xScale = c.width / box.width
    const yScale = c.height / box.height
    const data = c.getContext('2d').getImageData(Math.floor(left * xScale), Math.floor(top * yScale),
      Math.ceil(w * xScale), Math.ceil(h * yScale)).data
    const counts = [0, 0]
    let background = 0
    for (let i = 0; i < data.length; i += 4) {
      const rgb = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
      if (rgb === 0xffffff) background++
      for (const [index, color] of colors.entries()) if (rgb === color) counts[index]++
    }
    return { counts, background, area: data.length / 4 }
  }, {
    // Include antialiased edges despite the zoom control rounding to an integer percent.
    w: (expected.right - expected.left) * zoom + 4, h: (expected.bottom - expected.top) * zoom + 4,
    colors: [source.backgroundColor, source.strokeColor].map(color => parseInt(color.slice(1), 16)), after,
  })
  const before = await sample(false)
  assert.equal(before.background, before.area, 'Library insert region must be clear white background before add')
  const element = await targetedAdd(page, board, () => item.click(), async inserted => {
    assert.deepEqual(bounds(inserted), expected, 'Library tile must land in the measured clear region')
    const after = await sample(true)
    assert.notDeepEqual(after, before, 'Library insert region must visibly change after add')
    assert(after.counts.every(count => count > 0), `Library region needs expected fill and stroke pixels: ${JSON.stringify(after)}`)
    console.log(`  Library paint: ${JSON.stringify({ occupied, inserted: expected, before, after })}`)
  })
  assert.equal(element.type, source.type)
  assert.notEqual(element.id, source.id)
  console.log('  Library tile: one canonical targeted add without copied metadata; history and reload verified')
}

const canvasFocus = page => page.locator('.board-canvas :focus').elementHandle({ timeout })

// Opening the board that is already open (here from the palette) keeps its session, so an edit the server does not
// hold yet (a failed save) stays and is saved later.
async function reopenKeepsDraft(page, { id, stored }) {
  const title = `reopen check ${id}`
  const renamed = await fetch(new URL(`/board/api/boards/${id}`, page.url()), { method: 'PATCH', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ title }) })
  assert(renamed.ok)
  await page.locator('.board-title').getByText(title, { exact: true }).waitFor()
  const save = `**/board/api/boards/${id}/apply`
  await page.route(save, route => route.abort())
  const box = await canvas(page).boundingBox()
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2)
  await page.keyboard.press('ArrowRight')
  const draft = page.locator('.board-title').getByText('draft unsaved', { exact: true })
  await draft.waitFor()
  const palette = page.getByRole('dialog', { name: 'go to a page or search' })
  await page.keyboard.press('Meta+k')
  await palette.waitFor()
  await page.keyboard.type(title)
  await palette.getByRole('option', { name: new RegExp(`^${title}`) }).click()
  await palette.waitFor({ state: 'hidden' })
  await page.waitForTimeout(500)
  assert.equal(await draft.count(), 1, 'opening the open board must keep its unsaved draft')
  await page.unroute(save)
  await page.getByRole('button', { name: 'retry', exact: true }).click()
  await revision(page, 2)
  assert.equal((await stored()).elements[0].element.x, rect.x + 1)
  console.log('  palette pick of the open board: unsaved draft kept, then saved')
}
async function pressAtBoard(page, key, code, { meta = false, ctrl = false, shift = false, alt = false } = {}) {
  const active = await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 160))
  assert(await page.locator('.board-canvas :focus').count(), `${key}: focus outside canvas: ${active}`)
  await page.evaluate(() => { window.boardReleaseKeys.length = 0 })
  await page.keyboard.press(key)
  const events = await page.evaluate(() => window.boardReleaseKeys.filter(({ code }) => !['MetaLeft', 'ControlLeft', 'ShiftLeft', 'AltLeft'].includes(code)))
  console.log(`  ${key} native capture: ${JSON.stringify(events)}`)
  const { target, ...event } = events[0] ?? {}
  assert.equal(events.length, 1, `${key}: expected exactly one non-modifier keydown at board capture`)
  assert.equal(target, active, `${key}: native key target must be the focused board element`)
  assert.deepEqual(event, { code, meta, shift, ctrl, alt, trusted: true })
}

async function layerOrder(page, { id, stored, url }) {
  const peer = await page.context().browser().newPage({ serviceWorkers: 'block', colorScheme: 'light', viewport: page.viewportSize() })
  const waitForFront = (client, rgb) => client.waitForFunction(color => {
    const canvas = document.querySelector('.board-canvas canvas.static')
    if (!canvas) return false
    const pixel = canvas.getContext('2d').getImageData(canvas.width / 2, canvas.height / 2, 1, 1).data
    return color.every((value, i) => pixel[i] === value)
  }, rgb, { timeout })
  try {
    await peer.goto(url)
    await revision(peer, 1)
    await waitForFront(peer, [255, 201, 201])
    const box = await canvas(page).boundingBox()
    const sent = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith(`/boards/${id}/apply`))
    await page.mouse.click(box.x + box.width / 2 - 65, box.y + box.height / 2, { button: 'right' })
    await page.locator('.context-menu').getByRole('button', { name: /^Bring to front/ }).click()
    const { operations } = (await sent).postDataJSON()
    assert.deepEqual(operations, [{ op: 'move', id: 'mark', if_revision: 1, after: { id: 'overlap', if_revision: 1 }, before: null }])
    await revision(page, 2)
    await revision(peer, 2)
    await waitForFront(page, [165, 216, 255])
    await waitForFront(peer, [165, 216, 255])
    await page.reload()
    await page.locator('.board-connection.live').waitFor()
    await revision(page, 2)
    await waitForFront(page, [165, 216, 255])
    assert.deepEqual((await stored()).elements.map(row => row.element.id), ['overlap', 'mark'])
  } finally {
    await peer.close()
  }
}

async function blockedMatrix(page, { stored }) {
  const box = await canvas(page).boundingBox()
  await page.mouse.click(box.x + box.width / 2 + 70, box.y + box.height / 2)
  const origin = await canvasFocus(page)
  await origin.evaluate(target => {
    window.boardReleaseKeys = []
    window.boardPaletteKeys = []
    window.addEventListener('keydown', event => {
      if (event.code === 'KeyK') window.boardPaletteKeys.push({ trusted: event.isTrusted, meta: event.metaKey,
        prevented: event.defaultPrevented, stopped: event.cancelBubble, focusedTarget: event.target === target })
    }, true)
    // React delegates board capture to #root. A same-node native listener still runs after
    // React stops propagation; a listener on .board-canvas itself would never see these keys.
    target.closest('#root').addEventListener('keydown', event => {
      if (!event.composedPath().some(node => node instanceof Element && node.matches('.board-canvas'))) return
      window.boardReleaseKeys.push({ target: event.target.outerHTML.slice(0, 160), code: event.code,
        meta: event.metaKey, shift: event.shiftKey, ctrl: event.ctrlKey, alt: event.altKey, trusted: event.isTrusted })
    }, true)
  })
  const chords = boardBlockedChords.flatMap(({ key, code, mod, shift, alt, action, feedback }) =>
    (mod ? ['Meta', 'Control'] : ['']).flatMap(modifier =>
      (mod && shift === undefined ? [false, true] : [Boolean(shift)]).map(shiftKey => ({
        key: [modifier, alt && 'Alt', shiftKey && 'Shift', alt || shift !== undefined ? code : key].filter(Boolean).join('+'), code,
        action, feedback, modifiers: { meta: modifier === 'Meta', ctrl: modifier === 'Control', shift: shiftKey, alt: Boolean(alt) },
        route: !mod && action === 'insert image' ? 'timeout' : 'button',
      }))))
  for (const { key, code, action, feedback: text, modifiers, route } of chords) {
    const close = async () => {
      if (route === 'button') await dismiss(page)
      else {
        const dismissButton = page.getByRole('button', { name: 'dismiss', exact: true })
        // WebKit follows the macOS default, where Tab skips buttons, so it focuses the button directly; the keyboard
        // path to it is checked in Chromium.
        if (page.context().browser().browserType().name() === 'webkit') await dismissButton.focus()
        else await pressAtBoard(page, 'Shift+Tab', 'Tab', { shift: true })
        assert(await dismissButton.evaluate(button => button === document.activeElement), 'timeout must remove a focused dismiss button')
      }
    }
    await unchanged(page, stored, async () => {
      await pressAtBoard(page, key, code, modifiers)
      assert(await origin.evaluate(target => target === document.activeElement), `${key}: blocked chord must retain exact canvas focus`)
    }, text, close)
    assert(await origin.evaluate(target => target === document.activeElement), `${key}: ${route} must return exact canvas focus`)
    console.log(`  ${key}: ${action}; ${text}; ${route} returns exact focus; unchanged`)
  }
  const palette = page.getByRole('dialog', { name: 'go to a page or search' })
  const openPalette = async () => {
    assert(await origin.evaluate(target => target === document.activeElement), 'Cmd+K must start on exact canvas focus')
    await page.evaluate(() => {
      window.boardReleaseKeys.length = 0
      window.boardPaletteKeys.length = 0
    })
    await page.keyboard.press('Meta+k')
    const recipients = await page.evaluate(() => ({ shell: window.boardPaletteKeys,
      board: window.boardReleaseKeys.filter(({ code }) => code === 'KeyK') }))
    console.log(`  Cmd+K capture: ${JSON.stringify(recipients)}`)
    assert.deepEqual(recipients, { shell: [{ trusted: true, meta: true, prevented: true, stopped: true, focusedTarget: true }], board: [] })
    await palette.waitFor()
    await namedControls(page, 'page palette')
    assert.equal(await page.locator('.excalidraw-hyperlinkContainer').count(), 0)
    assert.equal(await feedback(page, linkNotice).count(), 0)
  }
  for (const [route, close] of [
    ['Escape', () => page.keyboard.press('Escape')],
    ['button', () => palette.getByRole('button', { name: 'close search' }).click()],
    ['backdrop', async () => {
      // An outside press inside the Dialog's double-press window after it opens does not close it.
      await page.waitForTimeout(doublePress + 100)
      await page.locator('.dialog-backdrop').click({ position: { x: 2, y: 2 } })
    }],
  ]) {
    await unchanged(page, stored, openPalette, null, async () => {
      await close()
      await palette.waitFor({ state: 'hidden' })
      await page.waitForFunction(target => target === document.activeElement, origin, { timeout })
    })
    console.log(`  Cmd+K: shell only; ${route} returns exact focus; unchanged`)
  }
  await unchanged(page, stored, async () => {
    await page.mouse.click(box.x + box.width / 2 + 70, box.y + box.height / 2, { button: 'right' })
    const link = page.locator('.context-menu [data-testid="hyperlink"] button')
    await link.waitFor()
    await namedControls(page, 'element context menu')
    await link.click()
    assert.equal(await page.locator('.excalidraw-hyperlinkContainer').count(), 0)
  }, linkNotice)
  console.log('  element context menu Add link: rejected; unchanged')
  const linked = { ...rect, link: 'https://example.invalid/' }
  const elbow = { ...rect, type: 'arrow', elbowed: true, points: [[0, 0], [15, 15]] }
  for (const [name, data, text] of [
    ['HTML link paste', { text: 'link', html: `<a href="${linked.link}">link</a>` }, linkNotice],
    ['linked clipboard', { text: clip(linked) }, linkNotice],
    ['embedded clipboard', { text: clip({ ...rect, type: 'embeddable' }) }, linkNotice],
    ['image clipboard', { text: clip({ ...rect, type: 'image', fileId: 'fixture' }) }, imageNotice],
    ['elbow clipboard', { text: clip(elbow) }, elbowNotice],
    ['SVG paste', { text: '<svg xmlns="http://www.w3.org/2000/svg"><rect width="4" height="4"/></svg>' }, imageNotice],
    ['mixed HTML paste', { text: 'mixed text', html: '<p>mixed text<img src="data:image/png;base64,aA=="></p>' }, imageNotice],
    ['mixed file paste', { text: 'mixed file', file: true }, imageNotice],
    ['image file paste', { file: true }, imageNotice],
    ['image file drop', { type: 'drop', file: true }, imageNotice],
    ['linked scene drop', { type: 'drop', text: clip(linked) }, linkNotice],
    ['image scene drop', { type: 'drop', text: clip({ ...rect, type: 'image', fileId: 'fixture' }) }, imageNotice],
    ['elbow scene drop', { type: 'drop', text: clip(elbow) }, elbowNotice],
    ['SVG drop', { type: 'drop', text: '<svg></svg>' }, imageNotice],
  ]) {
    await unchanged(page, stored, () => transfer(page, data), text)
    console.log(`  ${name}: ${text}; unchanged`)
  }
  // Selecting a result navigates instead of returning focus to the previous page.
  await openPalette()
  await palette.getByRole('option', { name: 'board /board', exact: true }).click()
  await page.waitForURL('**/board')
  await page.waitForFunction(() => document.activeElement?.matches('main h1'), undefined, { timeout })
  console.log('  palette result: destination heading owns focus')
}

async function feedbackNoSteal(page, { stored }) {
  const focus = actions(page)
  await canvasFocus(page)
  await unchanged(page, stored, () => page.keyboard.press('9'), imageNotice, () => focus.focus())
  assert(await focus.evaluate(node => node === document.activeElement))
  console.log('  feedback timeout: intentionally moved focus stays on board actions')
}

async function elbowConversion(page, { stored }, mobile) {
  const { x, y, width, height } = await canvas(page).boundingBox()
  const left = x + width / 2 + 30
  const top = y + height / 2 + 70
  await page.keyboard.press('5')
  await page.mouse.move(left, top)
  await page.mouse.down()
  await page.mouse.move(left + 62, top + 50, { steps: 12 })
  await page.mouse.up()
  await revision(page, 2)
  assert((await stored()).elements.some(row => row.element.type === 'arrow' && !row.element.elbowed))
  const elbow = page.locator('label[title="Elbow arrow"]')
  const reachable = () => elbow.evaluateAll(labels => labels.some(label => {
    const r = label.getBoundingClientRect()
    return r.width > 0 && r.height > 0 && label.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))
  }))
  if (!mobile) {
    assert.equal(await reachable(), false, 'desktop zen elbow control is not reachable')
    assert(await elbow.evaluateAll(labels => labels.every(label => {
      const r = label.getBoundingClientRect()
      return !r.width || !r.height || r.right <= 0 || r.bottom <= 0 || r.left >= innerWidth || r.top >= innerHeight
    })), 'desktop zen exposes an elbow control inside the viewport')
    console.log('  desktop zen: elbow control outside viewport or absent; no click')
    return
  }
  await page.locator('.excalidraw button:is([title="Edit"],[aria-label="Edit"])').click()
  const propertiesLink = page.getByRole('button', { name: 'Add link', exact: true })
  await propertiesLink.waitFor()
  await namedControls(page, 'phone Edit')
  await unchanged(page, stored, async () => {
    await propertiesLink.click()
    assert.equal(await page.locator('.excalidraw-hyperlinkContainer').count(), 0)
  }, linkNotice)
  console.log('  phone Edit → Add link: rejected; unchanged')
  assert(await reachable(), 'phone Edit must expose a hittable elbow control')
  assert(await elbow.locator('input').isEnabled())
  await unchanged(page, stored, () => elbow.click(), elbowNotice)
  console.log('  390px phone Edit → Elbow arrow: rejected; canvas and storage unchanged')
}

async function selectiveUndo(page, { id, apply, stored }) {
  const peer = { ...rect, id: 'peer', x: 420 }
  const update = (element, if_revision) => apply([{ op: 'update', id: element.id, if_revision, element }])
  const viewport = await canvas(page).boundingBox()
  const cx = viewport.x + viewport.width / 2, cy = viewport.y + viewport.height / 2 + 3
  const hold = async (left, dx) => {
    await page.mouse.move(cx + left, cy)
    await page.mouse.down()
    await page.mouse.move(cx + left + dx, cy, { steps: 10 })
  }
  await update({ ...peer, y: 120 }, 1)
  await revision(page, 2)
  await hold(-160, 40)
  await update({ ...peer, y: 140 }, 2)
  await page.mouse.up()
  await revision(page, 4)
  const mark = (await stored()).elements.find(row => row.element.id === 'mark')
  assert(mark.element.x > 100)
  await hold(-160 + mark.element.x - 100, 25)
  await update({ ...mark.element, y: 140 }, mark.revision)
  const peerEdit = await stored()
  await page.mouse.up()
  const editAlert = page.getByRole('alert').filter({ hasText: 'changes overlap. your draft is kept.' })
  await editAlert.getByText('changes overlap. your draft is kept.', { exact: true }).waitFor()
  await namedControls(page, 'edit conflict')
  const names = ['Stroke width: Thin', 'Stroke width: Bold', 'Stroke width: Extra bold',
    'Stroke style: Solid', 'Stroke style: Dashed', 'Stroke style: Dotted',
    'Sloppiness: Architect', 'Sloppiness: Artist', 'Sloppiness: Cartoonist', 'Edges: Sharp', 'Edges: Round',
    'Selection', 'Rectangle', 'Diamond', 'Ellipse', 'Arrow', 'Line', 'Draw', 'Text', 'Eraser']
  assert.equal(await page.getByRole('radio').and(page.locator(':visible')).count(), names.length)
  for (const name of names) assert.equal(await page.getByRole('radio', { name, exact: true }).count(), 1, `edit conflict: ${name}`)
  assert.equal(await editAlert.locator('.board-revisions li').innerText(), 'mark · revision 2 → 3')
  assert.equal(peerEdit.revision, 5)
  assert.deepEqual(await stored(), peerEdit)
  // The shapes are in opposite canvas halves. The draft keeps the mark above the peer.
  const alignment = (above) => page.waitForFunction(expected => {
    const c = document.querySelector('canvas.static')
    const { width, height } = c
    const { data } = c.getContext('2d').getImageData(0, 0, width, height)
    const top = (start, end) => {
      for (let y = 0; y < height; y++) for (let x = start; x < end; x++) {
        const i = 4 * (y * width + x)
        if (data[i] === 165 && data[i + 1] === 216 && data[i + 2] === 255 && data[i + 3] === 255) return y
      }
      return -1
    }
    const mid = Math.floor(width / 2), left = top(0, mid), right = top(mid, width)
    return left >= 0 && right >= 0 && (expected ? left < right : left === right)
  }, above, { timeout })
  await alignment(true)
  await page.getByRole('button', { name: 'use current board' }).click()
  await editAlert.waitFor({ state: 'hidden' })
  await revision(page, 5)
  await alignment(false)
  assert.deepEqual(await stored(), peerEdit)

  await update({ ...peer, y: 160 }, 3)
  await revision(page, 6)
  const target = page.locator('.board-history > li').filter({ has: page.getByText('revision 6', { exact: true }) })
  await target.waitFor()
  await namedControls(page, 'board history')
  const undoPath = `**/boards/${id}/operations/*/undo`
  let beforeUndo
  await page.route(undoPath, async route => {
    assert.equal(route.request().method(), 'POST')
    await update({ ...peer, y: 180 }, 4)
    beforeUndo = await stored()
    await route.continue()
  }, { times: 1 })
  const [response] = await Promise.all([
    page.waitForResponse(undoPath),
    target.getByRole('button', { name: 'undo operation' }).click(),
  ])
  assert.equal(beforeUndo?.revision, 7, 'peer apply must commit before forwarding undo')
  const currentPeer = beforeUndo.elements.find(row => row.element.id === 'peer')
  assert.equal(currentPeer.element.y, 180)
  assert.equal(currentPeer.revision, 5)
  assert.equal(response.status(), 409)
  const detail = 'operation elements or relationships changed'
  assert.deepEqual(await response.json(), {
    code: 'undo_conflict', detail, changed: [{ id: 'peer', expected_revision: 4, current_revision: 5 }], retryable: false,
  })
  const alert = target.getByRole('alert')
  await alert.getByText(detail, { exact: true }).waitFor()
  assert.equal(await alert.locator('.board-revisions li').innerText(), 'peer · revision 4 → 5')
  assert.deepEqual(await stored(), beforeUndo)
  await alert.getByRole('button', { name: 'show current elements', exact: true }).click()
  const [history] = await Promise.all([
    page.waitForResponse(r => r.ok() && r.url().includes(`/boards/${id}/history?`)),
    alert.getByRole('button', { name: 'refresh history', exact: true }).click(),
  ])
  const { items } = await history.json()
  assert.equal(items[0].board_revision, 7)
  assert.deepEqual(items[0].touched_ids, ['peer'])
  assert.equal(items.find(item => item.board_revision === 6).can_undo, false)
  // An operation that cannot be undone says so in text; it has no undo control.
  await target.getByText("this operation can't be undone", { exact: true }).waitFor()
  assert.equal(await target.getByRole('button', { name: 'undo operation' }).count(), 0)
  await namedControls(page, 'history conflict')
  await revision(page, 7)
  assert.deepEqual(await stored(), beforeUndo)
  console.log(`  ${id}: draft retained and recoverable; peer revision 7, real HTTP 409, exact feedback, unchanged durable scene, history recovery`)
}

const fixtures = ['flow-long-labels', 'stack-mixed-human', 'cluster-dense-neighbors', 'compare-unicode', 'lanes-connections']
const viewports = [{ width: 1440, height: 900 }, { width: 390, height: 844 }]
// The binding phone matrix is 390px. Keep the narrow toolbar capture on one fixture.
const visualViewports = name => name === fixtures[0] ? [...viewports, { width: 320, height: 568 }] : viewports
const themes = ['light', 'dark']
const engines = [chromium, webkit]

function visualFixture(name) {
  // Reuse the seeded fixtures behind the committed golden tests.
  return JSON.parse(execFileSync('bun', ['--no-env-file', '-e', `
    import { loadBoardVisualFixture } from './web/check/board-visual-fixture'
    console.log(JSON.stringify(await loadBoardVisualFixture(process.argv[1])))
  `, name], { cwd: root, env: { PATH: process.env.PATH }, timeout }))
}

async function visualBoards(origin, env) {
  return Promise.all(fixtures.map(async name => {
    const { human, elements: generated } = visualFixture(name)
    const { request, companion } = JSON.parse(await readFile(join(root, `services/board/tests/fixtures/visual/${name}.json`)))
    const elements = JSON.parse(execFileSync(python, ['-I', '-B', '-c', `
import json
import sys
from nm_svc_board.layout import canonical_ids
name, requests, human, generated = json.load(sys.stdin)
result = []
for request in requests:
    subset = [e for e in generated if e['customData']['board']['layoutGroupId'] == request['id']]
    result.extend(canonical_ids(subset, name, request, [*human, *result]))
print(json.dumps(result))
`], { input: JSON.stringify([name, [request, ...(companion ? [companion] : [])], human, generated]), cwd: scratch, env, timeout }))
    assert.equal(elements.length, generated.length)
    const board = await fixture(origin, [...human, ...elements], name)
    const stored = await board.stored()
    const ids = elements.map(element => element.id)
    const scene = stored.elements.map(({ element }) => element)
    assert.equal(scene.length, human.length + ids.length)
    assert.deepEqual(scene.map(e => e.id).sort(), [...human.map(e => e.id), ...ids].sort())
    // Validate the canonical state that will actually be drawn, not just the compose result.
    const input = JSON.stringify({ request: { validate: ids, existing: scene }, context: { neighbors: [] } })
    const result = JSON.parse(execFileSync('bun', ['--no-env-file', 'web/src/boardLayoutCli.ts'], {
      cwd: root, env: { PATH: process.env.PATH }, input, timeout,
    }))
    assert(!result.quality, `${name}: stored candidate failed hard metrics`)
    return { name, ...board, count: scene.length }
  }))
}

async function capture(browser, origin, engine, board, viewport, theme) {
  const size = `${viewport.width}x${viewport.height}`
  const file = `${board.name}-${size}-${theme}-${engine}.png`
  const page = await browser.newPage({ serviceWorkers: 'block', colorScheme: theme,
    viewport, deviceScaleFactor: 1, hasTouch: viewport.width < 700, isMobile: viewport.width < 700 })
  page.setDefaultTimeout(timeout)
  page.setDefaultNavigationTimeout(timeout)
  await page.addInitScript(() => { window.EXCALIDRAW_ASSET_PATH = `${location.origin}/_board-assets/` })
  const faults = []
  page.on('pageerror', error => faults.push(error.message))
  page.on('console', message => {
    if (message.type() === 'error') faults.push(message.text())
  })
  page.on('requestfailed', request => faults.push(`${request.failure()?.errorText}: ${request.url()}`))
  page.on('response', response => { if (!response.ok() && response.status() !== 304) faults.push(`${response.status()}: ${response.url()}`) })
  await page.route('**/*', route => {
    if (new URL(route.request().url()).origin === origin) return route.continue()
    faults.push(`unexpected network origin: ${route.request().url()}`)
    return route.abort()
  })
  const presenceURL = `${origin}/board/api/boards/${board.id}/presence`
  let presenceId
  try {
    const [presence] = await Promise.all([
      page.waitForResponse(r => r.url() === presenceURL && r.request().method() === 'POST'),
      page.goto(board.url),
    ])
    assert(presence.ok(), file)
    presenceId = (await presence.json()).presence_id
    await revision(page, 1)
    await page.locator('.board-connection.live').waitFor()
    await page.getByRole('img', { name: `canvas minimap with ${board.count} items` }).waitFor()
    await rendered(page)
    await page.waitForFunction(() => [...document.fonts].some(font => font.family.replaceAll('"', '').replaceAll("'", "") === 'Noto Sans' && font.status === 'loaded'))
    const state = () => page.evaluate(() => ({
      viewport: { width: innerWidth, height: innerHeight }, scale: devicePixelRatio,
      theme: matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
      shell: getComputedStyle(document.documentElement).getPropertyValue('--color-canvas').trim(),
      zoom: document.querySelector('.board-zoom').textContent,
      peers: document.querySelectorAll('.excalidraw .collaborator').length,
      canvas: document.querySelector('.board-canvas canvas.static').toDataURL(),
    }))
    await page.evaluate(() => document.fonts.ready.then(() => {}))
    const before = await state()
    assert.deepEqual(before.viewport, viewport, file)
    assert.equal(before.scale, 1, file)
    assert.equal(before.theme, theme, file)
    assert.equal(before.shell.replace(/^#([0-9a-f])([0-9a-f])([0-9a-f])$/, '#$1$1$2$2$3$3'), theme === 'dark' ? '#171717' : '#e8e8e8', file)
    assert.equal(before.peers, 0, file)
    const png = await page.screenshot({ path: join(evidence, file), animations: 'disabled', caret: 'hide' })
    await chmod(join(evidence, file), 0o600)
    assert.equal(png.readUInt32BE(16), viewport.width, file)
    assert.equal(png.readUInt32BE(20), viewport.height, file)
    assert.deepEqual(await state(), before, `${file}: viewport, canvas or presence changed during capture`)
    assert.deepEqual(faults, [], file)
    return { fixture: board.name, viewport: size, theme, engine, file }
  } finally {
    await page.close()
    // Closing a browser context can cancel the editor's keepalive leave request.
    if (presenceId) assert((await fetch(`${presenceURL}/${presenceId}`, { method: 'DELETE', signal: AbortSignal.timeout(timeout) })).ok)
  }
}

async function writeMatrix(captures) {
  const pending = new Map(captures.map(cell => [cell.file, cell]))
  assert.equal(captures.length, 44)
  assert.equal(pending.size, 44, 'duplicate capture')
  assert.deepEqual((await readdir(evidence)).sort(), [...pending.keys()].sort())
  const panels = []
  const template = (await readFile(new URL('./board-release-panel.html', import.meta.url), 'utf8')).trimEnd()
  for (const fixture of fixtures) for (const { width, height } of visualViewports(fixture)) for (const theme of themes) {
    const viewport = `${width}x${height}`
    const key = `${fixture}-${viewport}-${theme}`
    const pair = engines.map(browser => {
      const engine = browser.name()
      const path = `${key}-${engine}.png`
      const cell = pending.get(path)
      assert.deepEqual(cell, { fixture, viewport, theme, engine, file: path })
      pending.delete(path)
      return { engine, file: path }
    })
    const panel = `${key}.html`
    const label = `${fixture} · ${viewport} · ${theme}`
    const review = theme === 'dark' ? 'pending canvas theme decision' : 'pending fresh visual review'
    const values = { label, revision: sha, review, width, height, chromium: pair[0].file, webkit: pair[1].file }
    await writeFile(join(evidence, panel), template.replace(/\$\{(\w+)\}/g, (_, key) => values[key]), { flag: 'wx', mode: 0o600 })
    panels.push({ fixture, viewport, theme, panel, review, captures: pair })
  }
  assert.equal(pending.size, 0, 'unexpected capture')
  assert.equal(new Set(panels.map(pair => pair.panel)).size, 22)
  await writeFile(join(evidence, 'manifest.json'), JSON.stringify({ revision: sha, panels }, null, 2) + '\n', { flag: 'wx', mode: 0o600 })
  console.log('visual gate: 44 raw captures, 22 paired review panels, hard metrics and browser audits passed')
}

try {
  const ports = await Promise.all(sockets.map(async socket => {
    socket.listen(0, host)
    await once(socket, 'listening')
    return socket.address().port
  }))
  const [upstream, gateway, admin] = ports
  assert(!ports.includes(2019), 'never use the live Caddy admin port')
  const origin = `http://${address(gateway)}`
  const caddyfile = join(scratch, 'Caddyfile')
  const env = { PATH: process.env.PATH, NM_CADDY_ADMIN_PORT: String(admin) }
  for (const [key, dir] of Object.entries({
    HOME: 'home', TMPDIR: 'tmp', NM_HOME: 'nm', NM_DATA_DIR: 'data', NM_LOG_DIR: 'logs',
    XDG_CONFIG_HOME: 'caddy-config', XDG_DATA_HOME: 'caddy-data',
  })) {
    env[key] = join(scratch, dir)
    await mkdir(env[key])
  }
  await writeFile(caddyfile, `{
  auto_https off
  admin ${address(admin)}
}
${origin} {
  bind ${host}
  encode zstd gzip
  @board path /board/api /board/api/* /board/healthz
  handle @board {
    reverse_proxy ${address(upstream)}
  }
  ${evidence ? `handle_path /_board-assets/fonts/* {
    root * ${JSON.stringify(join(root, 'web/node_modules/@excalidraw/excalidraw/dist/prod/fonts'))}
    file_server
  }` : ''}
  handle {
    root * ${JSON.stringify(dist)}
    try_files {path} /index.html
    file_server
  }
}
`)
  execFileSync(python, ['-I', '-B', '-c', `
from pathlib import Path
import sys
from nm_core import db
from nm_svc_board import migration, storage, scene, render, layout
for module in (db, migration, storage, scene, render, layout):
    if not Path(module.__file__).resolve().is_relative_to(sys.argv[1]):
        raise SystemExit("wrong candidate imports")
`, root], { cwd: scratch, env })
  console.log(`scratch loopback: app ${upstream}, gateway ${gateway}, admin ${address(admin)}`)
  await Promise.all(sockets.map(socket => new Promise(resolve => socket.close(resolve))))
  await launch(python, ['-I', '-B', '-m', 'uvicorn', 'nm_svc_board.app:app', '--host', host,
    '--port', String(upstream), '--timeout-graceful-shutdown', '3'], env, `http://${address(upstream)}/board/healthz`)
  await launch('caddy', ['run', '--config', caddyfile, '--adapter', 'caddyfile'], env, `${origin}/board/healthz`)
  const boards = evidence ? await visualBoards(origin, env) : []
  const captures = []
  for (const engine of engines) {
    console.log(engine.name())
    const browser = await engine.launch({ timeout })
    try {
      if (evidence) {
        for (const board of boards) for (const viewport of visualViewports(board.name)) for (const theme of themes) {
          captures.push(await capture(browser, origin, engine.name(), board, viewport, theme))
        }
        continue
      }
      for (const denial of ['blocked', 'forbidden']) await readOnlyBoard(browser, origin, denial)
      console.log(`${engine.name()}: P-06 (blocked and forbidden) passed`)
      if (mode === 'read-only') continue
      await boardLifecycle(browser, origin)
      await sceneIngress(browser, origin)
      await pasteRoutes(browser, origin)
      await checkBoard(browser, origin, [rect, { ...rect, id: 'far-mark', x: rect.x + 5 * rect.width, y: rect.y + 4 * rect.height }], false, libraryAdd)
      await checkBoard(browser, origin, [rect], false, imageSurface)
      await checkBoard(browser, origin, [rect], false, menuMatrix)
      await checkBoard(browser, origin, [rect], true, menuMatrix)
      await checkBoard(browser, origin, [], false, async page => namedControls(page, 'empty canvas'))
      await checkBoard(browser, origin, [rect, { ...rect, id: 'overlap', x: 180, backgroundColor: '#ffc9c9' }], false, blockedMatrix)
      await checkBoard(browser, origin, [rect, { ...rect, id: 'overlap', x: 180, backgroundColor: '#ffc9c9' }], false, layerOrder)
      await checkBoard(browser, origin, [rect], false, feedbackNoSteal)
      await checkBoard(browser, origin, [rect], false, reopenKeepsDraft)
      await checkBoard(browser, origin, [rect], false, (page, board) => elbowConversion(page, board, false))
      await checkBoard(browser, origin, [rect], true, (page, board) => elbowConversion(page, board, true))
      for (let i = 0; i < (engine === webkit ? 5 : 1); i++) {
        await checkBoard(browser, origin, [rect, { ...rect, id: 'peer', x: 420 }], false, selectiveUndo)
      }
      console.log(`${engine.name()}: no unload registration or policy warning; release checks passed`)
    } finally {
      await browser.close()
    }
  }
  if (evidence) await writeMatrix(captures)
} finally {
  for (const socket of sockets) if (socket.listening) socket.close()
  for (const { proc, closed } of children.reverse()) {
    proc.kill('SIGTERM')
    const timer = setTimeout(() => proc.kill('SIGKILL'), timeout)
    try { await closed } finally { clearTimeout(timer) }
  }
  await rm(scratch, { recursive: true, force: true })
}
