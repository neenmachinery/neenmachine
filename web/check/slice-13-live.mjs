// node web/check/slice-13-live.mjs local  # existing web/dist; synthetic writes; active service worker
// SLICE_13_ORIGIN=<authorized origin> node web/check/slice-13-live.mjs live <full sha>  # reads only; no build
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
const configured = process.env.SLICE_13_ORIGIN
const live = configured && URL.parse(configured)
assert.ok(!extra.length && ((local && !revision && !configured) || (mode === 'live' && /^[a-f0-9]{40}$/.test(revision ?? '') &&
  live?.href === `${live?.origin}/` && (live.protocol === 'https:' || live.protocol === 'http:' && live.hostname === '127.0.0.1'))),
'use local without an origin, or live FULL_SHA with an authorized SLICE_13_ORIGIN')
const head = git('rev-parse', 'HEAD')
assert.equal(git('status', '--porcelain'), '', 'gate requires a clean checkout')
git('cat-file', '-e', 'HEAD:web/check/slice-13-live.mjs')
if (!local) assert.equal(head, revision, 'checkout revision mismatch')
console.log(`checkout ${head}`)

const button = (scope, name) => target(scope, 'button', name)
const heading = (scope, name) => target(scope, 'heading', name)
const row = (scope, name) => target(scope, 'link', name)
const dialog = (scope, name) => target(scope, 'dialog', name)
const visible = locator => locator.waitFor({ state: 'visible' })
const hidden = locator => locator.waitFor({ state: 'hidden' })
const recordPath = /^\/relay\/api\/admin\/(messages|joins|machines|enrollment-tokens)(?:\/([a-f0-9]{32}))?$/
const staticPath = /^(?:\/(?:index\.html|sw\.js|manifest\.webmanifest|favicon\.ico)|\/(?:assets|pwa)\/[\w.-]+)$/
const id = n => n.toString(16).padStart(32, '0')
const stamp = time => new Date(time).toISOString()
const evidence = join(homedir(), '.zeta/scratch/neenmachine/ux-system/slice-13')

function destination(ref, origin) {
  const url = safeURL(ref, origin)
  assert.equal(url.pathname, '/relay', 'outside Relay')
  const { view, id: selected } = Object.fromEntries(url.searchParams)
  assert.ok(!view || ['joins', 'machines'].includes(view))
  assert.ok(!selected || /^(chat-[0-9a-f]{1,16}|[mt]-[0-9a-f]{32}|[0-9a-f]{32})$/.test(selected))
  assert.equal(url.searchParams.size, Number(!!view) + Number(!!selected), 'noncanonical Relay query')
  return url.href
}
for (const ref of ['https://elsewhere.invalid/relay', 'http://user@127.0.0.1/relay', '/relay#bad', '/tasks', '/relay?next=1', '/relay?id=a&id=b']) {
  assert.throws(() => destination(ref, new URL('http://127.0.0.1/')))
}

async function liveRead() {
  const response = await sameOriginGet(new URL('/api/services', live))
  assert.equal(response.status, 200)
  const facts = await response.json()
  assert.ok(/^[a-f0-9]{7,40}$/.test(facts.revision) && git('rev-parse', '--verify', facts.revision + '^{commit}') === revision, 'served revision mismatch')
  console.log(`live revision ${facts.revision}; ${await verifyServedAssets(live)} verified assets`)
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      const context = await browser.newContext({ serviceWorkers: 'block' })
      const denied = []
      await context.routeWebSocket('**/*', socket => { denied.push('websocket'); socket.close() })
      await context.route('**/*', async route => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.origin !== live.origin || request.method() !== 'GET') { denied.push('unexpected request'); return route.abort() }
        const allowed = url.pathname === '/relay' || staticPath.test(url.pathname) || /^\/relay\/api\/admin\/(messages|joins|machines|enrollment-tokens)$/.test(url.pathname)
        if (!allowed) { denied.push('unexpected path'); return route.abort() }
        const result = await fetch(url, { method: 'GET', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(5000) })
        const headers = Object.fromEntries(result.headers)
        delete headers['content-encoding']
        delete headers['content-length']
        await route.fulfill({ status: result.status, headers, body: Buffer.from(await result.arrayBuffer()) })
      })
      const page = await context.newPage()
      page.setDefaultTimeout(5000)
      page.on('pageerror', () => denied.push('runtime error'))
      await page.goto(destination('/relay', live))
      const main = page.getByRole('main')
      await visible(heading(main, 'relay'))
      await visible(button(main, 'add machine'))
      const rows = main.getByRole('list').getByRole('link')
      await rows.first().or(main.getByText(/^no conversations yet/)).waitFor()
      const hasConversations = !!await rows.count()
      if (hasConversations) {
        await rows.first().click()
        await visible(target(main, 'region', 'message history'))
      }
      await button(main, 'machines').click()
      await rows.first().or(main.getByText(/^no machines enrolled yet/)).waitFor()
      assert.equal(new URL(page.url()).search, '?view=machines')
      assert.deepEqual(denied, [])
      console.log(`PASS ${engine.name()} read-only Relay shell, ${hasConversations ? 'conversation detail' : 'empty conversations'}, machines`)
    } finally { await browser.close() }
  }
}

