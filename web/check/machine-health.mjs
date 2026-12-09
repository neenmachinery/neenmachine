import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { chromium, webkit } from 'playwright'
import { healthFixture } from './machine-health-fixture.mjs'

const [base, shots] = process.argv.slice(2)
assert.ok(base, 'usage: node check/machine-health.mjs http://127.0.0.1:<port> [screenshot directory]')
if (shots) await mkdir(shots, { recursive: true })
const button = (scope, name) => scope.getByRole('button', { name, exact: true })
const card = (page, suffix) => page.getByRole('article', { name: `fixture ${suffix}`, exact: true })
const focused = (target) => target.and(target.page().locator(':focus')).waitFor()

async function fixtures(page) {
  const api = { machines: healthFixture(), failRead: false, failWrite: false, loseWriteResponse: false, writes: [] }
  let nextRead, nextWrite
  const delay = (set) => {
    let release
    const gate = new Promise((resolve) => { release = resolve })
    set(gate)
    return release
  }
  api.holdRead = () => delay((gate) => { nextRead = gate })
  api.holdWrite = () => delay((gate) => { nextWrite = gate })
  await page.route('**/*', async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    assert.equal(url.origin, new URL(base).origin)
    if (!url.pathname.includes('/api/')) return route.continue()
    if (url.pathname === '/api/machines') {
      assert.equal(req.method(), 'GET')
      assert.equal(url.searchParams.get('include_retired'), '1')
      const gate = nextRead
      nextRead = undefined
      await gate
      return api.failRead ? route.fulfill({ status: 503 }) : route.fulfill({ json: { machines: api.machines } })
    }
    assert.equal(req.method(), 'PATCH')
    assert.ok(url.pathname.startsWith('/api/machines/'))
    const machine = api.machines.find(({ id }) => url.pathname.endsWith(`/${id}`))
    assert.ok(machine)
    const body = req.postDataJSON()
    assert.deepEqual(body, { retired: machine.state !== 'retired' })
    api.writes.push(body.retired)
    const gate = nextWrite
    nextWrite = undefined
    await gate
    if (api.failWrite) return route.fulfill({ status: 409 })
    machine.state = body.retired ? 'retired' : 'healthy'
    machine.warnings = []
    if (api.loseWriteResponse) return route.abort()
    return route.fulfill({ json: { ok: true } })
  })
  return api
}

async function measure(page, minimum, selector) {
  const failures = await page.locator(selector).evaluateAll((nodes, minimum) => nodes.flatMap((node) => {
    const { width, height } = node.getBoundingClientRect()
    return width && height && (width < minimum - .01 || height < minimum - .01) ? [`${node.textContent}: ${width}×${height}`] : []
  }), minimum)
  assert.deepEqual(failures, [])
  assert.deepEqual(await page.evaluate(() => [document.documentElement, document.querySelector('.content')]
    .map((node) => node.scrollWidth - node.clientWidth)), [0, 0], 'document and page stay within the viewport')
}

