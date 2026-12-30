// After bun run build: node check/agent-pending-status.mjs
// One table through both pending sign-in surfaces (accounts login and MCP tools sign-in), which share
// `usePendingStatus`: a status read that fails stops polling and shows one outage line with a read-only retry, the
// callback and cancel controls stay, and a read that answers is the attempt's real outcome.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 },
  plugins: [{ name: 'stream', configurePreviewServer(server) {
    server.middlewares.use((req, res, next) => {
      if (req.url !== '/agent/api/main/events') return next()
      res.writeHead(200, { 'Content-Type': 'text/event-stream' }).write(': ready\n\n')
    })
  } }] })
const base = `http://127.0.0.1:${server.httpServer.address().port}`

// Each surface: how to start an attempt, its status reply for a state, and its fixed text.
const surfaces = {
  login: {
    statusPath: '/agent/api/accounts/login/codex', startPath: '/agent/api/accounts/login/codex',
    reply: (state) => ({ state }),
    started: { state: 'pending', authorization_url: 'https://login.example.invalid/start' },
    async open(page) {
      await page.goto(`${base}/agent`)
      await page.getByRole('button', { name: 'agent settings', exact: true }).click()
      await page.getByRole('menuitem', { name: 'accounts and limits…' }).click()
      return page.getByRole('dialog', { name: 'accounts and limits' })
    },
    signIn: (scope) => scope.getByRole('button', { name: 'sign in to codex', exact: true }),
    paste: 'sign-in callback URL',
    outage: 'cannot check the codex sign-in: the agent engine is unavailable.',
    succeeded: 'signed in to codex.',
    failed: 'sign-in failed. start again or use the host command.',
    ended: 'this sign-in expired or is no longer pending. start sign-in again.',
    // The login server reports an attempt its engine no longer knows as idle.
    gone: 'idle',
  },
  tools: {
    statusPath: '/agent/api/mcp-servers/sign-in', startPath: '/agent/api/mcp-servers/linear/sign-in',
    reply: (state) => ({ name: 'linear', state, submitted: false }),
    started: { name: 'linear', state: 'pending', provider: 'login.example.invalid', expires_in: 300, authorization_url: 'https://login.example.invalid/start' },
    async open(page) {
      await page.goto(`${base}/agent?tools`)
      const row = page.locator('li[data-server="linear"]')
      await row.waitFor()
      return row
    },
    signIn: (scope) => scope.getByRole('button', { name: /^sign in to server .linear.$/ }),
    paste: 'sign-in address',
    outage: 'cannot check this sign-in: the agent engine is unavailable.',
    succeeded: 'signed in. the main agent uses it after bin/nm up agent.',
    failed: 'sign-in failed. check the server’s sign-in settings, then sign in again.',
    ended: 'this sign-in expired or ended. sign in again.',
    // A lost engine connection ends the attempt; the read after the outage says so.
    gone: 'ended',
  },
}

const down = Symbol('503')
// Each row: the status replies in order (the last repeats), then what the operator does and sees.
const table = [
  { name: 'success', plan: ['pending', 'succeeded'], async run(t) { await t.see('succeeded'); await t.noOutage() } },
  { name: '503 then retry success', plan: [down], async run(t) {
    await t.seeOutage()
    t.plan = ['succeeded']
    await t.retry()
    await t.see('succeeded')
    await t.noOutage()
  } },
  { name: 'repeated 503', plan: [down], async run(t) {
    await t.seeOutage()
    const reads = t.reads
    await t.retry()
    await t.page.waitForTimeout(2_500)
    assert.equal(t.reads, reads + 1, 'a retry reads once, then polling stops again')
    await t.seeOutage()
  } },
  { name: 'socket-level unavailable', plan: [down, 'gone'], async run(t) {
    await t.seeOutage()
    await t.retry()
    await t.see('ended')
    await t.noOutage()
    assert.equal(t.starts, 1, 'the ended attempt is not started again')
  } },
  { name: 'terminal failure', plan: ['failed'], async run(t) { await t.see('failed'); await t.noOutage() } },
  { name: 'cancel during an outage', plan: [down], async run(t) {
    await t.seeOutage()
    await t.scope.getByRole('button', { name: 'cancel sign-in', exact: true }).click()
    await t.scope.getByText('sign-in cancelled.', { exact: true }).waitFor()
    assert.equal(t.cancels, 1)
  } },
]