const pair = 'agent (desk) ↔ laptop'
const hostile = '<img src="/unexpected-relay-path"> & text'
const oldTitle = 'message 11'
const secret = 'S'.repeat(43)
const tokenId = id(300)
function fixture() {
  const time = Date.now()
  const created = stamp(time)
  const rows = new Map()
  const message = (n, date = n) => ({ id: id(n), from: n % 2 ? 'desk/project-a/agent' : 'laptop/project-b/laptop',
    to: n % 2 ? 'laptop/project-b/laptop' : 'desk/project-c/agent', from_session_id: id(100), to_session_id: id(101),
    title: `message ${n}`, body: n === 23 ? hostile : 'synthetic relay message', kind: 'info', in_reply_to: null,
    created_at: stamp(time - 60_000 + date * 1000), expires_at: stamp(time + 86_400_000), delivery_state: 'pending import', acknowledged_at: null })
  for (let n = 23; n >= 11; n--) rows.set(n, message(n))
  return { rows, message, created, token: null, empty: true, olderFailure: true, writes: [], errors: [], step: 'startup',
    machines: [{ id: id(201), slug: 'fixture-desk', created_at: created, revoked_at: null },
      { id: id(202), slug: 'retired-desk', created_at: created, revoked_at: created }] }
}

function serve(state) {
  return createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1')
    const route = url.pathname
    const json = (body, status = 200) => res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' }).end(JSON.stringify(body))
    const page = (items = [], next_cursor = null) => json({ items, next_cursor })
    try {
      if (req.method === 'GET' && (route === '/relay' || route === '/' || staticPath.test(route))) {
        const path = route === '/relay' || route === '/' ? '/index.html' : route
        return res.writeHead(200, { 'Content-Type': staticType(path) }).end(await readFile(join(web, 'dist', path)))
      }
      const [, name, credential] = route.match(recordPath) ?? []
      const cursor = url.searchParams.get('cursor')
      assert.ok(name && (!url.search || req.method === 'GET' && /^[0-9]+$/.test(cursor) && url.search === `?cursor=${cursor}`))
      assert.ok(!Object.keys(req.headers).some(header => /^(authorization|tailscale-user-)/.test(header)), 'unexpected credentials')
      if (req.method === 'GET' && !credential) {
        if (state.denial) return json({}, state.denial)
        if (state.empty) return page()
        if (name === 'messages') {
          if (cursor && state.olderFailure) return json({}, 503)
          // Overlap and reverse the older response, so append-only or index-based UIs fail.
          if (cursor === '12') return page([state.rows.get(11), state.rows.get(12), state.rows.get(11)])
          assert.equal(cursor, null)
          return page([...state.rows.entries()].filter(([n]) => n >= 12).map(([, row]) => row), '12')
        }
        if (name === 'joins') return page([{ id: id(203), machine_id: id(201), address: 'desk/project-a/agent',
          session_id: id(100), lease_expires_at: stamp(Date.now() + 90_000), state: state.machines[0].revoked_at ? 'stale' : 'active' }])
        if (name === 'machines') {
          const items = state.machines.map(row => ({ ...row }))
          const hold = state.holdRead
          state.holdRead = null
          if (hold) { hold.arrived(); await hold.wait }
          return page(items)
        }
        if (name === 'enrollment-tokens') return page(state.token ? [state.token] : [])
      }
      if (req.method !== 'GET') {
        // WebKit may omit Origin on a same-origin request. Match the actual RequestGuard contract.
        const { origin, 'sec-fetch-site': site } = req.headers
        assert.ok(!site || site === 'same-origin' || site === 'none', 'cross-site write')
        assert.ok(!origin || origin === `http://${req.headers.host}`, 'cross-origin write')
      }
      if (req.method === 'POST' && name === 'enrollment-tokens' && !credential) {
        assert.ok(!req.headers['content-length'] || req.headers['content-length'] === '0')
        state.writes.push('issue')
        state.token = { id: tokenId, created_at: state.created, expires_at: stamp(state.browserTime + 300_000) }
        return json({ ...state.token, token: secret }, 201)
      }
      if (req.method === 'DELETE' && name === 'machines' && credential === id(201)) {
        const outcome = state.outcome
        state.writes.push('revoke')
        if (state.holdWrite) await state.holdWrite.wait
        if (outcome) return json({}, outcome)
        state.machines[0].revoked_at = state.created
        return json({ ok: true })
      }
      throw new Error('unhandled request')
    } catch (error) {
      state.errors.push(`${state.step}: ${req.method} ${route} (${error.message.split("\n")[0]})`)
      if (!res.headersSent) json({}, 403)
      else res.end()
    }
  })
}

