// NM-248 local gate for the routed main-agent page. Not a CI step; one browser process at a time.
//   node web/check/agent-main.mjs                     # Chromium and WebKit, 1440/1920/390, light and dark
//   node web/check/agent-main.mjs --engine webkit     # one engine
//   node web/check/agent-main.mjs --shots <dir>       # only Chromium screenshots (1440, 390, light) of the changed states
// Builds the app into a temporary directory (web/dist is untouched), serves them with a fixture API
// on 127.0.0.1, and removes everything when done.
import assert from 'node:assert/strict'
import { mkdir, mkdtemp, readFile, readdir, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { staticType } from './served-assets.mjs'

const web = fileURLToPath(new URL('../', import.meta.url))
const route = '/agent'
const args = process.argv.slice(2)
const shots = args[0] === '--shots' ? args[1] : undefined
const only = args[0] === '--engine' ? { chromium, webkit }[args[1]] : undefined
assert.ok(args.length === 0 || ((shots || only) && args.length === 2), 'usage: agent-main.mjs [--engine chromium|webkit | --shots <dir>]')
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
const snapshot = () => ({ conversation_id: 'main', last_event_id: fx.cursor, messages: fx.messages, has_older: fx.has_older, stopped_from_web: fx.stopped_from_web,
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
  if (path === '/main') return fx.broken ? reply({ error: 'boom' }, 500) : reply(snapshot())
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
    if (planned?.delay) await new Promise((resolve) => setTimeout(resolve, planned.delay))
    if (planned) return reply(planned.body, planned.status)
    const event_id = `e-${fx.sends.length}`
    fx.queue = [...fx.queue, item(event_id, 'web', 'queued', fx.queue.length + 1, body.text)]
    emitQueue()
    return reply({ event_id, state: 'accepted', position: fx.queue.length - 1 }, 202)
  }
  if ((match = path.match(/^\/main\/queue\/([^/]+)\/(cancel|abort)$/)) && req.method === 'POST') {
    const [, id, action] = match
    if (action === 'cancel') {
      if (!fx.queue.some((row) => row.event_id === id)) return reply({ code: 'not_queued', detail: 'not queued' }, 409)
      fx.queue = fx.queue.filter((row) => row.event_id !== id).map((row, i) => ({ ...row, position: i + 1 }))
      // `quietCancel`: the stream is late, so only the 202 tells the page.
      if (!fx.quietCancel) emitQueue()
      return reply({}, 202)
    }
    if (fx.active?.event_id !== id) return reply({ code: 'not_running', detail: 'not running' }, 409)
    fx.active = { ...fx.active, abort_requested: true }
    emitQueue()
    const stopped = fx
    setTimeout(() => {
      if (stopped !== fx || fx.active?.event_id !== id) return
      const ended = { event_id: id, channel: fx.active.channel, reason: 'user_stop', requested_by: 'web' }
      fx.active = null
      fx.stopped_from_web = ended
      emitQueue(ended)
    }, fx.stopDelay ?? 300)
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
  if (path === '/status') return reply({ engine: 'ready', host_context: false })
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

// NM-251: Ioskeley Mono is the only font. Every element that shows its own text, and every native control that shows text, uses it.
const fonts = (page) => page.evaluate(() => {
  const found = new Set()
  for (const el of document.querySelectorAll('body *')) {
    if (!el.getClientRects().length || el.closest('svg')) continue
    const own = [...el.childNodes].some((node) => node.nodeType === Node.TEXT_NODE && node.textContent.trim())
    // A native control sets its own UA font; one that shows no text (an icon button) shows no font either.
    if (!own && !el.matches('input, textarea, select') && !(el.matches('button, summary') && el.textContent.trim())) continue
    const family = getComputedStyle(el).fontFamily
    if (!/^"?Ioskeley Mono/.test(family)) found.add(`${el.localName}.${[...el.classList].slice(0, 2).join('.')} "${(el.getAttribute('aria-label') ?? el.textContent).trim().slice(0, 30)}": ${family.split(',')[0]}`)
  }
  return [...found]
})

// The element with focus, as `h2 queue …` or `button <aria-label>`.
const focused = (page) => page.evaluate(() => {
  const el = document.activeElement
  return `${el?.localName} ${el?.getAttribute('aria-label') ?? el?.textContent?.trim() ?? ''}`
})
const ringShown = (page) => page.evaluate(() => document.activeElement?.matches(':focus-visible') ?? false)
// Focus moves after the write's answer: wait up to 3 s for it, then assert.
async function focusIs(page, pattern, what) {
  for (let end = Date.now() + 3000; Date.now() < end && !pattern.test(await focused(page));) await page.waitForTimeout(50)
  assert.match(await focused(page), pattern, what)
}

// The phone folds the queue and approvals into a summary row: open it before using them.
async function expand(page) {
  const summary = page.locator('aside[aria-label="queue and approvals"] button[aria-expanded="false"]')
  if (await summary.count()) await summary.click()
}
const transcriptHeight = (page) => page.locator('.agent-history').evaluate((el) => el.clientHeight)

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
  await page.goto(origin + route)
  await page.getByRole('heading', { name: 'main agent', level: 1 }).waitFor()
  await page.getByText('final answer').waitFor()
  await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent === 'ready')
  // Markdown renders in a worker: wait for it before measuring or capturing.
  await page.locator('.agent-assistant strong').last().waitFor()
  if (browser.browserType().name() === 'webkit') {
    await page.waitForTimeout(1000)
    const gap = await page.getByRole('region', { name: 'message history' }).evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
    assert.ok(gap <= 2, `WebKit did not follow parsed markdown: ${gap}px from bottom`)
  }
  return { context, page, errors }
}

// A page that does not reach the ready state (empty thread, load error).
async function openBare(browser, viewport, origin) {
  const mobile = viewport.width < 700
  const context = await browser.newContext({ viewport, colorScheme: 'light', hasTouch: mobile, isMobile: mobile, serviceWorkers: 'block', reducedMotion: 'reduce' })
  await context.route('**/*', (route) => new URL(route.request().url()).origin === origin ? route.continue() : route.abort())
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.goto(origin + route)
  await page.getByRole('heading', { name: 'main agent', level: 1 }).waitFor()
  return { context, page }
}

async function scenarios(browser, origin, viewport) {
  const engine = browser.browserType().name()
  const phone = viewport.width < 700
  const label = (name) => `${engine} ${viewport.width} ${name}`
  const step = async (name, run) => {
    reset()
    const { context, page, errors } = await open(browser, viewport, 'light', origin)
    try {
      await run(page)
      assert.deepEqual(await overflow(page), [], `${label(name)}: horizontal overflow`)
      assert.deepEqual(await fonts(page), [], `${label(name)}: a font other than Ioskeley Mono`)
      assert.deepEqual(errors, [], `${label(name)}: page errors`)
      console.log(`  pass ${label(name)}`)
    } finally { await context.close() }
  }
  const announced = (page, text) => page.waitForFunction((t) => [...document.querySelectorAll('aside [role=status]')].some((el) => el.textContent.startsWith(t)), text)

  await step('ready: header, no new action, long transcript, queue, approvals', async (page) => {
    assert.equal(await page.getByRole('button', { name: /new/i }).count(), 0, 'no "new conversation" action')
    if (phone) {
      // The summary row names the running turn, the waiting messages and the waiting approval above the fold.
      await page.getByRole('button', { name: /running 1 · waiting 2 · 1 approval/ }).waitFor()
      assert.equal(await page.getByText('showing the newest 200 messages').count(), 0, 'the phone hides the newest-200 line')
      await expand(page)
    } else await page.getByText('showing the newest 200 messages').waitFor()
    assert.equal(await page.getByRole('button', { name: 'stop running imessage turn' }).count(), 1)
    assert.equal(await page.getByRole('button', { name: 'cancel queued web message 1' }).count(), 1)
    assert.equal(await page.getByRole('button', { name: 'cancel queued imessage message 2' }).count(), 1)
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

  await step('cancel a queued message from web (Q5): focus moves on, one polite line', async (page) => {
    await expand(page)
    await page.getByRole('button', { name: 'cancel queued web message 1' }).click()
    await page.locator('[data-event="e-web"]').waitFor({ state: 'detached' })
    await focusIs(page, /^li queued.* imessage message: is the build green/, 'focus moves to the next row itself, not its control')
    await announced(page, 'cancelled: summarize the open NM tickets')
    await page.getByRole('button', { name: /cancel queued imessage message/ }).click()
    await page.locator('[data-event="e-im"]').waitFor({ state: 'detached' })
    await focusIs(page, /^h2 queue/, 'the last row gone: focus on the queue heading')
    assert.deepEqual(fx.writes, ['POST /agent/api/main/queue/e-web/cancel', 'POST /agent/api/main/queue/e-im/cancel'])
  })

  await step('a confirmed cancel removes the row without a queue event; a stale cancel says so', async (page) => {
    await expand(page)
    fx.quietCancel = true
    await page.getByRole('button', { name: 'cancel queued web message 1' }).click()
    await page.locator('[data-event="e-web"]').waitFor({ state: 'detached' })
    // The server dropped e-im without a queue event: the page still shows it, and the cancel is refused.
    fx.queue = fx.queue.filter((row) => row.event_id !== 'e-im')
    await page.getByRole('button', { name: 'cancel queued imessage message 2' }).click()
    const reason = page.getByText('that message is no longer queued.')
    await reason.waitFor()
    // The stale row is gone with its cancel, and the reason is in view (on the phone: right below the summary row).
    await page.locator('[data-event="e-im"]').waitFor({ state: 'detached' })
    assert.ok(await reason.evaluate((el) => { const box = el.getBoundingClientRect(); return box.top >= 0 && box.bottom <= innerHeight
      && document.elementFromPoint(box.left + 2, box.top + box.height / 2)?.closest('[role=alert]') !== null }), 'the reason is visible')
    await focusIs(page, /^h2 queue|^button running/, 'focus on the heading (or the phone summary)')
  })

  await step('stop an imessage-started turn from web: sender notice (Q5), focus moves on', async (page) => {
    await expand(page)
    await page.getByRole('button', { name: 'stop running imessage turn' }).click()
    await focusIs(page, /^li queued.* web message: summarize/, 'focus moves to the next row itself')
    await announced(page, 'stopping: check the backup status')
    await announced(page, 'stopped: check the backup status')
    await page.getByText('no partial reply was sent.').waitFor()
    assert.equal(await page.getByRole('button', { name: 'stop running imessage turn' }).count(), 0)
    await page.reload()
    await page.getByText('no partial reply was sent.').waitFor()
    await expand(page)
    assert.deepEqual(fx.writes, ['POST /agent/api/main/queue/e-run/abort'])
    await page.getByRole('button', { name: 'dismiss' }).click()
    await focusIs(page, /^h2 queue/, 'dismiss: focus on the queue heading')
  })

  await step('the "stopped from web" notice comes from `ended` alone', async (page) => {
    // The active item left in an earlier queue event; the one with `ended` still shows the notice.
    fx.active = null
    emitQueue()
    await page.locator('[data-event="e-run"]').waitFor({ state: 'detached' }).catch(() => {})
    emitQueue({ event_id: 'e-run', channel: 'imessage', reason: 'user_stop', requested_by: 'web' })
    await page.getByText('no partial reply was sent.').waitFor()
  })

  await step('tool cards survive an SSE disconnect (Last-Event-ID) and a reload', async (page) => {
    const group = page.locator('.agent-tool-group').last()
    const before = await page.locator('.agent-tool-group').count()
    emit('tool', { call_id: 'live-1', name: 'tickets.list', status: 'running', summary: '' })
    await page.waitForFunction((n) => document.querySelectorAll('.agent-tool-group').length === n + 1, before)
    assert.match(await group.innerText(), /· 1 step/)
    // A frame the page does not show still moves the resume cursor.
    emit('audit', { kind: 'turn' })
    const last = fx.cursor
    await new Promise((resolve) => setTimeout(resolve, 200))
    for (const feed of fx.feeds) feed.destroy()
    emit('tool', { call_id: 'live-2', name: 'activity.list', status: 'running', summary: '' })
    await page.waitForFunction(() => /· 2 steps/.test([...document.querySelectorAll('.agent-tool-group')].at(-1)?.textContent ?? ''), null, { timeout: 8000 })
    assert.equal(fx.opens.at(-1), last, 'the reconnect resumes with the last frame id, shown or not')
    // Commit both calls, then reload: the snapshot carries them.
    for (const call of ['live-1', 'live-2']) fx.messages = [...fx.messages, message(`m-${call}`, 'tool', '', { tool: { call_id: call, name: 'tickets.list', status: 'done', summary: 'ok' } })]
    await page.reload()
    await page.getByText('final answer').waitFor()
    assert.match(await group.innerText(), /· 2 steps/)
  })

  await step('committed assistant message clears a partial from a different key', async (page) => {
    emit('delta', { message_key: 'wake-delta', text: 'unfinished wake response' })
    await page.getByText('unfinished wake response', { exact: true }).waitFor()
    emit('message', message('settled-turn', 'assistant', 'settled reply'))
    await page.getByText('settled reply', { exact: true }).waitFor()
    assert.equal(await page.getByText('unfinished wake response', { exact: true }).count(), 0)
  })

  await step('503 engine_unavailable: retry with the same delivery id, 1 s then 2 s', async (page) => {
    fx.sendPlan = [0, 1].map(() => ({ status: 503, body: { code: 'engine_unavailable', retryable: true, detail: 'engine unavailable' } }))
    const field = page.getByLabel('message to the main agent')
    await field.fill('restart the backup')
    await page.getByRole('button', { name: 'send message' }).click()
    await focusIs(page, /^textarea/, 'send keeps focus in the composer')
    await page.getByText('sending, retrying (attempt 2)').waitFor()
    assert.equal(await field.inputValue(), 'restart the backup', 'the draft stays while retrying')
    await page.getByText('queued, position 3').waitFor({ timeout: 8000 })
    assert.equal(await field.inputValue(), '')
    assert.equal(fx.sends.length, 3)
    assert.equal(new Set(fx.sends.map((row) => row.delivery_id)).size, 1, 'one delivery id for every attempt')
    const gaps = fx.sends.slice(1).map((row, i) => row.at - fx.sends[i].at)
    assert.ok(gaps[0] >= 900 && gaps[0] < 1900 && gaps[1] >= 1900 && gaps[1] < 3500, `backoff gaps ${gaps}`)
  })

  await step('stop retrying: only while a retry waits; nothing resumes and the draft stays', async (page) => {
    const retryable = { status: 503, body: { code: 'engine_unavailable', retryable: true, detail: 'engine unavailable' } }
    fx.sendPlan = [retryable, { ...retryable, delay: 1500 }, retryable, retryable]
    const field = page.getByLabel('message to the main agent')
    const stopRetrying = page.getByRole('button', { name: 'stop retrying' })
    await field.fill('restart the backup')
    await page.getByRole('button', { name: 'send message' }).click()
    await stopRetrying.waitFor()
    // The second attempt is in flight: no retry waits, so there is nothing to stop.
    while (fx.sends.length < 2) await new Promise((resolve) => setTimeout(resolve, 50))
    await stopRetrying.waitFor({ state: 'detached' })
    // Its 503 schedules the third attempt; stop it there.
    await stopRetrying.waitFor({ timeout: 4000 })
    await stopRetrying.click()
    await focusIs(page, /^textarea/, 'stop retrying: focus on the composer')
    await page.getByText('stopped retrying').waitFor()
    await field.fill('a new draft')
    await new Promise((resolve) => setTimeout(resolve, 4500))
    assert.equal(fx.sends.length, 2, 'no attempt after stop retrying')
    assert.equal(await field.inputValue(), 'a new draft', 'the new draft is kept')
    assert.equal(await field.isEditable(), true)
  })

  await step('503 not retryable and a refusal receipt give the draft back', async (page) => {
    fx.sendPlan = [{ status: 503, body: { code: 'engine_unavailable', retryable: false, detail: 'protocol_mismatch' } },
      { status: 202, body: { event_id: 'e-x', state: 'refused', position: null, reason: 'daily_event_limit' } }]
    const field = page.getByLabel('message to the main agent')
    await field.fill('first try')
    await field.press('Enter').catch(() => {})
    if (phone) await page.getByRole('button', { name: 'send message' }).click()
    await page.getByText('sending is off: the engine is unavailable. your draft is kept.').waitFor()
    assert.equal(await page.getByText('protocol_mismatch').count(), 0, 'fixed copy: the server detail is not echoed')
    assert.equal(await field.inputValue(), 'first try')
    await page.getByRole('button', { name: 'send message' }).click()
    await page.getByText('daily message limit reached; resets at 00:00 UTC. send again').waitFor()
    assert.equal(await field.inputValue(), 'first try')
    assert.notEqual(fx.sends[0].delivery_id, fx.sends[1].delivery_id, 'a refused delivery is final; a resend is new')
  })

  const readyHeight = phone ? await (async () => {
    reset()
    const { context, page } = await open(browser, viewport, 'light', origin)
    try { return await transcriptHeight(page) } finally { await context.close() }
  })() : 0
  for (const [cause, kind, expected] of [['stream_interrupted', 'transport', 'reconnecting (stream_interrupted)'],
    ['protocol_mismatch', 'configuration', 'engine unavailable (protocol_mismatch)'],
    ['daily_event_limit', 'limit', 'daily message limit reached; resets at 00:00 UTC'],
    ['tree_budget_exhausted', 'limit', 'daily token limit reached; resets at 00:00 UTC']]) {
    await step(`D7 ${kind} block (${cause})`, async (page) => {
      const field = page.getByLabel('message to the main agent')
      await field.fill('keep this draft')
      fx.warnings = [{ id: 'w1', metric: 'events', day: '2026-12-17', percent: 90 }]
      emit('usage_warning', fx.warnings[0])
      await page.getByText('messages at 90% of the daily limit').waitFor()
      emit('runner_status', { state: 'blocked', cause, reset_at: null })
      const header = page.getByRole('status').first()
      await page.waitForFunction((text) => document.querySelector('[role=status]')?.textContent === text, phone ? expected.replace(/ \(.*\)$|; resets.*$/, '') : expected)
      assert.equal(await header.getAttribute('aria-live'), 'polite')
      assert.equal(await page.getByText('messages at 90% of the daily limit').count(), 0, 'no lower warning while blocked')
      const off = kind !== 'transport'
      // Blocked: read-only and aria-disabled, the draft kept and selectable; the send button off.
      assert.equal(await field.isEditable(), !off, 'composer editable only for a transport block')
      assert.equal(await field.getAttribute('aria-disabled'), off ? 'true' : null)
      assert.equal(await field.inputValue(), 'keep this draft')
      if (off) {
        assert.equal(await page.getByRole('button', { name: 'send message' }).isDisabled(), true)
        assert.ok(await field.evaluate((el) => { el.focus(); el.select(); return el.selectionEnd - el.selectionStart }) > 0, 'the draft can be selected')
        const reason = page.getByText(`sending is off: ${kind === 'limit' ? expected : 'engine unavailable'}`).filter({ visible: true }).first()
        await reason.waitFor()
        // The composer reason has the block's tone: danger only for configuration, on the desktop and the phone alike.
        const tone = await reason.evaluate((el) => el.closest('.text-danger, .text-orange')?.classList.contains('text-danger') ? 'danger' : 'warn')
        assert.equal(tone, kind === 'configuration' ? 'danger' : 'warn', 'composer reason tone')
      }
      // The block is stated in the header and once more in the composer; the desktop adds a note with its meaning.
      const statements = await page.getByText(kind === 'limit' ? expected.split(';')[0] : expected).filter({ visible: true }).count()
      if (phone) {
        assert.ok(statements <= 2, `${statements} statements of the block on the phone`)
        const height = await transcriptHeight(page)
        assert.ok(height >= readyHeight - 60, `phone transcript ${height} px blocked vs ${readyHeight} px ready`)
        console.log(`    phone transcript ${height} px blocked, ${readyHeight} px ready`)
      }
      await expand(page)
      assert.equal(await page.getByRole('button', { name: 'cancel queued web message 1' }).isEnabled(), true, 'queued items stay cancellable')
    })
  }

  await step('approve from the tray: focus moves to the next card, then the heading', async (page) => {
    fx.approvals = [approval, { ...approval, id: 'ap-2', call_id: 'call-ap2', action: 'close ticket' }]
    await page.reload()
    await page.getByText('final answer').waitFor()
    await expand(page)
    const tray = page.getByRole('region', { name: 'pending approvals' })
    await tray.getByRole('button', { name: 'approve once' }).first().click()
    await page.getByText('· 1 pending').waitFor()
    await focusIs(page, /^div approval: close ticket/, 'focus on the next card itself, not its decision buttons')
    await announced(page, 'approved')
    await tray.getByRole('button', { name: 'deny' }).click()
    await page.getByText('· 0 pending').waitFor()
    await focusIs(page, /^h2 approvals/, 'no card left: focus on the approvals heading')
    assert.deepEqual(fx.writes, ['POST /agent/api/approvals/ap-1/approve', 'POST /agent/api/approvals/ap-2/deny'])
  })

  // M-A: one deliberate key press is one write. A second Enter (30, 120, 250 ms later) or a held Enter lands on the next
  // card or row itself, where Enter does nothing.
  const third = { ...approval, id: 'ap-3', call_id: 'call-ap3', action: 'delete page' }
  const twoMore = [{ ...approval, id: 'ap-2', call_id: 'call-ap2', action: 'close ticket' }, third]
  const keyCases = [...[30, 120, 250].map((gap) => [`double Enter ${gap} ms`, async (page) => {
    await page.keyboard.press('Enter')
    await page.waitForTimeout(gap)
    await page.keyboard.press('Enter')
  }]), ['held Enter', async (page) => {
    for (let i = 0; i < 12; i++) { await page.keyboard.down('Enter'); await page.waitForTimeout(35) }
    await page.keyboard.up('Enter')
  }]]
  for (const [name, keys] of keyCases) {
    await step(`${name} on "approve once": one write`, async (page) => {
      fx.approvals = [approval, ...twoMore]
      await page.reload()
      await page.getByText('final answer').waitFor()
      await expand(page)
      await page.getByRole('region', { name: 'pending approvals' }).getByRole('button', { name: 'approve once' }).first().focus()
      await keys(page)
      await focusIs(page, /^div approval: close ticket/, 'focus on the next card itself')
      await page.waitForTimeout(600)
      assert.deepEqual(fx.writes, ['POST /agent/api/approvals/ap-1/approve'], `${name}: one approval`)
      assert.equal(await ringShown(page), true, 'a keyboard landing shows the focus ring')
    })
    await step(`${name} on "cancel": one write`, async (page) => {
      await expand(page)
      await page.getByRole('button', { name: 'cancel queued web message 1' }).focus()
      await keys(page)
      await focusIs(page, /^li queued.* imessage message/, 'focus on the next row itself')
      await page.waitForTimeout(600)
      assert.deepEqual(fx.writes, ['POST /agent/api/main/queue/e-web/cancel'], `${name}: one cancel`)
      assert.equal(await ringShown(page), true, 'a keyboard landing shows the focus ring')
    })
  }

  await step('a decision on an inline transcript card keeps the reader\'s place', async (page) => {
    fx.messages = [...fx.messages, message('tool-ap', 'tool', '', { tool: { call_id: 'call-ap', name: 'tickets.update', status: 'running', summary: '', approval_id: 'ap-1' } })]
    fx.approvals = [approval, ...twoMore]
    await page.reload()
    await page.getByText('final answer').waitFor()
    const inline = page.locator('.agent-history').getByRole('button', { name: 'approve once' })
    await inline.waitFor()
    await inline.focus()
    await page.keyboard.press('Enter')
    while (!fx.writes.length) await page.waitForTimeout(50)
    await page.waitForTimeout(300)
    assert.equal(await page.evaluate(() => !!document.activeElement?.closest('[aria-label="pending approvals"], aside')), false, 'focus does not jump to the tray')
    assert.deepEqual(fx.writes, ['POST /agent/api/approvals/ap-1/approve'])
  })

  await step('stopping: one "stopping…" label, accessible name matches it', async (page) => {
    fx.stopDelay = 3000
    await expand(page)
    await page.getByRole('button', { name: 'stop running imessage turn' }).click()
    const stopping = page.getByRole('button', { name: 'stopping imessage turn' })
    await stopping.waitFor()
    assert.equal(await stopping.innerText(), 'stopping…')
    assert.equal(await page.locator('[data-event="e-run"]').getByText('stopping', { exact: false }).count(), 1, 'one "stopping…" per row')
  })

  if (phone) await step('empty thread: the phone summary is not a toggle', async (page) => {
    fx.messages = []
    fx.approvals = []
    fx.active = null
    fx.queue = []
    await page.reload()
    await page.getByText('no messages yet').waitFor()
    await page.getByText('idle · waiting 0').waitFor()
    assert.equal(await page.locator('aside[aria-label="queue and approvals"] button[aria-expanded]').count(), 0, 'no show/hide toggle with nothing to show')
  })
  else await step('the newest-200 line keeps 8 px above the transcript', async (page) => {
    const gap = await page.evaluate(() => document.querySelector('.agent-history').getBoundingClientRect().top
      - [...document.querySelectorAll('p')].find((el) => el.textContent.startsWith('showing the newest')).getBoundingClientRect().bottom)
    assert.ok(gap >= 8, `gap ${gap} px`)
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
    await page.getByRole('link', { name: 'legacy history' }).focus()
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => document.activeElement?.id === 'legacy-history-title')
    assert.equal(await page.evaluate(() => getComputedStyle(document.activeElement).outlineOffset), '3px', 'the heading ring keeps off its glyphs')
    await page.locator('[data-conversation="old-2"]').getByText('archived', { exact: true }).waitFor()
    assert.equal(await page.locator('[data-conversation="old-1"]').getByText('archived', { exact: true }).count(), 0, 'archived marker only on archived rows')
    assert.deepEqual(await fonts(page), [], 'legacy list fonts')
    await page.getByRole('link', { name: /backup follow-up/ }).click()
    await page.waitForFunction(() => document.activeElement?.id === 'legacy-detail-title')
    await page.getByText('answer 1:').first().waitFor()
    assert.equal(await page.getByText('read-only', { exact: true }).filter({ visible: true }).count(), 1, 'one bar, "read-only" once')
    assert.equal(await page.locator('textarea').count(), 0, 'legacy detail has no composer')
    assert.equal(await page.getByRole('button', { name: /^(new|send)/ }).count(), 0)
    assert.deepEqual(await overflow(page), [], 'legacy detail overflow')
    assert.equal(new URL(page.url()).searchParams.get('history'), 'old-2')
    await page.goBack()
    await page.waitForFunction(() => document.activeElement?.getAttribute('data-conversation') === 'old-2')
    await page.getByRole('button', { name: 'back to main agent' }).click()
    await page.waitForFunction(() => document.activeElement?.textContent === 'legacy history')
    assert.deepEqual(fx.writes, [])
  })
}

// Once per engine: the load-error composer line, and the 700/701 px split under a block.
async function edges(browser, origin) {
  const engine = browser.browserType().name()
  for (const width of [1440, 390]) {
    reset({ broken: true })
    const { context, page } = await openBare(browser, { width, height: width < 700 ? 844 : 900 }, origin)
    try {
      await page.getByText('cannot load the main thread').waitFor()
      await page.getByText('sending is off until the thread loads.').waitFor()
      assert.equal(await page.getByText('loading the main thread').count(), 0)
    } finally { await context.close() }
    console.log(`  pass ${engine} ${width} load error: the composer says sending is off`)
  }
  for (const width of [699, 700, 701]) {
    reset()
    const { context, page } = await open(browser, { width, height: 900 }, 'light', origin)
    try {
      emit('runner_status', { state: 'blocked', cause: 'policy_mismatch', reset_at: null })
      await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent.startsWith('engine unavailable'))
      const note = await page.getByText('sending is off until the engine configuration is fixed').filter({ visible: true }).count()
      const details = await page.locator('form details').filter({ visible: true }).count()
      assert.equal(note + details, 1, `${engine} ${width}: exactly one of the note (${note}) and the phone details (${details})`)
    } finally { await context.close() }
    console.log(`  pass ${engine} ${width} block: one of note and phone details`)
  }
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
  await build({ root: web, logLevel: 'error', build: { outDir } })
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
    // Screenshots only, Chromium, 1440 and 390, light: the states whose visuals the fix rounds changed.
    await mkdir(shots, { recursive: true })
    const browser = await chromium.launch()
    const states = {
      ready: async () => {},
      policy: async (page) => {
        emit('runner_status', { state: 'blocked', cause: 'policy_mismatch', reset_at: null })
        await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent.startsWith('engine unavailable'))
      },
      limit: async (page) => {
        emit('runner_status', { state: 'blocked', cause: 'tree_budget_exhausted', reset_at: null })
        await page.waitForFunction(() => document.querySelector('[role=status]')?.textContent.startsWith('daily token limit'))
      },
      'send-refused': async (page) => {
        fx.sendPlan = [{ status: 503, body: { code: 'engine_unavailable', retryable: false, detail: 'engine unavailable' } }]
        await page.getByLabel('message to the main agent').fill('restart the backup')
        await page.getByRole('button', { name: 'send message' }).click()
        await page.locator('[role=alert]').first().waitFor()
      },
      'stale-cancel': async (page) => {
        await expand(page)
        fx.queue = fx.queue.filter((row) => row.event_id !== 'e-web')
        await page.getByRole('button', { name: 'cancel queued web message 1' }).click()
        await page.getByText('that message is no longer queued.').waitFor()
      },
      empty: async () => {},
      'load-error': async () => {},
    }
    const before = { empty: { messages: [], approvals: [], active: null, queue: [] }, 'load-error': { broken: true } }
    try {
      for (const width of [1440, 390]) for (const [name, run] of Object.entries(states)) {
        reset(before[name])
        const viewport = { width, height: width < 700 ? 844 : 900 }
        const { context, page } = name in before ? await openBare(browser, viewport, origin) : await open(browser, viewport, 'light', origin)
        try {
          if (name === 'empty') await page.getByText('no messages yet').waitFor()
          if (name === 'load-error') await page.getByText('cannot load the main thread').waitFor()
          await run(page)
          await capture(page, `${name}-${width}`)
        } finally { await context.close() }
      }
    } finally { await browser.close() }
    console.log(`screenshots in ${shots}`)
  } else for (const engine of only ? [only] : [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) await scenarios(browser, origin, { width, height: width < 700 ? 844 : 900 })
      await edges(browser, origin)
      // Width-only cells: every theme and 1920, ready state and legacy history.
      for (const width of [1440, 1920, 390]) for (const colorScheme of ['light', 'dark']) {
        reset()
        const { context, page } = await open(browser, { width, height: 900 }, colorScheme, origin)
        try {
          assert.deepEqual(await overflow(page), [], `${engine.name()} ${width} ${colorScheme}: overflow`)
          assert.deepEqual(await fonts(page), [], `${engine.name()} ${width} ${colorScheme}: fonts`)
          await page.getByRole('link', { name: 'legacy history' }).click()
          await page.getByRole('link', { name: /backup follow-up/ }).waitFor()
          assert.deepEqual(await overflow(page), [], `${engine.name()} ${width} ${colorScheme}: history overflow`)
          assert.deepEqual(await fonts(page), [], `${engine.name()} ${width} ${colorScheme}: history fonts`)
        } finally { await context.close() }
        console.log(`  pass ${engine.name()} ${width} ${colorScheme} width`)
      }
    } finally { await browser.close() }
    console.log(`PASS routed agent-main (${engine.name()})`)
  }
} finally {
  for (const feed of fx?.feeds ?? []) feed.destroy()
  if (server?.listening) { server.closeAllConnections(); await new Promise((resolve) => server.close(resolve)) }
  await rm(outDir, { recursive: true, force: true })
}
