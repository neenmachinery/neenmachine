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
const message = (id, role, text, extra) => ({ id, role, text, created_at: now, state: null, tool: null, delivery_id: null, ...extra })
// A row from before NM-254: a stored name and a status, no args, no detail.
const toolRow = (n, status = 'done') => message(`tool-${n}`, 'tool', '', { tool: { call_id: `call-${n}`, name: ['tickets.list', 'activity.list', 'artifact.get'][n % 3], status } })
// NM-254 step rows: the row id is the call id (live and committed), and the steps endpoint answers by it.
const stepTool = (call_id, name, status, fields = {}) => ({ call_id, name, status, args: null, result: null, exit_code: null, started_at: null, duration_ms: null, detail: true, ...fields })
const stepRow = (tool) => message(tool.call_id, 'tool', '', { tool })
const unbroken = 'x'.repeat(5000)
const manyLines = Array.from({ length: 80 }, (_, n) => `line ${n + 1}: ${n % 9 === 4 ? 'y'.repeat(300) : 'ok'}`).join('\n')
const stepTurn = () => [
  message('u-steps', 'user', 'check the repo and the backup', { delivery_id: 'd-steps', state: 'sent' }),
  stepRow(stepTool('step-ok', 'bash', 'done', { args: 'git status --short', result: 'M web/src/pages/AgentSteps.tsx', exit_code: 0, started_at: now, duration_ms: 1200 })),
  stepRow(stepTool('step-fail', 'bash', 'error', { args: 'false', result: 'boom: exit status 1', exit_code: 1, started_at: now, duration_ms: 80 })),
  stepRow(stepTool('step-cancel', 'bash', 'canceled', { args: 'sleep 99', result: 'tool execution canceled', duration_ms: 3000 })),
  stepRow(stepTool('step-long', 'read', 'done', { args: unbroken, result: 'line 1: ok', duration_ms: 40 })),
  stepRow(stepTool('step-query', 'nm__nm_query', 'done', { args: 'resource="tickets.list", params={"status":"open"}', result: '{"tickets":[]}' })),
  stepRow(stepTool('step-auth', 'nm__nm_query', 'error', { args: 'resource="github.prs"', result: 'Authentication failed' })),
  message('a-steps', 'assistant', 'the repo has one change and the backup is **fresh**.'),
  message('u-many', 'user', 'list every ticket one by one', { delivery_id: 'd-many', state: 'sent' }),
  ...Array.from({ length: 256 }, (_, n) => stepRow(stepTool(`many-${n}`, 'nm__nm_query', 'done', { args: `resource="tickets.get", params={"id":"NM-${n}"}`, result: `NM-${n}`, duration_ms: 15 }))),
  message('a-many', 'assistant', 'done: **256** tickets read.'),
]
// NM-254 S4: a turn with reasoning around a call. Claude thinking (the model's own text, cut to a preview) and a Codex
// summary (short, `summary` next to the label). The row id is the same live and committed; the steps endpoint answers by it.
// The server's preview of a long block (`steps.reasoning_view`): 280 characters, back to a space in their last 20.
const previewOf = (text) => {
  const kept = text.trim().slice(0, 280)
  const space = kept.lastIndexOf(' ')
  return `${(space >= 260 ? kept.slice(0, space) : kept).trimEnd()}…`
}
const reasoningRow = (id, text, provider_summary, clipped) => message(id, 'reasoning', text, { reasoning: { provider_summary, clipped } })
const claudeThought = `I should list the files first. **not bold** <b>not markup</b> ${'reasoning '.repeat(30)}${'r'.repeat(3000)} done.`
const reasoningTurn = () => [
  message('u-think', 'user', 'think, then list the files', { delivery_id: 'd-think', state: 'sent' }),
  reasoningRow('r-claude', previewOf(claudeThought), false, true),
  stepRow(stepTool('think-ls', 'bash', 'done', { args: 'ls', result: 'a.txt', exit_code: 0, duration_ms: 500 })),
  reasoningRow('r-codex', 'Two files; report them.', true, false),
  message('a-think', 'assistant', 'listed **two** files.', { state: 'sent' }),
]
// A joined (or steered) turn: the server projects its head and each joined text as separate user rows, then its steps
// and replies (main_thread._project_turn). One turn, one details row.
const joinedTurn = () => [
  message('u-join', 'user', 'what is on the calendar', { delivery_id: 'd-join', state: 'sent' }),
  message('u-join-2', 'user', 'and tomorrow too', { delivery_id: 'd-join-2', state: 'sent' }),
  stepRow(stepTool('join-cal', 'nm__nm_query', 'done', { args: 'resource="calendar.list"', result: '[]', duration_ms: 30 })),
  message('a-join', 'assistant', 'nothing today or tomorrow.'),
]
// A text turn that sent nothing, then the host's reminder (its own turn, main_thread queues it after the turn ends) and
// the reminder's reply: two details rows, the reply in the reminder's.
const reminderTurn = () => [
  message('u-silent', 'user', 'remind me later', { delivery_id: 'd-silent', state: 'sent' }),
  message('u-remind', 'user', 'host event host_notice: {"kind":"host_notice","payload":{"event_id":"d-silent"}}', { delivery_id: 'd-remind', state: 'sent' }),
  message('a-remind', 'assistant', 'noted: nothing to send.'),
]
const stepDetails = {
  'r-claude': { text: claudeThought, provider_summary: false },
  'think-ls': { args: { text: 'ls', truncated: false }, result: { text: 'a.txt', truncated: false, exit_code: 0, stdout: 'a.txt\n', stderr: '', cwd_after: null, images: 0 } },
  'step-ok': { args: { text: 'git status --short', truncated: false }, result: { text: '', truncated: false, exit_code: 0, stdout: 'M web/src/pages/AgentSteps.tsx\n', stderr: '', cwd_after: '/w/repo', images: 0 } },
  'step-fail': { args: { text: 'false', truncated: false }, result: { text: '', truncated: false, exit_code: 1, stdout: '', stderr: `boom: exit status 1\n${manyLines}`, cwd_after: null, images: 0 } },
  'step-cancel': { args: { text: 'sleep 99', truncated: false }, result: { text: 'tool execution canceled', truncated: false, exit_code: null, stdout: null, stderr: null, cwd_after: null, images: 0 } },
  'step-long': { args: { text: unbroken, truncated: true }, result: { text: manyLines, truncated: false, exit_code: null, stdout: null, stderr: null, cwd_after: null, images: 1 } },
  'step-query': { args: { text: '{\n  "resource": "tickets.list",\n  "params": {"status": "open"}\n}', truncated: false }, result: { text: '{"tickets":[]}', truncated: false, exit_code: null, stdout: null, stderr: null, cwd_after: null, images: 0 } },
  'step-auth': { args: { text: '{\n  "resource": "github.prs"\n}', truncated: false }, result: { text: 'Authentication failed', truncated: false, exit_code: null, stdout: null, stderr: null, cwd_after: null, images: 0 } },
}
const longTranscript = () => {
  const rows = []
  for (let n = 0; rows.length < 196; n++) {
    rows.push(message(`u-${n}`, 'user', n % 7 === 3 ? `please read ${'averyveryverylongunbrokentoken'.repeat(8)}` : `question ${n}: what changed in the deploy?`, { delivery_id: `d-${n}`, state: 'sent' }))
    if (n % 4 === 0) rows.push(toolRow(n))
    rows.push(message(`a-${n}`, 'assistant', n % 5 === 0 ? `| column | value |\n|---|---|\n| long | ${'x'.repeat(160)} |\n\n\`\`\`\n${'code '.repeat(60)}\n\`\`\`` : `answer ${n}: the deploy is **green**.`))
  }
  rows.push(...stepTurn(), ...reasoningTurn(), ...joinedTurn(), ...reminderTurn())
  rows.push(message('u-final', 'user', 'anything else?', { delivery_id: 'd-final', state: 'sent' }), message('a-final', 'assistant', 'final answer: nothing else.'))
  rows.push(message('notice-1', 'notice', 'the account reached its limit. choose another account, then send again.'))
  return rows
}
const item = (event_id, channel, state, position, preview, extra) => ({ event_id, channel, state, position, preview, sent_at: now, abort_requested: false, ...extra })
const legacyRows = [
  { id: 'old-1', title: 'deploy review from last week with a long title that must wrap on a phone screen', running: false, updated_at: '2026-12-10T12:00:00Z', archived_at: null, preview: 'the deploy is **green**.' },
  { id: 'old-2', title: 'backup follow-up', running: false, updated_at: '2026-12-01T12:00:00Z', archived_at: '2026-12-02T12:00:00Z', preview: '' },
]
// Matches `mcp_servers.listing` and `tests/test_native_agent_mcp.py` (`REVISION = "a" * 64`).
const mcpList = {
  revision: 'a'.repeat(64),
  servers: [
    { name: 'nm', reserved: true, enabled: true, trusted: true, status: 'ready', auth: 'none', oauth: false, transport: 'stdio', tool_count: 12, env: [], headers: [] },
    { name: 'docs', reserved: false, enabled: true, trusted: true, status: 'ready', auth: 'none', oauth: false, transport: 'streamable-http', tool_count: 4, env: [], headers: ['Authorization'] },
    { name: 'linear', reserved: false, enabled: true, trusted: true, status: 'unauthorized', auth: 'unauthorized', oauth: true, transport: 'streamable-http', tool_count: 0, env: [], headers: [] },
  ],
}

