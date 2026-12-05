// Slice 4 manual browser proof; slice 6 release gate. CI integration: /tasks?view=tickets&id=NM-43.
// From repo root: uv sync --locked; (cd web && bun install --frozen-lockfile && bun run --bun build)
// With Caddy on PATH and Playwright Chromium + WebKit installed: node web/check/board-release.mjs
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { access, mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { setTimeout as wait } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'

const root = fileURLToPath(new URL('../..', import.meta.url))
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
const imageNotice = 'images are not supported on this board'
const linkNotice = 'links are not supported on this board'
const elbowNotice = 'elbow arrows cannot be created or reshaped on this board'
const layerNotice = 'layer order is fixed in this release'
const canvas = page => page.locator('.excalidraw canvas.interactive').first()
const revision = (page, n) => page.locator('.board-title').getByText(`revision ${n}`, { exact: true }).waitFor()
const feedback = (page, text) => page.getByRole('alert').getByText(text, { exact: true })
const dismiss = page => page.getByRole('button', { name: 'dismiss', exact: true }).click()
const pixels = page => page.locator('.board-canvas canvas.static').evaluateAll(nodes => nodes.map(c => c.toDataURL()))
const rendered = page => page.waitForFunction(() => {
  const canvas = document.querySelector('.board-canvas canvas.static')
  return canvas?.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data.some((v, i) => i % 4 === 3 && v > 0)
}, undefined, { timeout })

async function fixture(origin, elements) {
  const request = async (path, body) => {
    const response = await fetch(`${origin}/board/api/boards${path}`, {
      signal: AbortSignal.timeout(timeout),
      ...(body && { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }),
    })
    assert(response.ok, response.ok ? undefined : `${response.status} ${await response.text()}`)
    return response.json()
  }
  const { id } = await request('', { title: 'release check board' })
  const apply = operations => request(`/${id}/apply`, { summary: 'peer edit', operations })
  const stored = async () => {
    const { presence: _presence, ...scene } = await request(`/${id}/scene`)
    return scene
  }
  await apply(elements.map(element => ({ op: 'add', element })))
  return { url: `${origin}/board/${id}`, id, apply, stored }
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
    const add = window.addEventListener
    window.addEventListener = function (type, ...args) {
      if (type === 'unload') console.info('board check: unload registered')
      return add.call(this, type, ...args)
    }
  })
  try {
    await page.goto(board.url)
    await canvas(page).waitFor()
    await revision(page, 1)
    await rendered(page)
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

async function transfer(page, { text, html, file, type = 'paste' }) {
  const { observed, prevented } = await canvas(page).evaluate((target, { text, html, file, type }) => {
    const data = new DataTransfer()
    if (text) data.setData('text/plain', text)
    if (html) data.setData('text/html', html)
    if (file) data.items.add(new File(['image fixture'], 'fixture.png', { type: 'image/png' }))
    const options = { bubbles: true, cancelable: true, composed: true }
    const event = type === 'paste'
      ? new ClipboardEvent('paste', { ...options, clipboardData: data })
      : new DragEvent('drop', { ...options, dataTransfer: data })
    let observed = false
    document.addEventListener(type, e => { observed = e === event }, { capture: true, once: true })
    target.dispatchEvent(event)
    return { observed, prevented: event.defaultPrevented }
  }, { text, html, file, type })
  assert(observed && prevented, `${type} did not reach the board capture handler`)
}

const canvasFocus = page => page.locator('.board-canvas :focus').elementHandle({ timeout })

async function pressAtBoard(page, key, code, { meta = false, shift = false } = {}) {
  const active = await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 160))
  assert(await page.locator('.board-canvas :focus').count(), `${key}: focus outside canvas: ${active}`)
  await page.evaluate(() => { window.boardReleaseKeys.length = 0 })
  await page.keyboard.press(key)
  const events = await page.evaluate(() => window.boardReleaseKeys.filter(({ code }) => !['MetaLeft', 'ShiftLeft'].includes(code)))
  console.log(`  ${key} native capture: ${JSON.stringify(events)}`)
  const { target, ...event } = events[0] ?? {}
  assert.equal(events.length, 1, `${key}: expected exactly one non-modifier keydown at board capture`)
  assert.equal(target, active, `${key}: native key target must be the focused board element`)
  assert.deepEqual(event, { code, meta, shift, ctrl: false, alt: false, trusted: true })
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
  for (const [key, code, text, modifiers, route] of [
    ['Meta+BracketLeft', 'BracketLeft', layerNotice, { meta: true }, 'button'],
    ['Meta+BracketRight', 'BracketRight', layerNotice, { meta: true }, 'Escape'],
    ['Meta+Shift+BracketLeft', 'BracketLeft', layerNotice, { meta: true, shift: true }, 'button'],
    ['Meta+Shift+BracketRight', 'BracketRight', layerNotice, { meta: true, shift: true }, 'button'],
    ['9', 'Digit9', imageNotice, {}, 'timeout'],
  ]) {
    const close = async () => {
      if (route === 'Escape') {
        await page.getByRole('button', { name: 'dismiss', exact: true }).focus()
        await page.keyboard.press('Escape')
      }
      else if (route === 'button') await dismiss(page)
      else {
        await pressAtBoard(page, 'Shift+Tab', 'Tab', { shift: true })
        assert(await page.getByRole('button', { name: 'dismiss', exact: true }).evaluate(button => button === document.activeElement), 'timeout must remove a focused dismiss button')
      }
    }
    await unchanged(page, stored, () => pressAtBoard(page, key, code, modifiers), text, close)
    assert(await origin.evaluate(target => target === document.activeElement), `${key}: ${route} must return exact canvas focus`)
    console.log(`  ${key}: ${text}; ${route} returns exact focus; unchanged`)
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
    assert.equal(await page.locator('.excalidraw-hyperlinkContainer').count(), 0)
    assert.equal(await feedback(page, linkNotice).count(), 0)
  }
  for (const [route, close] of [
    ['Escape', () => page.keyboard.press('Escape')],
    ['button', () => palette.getByRole('button', { name: 'close search' }).click()],
    ['backdrop', () => page.locator('.dialog-backdrop').click({ position: { x: 2, y: 2 } })],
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
    await page.locator('.context-menu [data-testid="hyperlink"] button').click()
    assert.equal(await page.locator('.excalidraw-hyperlinkContainer').count(), 0)
  }, linkNotice)
  console.log('  element context menu Add link: rejected; unchanged')
  const clip = (...elements) => JSON.stringify({ type: 'excalidraw/clipboard', elements, files: {} })
  const linked = { ...rect, link: 'https://example.invalid/' }
  const elbow = { ...rect, type: 'arrow', elbowed: true, points: [[0, 0], [15, 15]] }
  for (const [name, data, text] of [
    ['URL paste', { text: linked.link }, linkNotice],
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
  const focus = page.getByRole('button', { name: 'history', exact: true })
  await canvasFocus(page)
  await unchanged(page, stored, () => page.keyboard.press('9'), imageNotice, () => focus.focus())
  assert(await focus.evaluate(node => node === document.activeElement))
  console.log('  feedback timeout: intentionally moved focus stays on history')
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
  await page.getByRole('button', { name: 'history', exact: true }).click()
  const target = page.locator('.board-history > li').filter({ hasText: ' · revision 6 · ' })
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
  const unavailable = target.getByRole('button', { name: 'undo unavailable' })
  await unavailable.waitFor()
  assert(await unavailable.isDisabled())
  await page.keyboard.press('Escape')
  await page.getByRole('dialog', { name: 'board history' }).waitFor({ state: 'hidden' })
  await revision(page, 7)
  assert.deepEqual(await stored(), beforeUndo)
  console.log(`  ${id}: draft retained and recoverable; peer revision 7, real HTTP 409, exact feedback, unchanged durable scene, history recovery`)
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
  handle {
    root * ${JSON.stringify(dist)}
    try_files {path} /index.html
    file_server
  }
}
`)
  console.log(`scratch loopback: app ${upstream}, gateway ${gateway}, admin ${address(admin)}`)
  await Promise.all(sockets.map(socket => new Promise(resolve => socket.close(resolve))))
  await launch(python, ['-I', '-B', '-m', 'uvicorn', 'nm_svc_board.app:app', '--host', host,
    '--port', String(upstream), '--timeout-graceful-shutdown', '3'], env, `http://${address(upstream)}/board/healthz`)
  await launch('caddy', ['run', '--config', caddyfile, '--adapter', 'caddyfile'], env, `${origin}/board/healthz`)
  for (const engine of [chromium, webkit]) {
    console.log(engine.name())
    const browser = await engine.launch({ timeout })
    try {
      await checkBoard(browser, origin, [rect, { ...rect, id: 'overlap', x: 180, backgroundColor: '#ffc9c9' }], false, blockedMatrix)
      await checkBoard(browser, origin, [rect], false, feedbackNoSteal)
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
} finally {
  for (const socket of sockets) if (socket.listening) socket.close()
  for (const { proc, closed } of children.reverse()) {
    proc.kill('SIGTERM')
    const timer = setTimeout(() => proc.kill('SIGKILL'), timeout)
    try { await closed } finally { clearTimeout(timer) }
  }
  await rm(scratch, { recursive: true, force: true })
}
