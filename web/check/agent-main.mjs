// NM-248 S4W local gate for the dormant main-agent page. Not a CI step; one browser process at a time.
//   node web/check/agent-main.mjs                     # Chromium and WebKit, 1440/1920/390, light and dark
//   node web/check/agent-main.mjs --shots <dir>       # also Chromium screenshots: legacy /agent (before) and the harness (after)
// Builds the app and the harness into a temporary directory (web/dist is untouched), serves them with a fixture API
// on 127.0.0.1, and removes everything when done.
import assert from 'node:assert/strict'
import { mkdir, mkdtemp, readFile, readdir, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { staticType } from './served-assets.mjs'

const web = fileURLToPath(new URL('../', import.meta.url))
const harness = '/check/agent-main-harness.html'
const args = process.argv.slice(2)
const shots = args[0] === '--shots' ? args[1] : undefined
assert.ok(args.length === 0 || (shots && args.length === 2), 'usage: agent-main.mjs [--shots <dir>]')
const now = '2026-12-17T12:00:00Z'

// ---- fixture API -------------------------------------------------------------------------------------------------
const message = (id, role, text, extra) => ({ id, role, text, state: null, tool: null, delivery_id: null, ...extra })
const toolRow = (n, status = 'done') => message(`tool-${n}`, 'tool', '', { tool: { call_id: `call-${n}`, name: ['tickets.list', 'activity.list', 'artifact.get'][n % 3], status, summary: 'read complete' } })
const longTranscript = () => {
  const rows = []
  for (let n = 0; rows.length < 196; n++) {
    rows.push(message(`u-${n}`, 'user', n % 7 === 3 ? `please read ${'averyveryverylongunbrokentoken'.repeat(8)}` : `question ${n}: what changed in the deploy?`, { delivery_id: `d-${n}`, state: 'sent' }))
    if (n % 4 === 0) rows.push(toolRow(n))
    rows.push(message(`a-${n}`, 'assistant', n % 5 === 0 ? `| column | value |\n|---|---|\n| long | ${'x'.repeat(160)} |\n\n\`\`\`\n${'code '.repeat(60)}\n\`\`\`` : `answer ${n}: the deploy is **green**.`))
  }
  rows.push(message('u-final', 'user', 'anything else?', { delivery_id: 'd-final', state: 'sent' }), message('a-final', 'assistant', 'final answer: nothing else.'))
  rows.push(message('notice-1', 'notice', 'the account reached its limit. choose another account, then send again.'))
  return rows
}
const item = (event_id, channel, state, position, preview, extra) => ({ event_id, channel, state, position, preview, sent_at: now, abort_requested: false, ...extra })
const approval = { id: 'ap-1', conversation_id: 'main', call_id: 'call-ap', action: 'update ticket',
  target: { kind: 'ticket', id: 'NM-1', label: 'NM-1 · rotate the nightly logs' }, changes: [{ field: 'status', before: 'todo', after: 'done' }],
  body: null, reversible: true, undo: 'set the status back to todo.', state: 'pending' }
const legacyRows = [
  { id: 'old-1', title: 'deploy review from last week with a long title that must wrap on a phone screen', running: false, updated_at: '2026-12-10T12:00:00Z', archived_at: null, preview: 'the deploy is **green**.' },
  { id: 'old-2', title: 'backup follow-up', running: false, updated_at: '2026-12-01T12:00:00Z', archived_at: '2026-12-02T12:00:00Z', preview: '' },
]

let fx
function reset(change = {}) {
  for (const feed of fx?.feeds ?? []) feed.destroy()
  fx = { cursor: 40, log: [], feeds: new Set(), opens: [], writes: [], sends: [], sendPlan: [],
    messages: longTranscript(), approvals: [approval], warnings: [], status: { state: 'ready' }, has_older: true,
    active: item('e-run', 'imessage', 'running', null, 'check the backup status and text me the result'),
    queue: [item('e-web', 'web', 'queued', 1, 'summarize the open NM tickets'), item('e-im', 'imessage', 'queued', 2, `is the build green? ${'longword'.repeat(20)}`)],
    ...change }
}
const snapshot = () => ({ conversation_id: 'main', last_event_id: fx.cursor, messages: fx.messages, has_older: fx.has_older,
  approvals: fx.approvals, warnings: fx.warnings, status: fx.status, queue: fx.queue, active: fx.active })
function emit(type, data) {
  const event = { id: ++fx.cursor, type, data }
  fx.log.push(event)
  for (const feed of fx.feeds) feed.write(frame(event))
}
const frame = ({ id, type, data }) => `id: ${id}\nevent: ${type}\ndata: ${JSON.stringify(data)}\n\n`
const emitQueue = (ended = null) => emit('queue', { queue: fx.queue, active: fx.active, ended })

async function api(req, res, url) {
  const reply = (body, status = 200) => res.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(body))
  const body = req.method === 'POST' ? await new Promise((resolve) => { let raw = ''; req.on('data', (c) => { raw += c }); req.on('end', () => resolve(raw ? JSON.parse(raw) : null)) }) : null
  if (req.method !== 'GET') fx.writes.push(`${req.method} ${url.pathname}`)
  const path = url.pathname.replace(/^\/agent\/api/, '')
  let match
  if (path === '/main') return reply(snapshot())
  if (path === '/main/events') {
    const after = Number(req.headers['last-event-id'] ?? 0)
    fx.opens.push(after)
    res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' }).write(': ready\n\n')
    for (const event of fx.log) if (event.id > after) res.write(frame(event))
    fx.feeds.add(res)
    res.once('close', () => fx.feeds.delete(res))
    return
  }
  if (path === '/main/messages' && req.method === 'POST') {
    fx.sends.push({ ...body, at: Date.now() })
    const planned = fx.sendPlan.shift()
    if (planned) return reply(planned.body, planned.status)
    const event_id = `e-${fx.sends.length}`
    fx.queue = [...fx.queue, item(event_id, 'web', 'queued', fx.queue.length + 1, body.text)]
    emitQueue()
    return reply({ event_id, state: 'accepted', position: fx.queue.length }, 202)
  }
  if ((match = path.match(/^\/main\/queue\/([^/]+)\/(cancel|abort)$/)) && req.method === 'POST') {
    const [, id, action] = match
    if (action === 'cancel') {
      if (!fx.queue.some((row) => row.event_id === id)) return reply({ code: 'not_queued', detail: 'not queued' }, 409)
      fx.queue = fx.queue.filter((row) => row.event_id !== id).map((row, i) => ({ ...row, position: i + 1 }))
      emitQueue()
      return reply({}, 202)
    }
    if (fx.active?.event_id !== id) return reply({ code: 'not_running', detail: 'not running' }, 409)
    fx.active = { ...fx.active, abort_requested: true }
    emitQueue()
    setTimeout(() => {
      const ended = { event_id: id, channel: fx.active.channel, reason: 'user_stop', requested_by: 'web' }
      fx.active = null
      emitQueue(ended)
    }, 300)
    return reply({}, 202)
  }
  if (path === '/main/search') return reply({ results: [{ message_id: 'a-1', role: 'assistant', snippet: [{ text: 'answer 1: the ', hit: false }, { text: 'deploy', hit: true }, { text: ' is green.', hit: false }] }] })
  if (path === '/approvals') return reply({ approvals: fx.approvals.filter((row) => row.state === 'pending') })
  if ((match = path.match(/^\/approvals\/([^/]+)\/(approve|deny)$/)) && req.method === 'POST') {
    const decided = { ...fx.approvals.find((row) => row.id === match[1]), state: match[2] === 'approve' ? 'approved' : 'denied' }
    fx.approvals = fx.approvals.map((row) => row.id === decided.id ? decided : row)
    emit('approval', decided)
    return reply(decided)
  }
  if (path === '/history') return reply({ conversations: legacyRows })
  if ((match = path.match(/^\/history\/([^/]+)$/))) {
    const row = legacyRows.find((r) => r.id === match[1])
    return row ? reply({ ...row, messages: longTranscript().slice(0, 12), approvals: [] }) : reply({ error: 'not_found' }, 404)
  }
  // The legacy page (screenshots only).
  if (path === '/status') return reply({ engine: 'ready', host_context: false })
  if (path === '/conversations') return reply({ conversations: legacyRows.map((row) => ({ ...row, pending_approvals: 0 })) })
  if (path === '/accounts') return reply({ resident_conversation_id: null, accounts: [], providers: [] })
  return reply({ error: 'no fixture' }, 404)
}