let fx
function reset(change = {}) {
  for (const feed of fx?.feeds ?? []) feed.destroy()
  fx = { cursor: 40, log: [], feeds: new Set(), opens: [], writes: [], sends: [], sendPlan: [], stepReads: [],
    messages: longTranscript(), status: { state: 'ready' }, has_older: true,
    active: item('e-run', 'imessage', 'running', null, 'check the backup status and text me the result'),
    queue: [item('e-web', 'web', 'queued', 1, 'summarize the open NM tickets'), item('e-im', 'imessage', 'queued', 2, `is the build green? ${'longword'.repeat(20)}`)],
    ...change }
}
const snapshot = () => ({ conversation_id: 'main', last_event_id: fx.cursor, messages: fx.messages, has_older: fx.has_older, stopped_from_web: fx.stopped_from_web,
  status: fx.status, queue: fx.queue, active: fx.active })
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
    if (fx.gone) {
      fx.gone = false
      return reply({ code: 'gone', detail: 'event cursor expired' }, 410)
    }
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
  if ((match = path.match(/^\/main\/steps\/([^/]+)$/))) {
    const id = decodeURIComponent(match[1])
    fx.stepReads.push(id)
    if (fx.stepDelay) await new Promise((resolve) => setTimeout(resolve, fx.stepDelay))
    const live = fx.liveSteps?.[id]
    const found = live ?? stepDetails[id] ?? (id.startsWith('many-') ? { args: { text: id, truncated: false }, result: { text: 'ok', truncated: false, exit_code: null, stdout: null, stderr: null, cwd_after: null, images: 0 } } : undefined)
    return found ? reply(found) : reply({ code: 'not_found', detail: 'no such step' }, 404)
  }
  if (path === '/main/search') return reply({ results: [{ message_id: 'a-1', role: 'assistant', snippet: [{ text: 'answer 1: the ', hit: false }, { text: 'deploy', hit: true }, { text: ' is green.', hit: false }] }] })
  if (path === '/history') return reply({ conversations: legacyRows })
  if ((match = path.match(/^\/history\/([^/]+)$/))) {
    const row = legacyRows.find((r) => r.id === match[1])
    return row ? reply({ ...row, messages: longTranscript().slice(0, 12) }) : reply({ error: 'not_found' }, 404)
  }
  if (path === '/status') return reply({ engine: 'ready', host_context: false })
  if (path === '/accounts') return reply({ resident_conversation_id: null, accounts: [], providers: [] })
  if (path === '/mcp-servers') return reply(mcpList)
  if (path === '/mcp-servers/sign-in') return reply({ state: 'idle' })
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

// NM-254: blank scroll space past the last row (a visually hidden word laid out past a clipped line), in px.
const phantom = (page) => page.locator('.agent-history').evaluate((el) => {
  const list = el.querySelector(':scope > ol')
  return el.scrollHeight - Math.max(el.clientHeight, Math.ceil(list.offsetTop + list.offsetHeight))
})

const focusName = (page) => page.evaluate(() => {
  const el = document.activeElement
  return `${el?.localName} ${el?.getAttribute('aria-label') ?? el?.textContent?.trim().slice(0, 40) ?? ''}`
})