function position(history, anchor = null) {
  return history.evaluate((box, anchor) => {
    const top = box.getBoundingClientRect().top
    const rows = [...box.querySelectorAll('[data-message]')]
    const first = rows.find(row => anchor ? row.dataset.message === anchor : row.getBoundingClientRect().bottom > top)
    return { id: first?.getAttribute('data-message'), offset: first?.getBoundingClientRect().top - top,
      unique: new Set(rows.map(row => row.getAttribute('data-message'))).size === rows.length }
  }, anchor)
}

async function layout(scope, minimum) {
  const sizes = await scope.getByRole('button').or(scope.getByRole('link')).evaluateAll(nodes => nodes.map(node => {
    const rect = node.getBoundingClientRect()
    return { width: rect.width, height: rect.height, left: rect.left, right: rect.right, viewport: innerWidth }
  }))
  assert.ok(sizes.length)
  for (const size of sizes) assert.ok(size.width >= minimum && size.height >= minimum && size.left >= 0 && size.right <= size.viewport,
    `target geometry ${JSON.stringify(size)} for ${minimum}px`)
}

function hold() {
  const waiting = Promise.withResolvers()
  const started = Promise.withResolvers()
  return { wait: waiting.promise, release: waiting.resolve, arrived: started.resolve, started: started.promise }
}