// ---- checks ------------------------------------------------------------------------------------------------------
async function overflow(page) {
  return page.evaluate(async () => {
    await document.fonts.ready
    await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const root = [document.documentElement, document.body]
    const found = []
    for (const el of [...root, ...document.querySelectorAll('*')]) {
      if (!(el instanceof HTMLElement) || (!root.includes(el) && (!el.getClientRects().length || el.closest('.sr-only')))) continue
      if (!root.includes(el) && !/^(auto|scroll|hidden|clip)$/.test(getComputedStyle(el).overflowX) && !el.matches('pre, table')) continue
      const before = el.scrollLeft
      el.scrollLeft = 10000
      const moved = el.scrollLeft !== before
      el.scrollLeft = before
      if (el.scrollWidth > el.clientWidth || moved) found.push(`${el.localName}.${[...el.classList].slice(0, 3).join('.')} ${el.clientWidth}<${el.scrollWidth}`)
    }
    return found
  })
}

const focusName = (page) => page.evaluate(() => {
  const el = document.activeElement
  return `${el?.localName} ${el?.getAttribute('aria-label') ?? el?.textContent?.trim().slice(0, 40) ?? ''}`
})

async function tabUntil(page, name, limit = 12) {
  for (let i = 0; i < limit; i++) {
    await page.keyboard.press(page.context().browser().browserType().name() === 'webkit' ? 'Alt+Tab' : 'Tab')
    if ((await focusName(page)).includes(name)) return i + 1
  }
  throw new Error(`focus never reached "${name}" (at ${await focusName(page)})`)
}

