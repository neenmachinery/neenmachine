// After bun run build: node check/agent-outage.mjs
// One engine outage is one announcement per surface. Through the tools panel and the accounts dialog, with a pending
// sign-in, every mix of failing reads (the list, the sign-in status, both) with and without a refused write shows exactly
// one alert on the whole page. The outage line names each failed read and a write refused during it; its one retry
// reads again only what failed and writes nothing.
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const server = await preview({ root: process.cwd(), preview: { host: '127.0.0.1', port: 0 },
  plugins: [{ name: 'stream', configurePreviewServer(server) {
    server.middlewares.use((req, res, next) => {
      if (req.url !== '/agent/api/main/events') return next()
      res.writeHead(200, { 'Content-Type': 'text/event-stream' }).write(': ready\n\n')
    })
  } }] })
const base = `http://127.0.0.1:${server.httpServer.address().port}`

const surfaces = {
  tools: {
    listPath: '/agent/api/mcp-servers', statusPath: '/agent/api/mcp-servers/sign-in', startPath: '/agent/api/mcp-servers/linear/sign-in',
    writePath: '/agent/api/mcp-servers/linear/enabled',
    started: { name: 'linear', state: 'pending', provider: 'login.example.invalid', expires_in: 300, authorization_url: 'https://login.example.invalid/start' },
    status: { name: 'linear', state: 'pending', submitted: false },
    listText: 'cannot reload the mcp servers. the list below may be out of date.',
    statusText: 'cannot check this sign-in: the agent engine is unavailable.',
    refusedText: 'server “linear”: the engine refused this change.',
    async open(page) {
      await page.goto(`${base}/agent?tools`)
      await page.locator('li[data-server="linear"]').waitFor()
      return page
    },
    signIn: (page) => page.getByRole('button', { name: 'sign in to server “linear”', exact: true }),
    // The list is read again by the panel's reload.
    readList: (page) => page.getByRole('button', { name: 'reload', exact: true }).click(),
    refuse: (page) => page.getByRole('button', { name: 'disable server “linear”', exact: true }).click(),
  },
  accounts: {
    listPath: '/agent/api/accounts', statusPath: '/agent/api/accounts/login/codex', startPath: '/agent/api/accounts/login/codex',
    writePath: '/agent/api/accounts/login/codex/callback',
    started: { state: 'pending', authorization_url: 'https://login.example.invalid/start' },
    status: { state: 'pending' },
    listText: 'cannot read accounts.',
    statusText: 'cannot check the codex sign-in: the agent engine is unavailable.',
    refusedText: 'the sign-in URL was refused.',
    async open(page) {
      await page.goto(`${base}/agent`)
      return openAccounts(page)
    },
    signIn: (dialog) => dialog.getByRole('button', { name: 'sign in to codex', exact: true }),
    // The dialog reads the accounts each time it opens.
    async readList(page) {
      await page.keyboard.press('Escape')
      await page.getByRole('dialog', { name: 'accounts and limits' }).waitFor({ state: 'hidden' })
      await openAccounts(page)
    },
    async refuse(page) {
      await page.getByLabel('sign-in callback URL').fill('http://localhost:1455/auth/callback?code=x&state=y')
      await page.getByRole('button', { name: 'submit URL', exact: true }).click()
    },
  },
}

async function openAccounts(page) {
  await page.getByRole('button', { name: 'agent settings', exact: true }).click()
  await page.getByRole('menuitem', { name: 'accounts and limits…' }).click()
  const dialog = page.getByRole('dialog', { name: 'accounts and limits' })
  await dialog.waitFor()
  return dialog
}

// Every mix of failing reads, each with and without a refused write, and the refused write alone.
const rows = []
for (const down of [['list'], ['status'], ['list', 'status'], []]) for (const refused of down.length ? [false, true] : [true]) {
  rows.push({ name: `${down.join(' + ') || 'no read'} down${refused ? ', refused write' : ''}`, down, refused })
}

let failures = 0
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const [surface, s] of Object.entries(surfaces)) for (const row of rows) {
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
  const t = { listDown: false, statusDown: false, started: false, requests: [] }
  await context.route('https://login.example.invalid/**', (route) => route.fulfill({ body: 'mock provider' }))
  await context.route(/\/api\/(?!main\/events)/, (route) => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const method = req.method()
    t.requests.push(`${method} ${path}`)
    const reply = (json, code = 200) => route.fulfill({ json, status: code })
    const unavailable = () => reply({ code: 'engine_unavailable', detail: 'the agent engine is unavailable.' }, 503)
    if (method === 'POST' && path === s.startPath) { t.started = true; return reply(s.started, 202) }
    if (method === 'POST' && path === s.writePath) {
      return reply(path.endsWith('/callback') ? { code: 'state_mismatch', detail: 'state mismatch' } : { code: 'refused', detail: 'the engine refused this change.' }, 409)
    }
    if (method === 'GET' && path === s.statusPath) {
      if (!t.started) return path.includes('mcp') ? reply({ name: null, state: 'idle', submitted: false }) : reply({ state: 'idle' })
      return t.statusDown ? unavailable() : reply(s.status)
    }
    if (method === 'GET' && path === s.listPath && t.listDown) return unavailable()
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
  const alerts = () => page.getByRole('alert').allTextContents()
  try {
    const scope = await s.open(page)
    const popup = context.waitForEvent('page')
    await s.signIn(scope).click()
    await (await popup).close()
    t.listDown = row.down.includes('list')
    t.statusDown = row.down.includes('status')
    // The status read fails at its next poll; the list read when it is read again.
    if (t.statusDown) await page.getByText(s.statusText).first().waitFor()
    if (t.listDown) { await s.readList(page); await page.getByText(s.listText).first().waitFor() }
    if (row.refused) { await s.refuse(page); await page.getByText(s.refusedText).first().waitFor() }
    await page.waitForTimeout(1_500)
    const shown = await alerts()
    assert.equal(shown.length, 1, `one alert on the page: ${JSON.stringify(shown)}`)
    for (const [down, text] of [[t.statusDown, s.statusText], [t.listDown, s.listText], [row.refused, s.refusedText]]) {
      if (down) assert.ok(shown[0].includes(text), `the line names “${text}”: ${shown[0]}`)
    }
    if (!row.down.length) return
    // The one retry reads again what failed, and only that, and writes nothing.
    t.listDown = t.statusDown = false
    const before = t.requests.length
    assert.equal(await page.getByRole('button', { name: 'retry', exact: true }).count(), 1, 'one retry')
    await page.getByRole('button', { name: 'retry', exact: true }).click()
    await page.waitForTimeout(1_500)
    const after = t.requests.slice(before)
    assert.deepEqual(after.filter((line) => !line.startsWith('GET ')), [], 'retry writes nothing')
    for (const [down, path] of [[row.down.includes('list'), s.listPath], [row.down.includes('status'), s.statusPath]]) {
      if (down) assert.ok(after.includes(`GET ${path}`), `retry reads ${path}`)
    }
    if (!row.down.includes('list')) assert.ok(!after.includes(`GET ${s.listPath}`), 'retry does not read the list that answered')
    const left = await alerts()
    assert.ok(left.every((text) => !text.includes(s.statusText) && !text.includes(s.listText)), `the outage ends: ${JSON.stringify(left)}`)
    assert.ok(left.length <= 1, `at most the refused write is left: ${JSON.stringify(left)}`)
  } finally { await context.close() }
}