async function matrix(page, api, width, engine, theme) {
  const phone = width < 600
  const minimum = phone ? 44 : 40
  const desktop = card(page, 'desktop')
  const low = card(page, 'low disk')
  const critical = card(page, 'critical disk')
  const stale = card(page, 'stale')
  const retired = card(page, 'retired')
  const toggle = button(page, 'show retired')
  const refresh = button(page, 'refresh')
  const retire = button(desktop, 'retire machine')
  const dialog = page.getByRole('dialog', { name: 'retire machine?' })
  await page.goto(`${base}/health`)
  await page.getByRole('heading', { name: 'machine health', exact: true }).waitFor()
  await page.getByText('6 machines · 4 warnings', { exact: true }).waitFor()
  await desktop.getByRole('img', { name: /^90-day history · lowest .* · latest 142 GB$/ }).waitFor()
  assert.match(await desktop.locator('polyline').getAttribute('points'), /^(?:\S+ ){89}\S+$/)
  await desktop.getByText('healthy', { exact: true }).waitFor()
  await desktop.getByText('battery unavailable', { exact: true }).waitFor()
  assert.deepEqual(await desktop.locator('.health-paths:first-of-type li span').allTextContents(), ['5.7 GB', '2.3 GB'])
  await low.getByText('low disk', { exact: true }).waitFor()
  await low.getByText('path names hidden on this machine', { exact: true }).waitFor()
  assert.equal(await low.locator('code').count(), 0)
  await critical.getByText('critical disk · sync failed', { exact: true }).waitFor()
  await card(page, 'failed sync').getByText('last full sync: failed', { exact: true }).waitFor()
  await card(page, 'missing data').getByText('disk unavailable', { exact: true }).waitFor()
  await card(page, 'missing data').getByText('sync result unavailable', { exact: true }).waitFor()
  await stale.getByText('stale', { exact: true }).waitFor()
  await stale.getByText(/last known/).waitFor()
  assert.equal(await stale.getByText(/^last received/).locator('time').getAttribute('datetime'), api.machines.at(-1).last_report_at)
  assert.equal(await retired.count(), 0, 'retired is hidden by default')
  const columns = await page.locator('.health-grid').evaluate((node) => getComputedStyle(node).gridTemplateColumns.split(' ').length)
  assert.equal(phone ? columns === 1 : columns > 1, true, 'phone stacks cards; desktop keeps a grid')
  await measure(page, minimum, '.health [data-ui]')
  if (shots && engine === 'chromium' && (width === 1440 || width === 390)) {
    await page.screenshot({ path: join(shots, `after-${width}-${theme}.png`) })
    if (phone && theme === 'light') await critical.screenshot({ path: join(shots, 'after-390-critical.png') })
  }
  await refresh.focus()
  await page.keyboard.press(engine === 'webkit' ? 'Alt+Tab' : 'Tab')
  await focused(toggle)
  assert.ok(await toggle.evaluate((node) => node.matches(':focus-visible') && parseFloat(getComputedStyle(node).outlineWidth) === 2))
  await toggle.press('Space')
  await retired.getByText('retired', { exact: true }).waitFor()
  assert.equal(await page.getByText('6 machines · 4 warnings', { exact: true }).count(), 1)
  await toggle.press('Space')
  await retired.waitFor({ state: 'detached' })
  await retire.click()
  await dialog.getByText(/keeps history/).waitFor()
  await focused(button(dialog, 'cancel'))
  await dialog.evaluate((node) => Promise.all(node.getAnimations().map((animation) => animation.finished)))
  await measure(page, minimum, '.dialog-actions button')
  const key = await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k')
  await page.keyboard.press(key)
  const tab = engine === 'webkit' ? 'Alt+Tab' : 'Tab'
  await focused(button(dialog, 'cancel'))
  await page.keyboard.press(tab)
  await focused(button(dialog, 'retire machine'))
  await page.keyboard.press(tab)
  await focused(button(dialog, 'cancel'))
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'hidden' })
  await focused(retire)
  assert.equal(api.writes.length, 0, 'cancel writes nothing')

  async function retireWith(fail) {
    api.failWrite = fail
    const release = api.holdWrite()
    try {
      await retire.press('Enter')
      await button(dialog, 'retire machine').click()
      await desktop.waitFor({ state: 'detached' })
      await focused(refresh)
    } finally { release() }
    if (fail) {
      await page.getByRole('alert').filter({ hasText: 'could not retire machine' }).waitFor()
      await retire.waitFor()
    } else await page.getByText('5 machines · 4 warnings', { exact: true }).waitFor()
  }
  await retireWith(true)
  await retireWith(false)
  await toggle.click()
  const restore = button(desktop, 'restore')
  await restore.waitFor()
  for (const fail of [true, false]) {
    api.failWrite = fail
    const release = api.holdWrite()
    try {
      await restore.press('Enter')
      await desktop.getByText('checking', { exact: true }).waitFor()
      await page.getByText('6 machines · 4 warnings', { exact: true }).waitFor()
    } finally { release() }
    if (fail) {
      await page.getByRole('alert').filter({ hasText: 'could not restore machine' }).waitFor()
      await restore.waitFor()
    } else await desktop.getByText('healthy', { exact: true }).waitFor()
    await focused(fail ? restore : retire)
  }
  assert.deepEqual(api.writes, [true, true, false, false])

  api.loseWriteResponse = true
  await button(retired, 'restore').press('Enter')
  // The optimistic restore shows “checking”; only the server read can show “healthy”.
  await retired.getByText('healthy', { exact: true }).waitFor()
  assert.equal(await page.getByRole('alert').textContent(), 'write not confirmed. current state refreshed.',
    'lost restore response must say not confirmed after the card shows the server-refreshed state')
}

async function readStates(page, api) {
  const full = api.machines
  api.failRead = true
  const release = api.holdRead()
  try {
    await page.goto(`${base}/health`)
    await page.getByText('loading machine health…', { exact: true }).waitFor()
  } finally { release() }
  await page.getByRole('alert').filter({ hasText: 'cannot load machine health' }).waitFor()
  api.failRead = false
  api.machines = []
  await button(page, 'retry').click()
  await page.getByText(/no reports yet/).waitFor()
  assert.equal(await page.getByRole('link', { name: 'download nm-sync' }).getAttribute('href'), '/sync/cli')
  await page.getByText('nm-sync run', { exact: true }).waitFor()
  api.machines = full.slice(0, 1)
  const refresh = button(page, 'refresh')
  await refresh.click()
  await page.getByText('1 machine · all clear', { exact: true }).waitFor()
  api.failRead = true
  const finish = api.holdRead()
  try {
    await refresh.press('Enter')
    const busy = button(page, 'refreshing…')
    await focused(busy)
    assert.equal(await busy.getAttribute('aria-disabled'), 'true')
    await card(page, 'desktop').waitFor()
  } finally { finish() }
  await page.getByRole('alert').filter({ hasText: 'refresh failed' }).waitFor()
  await focused(refresh)
  await card(page, 'desktop').waitFor()
}

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of [1440, 390, 320]) for (const theme of ['light', 'dark']) {
      const phone = width < 600
      const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 }, colorScheme: theme, hasTouch: phone,
        isMobile: phone, serviceWorkers: 'block', locale: 'en-US', timezoneId: 'UTC' })
      page.setDefaultTimeout(5000)
      const errors = []
      page.on('pageerror', (error) => errors.push(error.message))
      try {
        const api = await fixtures(page)
        await matrix(page, api, width, engine, theme)
        if (width === 390 && theme === 'light') await readStates(page, api)
        assert.deepEqual(errors, [])
        console.log(`PASS ${engine} ${width} ${theme}`)
      } finally { await page.close() }
    }
  } finally { await browser.close() }
}