async function open(browser, viewport, colorScheme, origin) {
  const mobile = viewport.width < 700
  const context = await browser.newContext({ viewport, colorScheme, hasTouch: mobile, isMobile: mobile, serviceWorkers: 'block', reducedMotion: 'reduce' })
  await context.route('**/*', (route) => new URL(route.request().url()).origin === origin ? route.continue() : route.abort())
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  const errors = []
  page.on('pageerror', (error) => errors.push(error.message))
  await page.goto(origin + harness)
  await page.getByRole('heading', { name: 'main agent', level: 1 }).waitFor()
  await page.getByText('final answer').waitFor()
  await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent === 'ready')
  // Markdown renders in a worker: wait for it before measuring or capturing.
  await page.locator('.agent-assistant strong').last().waitFor()
  return { context, page, errors }
}

async function scenarios(browser, origin, viewport) {
  const engine = browser.browserType().name()
  const label = (name) => `${engine} ${viewport.width} ${name}`
  const step = async (name, run) => {
    reset()
    const { context, page, errors } = await open(browser, viewport, 'light', origin)
    try {
      await run(page)
      const wide = await overflow(page)
      assert.deepEqual(wide, [], `${label(name)}: horizontal overflow`)
      assert.deepEqual(errors, [], `${label(name)}: page errors`)
      console.log(`  pass ${label(name)}`)
    } finally { await context.close() }
  }

  await step('ready: header, no new action, long transcript, queue, approvals', async (page) => {
    assert.equal(await page.getByRole('button', { name: /new/i }).count(), 0, 'no "new conversation" action')
    assert.equal(await page.getByRole('button', { name: 'stop running imessage turn' }).count(), 1)
    assert.equal(await page.getByRole('button', { name: 'cancel queued web message 1' }).count(), 1)
    assert.equal(await page.getByRole('button', { name: 'cancel queued imessage message 2' }).count(), 1)
    await page.getByText('showing the newest 200 messages').waitFor()
    assert.equal(await page.getByRole('status').first().getAttribute('aria-live'), 'polite')
    // Keyboard path: composer, then the queue (stop, cancel, cancel), then the approval tray.
    await page.getByLabel('message to the main agent').focus()
    const order = []
    for (const name of ['stop running imessage turn', 'cancel queued web message 1', 'cancel queued imessage message 2', 'approve once']) {
      await tabUntil(page, name)
      order.push(name)
    }
    assert.equal(order.length, 4)
  })

  await step('cancel a queued imessage message from web (Q5)', async (page) => {
    await page.getByRole('button', { name: 'cancel queued imessage message 2' }).click()
    await page.getByRole('button', { name: 'cancel queued imessage message 2' }).waitFor({ state: 'detached' })
    assert.deepEqual(fx.writes, ['POST /agent/api/main/queue/e-im/cancel'])
  })

  await step('stop an imessage-started turn from web: sender notice (Q5)', async (page) => {
    await page.getByRole('button', { name: 'stop running imessage turn' }).click()
    await page.getByText('the sender got a “stopped from web” text').waitFor()
    assert.equal(await page.getByRole('button', { name: 'stop running imessage turn' }).count(), 0)
    assert.deepEqual(fx.writes, ['POST /agent/api/main/queue/e-run/abort'])
  })

  await step('tool cards survive an SSE disconnect (Last-Event-ID) and a reload', async (page) => {
    const group = page.locator('.agent-tool-group').last()
    const before = await page.locator('.agent-tool-group').count()
    emit('tool', { call_id: 'live-1', name: 'tickets.list', status: 'running', summary: '' })
    await page.waitForFunction((n) => document.querySelectorAll('.agent-tool-group').length === n + 1, before)
    assert.match(await group.innerText(), /· 1 step/)
    const last = fx.cursor
    for (const feed of fx.feeds) feed.destroy()
    emit('tool', { call_id: 'live-2', name: 'activity.list', status: 'running', summary: '' })
    await page.waitForFunction(() => /· 2 steps/.test([...document.querySelectorAll('.agent-tool-group')].at(-1)?.textContent ?? ''), null, { timeout: 8000 })
    assert.equal(fx.opens.at(-1), last, 'the reconnect resumes with the last applied event id')
    // Commit both calls, then reload: the snapshot carries them.
    for (const call of ['live-1', 'live-2']) fx.messages = [...fx.messages, message(`m-${call}`, 'tool', '', { tool: { call_id: call, name: 'tickets.list', status: 'done', summary: 'ok' } })]
    await page.reload()
    await page.getByText('final answer').waitFor()
    assert.match(await group.innerText(), /· 2 steps/)
  })

  await step('503 engine_unavailable: retry with the same delivery id, 1 s then 2 s', async (page) => {
    fx.sendPlan = [0, 1].map(() => ({ status: 503, body: { code: 'engine_unavailable', retryable: true, detail: 'engine unavailable' } }))
    const field = page.getByLabel('message to the main agent')
    await field.fill('restart the backup')
    await page.getByRole('button', { name: 'send message' }).click()
    await page.getByText('sending, retrying').waitFor()
    assert.equal(await field.inputValue(), 'restart the backup', 'the draft stays while retrying')
    await page.getByText('queued, position 3').waitFor({ timeout: 8000 })
    assert.equal(await field.inputValue(), '')
    assert.equal(fx.sends.length, 3)
    assert.equal(new Set(fx.sends.map((row) => row.delivery_id)).size, 1, 'one delivery id for every attempt')
    const gaps = fx.sends.slice(1).map((row, i) => row.at - fx.sends[i].at)
    assert.ok(gaps[0] >= 900 && gaps[0] < 1900 && gaps[1] >= 1900 && gaps[1] < 3500, `backoff gaps ${gaps}`)
  })

  await step('503 not retryable and a refusal receipt give the draft back', async (page) => {
    fx.sendPlan = [{ status: 503, body: { code: 'engine_unavailable', retryable: false, detail: 'protocol_mismatch' } },
      { status: 202, body: { event_id: 'e-x', state: 'refused', position: null, reason: 'daily_event_limit' } }]
    const field = page.getByLabel('message to the main agent')
    await field.fill('first try')
    await field.press('Enter').catch(() => {})
    if (viewport.width < 700) await page.getByRole('button', { name: 'send message' }).click()
    await page.getByText('engine unavailable (protocol_mismatch)').waitFor()
    assert.equal(await field.inputValue(), 'first try')
    await page.getByRole('button', { name: 'send message' }).click()
    await page.getByText('daily limit reached; resets at 00:00 UTC. send again').waitFor()
    assert.equal(await field.inputValue(), 'first try')
    assert.notEqual(fx.sends[0].delivery_id, fx.sends[1].delivery_id, 'a refused delivery is final; a resend is new')
  })

  for (const [cause, kind] of [['stream_interrupted', 'transport'], ['protocol_mismatch', 'configuration'], ['daily_event_limit', 'limit']]) {
    await step(`D7 ${kind} block (${cause})`, async (page) => {
      fx.warnings = kind === 'limit' ? [{ id: 'w1', metric: 'events', day: '2026-12-17', percent: 90 }] : []
      if (kind === 'limit') emit('usage_warning', fx.warnings[0])
      emit('runner_status', { state: 'blocked', cause, reset_at: null })
      const header = page.getByRole('status').first()
      const expected = kind === 'transport' ? `reconnecting (${cause})` : kind === 'configuration' ? `engine unavailable (${cause})` : 'daily limit reached; resets at 00:00 UTC'
      await page.waitForFunction((text) => document.querySelector('[role=status]')?.textContent === text, expected)
      assert.equal(await header.getAttribute('aria-live'), 'polite')
      const field = page.getByLabel('message to the main agent')
      assert.equal(await field.isDisabled(), kind !== 'transport', 'composer enabled only for a transport block')
      if (kind === 'limit') await page.getByText('messages at 90% of the daily limit').first().waitFor()
      if (kind !== 'transport') await page.getByText(`sending is off: ${kind === 'limit' ? 'daily limit reached' : 'engine unavailable'}`).waitFor()
      assert.equal(await page.getByRole('button', { name: 'cancel queued web message 1' }).isEnabled(), true, 'queued items stay cancellable')
      if (kind === 'transport' && engine === 'chromium' && viewport.width === 1440) await capture(page, 'blocked-transport')
    })
  }

  await step('approve from the tray', async (page) => {
    await page.getByRole('region', { name: 'pending approvals' }).getByRole('button', { name: 'approve once' }).click()
    await page.getByText('· 0 pending').waitFor()
    assert.deepEqual(fx.writes, ['POST /agent/api/approvals/ap-1/approve'])
  })

  await step('search the main thread; Escape clears it', async (page) => {
    const search = page.getByRole('searchbox', { name: 'search the main thread' })
    await search.fill('deploy')
    await page.locator('mark', { hasText: 'deploy' }).waitFor()
    await search.press('Escape')
    assert.equal(await search.inputValue(), '')
    await page.getByText('final answer').waitFor()
  })

  await step('legacy history: read-only list and detail, focus returns', async (page) => {
    await page.getByRole('button', { name: 'legacy history' }).click()
    await page.waitForFunction(() => document.activeElement?.id === 'legacy-history-title')
    await page.getByRole('button', { name: /backup follow-up/ }).click()
    await page.waitForFunction(() => document.activeElement?.id === 'legacy-detail-title')
    await page.getByText('answer 1:').first().waitFor()
    assert.equal(await page.locator('textarea').count(), 0, 'legacy detail has no composer')
    assert.equal(await page.getByRole('button', { name: /^(new|send)/ }).count(), 0)
    assert.deepEqual(await overflow(page), [], 'legacy detail overflow')
    await page.getByRole('button', { name: 'back to history' }).click()
    await page.waitForFunction(() => document.activeElement?.getAttribute('data-conversation') === 'old-2')
    await page.getByRole('button', { name: 'back to main agent' }).click()
    await page.waitForFunction(() => document.activeElement?.textContent === 'legacy history')
    assert.deepEqual(fx.writes, [])
  })
}