let failures = 0
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const [surface, s] of Object.entries(surfaces)) for (const row of table) {
        try { await verify(browser, s, row); console.log(`PASS ${engine.name()} ${surface}: ${row.name}`) }
        catch (error) { failures++; console.log(`FAIL ${engine.name()} ${surface}: ${row.name}\n${error.stack}`) }
      }
    } finally { await browser.close() }
  }
} finally { await server.close() }
if (failures) { console.log(`${failures} failed`); process.exit(1) }

async function verify(browser, s, row) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
  context.setDefaultTimeout(5_000)
  const t = { plan: [...row.plan], reads: 0, starts: 0, cancels: 0, started: false }
  await context.route('https://login.example.invalid/**', (route) => route.fulfill({ body: 'mock provider' }))
  await context.route(/\/api\/(?!main\/events)/, (route) => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const method = req.method()
    const reply = (json, code = 200) => route.fulfill({ json, status: code })
    if (method === 'POST' && path === s.startPath) { t.starts++; t.started = true; return reply(s.started, 202) }
    if (method === 'DELETE' && path === s.startPath) { t.cancels++; t.started = false; return reply(s.reply('cancelled')) }
    if (method === 'GET' && path === s.statusPath) {
      if (!t.started) return reply(s.reply('idle'))
      t.reads++
      const next = t.plan.length > 1 ? t.plan.shift() : t.plan[0]
      if (next === down) return reply({ code: 'engine_unavailable', detail: 'the agent engine is unavailable.' }, 503)
      if (next !== 'pending') t.started = false
      return reply(s.reply(next === 'gone' ? s.gone : next))
    }
    switch (path) {
      case '/agent/api/status': return reply({ engine: 'ready', capabilities: [], login_callback: true })
      case '/agent/api/main': return reply({ conversation_id: 'main', messages: [], warnings: [], queue: [], active: null, has_older: false, status: { state: 'ready' }, last_event_id: 0 })
      case '/agent/api/accounts': return reply({ revision: 1, accounts: [], resident_conversation_id: 'main', login_callback: true, providers: [{ id: 'codex', credentials_present: true }] })
      case '/agent/api/mcp-servers': return reply({ revision: 'a'.repeat(64), servers: [
        { name: 'linear', reserved: false, enabled: true, trusted: true, status: 'unauthorized', auth: 'unauthorized', oauth: true, transport: 'streamable-http', tool_count: 0, env: [], headers: [] }] })
      default: return reply({ items: [], events: [], sources: [], services: [], next: null })
    }
  })
  const page = await context.newPage()
  try {
    const scope = await s.open(page)
    Object.assign(t, {
      page, scope,
      see: (key) => scope.getByText(s[key], { exact: true }).waitFor(),
      retry: () => scope.getByRole('button', { name: 'retry', exact: true }).click(),
      async seeOutage() {
        await scope.getByText(s.outage, { exact: true }).waitFor()
        const reads = t.reads
        await page.waitForTimeout(2_500)
        assert.equal(t.reads, reads, 'polling stops after a failed read')
        // The attempt is still the operator's: its paste field and cancel stay; only a read is offered.
        await scope.getByLabel(s.paste).waitFor()
        await scope.getByRole('button', { name: 'cancel sign-in', exact: true }).waitFor()
        assert.equal(await scope.getByRole('alert').count(), 1, 'one outage line')
      },
      async noOutage() {
        assert.equal(await scope.getByText(s.outage, { exact: true }).count(), 0)
        assert.equal(await scope.getByRole('button', { name: 'retry', exact: true }).count(), 0)
      },
    })
    const popup = context.waitForEvent('page')
    await s.signIn(scope).click()
    await (await popup).close()
    await row.run(t)
  } finally { await context.close() }
}