// NM-312: two fonts. Community Sans for prose and controls; Ioskeley Mono for code, kbd, pre, samp, tables (headers
// included), times and ids (the font-code utility), and every digit by the face's unicode-range. Every element that shows
// its own text, and every native control that shows text, uses one of them: Ioskeley Mono when it is one of those
// elements or inside one, Community Sans when none holds it. Inside one, only a label or legend, or an element whose own
// class asks for the UI font (font-mono or font-ui), may use Community Sans.
const fonts = (page) => page.evaluate(() => {
  const code = 'code, kbd, pre, samp, table, time, .font-code'
  const found = new Set()
  for (const el of document.querySelectorAll('body *')) {
    if (!el.getClientRects().length || el.closest('svg')) continue
    const own = [...el.childNodes].some((node) => node.nodeType === Node.TEXT_NODE && node.textContent.trim())
    // A native control sets its own UA font; one that shows no text (an icon button) shows no font either.
    if (!own && !el.matches('input, textarea, select') && !(el.matches('button, summary') && el.textContent.trim())) continue
    const family = getComputedStyle(el).fontFamily
    const ui = /^"?Community Sans"?, "?Ioskeley Mono"?,/
    const expected = !el.closest(code) ? ui
      : el.matches('label, legend, .font-mono, .font-ui') && !el.matches(code) ? /^"?(Ioskeley Mono|Community Sans)"?,/
      : /^"?Ioskeley Mono"?,/
    if (!expected.test(family)) found.add(`${el.localName}.${[...el.classList].slice(0, 2).join('.')} "${(el.getAttribute('aria-label') ?? el.textContent).trim().slice(0, 30)}": ${family}`)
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

const transcriptHeight = (page) => page.locator('.agent-history').evaluate((el) => el.clientHeight)

async function tabUntil(page, name, limit = 12) {
  for (let i = 0; i < limit; i++) {
    await page.keyboard.press(page.context().browser().browserType().name() === 'webkit' ? 'Alt+Tab' : 'Tab')
    if ((await focusName(page)).includes(name)) return i + 1
  }
  throw new Error(`focus never reached "${name}" (at ${await focusName(page)})`)
}

// A turn's details row: by its operator message, or by one of its steps (its disclosure id names both).
const turnOf = (page, id) => page.locator(`.agent-tool-group[data-group^="group:"][data-group$="turn:${id}"]`)
const turnWith = (page, stepId) => page.locator(`.agent-tool-group[data-group^="group:"][data-group*="${stepId}"]`)
// The work summary is the first thing an opened turn says after its facts.
const workOf = (group) => group.locator('.agent-group-summary').innerText()
const stepGroup = (page) => turnOf(page, 'u-steps')
// Opens the NM-254 turn: its group and every step (full output directly); then the 256-tool group (its steps closed) and reasoning.
async function openSteps(page) {
  const group = stepGroup(page)
  await group.locator('summary').first().click()
  const steps = group.locator('.agent-step')
  await steps.nth(5).waitFor()
  for (let n = 0; n < 6; n++) {
    await steps.nth(n).locator('summary').first().click()
    await steps.nth(n).locator('pre[tabindex="0"]').first().waitFor()
  }
  await turnOf(page, 'u-many').locator('summary').first().click()
  const thought = reasoningGroup(page)
  await thought.locator('summary').first().click()
  await thought.locator('.agent-step').first().locator('summary').first().click()
  await thought.getByRole('region', { name: 'reasoning' }).getByText(/done\.$/).first().waitFor()
}
const reasoningGroup = (page) => turnOf(page, 'u-think')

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
  await page.getByText('final answer').first().waitFor()
  // Ready: the composer takes input and the thread shows no problem (a ready thread has no status line).
  await page.waitForFunction(() => document.querySelector('.agent-thread-state')?.textContent === '' && !document.querySelector('.agent-main textarea')?.hasAttribute('aria-disabled'))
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
  const step = async (name, run, fixture, colorScheme = 'light') => {
    reset(fixture)
    const { context, page, errors } = await open(browser, viewport, colorScheme, origin)
    try {
      await run(page)
      assert.deepEqual(await overflow(page), [], `${label(name)}: horizontal overflow`)
      assert.deepEqual(await fonts(page), [], `${label(name)}: a font other than Community Sans (UI) and Ioskeley Mono (code)`)
      assert.deepEqual(errors, [], `${label(name)}: page errors`)
      console.log(`  pass ${label(name)}`)
    } finally { await context.close() }
  }
  const announced = (page, text) => page.waitForFunction((t) => [...document.querySelectorAll('aside [role=status]')].some((el) => el.textContent.startsWith(t)), text)

  await step('ready: header, no new action, long transcript, queue', async (page) => {
    assert.equal(await page.getByRole('button', { name: /new/i }).count(), 0, 'no "new conversation" action')
    // The newest-200 line describes the search field on the desktop and the phone alike.
    await page.getByText('showing the newest 200 messages').first().waitFor({ state: 'attached' })
    // Every width shows the running turn and each waiting message, with no toggle in front of them.
    assert.equal(await page.locator('aside[aria-label="queue"] [aria-expanded], aside[aria-label="queue"] details').count(), 0, 'the queue has no disclosure')
    for (const event of ['e-run', 'e-web', 'e-im']) assert.ok(await page.locator(`[data-event="${event}"]`).isVisible(), `${event} is shown`)
    // One stop control, in the composer; the running row shows its state only.
    assert.equal(await page.getByRole('button', { name: 'stop running turn' }).count(), 1)
    assert.equal(await page.locator('[data-event="e-run"] button').count(), 0, 'no stop on the queue row')
    assert.equal(await page.getByRole('button', { name: 'cancel queued web message 1' }).count(), 1)
    assert.equal(await page.getByRole('button', { name: 'cancel queued imessage message 2' }).count(), 1)
    assert.equal(await page.locator('.agent-thread-state').getAttribute('aria-live'), 'polite')
    // Keyboard path: composer, its stop, then the queue (cancel, cancel).
    await page.getByLabel('message to the main agent').focus()
    const order = []
    for (const name of ['stop running turn', 'cancel queued web message 1', 'cancel queued imessage message 2']) {
      await tabUntil(page, name)
      order.push(name)
    }
    assert.equal(order.length, 3)
  })

  await step('cancel a queued message from web (Q5): focus moves on, one polite line', async (page) => {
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
    fx.quietCancel = true
    await page.getByRole('button', { name: 'cancel queued web message 1' }).click()
    await page.locator('[data-event="e-web"]').waitFor({ state: 'detached' })
    // The server dropped e-im without a queue event: the page still shows it, and the cancel is refused.
    fx.queue = fx.queue.filter((row) => row.event_id !== 'e-im')
    await page.getByRole('button', { name: 'cancel queued imessage message 2' }).click()
    // The page's one alert announces it; the queue shows it in place as plain text.
    await page.getByRole('alert').filter({ hasText: 'that message is no longer queued.' }).waitFor()
    const reason = page.getByRole('region', { name: 'queue' }).getByText('that message is no longer queued.')
    await reason.waitFor()
    // The stale row is gone with its cancel, and the reason is in view.
    await page.locator('[data-event="e-im"]').waitFor({ state: 'detached' })
    assert.ok(await reason.evaluate((el) => { const box = el.getBoundingClientRect(); return box.top >= 0 && box.bottom <= innerHeight
      && el.contains(document.elementFromPoint(box.left + 2, box.top + box.height / 2)) }), 'the reason is visible')
    assert.equal(await page.getByRole('alert').count(), 1, 'one alert on the page')
    await focusIs(page, /^h2 queue/, 'focus on the queue heading')
  })

  await step('stop an imessage-started turn from web: sender notice (Q5), focus moves on', async (page) => {
    await page.getByRole('button', { name: 'stop running turn' }).click()
    await focusIs(page, /^textarea/, 'focus moves to the composer')
    await announced(page, 'stopping: check the backup status')
    await announced(page, 'stopped: check the backup status')
    await page.getByText('no partial reply was sent.').first().waitFor()
    assert.equal(await page.getByRole('button', { name: /stop(ping)? running turn/ }).count(), 0)
    await page.reload()
    await page.getByText('no partial reply was sent.').first().waitFor()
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
    await page.getByText('no partial reply was sent.').first().waitFor()
  })

  await step('steps: closed by default, one line each, detail fetched once, full output', async (page) => {
    assert.equal(await page.locator('.agent-tool-group details[open]').count(), 0, 'every group starts closed')
    assert.equal(await page.locator('.agent-step').count(), 0, 'a closed group renders no steps')
    const group = stepGroup(page)
    const summary = group.locator('summary').first()
    await summary.focus()
    await page.keyboard.press('Enter')
    // The turn's work summary is the disclosure's label and its facts show under it, open or closed; open, its steps.
    assert.equal(await summary.innerText(), 'worked 4.3s · 6 tools · 2 failed · 1 canceled')
    const steps = group.locator('.agent-step')
    await steps.nth(5).waitFor()
    assert.equal(await workOf(group), 'worked 4.3s · 6 tools · 2 failed · 1 canceled')
    assert.match(await group.locator('.agent-turn-facts').innerText(), /^recorded .+ · replies shown here only, not texted$/)
    assert.ok(await phantom(page) <= 1, `opening a group adds no blank scroll space (${await phantom(page)} px)`)
    assert.ok(await ringShown(page), 'the group summary shows the focus ring')
    assert.equal(await steps.locator('details[open]').count(), 0, 'every step starts closed')
    const ok = steps.nth(0).locator('summary').first()
    // The accessible name: human tool label, status word, duration, then the cut argument and result. The visible line is hidden from it.
    const name = (n) => steps.nth(n).locator('summary > .sr-only').first().textContent()
    const shown = (n) => steps.nth(n).locator('summary > .agent-step-summary').first().textContent()
    assert.equal(await name(0), 'bash, done, 1.2s, git status --short, M web/src/pages/AgentSteps.tsx')
    assert.equal(await shown(0), 'bash git status --short → M web/src/pages/AgentSteps.tsx')
    assert.equal(await name(1), 'bash, failed, false, boom: exit status 1')
    assert.equal(await shown(1), 'bash false · failed: boom: exit status 1')
    // A result that only says "canceled" is not shown again after the status word.
    assert.equal(await name(2), 'bash, canceled, 3s, sleep 99')
    assert.equal(await shown(2), 'bash sleep 99 · canceled')
    assert.equal(await name(3), `read, done, ${'x'.repeat(80)}…, line 1: ok`)
    assert.equal(await name(4), 'nm_query, done, resource="tickets.list", params={"status":"open"}, {"tickets":[]}')
    assert.equal(await shown(4), 'nm_query resource="tickets.list", params={"status":"open"} → {"tickets":[]}')
    assert.equal(await shown(5), 'nm_query resource="github.prs" · failed: Authentication failed')
    assert.equal(await steps.nth(1).locator('.text-danger').count(), 2, 'danger tone only on the failed glyph and word')
    assert.equal(await steps.nth(1).locator('summary svg.icon').count(), 1, 'failed status uses an icon glyph, not text !')
    // Group and step chevrons share the right edge.
    const chevronRight = (loc) => loc.locator('summary > svg.glyph').last().evaluate((el) => Math.round(el.getBoundingClientRect().right))
    assert.ok(Math.abs((await chevronRight(group)) - (await chevronRight(steps.nth(0)))) <= 2, 'group and step chevrons align on the right edge')
    for (const n of [0, 1, 2, 3, 4, 5]) {
      const height = await steps.nth(n).locator('summary').first().evaluate((el) => el.getBoundingClientRect().height)
      assert.ok(height >= (phone ? 44 : 40), `step ${n} summary is a ${phone ? 44 : 40} px target (${height})`)
    }
    // Space opens a step; its detail is fetched once, also after closing and opening it again.
    await ok.focus()
    await page.keyboard.press(' ')
    await steps.nth(0).locator('pre[tabindex="0"]').first().waitFor()
    await steps.nth(0).getByText('exit 0 · cwd /w/repo').first().waitFor()
    assert.equal(await steps.nth(0).getByText('full output').count(), 0, 'no full output toggle')
    const stepSizes = await steps.nth(0).evaluate((el) => {
      const partLabel = getComputedStyle(el.querySelector('summary ~ div p'))
      const code = getComputedStyle(el.querySelector('pre[tabindex="0"]'))
      return { label: `${partLabel.fontSize}/${partLabel.lineHeight}`, code: `${code.fontSize}/${code.lineHeight}` }
    })
    assert.deepEqual(stepSizes, { label: '11px/17px', code: '12px/18px' }, 'step part labels 11/17 and output 12/18')
    await page.keyboard.press(' ')
    await page.keyboard.press(' ')
    await steps.nth(0).locator('pre[tabindex="0"]').first().waitFor()
    assert.deepEqual(fx.stepReads, ['step-ok'], 'one fetch per step')
    // A long stderr: shown complete, once, in one wrapped CodeBlock with no nested disclosure and no height cap.
    await steps.nth(1).locator('summary').first().click()
    const block = steps.nth(1).locator('pre[tabindex="0"]', { hasText: 'boom' })
    await block.waitFor()
    assert.equal(await steps.nth(1).locator('details details').count(), 0, 'no nested full output disclosure')
    assert.equal(await steps.nth(1).getByText('full output').count(), 0, 'no full output label')
    assert.equal(await steps.nth(1).locator('pre').count(), 2, 'arguments and stderr each shown once')
    const stderrText = await block.textContent()
    assert.ok(stderrText.startsWith('boom: exit status 1') && stderrText.endsWith('line 80: ok'), 'complete stderr shown directly')
    assert.equal(await block.evaluate((el) => getComputedStyle(el).maxHeight), 'none', 'no inner max-height cap on step output')
    assert.equal(await block.evaluate((el) => getComputedStyle(el).overflowX === 'hidden' || el.scrollWidth <= el.clientWidth), true)
    // A 5,000-character unbroken argument wraps in the summary and the full output.
    await steps.nth(3).locator('summary').first().click()
    await steps.nth(3).getByText('the text was cut before it was stored.').first().waitFor()
    await steps.nth(3).locator('pre[tabindex="0"]').first().waitFor()
    assert.equal(await steps.nth(3).locator('details details').count(), 0, 'no nested disclosure for long step')
    assert.ok(await phantom(page) <= 1, `no blank scroll space with steps open (${await phantom(page)} px)`)
  })

  await step('joined turn: one details row after both inputs, its steps inside', async (page) => {
    for (const id of ['u-join', 'u-join-2']) await page.locator(`[data-row="${id}"]`).waitFor()
    assert.equal(await turnWith(page, 'join-cal').count(), 1, 'the joined turn has one details row')
    assert.equal(await turnOf(page, 'u-join-2').count(), 0, 'a joined input opens no turn of its own')
    const group = turnOf(page, 'u-join')
    assert.equal(await group.count(), 1)
    await group.locator('summary').first().click()
    await group.locator('.agent-step').first().waitFor()
    assert.equal(await group.locator('.agent-step').count(), 1, 'the head\'s details hold the turn\'s step')
    await group.locator('summary').first().click()
  })

  await step('host reminder: its own turn after the silent text turn, with the reminder\'s reply', async (page) => {
    await page.locator('[data-row="a-remind"]').waitFor()
    assert.equal(await turnOf(page, 'u-silent').count(), 1, 'the silent text turn keeps its details row')
    const group = turnOf(page, 'u-remind')
    assert.equal(await group.count(), 1, 'the reminder is a turn of its own')
    // A turn without steps has no disclosure: its facts are the row.
    assert.equal(await group.locator('details').count(), 0, 'no disclosure on a turn without steps')
    assert.match(await group.locator('.agent-turn-facts').innerText(), /^host event · recorded .+ · replies shown here only, not texted/)
  })

  await step('reasoning: closed, label and preview, plain full text directly when opened, fetched once', async (page) => {
    const group = reasoningGroup(page)
    await group.locator('summary').first().click()
    const steps = group.locator('.agent-step')
    await steps.nth(2).waitFor()
    // A texted reply is named in its turn's details, not beside the reply.
    await group.locator('.agent-turn-facts').getByText('texted to your phone: “listed **two** files.”').first().waitFor()
    assert.equal(await workOf(group), 'worked 0.5s · 1 tool · 2 reasoning')
    assert.equal(await steps.locator('details[open]').count(), 0, 'every reasoning block starts closed')
    const name = (n) => steps.nth(n).locator('summary > .sr-only').first().textContent()
    const shown = (n) => steps.nth(n).locator('summary > [aria-hidden="true"].line-clamp-2').first().textContent()
    assert.equal(await name(0), `reasoning, ${claudeThought.replace(/\*\*(.+?)\*\*/g, '$1').slice(0, 80)}…`, 'short name: label and cut preview, no ** pairs')
    assert.ok((await shown(0)).startsWith('reasoning I should list the files first.'), 'Claude thinking has no summary word')
    assert.equal(await name(2), 'reasoning, summary, Two files; report them.')
    assert.equal(await shown(2), 'reasoning summary Two files; report them.')
    for (const n of [0, 2]) {
      const height = await steps.nth(n).locator('summary').first().evaluate((el) => el.getBoundingClientRect().height)
      assert.ok(height >= (phone ? 44 : 40), `reasoning ${n} summary is a ${phone ? 44 : 40} px target (${height})`)
    }
    const claude = steps.nth(0)
    await claude.locator('summary').first().focus()
    await page.keyboard.press('Enter')
    const text = claude.getByRole('region', { name: 'reasoning' })
    await text.getByText(/done\.$/).first().waitFor()
    assert.ok(await ringShown(page), 'the reasoning summary shows the focus ring')
    assert.equal(await shown(0), 'reasoning', 'open, the label drops the preview the body shows')
    assert.equal(await claude.locator('details details').count(), 0, 'no nested full reasoning disclosure')
    assert.equal(await claude.getByText('full reasoning').count(), 0, 'no full reasoning toggle')
    assert.equal(await text.textContent(), claudeThought, 'the whole text, plain')
    assert.equal(await text.evaluate((el) => getComputedStyle(el).maxHeight), 'none', 'no inner max-height cap on reasoning')
    assert.equal(await text.evaluate((el) => `${getComputedStyle(el).fontSize}/${getComputedStyle(el).lineHeight}`), '12px/18px', 'reasoning body is 12/18')
    assert.equal(await claude.locator('strong, b, a').count(), 0, 'never Markdown or HTML')
    await page.keyboard.press('Enter')
    await page.keyboard.press('Enter')
    await text.waitFor()
    assert.deepEqual(fx.stepReads, ['r-claude'], 'one fetch')
    await steps.nth(2).locator('summary').first().click()
    await steps.nth(2).getByRole('region', { name: 'reasoning' }).getByText(/^Two files; report them\.$/).first().waitFor()
    assert.equal(await steps.nth(2).getByText('full reasoning').count(), 0, 'a short block has no full reasoning')
    assert.deepEqual(fx.stepReads, ['r-claude'], 'an unclipped block needs no fetch')
    assert.ok(await phantom(page) <= 1, `no blank scroll space with reasoning open (${await phantom(page)} px)`)
  })

  await step('live reasoning streams closed; the commit keeps it open and focused, one row', async (page) => {
    const id = 'r-live'
    emit('message', message('u-live-r', 'user', 'think about it', { delivery_id: 'd-live-r', state: 'sent' }))
    await page.getByText('thinking…').first().waitFor()
    emit('reasoning', { id, text: 'Let me look ', replace: false, provider_summary: false })
    const group = page.locator('.agent-tool-group').last()
    await group.locator('summary').filter({ hasText: /^reasoning$/ }).waitFor()
    assert.equal(await page.getByText('thinking…').count(), 0, 'no thinking… line once reasoning shows')
    assert.equal(await group.locator('details').first().getAttribute('open'), null, 'the group stays closed while it streams')
    await group.locator('summary').first().click()
    const live = group.locator('.agent-step').first()
    assert.equal(await live.locator('details').first().getAttribute('open'), null, 'the block stays closed while it streams')
    await live.locator('summary').first().focus()
    await page.keyboard.press('Enter')
    const region = live.getByRole('region', { name: 'reasoning' })
    await region.getByText(/^Let me look$/).first().waitFor()
    const rest = `at the files. ${'more '.repeat(80)}end.`
    emit('reasoning', { id, text: rest, replace: false, provider_summary: false })
    const whole = `Let me look ${rest}`
    await region.getByText(whole, { exact: true }).first().waitFor()
    assert.equal(await live.locator('details details').count(), 0, 'no nested full reasoning disclosure while streaming')
    assert.deepEqual(fx.stepReads, [], 'a live block shows its own text')
    stepDetails[id] = { text: whole, provider_summary: false }
    emit('message', reasoningRow(id, previewOf(whole), false, true))
    await page.waitForTimeout(300)
    await region.getByText(whole, { exact: true }).first().waitFor()
    assert.equal(await page.locator('.agent-step').count(), 1, 'the committed row replaces the live one')
    assert.equal(await live.locator('details').first().getAttribute('open'), '', 'the commit keeps the block open')
    assert.equal(await page.evaluate(() => document.activeElement?.closest('.agent-step')?.querySelector('summary') === document.activeElement), true, 'focus stays on the reasoning summary')
    assert.ok(await ringShown(page), 'with its ring')
    assert.deepEqual(fx.stepReads, [id], 'the committed full text is read once')
    delete stepDetails[id]
  })

  await step('a 256-step turn opens at once', async (page) => {
    const group = turnOf(page, 'u-many')
    const started = Date.now()
    await group.locator('summary').first().click()
    await group.locator('.agent-step').nth(255).waitFor()
    const ms = Date.now() - started
    assert.ok(ms < 2000, `256 steps rendered in ${ms} ms`)
    console.log(`  256 steps rendered in ${ms} ms`)
  })

  await step('a live step ticks; the end frame and its commit keep it open and focused', async (page) => {
    const started = new Date(Date.now() - 5000).toISOString()
    fx.liveSteps = { 'live-1': { args: { text: 'sleep 9', truncated: false } } }
    emit('tool', stepTool('live-1', 'bash', 'running', { args: 'sleep 9', started_at: started }))
    const group = page.locator('.agent-tool-group').last()
    await group.filter({ hasText: /running bash · \d+s/ }).waitFor()
    await group.locator('summary').first().click()
    const live = group.locator('.agent-step').first()
    const summary = live.locator('summary').first()
    const first = await summary.textContent()
    assert.equal(await summary.locator('.sr-only').textContent(), 'bash, running, sleep 9', 'the ticking time is not spoken')
    assert.equal(await summary.locator('.agent-step-summary').textContent(), 'bash sleep 9 · running', 'running step shows its status word')
    await page.waitForFunction((text) => document.querySelector('.agent-tool-group:last-of-type .agent-step summary')?.textContent !== text, first, { timeout: 3000 })
    const [groupElapsed, stepElapsed] = await group.evaluate((el) => [
      el.querySelector(':scope > details > summary .tabular-nums > span[aria-hidden="true"]')?.textContent?.replace(/^\s*·\s*/, '').trim() ?? '',
      el.querySelector('.agent-step summary .tabular-nums')?.textContent?.trim() ?? '',
    ])
    assert.ok(groupElapsed && stepElapsed === groupElapsed, `group (${groupElapsed}) and step (${stepElapsed}) elapsed text match`)
    await summary.focus()
    await page.keyboard.press('Enter')
    await live.getByText('no result yet.').first().waitFor()
    fx.liveSteps['live-1'] = { args: { text: 'sleep 9', truncated: false }, result: { text: '', truncated: false, exit_code: 0, stdout: 'slept\n', stderr: '', cwd_after: null, images: 0 } }
    const done = stepTool('live-1', 'bash', 'done', { args: 'sleep 9', result: 'slept', exit_code: 0, started_at: started, duration_ms: 9000 })
    emit('tool', done)
    await live.locator('pre', { hasText: 'slept' }).waitFor()
    await live.locator('summary .tabular-nums', { hasText: '9s' }).waitFor()
    emit('message', stepRow(done))
    await page.waitForTimeout(300)
    assert.equal(await live.locator('details').first().getAttribute('open'), '', 'the commit keeps the step open')
    assert.equal(await page.evaluate(() => document.activeElement?.closest('.agent-step')?.textContent.startsWith('bash, done')), true, 'focus stays on the step')
    assert.equal(await group.locator('.agent-step').count(), 1, 'the committed row replaces the live one')
    assert.deepEqual(fx.stepReads, ['live-1', 'live-1'], 'one fetch while running, one after it ended')
  })

  // NM-254: a disclosure's node can be replaced (a live row commits with its turn's message, older rows join the first
  // turn). For every commit order and every focus place: open state, keyboard focus and its ring, and the focused row's
  // place in the view are kept, and each step is one row.
  const settledAt = new Date(Date.now() - 5000).toISOString()
  const stepA = (status) => stepTool('live-a', 'bash', status, { args: 'echo live-a', started_at: settledAt, ...(status === 'done' && { result: 'live-a', exit_code: 0, duration_ms: 2000 }) })
  const stepB = (status) => stepTool('live-b', 'bash', status, { args: 'echo live-b', started_at: settledAt, ...(status === 'done' && { result: 'live-b', exit_code: 0, duration_ms: 2000 }) })
  const userRow = message('u-live', 'user', 'echo both', { delivery_id: 'd-live', state: 'sent' })
  const reply = message('a-between', 'assistant', 'between the steps')
  // Rows after the steps, so the view can rest away from the bottom (it does not follow there).
  const after = [...longTranscript().slice(0, 40), message('a-final', 'assistant', 'final answer: nothing else.')]
  const orders = {
    'user row + steps': { live: true, commit: [userRow, stepRow(stepA('done')), stepRow(stepB('done'))], landed: 'echo both' },
    'user row + A + reply + B': { live: true, commit: [userRow, stepRow(stepA('done')), reply, stepRow(stepB('done'))], landed: 'between the steps' },
    'older rows before the first group': {
      fixture: { messages: [stepRow(stepA('done')), stepRow(stepB('done')), ...after] },
      older: [message('u-older', 'user', 'older question', { delivery_id: 'd-older', state: 'sent' }), stepRow(stepTool('live-x', 'bash', 'done', { args: 'echo live-x', duration_ms: 10 }))],
      landed: 'older question',
    },
  }
  const stepOf = (page, id) => page.locator('.agent-step').filter({ hasText: `echo ${id}` })
  const places = {
    'group summary': (page) => page.locator('.agent-tool-group').filter({ has: stepOf(page, 'live-a') }).locator('summary').first(),
    'step A summary': (page) => stepOf(page, 'live-a').locator('summary').first(),
    'step B summary': (page) => stepOf(page, 'live-b').locator('summary').first(),
    "B's code block": (page) => stepOf(page, 'live-b').locator('pre[aria-label="bash arguments"]'),
  }
  // Where focus is: the kind of disclosure, the steps it belongs to (a group: all of its steps), its ring, its top in the view.
  const focusFacts = (page) => page.evaluate(() => {
    const el = document.activeElement
    const box = document.querySelector('.agent-history')
    const args = (root) => [...root.querySelectorAll('.agent-step summary')].map((s) => s.textContent.match(/echo (live-\w)/)?.[1]).filter(Boolean)
    const kind = el?.matches('.agent-tool-group > details > summary') ? 'group' : el?.matches('.agent-step > details > summary') ? 'step'
      : el?.matches('pre') ? el.getAttribute('aria-label') : el?.localName
    const owner = kind === 'group' ? el.closest('.agent-tool-group') : el?.closest('.agent-step')
    return { kind, steps: owner ? args(owner) : [], ring: el?.matches(':focus-visible') ?? false,
      top: Math.round((el.getBoundingClientRect().top - box.getBoundingClientRect().top) * 10) / 10 }
  })
  const openFacts = (page) => page.evaluate(() => ['live-a', 'live-b'].map((id) => {
    const step = [...document.querySelectorAll('.agent-step')].filter((el) => el.querySelector('summary')?.textContent.includes(`echo ${id}`))
    const details = step[0]?.closest('.agent-tool-group').querySelector('details')
    return { id, rows: step.length, group: details?.open ?? false, step: step[0]?.querySelector('details')?.open ?? false }
  }))
  for (const [order, plan] of Object.entries(orders)) for (const [place, target] of Object.entries(places)) {
    await step(`${order}, focus on ${place}: open, focus, ring and place kept`, async (page) => {
      fx.liveSteps = { 'live-a': { args: { text: 'echo live-a', truncated: false } }, 'live-b': { args: { text: manyLines, truncated: false } }, 'live-x': { args: { text: 'echo live-x', truncated: false } } }
      if (plan.live) {
        emit('tool', stepA('running'))
        emit('tool', stepB('running'))
      }
      const group = turnWith(page, 'live-a')
      await group.waitFor()
      await group.locator('summary').first().click()
      for (const id of ['live-a', 'live-b']) {
        await stepOf(page, id).locator('summary').first().click()
        await stepOf(page, id).locator('pre[tabindex="0"]').first().waitFor()
      }
      await stepOf(page, 'live-b').locator('pre[aria-label="bash arguments"]').waitFor()
      // Keyboard focus (the browser's own, ring included): Tab from the group summary to the target, or back to the group
      // summary from step A. WebKit tabs to summaries with Option. Then a resting place away from the bottom, where the view
      // would follow new rows instead.
      const tab = engine === 'webkit' ? 'Alt+Tab' : 'Tab'
      const isTarget = () => target(page).evaluate((el) => el === document.activeElement)
      if (place === 'group summary') {
        await places['step A summary'](page).focus()
        await page.keyboard.press(`Shift+${tab}`)
      } else {
        await places['group summary'](page).focus()
        for (let n = 0; n < 6 && !(await isTarget()); n++) await page.keyboard.press(tab)
      }
      assert.ok(await isTarget(), `${order} / ${place}: Tab reaches the target`)
      await page.locator('.agent-history').evaluate((box) => {
        const el = document.activeElement
        const at = box.scrollTop + el.getBoundingClientRect().top - box.getBoundingClientRect().top
        const bottom = box.scrollHeight - box.clientHeight
        box.scrollTop = Math.max(0, Math.min(at - box.clientHeight / 3, bottom - 120))
      })
      await page.waitForTimeout(150)
      const before = await focusFacts(page)
      assert.ok(before.ring, `${order} / ${place}: keyboard focus shows its ring before the commit`)
      if (plan.live) for (const row of plan.commit) emit('message', row)
      else {
        // The cursor expired: the page reads a fresh snapshot whose window starts earlier.
        fx.messages = [...plan.older, ...fx.messages]
        fx.gone = true
        for (const feed of fx.feeds) feed.destroy()
      }
      await page.getByText(plan.landed, { exact: true }).first().waitFor({ timeout: 8000 })
      if (plan.live) await stepOf(page, 'live-b').locator('summary .sr-only', { hasText: 'bash, done' }).waitFor()
      await page.waitForTimeout(300)
      const now = await focusFacts(page)
      for (const facts of await openFacts(page)) {
        assert.deepEqual(facts, { id: facts.id, rows: 1, group: true, step: true }, `${order} / ${place}: open state of ${facts.id}`)
      }
      if (plan.landed === 'between the steps') {
        assert.equal(await page.locator('.agent-tool-group').filter({ has: stepOf(page, 'live-a') }).filter({ has: stepOf(page, 'live-b') }).count(), 1, 'the turn keeps both steps around its reply')
      }
      // A group is the same disclosure while it holds the first step it held.
      assert.equal(now.kind, before.kind, `${order} / ${place}: focus on the same kind of disclosure`)
      assert.ok(now.kind === 'group' ? now.steps.includes(before.steps[0]) : now.steps.join() === before.steps.join(), `${order} / ${place}: focus on ${now.steps} (was ${before.steps})`)
      assert.ok(now.ring, `${order} / ${place}: the focus ring stays`)
      assert.ok(Math.abs(now.top - before.top) <= 2, `${order} / ${place}: focused top ${before.top} -> ${now.top}`)
    }, plan.fixture)
  }

  // NM-254: where the view rests. It pins to the bottom only for new content or a resized box while at the bottom; any
  // other growth (a toggle, a step detail that loads) keeps it, and the anchor is the focused row only while it is in view.
  const history = (page) => page.locator('.agent-history')
  const toBottom = async (page) => {
    await history(page).evaluate((box) => { box.scrollTop = box.scrollHeight })
    await page.waitForTimeout(150)
  }
  const gap = (page) => history(page).evaluate((box) => box.scrollHeight - box.clientHeight - box.scrollTop)
  const topOf = (locator) => locator.evaluate((el) => el.getBoundingClientRect().top - document.querySelector('.agent-history').getBoundingClientRect().top)
  const liveGroup = async (page) => {
    fx.liveSteps = { 'live-a': { args: { text: 'echo live-a', truncated: false } }, 'live-b': { args: { text: manyLines, truncated: false } } }
    emit('tool', stepA('running'))
    emit('tool', stepB('running'))
    const group = turnWith(page, 'live-a')
    await group.waitFor()
    await group.locator('summary').first().click()
    await stepOf(page, 'live-b').waitFor()
  }
  const views = {
    'at the bottom, opening the last step with a 150 ms read keeps its summary in place': async (page) => {
      await liveGroup(page)
      await toBottom(page)
      const summary = stepOf(page, 'live-b').locator('summary').first()
      const before = await topOf(summary)
      fx.stepDelay = 150
      await summary.click()
      await stepOf(page, 'live-b').getByText('loading…').first().waitFor()
      await stepOf(page, 'live-b').locator('pre').first().waitFor()
      await page.waitForTimeout(300)
      const now = await topOf(summary)
      assert.ok(Math.abs(now - before) <= 2, `opened step summary top ${before} -> ${now}`)
    },
    'focused step B scrolled out of view: a commit above it keeps the rows in view': async (page) => {
      await liveGroup(page)
      await toBottom(page)
      await stepOf(page, 'live-b').locator('summary').first().click()
      await stepOf(page, 'live-b').locator('pre').first().waitFor()
      // Scroll up until B is below the view, then take the first message row in the view as the reference.
      const ref = await history(page).evaluate(async (box) => {
        const b = [...document.querySelectorAll('.agent-step summary')].find((s) => s.textContent.includes('echo live-b'))
        box.scrollTop -= b.getBoundingClientRect().bottom - box.getBoundingClientRect().top + 60
        await new Promise((resolve) => setTimeout(resolve, 150))
        const view = box.getBoundingClientRect()
        const row = [...box.querySelectorAll('ol > li.agent-assistant, ol > li.agent-user')].find((li) => li.getBoundingClientRect().top >= view.top + 8)
        return row.textContent.slice(0, 40)
      })
      const row = page.locator('ol > li').filter({ hasText: ref }).first()
      assert.ok(await stepOf(page, 'live-b').locator('summary').first().evaluate((el) => el === document.activeElement), 'B keeps focus')
      const before = await topOf(row)
      for (const commit of [userRow, stepRow(stepA('done')), stepRow(stepB('done'))]) emit('message', commit)
      await page.getByText('echo both', { exact: true }).first().waitFor()
      await stepOf(page, 'live-b').locator('summary .sr-only', { hasText: 'bash, done' }).waitFor()
      await page.waitForTimeout(300)
      const now = await topOf(row)
      assert.ok(Math.abs(now - before) <= 2, `row ${ref} in view: top ${before} -> ${now}`)
    },
    'at the bottom, a new live row and a new reply are followed': async (page) => {
      await toBottom(page)
      const groups = await page.locator('.agent-tool-group').count()
      emit('tool', stepTool('live-new', 'bash', 'running', { args: 'echo new', started_at: settledAt }))
      await page.waitForFunction((n) => document.querySelectorAll('.agent-tool-group').length === n + 1, groups)
      await page.waitForTimeout(300)
      assert.ok(await gap(page) <= 2, `${await gap(page)} px from the bottom after a new live row`)
      emit('message', message('a-new', 'assistant', `a new reply\n\n${'with **many** lines\n\n'.repeat(12)}`))
      await page.locator('.agent-assistant', { hasText: 'a new reply' }).locator('strong').last().waitFor()
      await page.waitForTimeout(300)
      assert.ok(await gap(page) <= 2, `${await gap(page)} px from the bottom after a new reply`)
    },
    'at the bottom, a growing composer and a smaller window keep the view at the bottom': async (page) => {
      await toBottom(page)
      const height = () => history(page).evaluate((el) => el.clientHeight)
      const box = await height()
      await page.getByLabel('message to the main agent').fill('one\ntwo\nthree\nfour\nfive\nsix')
      await page.waitForTimeout(300)
      assert.ok(await gap(page) <= 2, `${await gap(page)} px from the bottom after the composer grew (box ${box} -> ${await height()})`)
      await page.setViewportSize({ width: viewport.width, height: viewport.height - 150 })
      await page.waitForTimeout(300)
      assert.ok(await height() < box, 'the box is smaller')
      assert.ok(await gap(page) <= 2, `${await gap(page)} px from the bottom after the window shrank`)
    },
  }
  // NM-254 S4 / NM-278: a live block commits while open. Its text stays until the read answers: no `loading…`,
  // the region keeps its node and focus, and the view neither moves nor goes stale for the next block.
  // A stopped turn's rows take the live ids too (an interrupted one as well); its commit can come after the queue is idle,
  // here 2.6 s later: the block stays, one row, open and focused.
  const endings = [['region', 0], ['region', 200], ['summary', 0], ['summary', 200], ['summary', 0, 'stop'], ['region', 200, 'stop']]
  for (const [focusOn, above, stop] of endings) {
    views[`live reasoning commits${stop ? ' 2.6 s after a stop' : ''} while open, focus on its ${focusOn}, ${above ? `${above} px above` : 'at'} the bottom`] = async (page) => {
      const id = 'r-swap'
      const whole = `Let me look at the files. ${'more '.repeat(600)}end.`
      // The turn's message is on the page first, so the commit changes only the block (not the turn it belongs to).
      emit('message', message('u-swap', 'user', 'look at the files', { delivery_id: 'd-swap', state: 'sent' }))
      await page.getByText('look at the files', { exact: true }).first().waitFor()
      emit('reasoning', { id, text: whole, replace: true, provider_summary: false })
      const group = page.locator('.agent-tool-group').last()
      await group.locator('summary').filter({ hasText: /^reasoning$/ }).waitFor()
      await group.locator('summary').first().click()
      const block = group.locator('.agent-step').first()
      await block.locator('summary').first().click()
      const region = block.getByRole('region', { name: 'reasoning' })
      await region.getByText(/end\.$/).first().waitFor()
      await region.evaluate((el) => { el.dataset.check = 'kept' })
      const target = focusOn === 'region' ? region : block.locator('summary').first()
      await target.focus()
      await toBottom(page)
      if (above) await history(page).evaluate((box, dy) => { box.scrollTop -= dy }, above)
      await page.waitForTimeout(150)
      const focusTop = () => page.evaluate(() => document.activeElement.getBoundingClientRect().top - document.querySelector('.agent-history').getBoundingClientRect().top)
      const where = `${focusOn}, ${above} px above the bottom${stop ? ', stopped' : ''}`
      const blocks = () => group.locator('.agent-step').count()
      if (stop) {
        fx.active = null
        emitQueue({ event_id: 'e-run', channel: 'web', reason: 'user_stop', requested_by: 'web' })
        await page.waitForTimeout(300)
      }
      const before = await focusTop()
      if (stop) {
        await page.waitForTimeout(2300)
        assert.equal(await blocks(), 1, `${where}: the live block stays until its commit`)
        assert.ok(await target.evaluate((el) => el === document.activeElement), `${where}: focus stays before the commit`)
      }
      // Any `loading…` from the commit to the read's answer counts.
      await page.evaluate(() => {
        window.sawLoading = false
        new MutationObserver(() => { window.sawLoading ||= document.querySelector('.agent-history').textContent.includes('loading…') })
          .observe(document.querySelector('.agent-history'), { childList: true, subtree: true, characterData: true })
      })
      stepDetails[id] = { text: whole, provider_summary: false }
      fx.stepDelay = 400
      emit('message', reasoningRow(id, previewOf(whole), false, true))
      for (let end = Date.now() + 3000; Date.now() < end && !fx.stepReads.includes(id);) await page.waitForTimeout(50)
      assert.deepEqual(fx.stepReads, [id], `${where}: the committed text is read`)
      await page.waitForTimeout(700)
      assert.equal(await page.evaluate(() => window.sawLoading), false, `${where}: no loading… while the read runs`)
      assert.equal(await region.evaluate((el) => el.dataset.check), 'kept', `${where}: the region keeps its node`)
      assert.ok(await target.evaluate((el) => el === document.activeElement), `${where}: focus stays on the ${focusOn}`)
      const dy = (await focusTop()) - before
      assert.ok(Math.abs(dy) < 1, `${where}: the focused ${focusOn} moved ${dy} px`)
      assert.equal(await blocks(), 1, `${where}: one block`)
      if (stop) return delete stepDetails[id]
      // One more streamed block: followed only from the bottom.
      emit('reasoning', { id: 'r-next', text: 'Next I check the logs. ', replace: true, provider_summary: false })
      await group.locator('.agent-step').nth(1).waitFor()
      await page.waitForTimeout(300)
      if (above) {
        const moved = (await focusTop()) - before
        assert.ok(Math.abs(moved) < 1, `${where}: no pin to the bottom (${moved} px)`)
        assert.ok(await gap(page) > 100, `${where}: the view stays above the bottom (${await gap(page)} px)`)
      } else assert.ok(await gap(page) <= 2, `${where}: the view follows (${await gap(page)} px from the bottom)`)
      delete stepDetails[id]
    }
  }
  for (const [name, run] of Object.entries(views)) await step(name, run)

  await step('steps survive an SSE disconnect (Last-Event-ID) and a reload', async (page) => {
    const group = page.locator('.agent-tool-group').last()
    const before = await page.locator('.agent-tool-group').count()
    emit('tool', { call_id: 'live-1', name: 'tickets.list', status: 'running' })
    await page.waitForFunction((n) => document.querySelectorAll('.agent-tool-group').length === n + 1, before)
    assert.match(await group.innerText(), /^running tickets\.list$/)
    // A frame the page does not show still moves the resume cursor.
    emit('audit', { kind: 'turn' })
    const last = fx.cursor
    await new Promise((resolve) => setTimeout(resolve, 200))
    for (const feed of fx.feeds) feed.destroy()
    emit('tool', { call_id: 'live-2', name: 'activity.list', status: 'running' })
    await page.waitForFunction(() => ([...document.querySelectorAll('.agent-tool-group')].at(-1)?.textContent ?? '').startsWith('running tickets.list, activity.list'), null, { timeout: 8000 })
    assert.equal(fx.opens.at(-1), last, 'the reconnect resumes with the last frame id, shown or not')
    // Commit both calls, then reload: the snapshot carries them.
    for (const call of ['live-1', 'live-2']) fx.messages = [...fx.messages, message(`m-${call}`, 'tool', '', { tool: { call_id: call, name: 'tickets.list', status: 'done' } })]
    await page.reload()
    await page.getByText('final answer').first().waitFor()
    // Closed, a finished turn reads its work summary.
    assert.equal(await workOf(group), '2 tools')
    assert.equal(await group.locator('details').first().getAttribute('open'), null, 'the turn stays closed')
  })

  await step('committed assistant message clears a partial from a different key', async (page) => {
    emit('delta', { message_key: 'wake-delta', text: 'unfinished wake response' })
    await page.getByText('unfinished wake response', { exact: true }).first().waitFor()
    emit('message', message('settled-turn', 'assistant', 'settled reply'))
    await page.getByText('settled reply', { exact: true }).first().waitFor()
    assert.equal(await page.getByText('unfinished wake response', { exact: true }).count(), 0)
  })

  await step('503 engine_unavailable: retry with the same delivery id, 1 s then 2 s', async (page) => {
    fx.sendPlan = [0, 1].map(() => ({ status: 503, body: { code: 'engine_unavailable', retryable: true, detail: 'engine unavailable' } }))
    const field = page.getByLabel('message to the main agent')
    await field.fill('restart the backup')
    await page.getByRole('button', { name: 'send message' }).click()
    await focusIs(page, /^textarea/, 'send keeps focus in the composer')
    await page.getByText('sending, retrying (attempt 2)').first().waitFor()
    assert.equal(await field.inputValue(), 'restart the backup', 'the draft stays while retrying')
    await page.getByText('queued, position 3').first().waitFor({ timeout: 8000 })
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
    await page.getByText('stopped retrying').first().waitFor()
    await field.fill('a new draft')
    await new Promise((resolve) => setTimeout(resolve, 4500))
    assert.equal(fx.sends.length, 2, 'no attempt after stop retrying')
    assert.equal(await field.inputValue(), 'a new draft', 'the new draft is kept')
    assert.equal(await field.isEditable(), true)
  })

  await step('503 not retryable gives the draft back so it can be sent again', async (page) => {
    fx.sendPlan = [{ status: 503, body: { code: 'engine_unavailable', retryable: false, detail: 'protocol_mismatch' } },
      { status: 202, body: { event_id: 'e-x', state: 'accepted', position: null } }]
    const field = page.getByLabel('message to the main agent')
    await field.fill('first try')
    await field.press('Enter').catch(() => {})
    if (phone) await page.getByRole('button', { name: 'send message' }).click()
    await page.getByText('sending is off: the engine is unavailable. your draft is kept.').first().waitFor()
    assert.equal(await page.getByText('protocol_mismatch').count(), 0, 'fixed copy: the server detail is not echoed')
    assert.equal(await field.inputValue(), 'first try')
    await page.getByRole('button', { name: 'send message' }).click()
    await page.getByText('sent.', { exact: true }).first().waitFor()
    assert.equal(await field.inputValue(), '')
    assert.notEqual(fx.sends[0].delivery_id, fx.sends[1].delivery_id, 'a confirmed failure gets a new delivery id on resend')
  })

  const readyHeight = phone ? await (async () => {
    reset()
    const { context, page } = await open(browser, viewport, 'light', origin)
    try { return await transcriptHeight(page) } finally { await context.close() }
  })() : 0
  for (const [cause, kind, expected] of [['stream_interrupted', 'transport', 'reconnecting (connection lost)'],
    ['protocol_mismatch', 'configuration', 'engine unavailable (protocol mismatch)']]) {
    await step(`D7 ${kind} block (${cause})`, async (page) => {
      const field = page.getByLabel('message to the main agent')
      await field.fill('keep this draft')
      emit('runner_status', { state: 'blocked', cause })
      const header = page.locator('.agent-thread-state')
      await page.waitForFunction((text) => document.querySelector('.agent-thread-state')?.textContent === text, expected)
      assert.equal(await page.getByText(cause).count(), 0, 'no raw cause token shown')
      assert.equal(await header.getAttribute('aria-live'), 'polite')
      const off = kind !== 'transport'
      // Blocked: read-only and aria-disabled, the draft kept and selectable; the send button off.
      assert.equal(await field.isEditable(), !off, 'composer editable only for a transport block')
      assert.equal(await field.getAttribute('aria-disabled'), off ? 'true' : null)
      assert.equal(await field.inputValue(), 'keep this draft')
      if (off) {
        assert.equal(await page.getByRole('button', { name: 'send message' }).isDisabled(), true)
        assert.ok(await field.evaluate((el) => { el.focus(); el.select(); return el.selectionEnd - el.selectionStart }) > 0, 'the draft can be selected')
      }
      const consequence = kind === 'transport' ? 'showing committed messages only.'
        : kind === 'configuration' ? 'sending is off until the engine configuration is fixed.' : 'sending is off until the reset.'
      const hint = page.getByText(consequence).filter({ visible: true }).first()
      await hint.waitFor()
      // The composer consequence has the block's tone: danger only for configuration, on the desktop and the phone alike.
      const tone = await hint.evaluate((el) => el.closest('.text-danger, .text-orange')?.classList.contains('text-danger') ? 'danger' : 'warn')
      assert.equal(tone, kind === 'configuration' ? 'danger' : 'warn', 'composer consequence tone')
      // The block reason is stated once, in the composer's badge, beside the consequence.
      // The visually hidden live status (for screen readers) does not count as a visible statement.
      const statements = await page.getByText(expected).filter({ visible: true }).evaluateAll((els) => els.filter((el) => !el.closest('.sr-only')).length)
      assert.equal(statements, 1, `${statements} statements of the block reason`)
      if (phone) {
        const height = await transcriptHeight(page)
        // The block reason and its consequence share the composer's hint row, which can wrap to two lines on the phone.
        assert.ok(height >= readyHeight - 80, `phone transcript ${height} px blocked vs ${readyHeight} px ready`)
        console.log(`    phone transcript ${height} px blocked, ${readyHeight} px ready`)
      }
        assert.equal(await page.getByRole('button', { name: 'cancel queued web message 1' }).isEnabled(), true, 'queued items stay cancellable')
    })
  }

  // M-A: one deliberate key press is one write. A second Enter (30, 120, 250 ms later) or a held Enter lands on the next
  // row itself, where Enter does nothing.
  const keyCases = [...[30, 120, 250].map((gap) => [`double Enter ${gap} ms`, async (page) => {
    await page.keyboard.press('Enter')
    await page.waitForTimeout(gap)
    await page.keyboard.press('Enter')
  }]), ['held Enter', async (page) => {
    for (let i = 0; i < 12; i++) { await page.keyboard.down('Enter'); await page.waitForTimeout(35) }
    await page.keyboard.up('Enter')
  }]]
  for (const [name, keys] of keyCases) {
    await step(`${name} on "cancel": one write`, async (page) => {
        await page.getByRole('button', { name: 'cancel queued web message 1' }).focus()
      await keys(page)
      await focusIs(page, /^li queued.* imessage message/, 'focus on the next row itself')
      await page.waitForTimeout(600)
      assert.deepEqual(fx.writes, ['POST /agent/api/main/queue/e-web/cancel'], `${name}: one cancel`)
      assert.equal(await ringShown(page), true, 'a keyboard landing shows the focus ring')
    })
  }

  await step('stopping: one "stopping…" label, accessible name matches it', async (page) => {
    fx.stopDelay = 3000
    await page.getByRole('button', { name: 'stop running turn' }).click()
    const stopping = page.getByRole('button', { name: 'stopping running turn' })
    await stopping.waitFor()
    assert.equal(await stopping.innerText(), 'stopping…')
    assert.equal(await page.locator('[data-event="e-run"]').getByText('stopping', { exact: false }).count(), 1, 'one "stopping…" per row')
  })

  await step('failed stop on one turn does not carry failed state to the next turn', async (page) => {
    const stop = page.getByRole('button', { name: 'stop running turn' })
    fx.active = null
    await stop.focus()
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => document.querySelector('button[aria-label="stop running turn"]')?.hasAttribute('data-failed'))
    assert.equal(await stop.evaluate((el) => el === document.activeElement), true, 'failed stop keeps focus')
    fx.active = item('e-next', 'web', 'running', null, 'next turn')
    emitQueue()
    await page.waitForFunction(() => document.querySelector('button[aria-label="stop running turn"]')?.getAttribute('data-failed') === null)
    assert.equal(await stop.getAttribute('data-failed'), null, 'new turn stop button does not inherit prior failure')
    assert.equal(await stop.evaluate((el) => el === document.activeElement), true, 'direct turn swap keeps focus on stop')
    fx.active = null
    emitQueue()
    await stop.waitFor({ state: 'detached' })
    await focusIs(page, /^textarea/, 'unmounting focused stop moves focus to composer')
  })

  if (phone) await step('empty thread: an idle queue shows nothing; a started turn shows its row above a composer that stays put', async (page) => {
    fx.messages = []
    fx.active = null
    fx.queue = []
    await page.reload()
    await page.getByText('no messages yet').first().waitFor()
    assert.equal(await page.locator('aside[aria-label="queue"] button[aria-expanded]').count(), 0, 'no show/hide toggle with nothing to show')
    assert.equal((await page.locator('aside[aria-label="queue"]').innerText()).trim(), '', 'an idle queue shows no text')
    const composerTop = () => page.locator('form').evaluate((el) => el.getBoundingClientRect().top)
    const idleTop = await composerTop()
    fx.active = item('e-run-phone', 'web', 'running', null, 'start a turn')
    emitQueue()
    await page.getByRole('button', { name: 'stop running turn' }).waitFor()
    await page.locator('[data-event="e-run-phone"]').waitFor()
    assert.equal(await composerTop(), idleTop, 'composer top: idle vs running at 390')
  })
  else await step('newest-200 line describes the search field under the composer', async (page) => {
    const info = await page.evaluate(() => {
      const form = document.querySelector('form')
      const search = document.querySelector('input[type="search"]')
      const descId = search?.getAttribute('aria-describedby')
      const desc = descId ? document.getElementById(descId) : null
      return {
        belowComposer: !!(form && search && search.getBoundingClientRect().top >= form.getBoundingClientRect().bottom - 1),
        descText: desc?.textContent ?? '',
      }
    })
    assert.equal(info.belowComposer, true, 'search field sits directly under the composer box')
    assert.match(info.descText, /^showing the newest 200 messages\./, 'newest-200 line is the search description')
  })

  await step('jump-to-bottom button has an opaque background and never overlaps transcript text at 390', async (page) => {
    await history(page).evaluate((el) => { el.scrollTop = 0 })
    const jump = page.getByRole('button', { name: 'Jump to bottom' })
    await jump.waitFor()
    const bg = await jump.evaluate((el) => getComputedStyle(el).backgroundColor)
    assert.notEqual(bg, 'rgba(0, 0, 0, 0)', 'jump button background must not be transparent')
    assert.notEqual(bg, 'transparent', 'jump button background must not be transparent')
    assert.ok(!/^rgba\([^)]*,\s*0\s*\)$/.test(bg), `jump button background is opaque (${bg})`)
    if (phone) {
      const waitForStableJumpGeometry = async () => {
        await jump.waitFor({ state: 'visible' })
        await page.evaluate(async () => {
          const deadline = performance.now() + 3000
          const snap = () => {
            const hist = document.querySelector('.agent-history')
            const btn = document.querySelector('button[aria-label="Jump to bottom"]')
            if (!hist || !btn) return null
            const h = hist.getBoundingClientRect()
            const j = btn.getBoundingClientRect()
            if (j.width <= 0 || j.height <= 0 || h.width <= 0 || h.height <= 0) return null
            return [
              Math.round(hist.scrollTop),
              hist.clientHeight,
              hist.scrollHeight,
              Math.round(h.top),
              Math.round(h.bottom),
              Math.round(j.top),
              Math.round(j.bottom),
              Math.round(j.width),
              Math.round(j.height),
            ].join(':')
          }
          let prev = null
          let stable = 0
          while (performance.now() < deadline) {
            await new Promise((resolve) => requestAnimationFrame(resolve))
            const cur = snap()
            if (cur && cur === prev) {
              stable += 1
              if (stable >= 2) return
            } else {
              prev = cur
              stable = 0
            }
          }
          throw new Error(`jump geometry did not stabilize within 3000ms (last=${prev})`)
        })
      }
      await waitForStableJumpGeometry()
      const box = await jump.boundingBox()
      assert.ok(box && box.width >= 44 && box.height >= 44, `jump button is a 44x44 touch target (${box?.width}x${box?.height})`)
      const measureOverlap = () => page.evaluate(() => {
        const hist = document.querySelector('.agent-history')
        const btn = document.querySelector('button[aria-label="Jump to bottom"]')
        const h = hist.getBoundingClientRect()
        const j = btn.getBoundingClientRect()
        const overlaps = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top
        const intersecting = []
        for (const li of hist.querySelectorAll('ol > li')) {
          const r = li.getBoundingClientRect()
          const clipped = { left: Math.max(r.left, h.left), right: Math.min(r.right, h.right), top: Math.max(r.top, h.top), bottom: Math.min(r.bottom, h.bottom) }
          if (clipped.bottom > clipped.top && clipped.right > clipped.left && overlaps(j, clipped)) {
            intersecting.push({ text: li.textContent.trim().slice(0, 40), top: Math.round(clipped.top), bottom: Math.round(clipped.bottom) })
          }
        }
        return { historyBottom: Math.round(h.bottom), jumpTop: Math.round(j.top), jumpBottom: Math.round(j.bottom), intersecting }
      })
      // At scrollTop = 0 and scrolled near the bottom where the last visible text is in view, the jump control cannot intersect transcript content.
      const atTop = await measureOverlap()
      assert.deepEqual(atTop.intersecting, [], `jump button (${atTop.jumpTop}..${atTop.jumpBottom}) overlaps transcript content at top (historyBottom=${atTop.historyBottom}): ${JSON.stringify(atTop.intersecting)}`)
      assert.ok(atTop.jumpTop >= atTop.historyBottom - 1, `jump button top (${atTop.jumpTop}) must not intrude above transcript viewport bottom (${atTop.historyBottom})`)
      await history(page).evaluate((el) => { el.scrollTop = Math.max(0, el.scrollHeight - el.clientHeight - 60) })
      await waitForStableJumpGeometry()
      assert.ok(await history(page).evaluate((el) => el.scrollTop > 0 && el.scrollHeight - el.clientHeight - el.scrollTop > 0), 'near-bottom scroll position stays above bottom')
      const nearBottom = await measureOverlap()
      assert.deepEqual(nearBottom.intersecting, [], `jump button (${nearBottom.jumpTop}..${nearBottom.jumpBottom}) overlaps last visible transcript text (historyBottom=${nearBottom.historyBottom}): ${JSON.stringify(nearBottom.intersecting)}`)
      assert.ok(nearBottom.jumpTop >= nearBottom.historyBottom - 1, `jump button top (${nearBottom.jumpTop}) must not intrude above transcript viewport bottom (${nearBottom.historyBottom})`)
      await jump.focus()
      await page.keyboard.press('Enter')
      await jump.waitFor({ state: 'detached' })
      assert.ok(await gap(page) <= 2, `jump-to-bottom scrolled to bottom (${await gap(page)} px)`)
      await focusIs(page, /^div message history/, 'jump-to-bottom returns focus to message history')
    }
  })

  if (!phone) await step('a starting turn does not move the composer; copy shows on hover and keyboard focus', async (page) => {
    // The queue column stays from 1100 px: the composer keeps its place when a message queues and its turn runs.
    const composerLeft = () => page.locator('form').evaluate((el) => el.getBoundingClientRect().left)
    const idle = await composerLeft()
    await page.getByLabel('message to the main agent').fill('start a turn')
    await page.getByRole('button', { name: 'send message' }).click()
    await page.locator('aside li[data-event]').first().waitFor()
    assert.equal(await composerLeft(), idle, 'composer left: idle vs queued')
    fx.queue = []
    fx.active = item('e-1', 'web', 'running', null, 'start a turn')
    emitQueue()
    await page.getByRole('button', { name: 'stop running turn' }).waitFor()
    assert.equal(await composerLeft(), idle, 'composer left: idle vs running')
    // The copy icon of a reply: hidden at rest, shown on row hover and on keyboard focus (with its ring).
    const reply = page.locator('.agent-assistant').filter({ hasText: 'final answer' })
    const opacity = () => reply.locator('.agent-copy').evaluate((el) => getComputedStyle(el).opacity)
    await page.mouse.move(0, 0)
    assert.equal(await opacity(), '0', 'copy hidden at rest')
    await reply.hover()
    assert.equal(await opacity(), '1', 'copy shows on hover')
    await page.mouse.move(0, 0)
    await page.getByLabel('message to the main agent').focus()
    // The last turn has no steps: its facts line is text, not a stop, so Shift+Tab reaches the reply's copy.
    await page.keyboard.press(engine === 'webkit' ? 'Alt+Shift+Tab' : 'Shift+Tab')
    await focusIs(page, /^button Copy message/, 'Shift+Tab from the composer lands on the last reply\'s copy')
    assert.equal(await opacity(), '1', 'copy shows on keyboard focus')
    assert.equal(await ringShown(page), true, 'the focused copy shows its ring')
  }, { active: null, queue: [] })

  await step('search the main thread; Escape clears it, then moves focus to the composer', async (page) => {
    const search = page.getByRole('searchbox', { name: 'search the main thread' })
    await search.fill('deploy')
    await page.locator('mark', { hasText: 'deploy' }).waitFor()
    await page.getByText('1 message', { exact: true }).first().waitFor({ state: 'attached' })
    const clear = page.getByRole('button', { name: 'clear search' })
    const clearBox = await clear.boundingBox()
    assert.ok(clearBox.width >= (phone ? 44 : 40) && clearBox.height >= (phone ? 44 : 40), `clear target ${clearBox.width}x${clearBox.height}`)
    await search.press('Escape')
    assert.equal(await search.inputValue(), '')
    assert.equal(await search.evaluate((el) => el === document.activeElement), true, 'Escape with query keeps focus in search')
    await page.getByText('final answer').first().waitFor()
    await search.press('Escape')
    await focusIs(page, /^textarea/, 'Escape on empty search moves focus to composer')
  })

  await step('legacy history: read-only list and detail, focus returns', async (page) => {
    await page.getByRole('button', { name: 'agent settings' }).focus()
    await page.keyboard.press('Enter')
    await page.getByRole('menuitem', { name: 'legacy history' }).focus()
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => document.activeElement?.id === 'legacy-history-title')
    assert.equal(await page.evaluate(() => getComputedStyle(document.activeElement).outlineOffset), '3px', 'the heading ring keeps off its glyphs')
    await page.locator('[data-conversation="old-2"]').getByText('archived', { exact: true }).first().waitFor()
    assert.equal(await page.locator('[data-conversation="old-1"]').getByText('archived', { exact: true }).count(), 0, 'archived marker only on archived rows')
    assert.deepEqual(await fonts(page), [], 'legacy list fonts')
    await page.getByRole('link', { name: /backup follow-up/ }).click()
    await page.waitForFunction(() => document.activeElement?.id === 'legacy-detail-title')
    await page.getByText('answer 1:').first().waitFor()
    assert.equal(await page.getByText('read-only', { exact: true }).filter({ visible: true }).count(), 1, 'one bar, "read-only" once')
    assert.equal(await page.locator('textarea').count(), 0, 'legacy detail has no composer')
    // A row from before NM-254 shows its stored name and status, no args, and does not open.
    await page.locator('.agent-tool-group summary').first().click()
    const legacy = page.locator('.agent-step').first()
    assert.equal(await legacy.locator('.sr-only').textContent(), 'tickets.list, done')
    assert.equal(await legacy.locator('.agent-step-summary').textContent(), 'tickets.list')
    assert.equal(await legacy.locator('details').count(), 0)
    assert.equal(await page.getByRole('button', { name: /^(new|send)/ }).count(), 0)
    assert.deepEqual(await overflow(page), [], 'legacy detail overflow')
    assert.equal(new URL(page.url()).searchParams.get('history'), 'old-2')
    await page.goBack()
    await page.waitForFunction(() => document.activeElement?.getAttribute('data-conversation') === 'old-2')
    await page.getByRole('button', { name: 'back to main agent' }).click()
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'agent settings')
    assert.deepEqual(fx.writes, [])
  })

  for (const colorScheme of ['light', 'dark']) {
    await step(`tools panel (/agent?tools, ${colorScheme}): opens via UI, validates panel, focus returns on close`, async (page) => {
      assert.equal(await page.evaluate((scheme) => matchMedia(`(prefers-color-scheme: ${scheme})`).matches, colorScheme), true, `color scheme is ${colorScheme}`)
      await page.getByRole('button', { name: 'agent settings' }).focus()
      await page.keyboard.press('Enter')
      await page.getByRole('menuitem', { name: 'tools' }).focus()
      await page.keyboard.press('Enter')
      await page.waitForFunction(() => document.activeElement?.id === 'agent-tools-title')
      assert.equal(new URL(page.url()).searchParams.has('tools'), true, 'URL reflects /agent?tools')
      assert.equal(await page.evaluate(() => getComputedStyle(document.activeElement).outlineOffset), '3px', 'tools heading ring keeps off its glyphs')
      await page.getByRole('heading', { name: 'tools', exact: true, level: 2 }).waitFor()
      await page.getByRole('region', { name: 'mcp servers', exact: true }).waitFor()
      // A row shows its name, then its facts right under it: nothing on the row is behind a toggle.
      const facts = async (server, text) => {
        const row = page.locator(`li[data-server="${server}"]`)
        assert.equal(await row.locator('details, [aria-expanded]').count(), 0, `${server}: the row has no disclosure`)
        assert.ok(await row.getByText(text).filter({ visible: true }).count() > 0, `${server}: "${text}" is visible on the row`)
      }
      await facts('nm', 'managed · read-only · enabled · stdio · 12 tools')
      assert.equal(await page.locator('li[data-server="nm"] button').count(), 0, 'nm is read-only with no action buttons')
      await facts('docs', 'http · 4 tools')
      await facts('docs', 'headers: Authorization')
      await facts('linear', 'oauth · tool count after test')
      assert.deepEqual(await overflow(page), [], `tools panel (${colorScheme}) overflow`)
      assert.deepEqual(await fonts(page), [], `tools panel (${colorScheme}) fonts`)
      const back = page.getByRole('button', { name: 'back to main agent' })
      await back.focus()
      await page.keyboard.press('Enter')
      await page.waitForFunction(() => !new URL(location.href).searchParams.has('tools'))
      await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'agent settings')
      assert.deepEqual(fx.writes, [])
    }, undefined, colorScheme)
  }
}