async function capture(page, name, suffix = '') {
  if (!shots) return
  await page.evaluate(() => document.fonts.ready)
  await page.screenshot({ path: join(shots, `${name}${suffix}.png`), animations: 'disabled' })
}

// ---- run ---------------------------------------------------------------------------------------------------------
const { build } = await import('vite')
const outDir = await mkdtemp(join(web, 'node_modules', '.agent-main-'))
let server
try {
  await build({ root: web, logLevel: 'error', build: { outDir, rolldownOptions: { input: [join(web, 'index.html'), join(web, harness)] } } })
  const files = new Map()
  for (const file of await readdir(outDir, { recursive: true, withFileTypes: true })) {
    if (file.isFile()) files.set(join(file.parentPath, file.name).slice(outDir.length), await readFile(join(file.parentPath, file.name)))
  }
  server = createServer((req, res) => {
    const url = new URL(req.url, 'http://local')
    if (url.pathname.startsWith('/agent/api/')) return void api(req, res, url).catch((error) => res.writeHead(500).end(String(error)))
    if (url.pathname.includes('/api/')) return res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ services: [], checked_at: now, revision: 'fixture', error: null, storage: null, items: [], events: [], next: null }))
    if (req.method !== 'GET') return res.writeHead(403).end()
    const path = files.has(url.pathname) ? url.pathname : url.pathname.startsWith('/assets/') ? '' : '/index.html'
    if (!files.has(path)) return res.writeHead(404).end()
    res.writeHead(200, { 'Content-Type': staticType(path) }).end(files.get(path))
  })
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve))
  const origin = `http://127.0.0.1:${server.address().port}`
  reset()

  if (shots) {
    await mkdir(shots, { recursive: true })
    const browser = await chromium.launch()
    try {
      for (const width of [1440, 390]) for (const colorScheme of ['light', 'dark']) {
        const viewport = { width, height: width < 700 ? 844 : 900 }
        const context = await browser.newContext({ viewport, colorScheme, serviceWorkers: 'block', reducedMotion: 'reduce', hasTouch: width < 700, isMobile: width < 700 })
        const page = await context.newPage()
        await page.goto(`${origin}/agent`)
        await page.getByText('backup follow-up').first().waitFor()
        await capture(page, `before-legacy-agent-${width}-${colorScheme}`)
        await context.close()
        reset()
        const opened = await open(browser, viewport, colorScheme, origin)
        await capture(opened.page, `after-main-agent-${width}-${colorScheme}`)
        await opened.context.close()
      }
    } finally { await browser.close() }
    console.log(`screenshots in ${shots}`)
  }

  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) await scenarios(browser, origin, { width, height: width < 700 ? 844 : 900 })
      // Width-only cells: every theme and 1920, ready state and legacy history.
      for (const width of [1440, 1920, 390]) for (const colorScheme of ['light', 'dark']) {
        reset()
        const { context, page } = await open(browser, { width, height: 900 }, colorScheme, origin)
        try {
          assert.deepEqual(await overflow(page), [], `${engine.name()} ${width} ${colorScheme}: overflow`)
          await page.getByRole('button', { name: 'legacy history' }).click()
          await page.getByRole('button', { name: /backup follow-up/ }).waitFor()
          assert.deepEqual(await overflow(page), [], `${engine.name()} ${width} ${colorScheme}: history overflow`)
        } finally { await context.close() }
        console.log(`  pass ${engine.name()} ${width} ${colorScheme} width`)
      }
    } finally { await browser.close() }
  }
  console.log('PASS agent-main harness')
} finally {
  for (const feed of fx?.feeds ?? []) feed.destroy()
  if (server?.listening) { server.closeAllConnections(); await new Promise((resolve) => server.close(resolve)) }
  await rm(outDir, { recursive: true, force: true })
}
