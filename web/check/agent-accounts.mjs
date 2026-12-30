// After bun run build: node check/agent-accounts.mjs <screenshot-directory>
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const shots = process.argv[2]
if (!shots) throw new Error('pass a screenshot directory')
await mkdir(shots, { recursive: true })
const now = '2026-12-09T01:00:00Z'
const row = { id: 'sample', title: 'morning review', updated_at: now, archived_at: null, running: false, preview: '' }
const label = 'Operations account with an intentionally long label for narrow screens'
let feed
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: Number(process.env.AGENT_ACCOUNTS_PORT ?? 0), strictPort: true },
  plugins: [{ name: 'stream', configurePreviewServer(server) {
    server.middlewares.use((req, res, next) => {
      if (req.url !== '/agent/api/main/events') return next()
      feed = res
      res.writeHead(200, { 'Content-Type': 'text/event-stream' }).write(': ready\n\n')
    })
  } }] })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) for (const colorScheme of ['light', 'dark']) await verify(browser, engine.name(), width, colorScheme)
    } finally { await browser.close() }
  }
} finally { feed?.end(); await server.close() }

async function verify(browser, name, width, colorScheme) {
  const touch = width === 390
  const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, isMobile: touch, hasTouch: touch,
    timezoneId: 'Europe/Paris', locale: 'en-GB', colorScheme, serviceWorkers: 'block' })
  context.setDefaultTimeout(5_000)
  const stem = `${name}-${width}-${colorScheme}`
  let capable = true
  let login = 'idle'
  let sends = 0
  let removed = false
  let selected = false
  let refreshed = false
  let callbacks = 0
  // Engine outage fixtures: a 503 on the login status read and on the accounts read; `reads` counts status reads.
  let loginDown = false
  let accountsDown = false
  let reads = 0
  const callback = 'http://localhost:1455/auth/callback?code=fixture&state=fixture'
  const status = { engine: 'ready', zeta_revision: '0123456789abcdef', protocol_version: '1.2',
    capabilities: ['account_list_idle_v1', 'send_host_context'], last_reconnect_at: now, degraded_cause: null,
    resident: { controllers: 1, controller_limit: 1, sessions: 1, session_limit: 1 },
    }
  const accounts = () => [
    ...(!removed ? [{ id: 'codex:main', label: 'primary', available: true, current: !selected, default: true, usage: { freshness: 'now',
      snapshot: { captured_at: now, windows: [{ kind: 'primary', used_percent: 22, window_minutes: 10080, resets_at: now }], model_windows: [] } } }] : []),
    { id: 'codex:backup', label, available: true, current: selected, default: false,
      usage: { freshness: refreshed ? 'stale' : 'usage unknown', ...(refreshed && { error: 'fixture' }), snapshot: null } },
    { id: 'anthropic:work', label: 'work', available: true, current: false, default: false, usage: { freshness: 'now', snapshot: { captured_at: now, windows: [
      { kind: 'five_hour', used_percent: 80, window_minutes: 300, resets_at: now },
      { kind: 'seven_day', used_percent: 95, window_minutes: 10080, resets_at: now },
    ], model_windows: [{ kind: 'seven_day_sonnet', used_percent: 100, window_minutes: 10080, resets_at: now }] } } },
  ]
  await context.route('https://login.example.invalid/**', (route) => route.fulfill({ body: 'mock provider' }))
  await context.route(/\/api\/(?!main\/events)/, (route) => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const method = req.method()
    const reply = (json, code = 200) => route.fulfill({ json, status: code })
    switch (path) {
      case '/agent/api/status': return reply({ ...status, login_callback: capable })
      case '/agent/api/main': return reply({ conversation_id: row.id, messages: [], warnings: [], queue: [], active: null, has_older: false, status: { state: 'ready' }, last_event_id: 0 })
      case '/agent/api/accounts':
        if (accountsDown) return reply({ code: 'engine_unavailable', detail: 'down' }, 503)
        return reply({ revision: 1, accounts: accounts(), resident_conversation_id: row.id, login_callback: capable, providers: [{ id: 'codex', credentials_present: true }, { id: 'claude', credentials_present: true }] })
      case '/agent/api/accounts/switch':
        assert.deepEqual(req.postDataJSON(), { account: 'codex:backup', confirm: true })
        selected = true; return reply({ account: 'codex:backup', replay: false, accounts: accounts() })
      case '/agent/api/accounts/logout':
        assert.deepEqual(req.postDataJSON(), { account: 'codex:main', confirm: true })
        removed = true; return reply({ accounts: accounts() })
      case '/agent/api/accounts/usage/refresh':
        assert.equal(req.postData(), null)
        refreshed = true; return reply({ accounts: accounts() })
      case '/agent/api/accounts/login/codex':
        if (method === 'POST') { login = 'pending'; return reply({ state: login, authorization_url: 'https://login.example.invalid/start' }, 202) }
        if (method === 'DELETE') login = 'cancelled'
        if (method === 'GET') reads++
        if (method === 'GET' && loginDown) return reply({ code: 'engine_unavailable', detail: 'down' }, 503)
        return reply({ state: login })
      case '/agent/api/accounts/login/codex/callback':
        assert.equal(req.postDataJSON().callback_url === callback, true)
        const error = ['callback_url_invalid', 'state_mismatch', 'login_not_pending'][callbacks++]
        if (error === 'login_not_pending') login = 'idle'
        if (error) return reply({ code: error, detail: callback }, error === 'login_not_pending' ? 409 : 422)
        login = 'succeeded'; return reply({ state: 'pending' }, 202)
      case '/agent/api/main/messages':
        sends++; return reply({ code: 'engine_unavailable' }, 503)
      default: return reply({ items: [], events: [], sources: [], services: [], next: null })
    }
  })
  const page = await context.newPage()
  const press = (locator) => touch ? locator.tap() : locator.click()
  const button = (scope, name) => scope.getByRole('button', { name, exact: true })
  const dialog = page.getByRole('dialog', { name: 'accounts and limits' })
  const shot = async (name) => {
    await page.waitForFunction(() => {
      const popup = document.querySelector('.agent-settings[data-open]')
      return popup && getComputedStyle(popup).opacity === '1'
    })
    await page.screenshot({ path: join(shots, `${stem}-${name}.png`) })
  }
  async function openLogin() {
    const popup = context.waitForEvent('page', { timeout: 5_000 })
    await press(button(dialog, 'sign in to codex'))
    const tab = await popup
    await tab.waitForURL('https://login.example.invalid/start')
    await tab.close()
  }
  try {
    await page.goto(`${base}/agent`)
    await page.getByRole('heading', { name: 'main agent' }).waitFor()
    // The header shows no provider or usage; accounts and limits open from the agent settings menu.
    const opener = page.getByRole('button', { name: 'agent settings', exact: true })
    async function openAccounts() {
      await press(opener)
      await press(page.getByRole('menuitem', { name: 'accounts and limits…' }))
    }
    assert.equal(await page.getByText('auto-approve', { exact: true }).count(), 0)
    assert.equal(await page.getByRole('button', { name: /^accounts and limits/ }).count(), 0, 'no usage pill in the header')
    if (!touch) {
      await page.screenshot({ path: join(shots, `${stem}-header.png`) })
      await openAccounts()
      await page.waitForFunction(() => {
        const popup = document.querySelector('.agent-settings[data-open]')
        return popup && getComputedStyle(popup).opacity === '1'
      })
      const close = button(dialog, 'Close')
      const [popup, target] = await Promise.all([dialog.boundingBox(), close.boundingBox()])
      assert.ok(target.x + target.width >= popup.x + popup.width - 12 && target.y - popup.y <= 12, `close ${JSON.stringify(target)} in dialog ${JSON.stringify(popup)}`)
      await press(close)
      await dialog.waitFor({ state: 'hidden' })
      assert.equal(await opener.evaluate((node) => node === document.activeElement), true)
    }
    const message = page.getByRole('textbox', { name: 'message to the main agent', exact: true })
    await message.fill('preserve this draft')
    await press(button(page, 'send message'))
    await page.getByText(/sending is off: the engine is unavailable/).first().waitFor()
    assert.equal(await message.inputValue(), 'preserve this draft')
    await openAccounts()
    await dialog.getByRole('button', { name: 'sign in again to work', exact: true }).waitFor()
    await dialog.getByText('7-day usage window', { exact: true }).first().waitFor()
    assert.doesNotMatch(await dialog.innerText(), /168 hr/)
    const meters = dialog.locator('[role=meter]')
    await dialog.getByText('Sonnet 7-day usage window', { exact: true }).first().waitFor()
    for (const [i, percent, token] of [[0, 22, '--color-positive'], [1, 80, '--color-orange'], [2, 95, '--color-danger'],
      [3, 100, '--color-danger']]) {
      await checkMeter(meters.nth(i), percent, token)
    }
    const diagnostics = dialog.locator('summary').filter({ hasText: 'Engine diagnostics' })
    const capability = dialog.getByText('account_list_idle_v1, send_host_context', { exact: true })
    assert.equal(await capability.isVisible(), false)
    await shot('accounts')
    await diagnostics.scrollIntoViewIfNeeded()
    await shot('guardrails')
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await press(diagnostics)
    await capability.waitFor()
    const motion = await diagnostics.locator('.glyph').evaluate((node) => {
      const style = getComputedStyle(node)
      return [style.animationName, style.transitionDuration]
    })
    assert.deepEqual(motion, ['none', '0s'])
    await press(diagnostics)
    await capability.waitFor({ state: 'hidden' })
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    assert.equal(await dialog.evaluate((node) => node.scrollWidth <= node.clientWidth), true)
    await press(button(dialog, `switch to ${label}`))
    assert.equal(selected, false)
    assert.equal(await button(dialog, 'back').evaluate((node) => node === document.activeElement), true)
    await dialog.getByText(/no message will be resent/).first().waitFor()
    await shot('confirm')
    await press(button(dialog, 'confirm switch'))
    await dialog.getByText('account switched. send again when ready.').first().waitFor()
    await press(button(dialog, 'remove primary locally'))
    assert.equal(removed, false)
    await press(button(dialog, 'confirm removal'))
    await dialog.getByText('account removed locally.').first().waitFor()
    await press(button(dialog, 'refresh usage'))
    await dialog.getByText(/latest usage refresh failed/).first().waitFor()
    assert.equal(sends, 1)
    await dialog.getByText('open sign-in, then paste the URL your browser shows.').first().waitFor()
    await openLogin()
    const field = dialog.getByLabel('sign-in callback URL')
    for (const error of [/URL not accepted/, /URL is from a different sign-in/, /sign-in expired/]) {
      await field.fill(callback)
      await press(button(dialog, 'submit URL'))
      await dialog.getByText(error).first().waitFor()
      assert.equal((await dialog.innerText()).includes(callback), false)
      if (error.source.includes('expired')) assert.equal(await field.count(), 0)
      else assert.equal(await field.inputValue(), '')
      if (error.source.includes('different')) await shot('login')
    }
    await openLogin()
    await field.fill(callback)
    await press(button(dialog, 'submit URL'))
    await dialog.getByText('signed in to codex.').first().waitFor()
    capable = false
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    await openAccounts()
    await dialog.getByText(/open sign-in in a browser on the agent host/).first().waitFor()
    if (touch) {
      await page.keyboard.press('Escape')
      await dialog.waitFor({ state: 'detached' })
      // Capture the opening geometry without racing the dialog transition from Node.
      const opening = await page.evaluateHandle((names) => {
        const frame = { targets: null }
        const observer = new MutationObserver(() => {
          const popup = document.querySelector('.agent-settings[data-open]')
          if (!popup) return
          const buttons = [...popup.querySelectorAll('button')]
          const targets = names.map((name) => buttons.find((node) => (node.getAttribute('aria-label') ?? node.textContent.trim()) === name))
          if (targets.some((node) => !node)) return
          frame.targets = targets.map((node, i) => ({ name: names[i], ...node.getBoundingClientRect().toJSON() }))
          observer.disconnect()
        })
        observer.observe(document.body, { childList: true, subtree: true, attributes: true })
        return frame
      }, ['refresh usage', 'sign in to codex', 'sign in to claude', 'Close'])
      await openAccounts()
      const targets = await page.waitForFunction((frame) => frame.targets, opening)
      for (const { name, width, height } of await targets.jsonValue()) {
        assert.ok(width >= 44 && height >= 44,
          `${stem} capability-false: ${name} must be at least 44×44px; got ${width.toFixed(2)}×${height.toFixed(2)}px`)
      }
      assert.equal(await dialog.evaluate((node) => node.scrollWidth <= node.clientWidth), true)
    }
    await openLogin()
    await dialog.getByText(/waiting for codex/).first().waitFor()
    assert.equal(await field.count(), 0)
    await press(button(dialog, 'cancel sign-in'))
    await dialog.getByText('sign-in cancelled.').first().waitFor()
    // An engine outage during a pending sign-in: one inline failure, no more automatic reads, and a read-only check.
    loginDown = true
    await openLogin()
    await dialog.getByText('cannot check the codex sign-in: the agent engine is unavailable.').first().waitFor()
    const stalledReads = reads
    await page.waitForTimeout(2_500)
    assert.equal(reads, stalledReads, 'polling stops while the engine is unavailable')
    assert.equal(await dialog.getByText(/waiting for codex/).count(), 0)
    loginDown = false
    await press(button(dialog, 'retry'))
    await dialog.getByText(/waiting for codex/).first().waitFor()
    assert.ok(reads > stalledReads)
    await press(button(dialog, 'cancel sign-in'))
    await dialog.getByText('sign-in cancelled.').first().waitFor()
    // Both reads fail while a pasteable sign-in is pending: one outage line, and the paste field stays.
    capable = true
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    await openAccounts()
    await openLogin()
    await field.waitFor()
    loginDown = true
    accountsDown = true
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    await openAccounts()
    // One line holds both failed reads, in the order they failed.
    await dialog.getByRole('alert').filter({ hasText: 'cannot read accounts' }).filter({ hasText: 'cannot check the codex sign-in' }).waitFor()
    assert.equal(await dialog.getByRole('alert').count(), 1, 'one outage line for both reads')
    await field.waitFor()
    assert.equal(await button(dialog, 'refresh usage').count(), 0, 'no account write while the list is unknown')
    loginDown = false
    accountsDown = false
    await press(button(dialog, 'retry'))
    await dialog.getByText(/waiting for codex/).first().waitFor()
    await button(dialog, 'refresh usage').waitFor()
    await press(button(dialog, 'cancel sign-in'))
    await dialog.getByText('sign-in cancelled.').first().waitFor()
    capable = false
    // A failed accounts read: one error with a read-only retry, and no sign-in or refresh controls.
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    accountsDown = true
    await openAccounts()
    await dialog.getByText(/^cannot read accounts/).first().waitFor()
    for (const name of ['refresh usage', 'sign in to codex']) assert.equal(await button(dialog, name).count(), 0, name)
    assert.equal(await dialog.getByText(/open sign-in in a browser on the agent host/).count(), 0)
    accountsDown = false
    await press(button(dialog, 'retry'))
    await button(dialog, 'sign in to codex').waitFor()
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    assert.equal(await opener.evaluate((node) => node === document.activeElement), true)
    console.log(`${stem}: pass`)
  } finally { feed?.end(); await context.close() }
}

async function checkMeter(meter, percent, token) {
  const measured = await meter.evaluate((track, token) => {
    const fill = track.firstElementChild
    const expected = document.createElement('span')
    expected.style.color = `var(${token})`
    track.append(expected)
    const color = getComputedStyle(expected).color
    expected.remove()
    return { ratio: 100 * fill.getBoundingClientRect().width / track.getBoundingClientRect().width,
      color: getComputedStyle(fill).backgroundColor, expected: color }
  }, token ?? '--color-positive')
  assert.ok(Math.abs(measured.ratio - percent) < 1, `expected ${percent}%, got ${measured.ratio}%`)
  assert.equal(measured.color, measured.expected)
}