// Once per engine: the load-error composer line, and the 700/701 px split under a block.
async function edges(browser, origin) {
  const engine = browser.browserType().name()
  for (const width of [1440, 390]) {
    reset({ broken: true })
    const { context, page } = await openBare(browser, { width, height: width < 700 ? 844 : 900 }, origin)
    try {
      // The body states the load error once; the thread has no other status line.
      await page.locator('[role=alert]', { hasText: 'cannot load the main thread. retrying…' }).waitFor()
      assert.equal(await page.locator('.agent-thread-state').textContent(), '')
      await page.getByText('sending is off until the thread loads.').first().waitFor()
      assert.equal(await page.getByText('loading main thread').count(), 0)
    } finally { await context.close() }
    console.log(`  pass ${engine} ${width} load error: the composer says sending is off`)
  }
  for (const width of [699, 700, 701]) {
    reset()
    const { context, page } = await open(browser, { width, height: 900 }, 'light', origin)
    try {
      emit('runner_status', { state: 'blocked', cause: 'policy_mismatch' })
      await page.waitForFunction(() => document.querySelector('.agent-thread-state')?.textContent === 'engine unavailable (policy mismatch)')
      const hint = await page.getByText('sending is off until the engine configuration is fixed').filter({ visible: true }).count()
      assert.equal(hint, 1, `${engine} ${width}: consequence shown once in composer hint (${hint})`)
      assert.equal(await page.getByText('policy_mismatch').count(), 0, `${engine} ${width}: no raw cause token`)
    } finally { await context.close() }
    console.log(`  pass ${engine} ${width} block: reason in badge, consequence in composer`)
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
        emit('runner_status', { state: 'blocked', cause: 'policy_mismatch' })
        await page.waitForFunction(() => document.querySelector('.agent-thread-state')?.textContent.startsWith('engine unavailable'))
      },
      'send-refused': async (page) => {
        fx.sendPlan = [{ status: 503, body: { code: 'engine_unavailable', retryable: false, detail: 'engine unavailable' } }]
        await page.getByLabel('message to the main agent').fill('restart the backup')
        await page.getByRole('button', { name: 'send message' }).click()
        await page.locator('[role=alert]').first().waitFor()
      },
      'stale-cancel': async (page) => {
            fx.queue = fx.queue.filter((row) => row.event_id !== 'e-web')
        await page.getByRole('button', { name: 'cancel queued web message 1' }).click()
        await page.getByRole('region', { name: 'queue' }).getByText('that message is no longer queued.').first().waitFor()
      },
      'steps-closed': async (page) => {
        await stepGroup(page).evaluate((el) => el.scrollIntoView({ block: 'center' }))
      },
      steps: async (page) => {
        const group = stepGroup(page)
        await group.locator('summary').first().click()
        for (const n of [0, 1, 3]) await group.locator('.agent-step').nth(n).locator('summary').first().click()
        await group.locator('.agent-step').nth(3).locator('pre[tabindex="0"]').first().waitFor()
        await group.evaluate((el) => el.scrollIntoView({ block: 'start' }))
      },
      reasoning: async (page) => {
        const group = reasoningGroup(page)
        await group.locator('summary').first().click()
        for (const n of [0, 2]) await group.locator('.agent-step').nth(n).locator('summary').first().click()
        await group.getByRole('region', { name: 'reasoning' }).first().waitFor()
        await group.evaluate((el) => el.scrollIntoView({ block: 'start' }))
      },
      empty: async () => {},
      'load-error': async () => {},
    }
    const before = { empty: { messages: [], active: null, queue: [] }, 'load-error': { broken: true } }
    try {
      for (const width of [1440, 390]) for (const [name, run] of Object.entries(states)) {
        reset(before[name])
        const viewport = { width, height: width < 700 ? 844 : 900 }
        const { context, page } = name in before ? await openBare(browser, viewport, origin) : await open(browser, viewport, 'light', origin)
        try {
          if (name === 'empty') await page.getByText('no messages yet').first().waitFor()
          if (name === 'load-error') await page.locator('[role=alert]', { hasText: 'cannot load the main thread' }).waitFor()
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
          await openSteps(page)
          assert.deepEqual(await overflow(page), [], `${engine.name()} ${width} ${colorScheme}: open steps overflow`)
          assert.deepEqual(await fonts(page), [], `${engine.name()} ${width} ${colorScheme}: open steps fonts`)
          await page.getByRole('button', { name: 'agent settings' }).click()
          await page.getByRole('menuitem', { name: 'legacy history' }).click()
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