async function localScenario(browser, settings, tag) {
  const state = fixture()
  const server = serve(state)
  await new Promise((ok, fail) => server.once('error', fail).listen(0, '127.0.0.1', ok))
  const origin = new URL(`http://127.0.0.1:${server.address().port}/`)
  const context = await browser.newContext({ ...settings, hasTouch: settings.viewport.width <= 700, serviceWorkers: 'allow' })
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  const phone = settings.viewport.width <= 700
  const main = page.getByRole('main')
  const add = button(main, 'add machine')
  const history = target(main, 'region', 'message history')
  const requestErrors = []
  page.on('pageerror', () => requestErrors.push('page error'))
  page.on('request', req => { if (new URL(req.url()).origin !== origin.origin || req.url().includes(secret)) requestErrors.push('escaped request') })
  page.on('console', log => { if (log.text().includes(secret)) requestErrors.push('secret in console') })
  const flipOffline = async offline => {
    if (browser.browserType().name() === 'chromium') return context.setOffline(offline)
    // WebKit does not implement the protocol's network emulation.
    await page.evaluate(offline => {
      Object.defineProperty(navigator, 'onLine', { configurable: true, value: !offline })
      window.dispatchEvent(new Event(offline ? 'offline' : 'online'))
    }, offline)
  }
  try {
    await context.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.fixtureClipboard = text } } })
    })
    await page.clock.install()
    await page.goto(destination('/relay', origin))
    await page.waitForFunction(() => navigator.serviceWorker.controller?.state === 'activated')
    state.step = 'true empty and view segments'
    await visible(main.getByText(/^no conversations yet/))
    await visible(add)
    await layout(main, phone ? 44 : 40)
    state.empty = false
    await page.clock.fastForward(4100)
    const conversation = row(main, `${pair} message 23`)
    await visible(conversation)
    await conversation.click()
    const selected = destination(page.url(), origin)
    await visible(heading(main, pair))
    await visible(history.getByText(hostile, { exact: true }))
    assert.equal(await history.locator('img').count(), 0)
    const back = button(main, 'back to conversations')
    await visible(back)
    assert.equal(await conversation.isVisible(), !phone)
    await back.click()
    await visible(conversation)
    if (phone) assert.equal(await conversation.evaluate(node => document.activeElement === node), true, 'back restores row focus')
    await page.goto(selected)
    await visible(heading(main, pair))

    state.step = 'automatic older failure, retry and anchor'
    await history.evaluate(box => { box.scrollTop = 25 })
    const errorText = 'could not load older messages.'
    const older = history.locator('.list-more').filter({ has: page.getByRole('alert').filter({ hasText: errorText }) })
    const earlier = older.getByRole('alert').filter({ hasText: errorText })
    await visible(earlier)
    assert.equal(await button(history, 'show older messages').count(), 0)
    state.olderFailure = false
    // Capture at the same interaction that invokes retry; locator auto-scroll may reposition the inline button.
    const retry = button(older, 'retry')
    await retry.scrollIntoViewIfNeeded()
    const before = await position(history)
    await retry.click()
    const oldMessage = history.getByText(oldTitle, { exact: true })
    // The alert disappears while retry is still loading; sample the anchor after the older page renders.
    await visible(oldMessage)
    await hidden(earlier)
    const after = await position(history, before.id)
    assert.equal(after.id, before.id, 'older retry preserves the anchored message')
    assert.ok(Math.abs(after.offset - before.offset) <= 2 && after.unique, 'older retry preserves offset and dedupes rows')
    assert.equal(await oldMessage.count(), 1)

    state.step = 'incremental 4s and offline'
    await history.evaluate(box => { box.scrollTop = 160 })
    const prior = await position(history)
    state.rows.set(24, state.message(24))
    state.rows.set(25, state.message(25, 13.5))
    await page.clock.fastForward(4100)
    await visible(history.getByText('message 24', { exact: true }))
    assert.equal(page.url(), selected)
    assert.ok(Math.abs((await position(history, prior.id)).offset - prior.offset) <= 2, 'refresh preserves anchored offset')
    await flipOffline(true)
    await visible(main.getByRole('status').filter({ hasText: 'showing saved results' }))
    await visible(heading(main, pair))
    await back.click()
    await visible(add)
    assert.equal(await add.isDisabled(), true)
    assert.deepEqual(state.writes, [])
    await flipOffline(false)

    state.step = 'thread empty, joins and machine sections'
    await page.goto(destination('/relay?id=chat-0000', origin))
    await visible(heading(main, 'conversation unavailable'))
    await back.click()
    await button(main, 'joins').click()
    await row(main, 'desk/project-a/agent').click()
    await visible(heading(main, 'desk/project-a/agent'))
    await button(main, 'back to joins').click()
    await button(main, 'machines').click()
    await visible(heading(main, 'active machines'))
    await visible(heading(main, 'revoked machines'))

    state.step = 'token copy, expiry and no persistence'
    await add.click()
    const enroll = dialog(page, 'add machine')
    await target(enroll, 'textbox', 'machine name').fill('new-laptop')
    state.browserTime = await page.evaluate(() => Date.now())
    await button(enroll, 'create token').click()
    await hidden(enroll)
    await visible(heading(main, 'enroll new-laptop'))
    await visible(main.getByText(/^shown once\. expires at/))
    const copyToken = button(main, 'copy token')
    await (phone ? copyToken.tap() : copyToken.click())
    await visible(page.getByText('copied.', { exact: true }))
    assert.equal(await copyToken.evaluate(node => document.activeElement === node), true, 'copy token keeps focus on feedback')
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    assert.equal(await copyToken.evaluate(node => document.activeElement === node), true, 'copy token keeps focus after clipboard settles')
    assert.equal(await page.evaluate(value => window.fixtureClipboard === value, secret), true, 'clipboard receives token only on copy')
    assert.deepEqual(await page.evaluate(async value => [location.href, JSON.stringify(history.state), JSON.stringify(localStorage), JSON.stringify(sessionStorage),
      ...(await Promise.all((await caches.keys()).map(async name => (await (await caches.open(name)).keys()).map(req => req.url)))).flat(),
    ].filter(part => part?.includes(value)).length, secret), 0, 'no secret persisted')
    await page.clock.fastForward(301_000)
    await visible(main.getByRole('status').filter({ hasText: 'token expired.' }))
    assert.equal(await button(main, 'copy token').count(), 0)
    assert.equal(await main.getByText(secret, { exact: true }).count(), 0)
    await add.click()
    await target(enroll, 'textbox', 'machine name').fill('second-laptop')
    state.browserTime = await page.evaluate(() => Date.now())
    await button(enroll, 'create token').click()
    await visible(heading(main, 'enroll second-laptop'))
    await button(main, 'conversations').click()
    await button(main, 'machines').click()
    assert.equal(await button(main, 'copy token').count(), 0, 'returning to a view does not recover one-time token')

    state.step = 'revoke confirmation and error outcomes'
    await row(main, 'fixture-desk').click()
    const revoke = button(main, 'revoke machine…')
    const confirm = dialog(page, 'revoke fixture-desk?')
    await revoke.click()
    const cancel = button(confirm, 'cancel')
    await visible(cancel)
    await visible(cancel.and(page.locator(':focus')))
    await cancel.click()
    await hidden(confirm)
    assert.equal(state.writes.filter(write => write === 'revoke').length, 0)
    await revoke.click()
    const submit = button(confirm, 'confirm revoke')
    for (const [status, message] of [[403, /not authorized/], [409, /conflict/], [503, /status unknown/]]) {
      state.outcome = status
      await submit.click()
      await visible(confirm.getByRole('alert').filter({ hasText: message }))
      assert.equal(state.machines[0].revoked_at, null)
    }
    assert.ok(await submit.isDisabled(), 'unknown revoke result blocks another submit in this dialog')
    // Refresh the machine state before opening a new confirmation for the poll race.
    await cancel.click()
    await hidden(confirm)
    await page.reload()
    await revoke.click()
    assert.equal(state.writes.filter(write => write === 'revoke').length, 3, 'refresh and reopen do not repeat the write')
    state.step = 'revoke poll race and authorization loss'
    state.outcome = undefined
    state.holdWrite = hold()
    await submit.click()
    await visible(button(confirm, 'revoking…'))
    const stale = hold()
    state.holdRead = stale
    await page.clock.fastForward(4100)
    await Promise.race([stale.started, page.waitForEvent('close', { timeout: 5000 })])
    assert.equal(state.machines[0].revoked_at, null)
    assert.equal(await main.getByText(/^this machine is revoked/).count(), 0)
    state.holdWrite.release()
    await hidden(confirm)
    await visible(main.getByText(/^this machine is revoked/))
    stale.release()
    await page.clock.fastForward(4100)
    await visible(main.getByText(/^this machine is revoked/))
    assert.equal(await revoke.count(), 0)
    state.denial = 401
    await page.clock.fastForward(4100)
    await visible(main.getByRole('alert').filter({ hasText: /^not authorized/ }))
    assert.equal(await add.count(), 0)
    assert.equal(await heading(main, 'fixture-desk').count(), 0)
    assert.deepEqual(state.errors, [])
    assert.deepEqual(requestErrors, [])
    console.log(`PASS ${tag}`)
  } catch (error) {
    await mkdir(evidence, { recursive: true })
    // Hide any still-visible synthetic secret before capturing failure evidence.
    await page.locator('.relay-token').evaluateAll(nodes => nodes.forEach(node => { node.textContent = '[redacted]' })).catch(() => {})
    await page.screenshot({ path: join(evidence, `${tag}-failure.png`) }).catch(() => {})
    console.error(`${tag} at ${state.step}`, state.errors, requestErrors)
    throw error
  } finally {
    state.holdRead?.release()
    state.holdWrite?.release()
    await context.close()
    server.close()
    server.closeAllConnections()
  }
}

if (local) {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [320, 390, 1440]) for (const colorScheme of ['light', 'dark']) for (const reducedMotion of ['no-preference', 'reduce']) {
        await localScenario(browser, { viewport: { width, height: width <= 700 ? 740 : 900 }, colorScheme, reducedMotion },
          `${engine.name()}-${width}-${colorScheme}-${reducedMotion}`)
      }
    } finally { await browser.close() }
  }
} else await liveRead()
