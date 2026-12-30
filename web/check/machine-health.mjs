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
const rows = (page) => page.locator('main section.machines > article')
// Where a row sits: 'active' above the Retired heading, 'retired' below it.
const group = (target) => target.evaluate((node) => {
  const heading = [...node.parentElement.children].find((child) => child.tagName === 'H2')
  return heading && heading.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING ? 'retired' : 'active'
})

async function fixtures(page) {
  const api = { machines: healthFixture(), failRead: false, failWrite: false, loseWriteResponse: false, expire: false, writes: [] }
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
    if (url.pathname === '/api/services') return route.fulfill({ json: { services: [], checked_at: new Date().toISOString() } })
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
    if (api.loseWriteResponse === 'before-commit') return route.abort()
    machine.state = body.retired ? 'retired' : 'healthy'
    machine.warnings = []
    if (api.expire) api.machines = api.machines.filter((other) => other !== machine)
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
  const refresh = button(page, 'refresh')
  const retire = button(desktop, 'retire machine')
  const dialog = page.getByRole('dialog', { name: 'retire machine?' })
  await page.goto(`${base}/health`)
  await page.getByRole('heading', { name: 'Machine health', exact: true }).waitFor()
  // Every report is a visible row, sorted by severity, with the retired machines listed directly below.
  await rows(page).first().waitFor()
  assert.equal(await page.locator('main details').count(), 0, 'no disclosure on the page')
  assert.deepEqual(await rows(page).locator('h3').allTextContents(),
    ['fixture critical disk', 'fixture low disk', 'fixture failed sync', 'fixture stale', 'fixture desktop', 'fixture missing data', 'fixture retired'])
  assert.deepEqual(await page.locator('main section.machines > h2').allTextContents(), ['Retired'])
  assert.equal(await group(retired), 'retired')
  assert.equal(await group(stale), 'active')
  await critical.getByText('free space until at least 25 GB and 10% are available; the next full nm-sync run refreshes this report.', { exact: true }).waitFor()
  await critical.getByText('critical disk', { exact: true }).waitFor()
  assert.match(await critical.innerText(), /no report since /)
  await critical.getByText('failed', { exact: true }).waitFor()
  await critical.getByText('2 failures', { exact: false }).waitFor()
  await low.getByText('low disk', { exact: true }).waitFor()
  await low.getByText('path names hidden on this machine', { exact: true }).waitFor()
  assert.equal(await low.locator('code').count(), 0, 'an aggregate report invents no path names')
  assert.equal(await stale.getByText(/^no report since/).locator('time').getAttribute('datetime'), api.machines.at(-1).last_report_at)
  await stale.getByText(/last known/).waitFor()
  await desktop.getByRole('img', { name: /^90-day history · lowest .* · latest 142 GB$/ }).waitFor()
  assert.match(await desktop.locator('polyline').getAttribute('points'), /^(?:\S+ ){89}\S+$/)
  await desktop.getByText('healthy', { exact: true }).waitFor()
  await desktop.locator('p').filter({ hasText: /^142 GB free of 512 GB · 27\.7%$/ }).waitFor()
  await desktop.getByText('macOS 26.1 · up 3 d 4 h', { exact: true }).waitFor()
  assert.equal(await desktop.getByText(/battery/).count(), 0, 'a missing battery reading is not repeated as text')
  assert.deepEqual(await desktop.getByRole('list').first().locator('li > span').allTextContents(), ['5.7 GB', '2.3 GB'])
  await desktop.getByText('largest worktree paths', { exact: true }).waitFor()
  await desktop.getByText(/^uploaded 760 MB · freed 2\.4 GB · 2 worktrees removed \(800 MB\)$/).waitFor()
  await desktop.getByText(/^scratch 9\.2 GB · worktrees 5\.8 GB · 4 worktrees$/).waitFor()
  await card(page, 'failed sync').getByText('failed', { exact: true }).waitFor()
  await card(page, 'missing data').getByText('disk unavailable', { exact: true }).waitFor()
  await card(page, 'missing data').getByText('sync result unavailable', { exact: true }).waitFor()
  await card(page, 'missing data').getByText('no disk history in the last 90 days', { exact: true }).waitFor()
  await card(page, 'low disk').getByText(/battery 92% · 85 cycles · normal/).waitFor()
  await retired.getByText('retired', { exact: true }).waitFor()
  await retired.getByText(/last known/).waitFor()
  assert.equal(await retired.getByText(/^last received/).locator('time').getAttribute('datetime'), api.machines.find(({ state }) => state === 'retired').last_report_at)
  await button(retired, 'restore').waitFor()
  assert.equal(await page.getByText(/last refreshed|open details|from details/).count(), 0, 'no copy about hidden details')
  const columns = await desktop.evaluate((node) => getComputedStyle(node).gridTemplateColumns.split(' ').length)
  assert.equal(phone ? columns === 1 : columns > 1, true, 'phone stacks a row; desktop aligns its columns')
  await measure(page, minimum, 'main [data-ui]')
  if (shots && engine === 'chromium' && (width === 1440 || width === 390)) {
    await page.screenshot({ path: join(shots, `after-${width}-${theme}.png`), fullPage: true })
    if (phone && theme === 'light') await critical.screenshot({ path: join(shots, 'after-390-critical.png') })
  }
  await refresh.focus()
  await page.keyboard.press(engine === 'webkit' ? 'Alt+Tab' : 'Tab')
  const first = button(critical, 'retire machine')
  await focused(first)
  assert.ok(await first.evaluate((node) => node.matches(':focus-visible') && parseFloat(getComputedStyle(node).outlineWidth) === 2))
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
      await desktop.getByText('retired', { exact: true }).waitFor()
      assert.equal(await group(desktop), 'retired', 'a retiring machine moves below the active rows')
    } finally { release() }
    if (fail) {
      await desktop.getByRole('alert').filter({ hasText: 'could not retire machine' }).waitFor()
      await focused(retire)
      assert.equal(await group(desktop), 'active')
    } else await focused(button(desktop, 'restore'))
  }
  await retireWith(true)
  await retireWith(false)
  const restore = button(desktop, 'restore')
  await restore.waitFor()
  for (const fail of [true, false]) {
    api.failWrite = fail
    const release = api.holdWrite()
    try {
      await restore.press('Enter')
      await desktop.getByText('checking', { exact: true }).waitFor()
      assert.equal(await group(desktop), 'active')
    } finally { release() }
    if (fail) {
      await desktop.getByRole('alert').filter({ hasText: 'could not restore machine' }).waitFor()
      await restore.waitFor()
    } else await desktop.getByText('healthy', { exact: true }).waitFor()
    await focused(fail ? restore : retire)
  }
  assert.deepEqual(api.writes, [true, true, false, false])
}

const refreshed = 'write not confirmed. current state refreshed.'
const unknown = 'status unknown. refresh before retrying.'
const refused = 'could not restore machine. the server refused the change.'
const cases = [
  { name: 'direct success', notice: [] },
  { name: 'definitive refusal', failWrite: true, notice: [refused] },
  { name: 'lost PATCH + automatic read success', loseWriteResponse: true, notice: [refreshed] },
  { name: 'lost PATCH + failed automatic read + manual refresh', loseWriteResponse: true, recover: 'manual', notice: [refreshed] },
  { name: 'lost PATCH + failed automatic read + route remount', loseWriteResponse: true, recover: 'remount', notice: [refreshed] },
  { name: 'lost PATCH + failed automatic read + held retry PATCH', loseWriteResponse: 'before-commit', recover: 'retry', notice: [] },
  { name: 'duplicate manual refreshes', loseWriteResponse: true, duplicate: true, notice: [refreshed] },
  { name: 'stale + warning badge', suffix: 'stale', badge: 'warning' },
  { name: 'stale + critical badge', suffix: 'critical disk', badge: 'critical' },
]

async function behaviorCases(page, api, engine) {
  const failures = []
  const restored = card(page, 'retired')
  const refresh = button(page, 'refresh')
  const ready = () => refresh.and(page.locator(':not([aria-disabled="true"])')).waitFor()
  const alerts = page.locator('main').getByRole('alert')
  const nav = page.locator('#site-nav')
  const machinesRead = () => page.waitForResponse((response) => new URL(response.url()).pathname === '/api/machines')
  async function refreshOnce() {
    const [response] = await Promise.all([machinesRead(), refresh.click()])
    assert.equal(response.status(), 200)
    await ready()
  }
  for (const { name, failWrite = false, loseWriteResponse = false, recover, duplicate, notice, suffix, badge } of cases) {
    try {
      Object.assign(api, { machines: healthFixture(), failRead: false, failWrite, loseWriteResponse, writes: [] })
      if (duplicate) api.machines[0].state = 'retired'
      await page.goto(`${base}/health`)
      await ready()
      if (badge) {
        const machine = card(page, suffix)
        const report = api.machines.find(({ name }) => name === `fixture ${suffix}`)
        await machine.getByText(/last known/).waitFor()
        assert.equal(await machine.getByText(/^no report since/).locator('time').getAttribute('datetime'), report.last_report_at)
        const status = machine.getByText(badge, { exact: true })
        await status.waitFor()
        assert.ok(await status.evaluate((node, tone) => node.classList.contains(tone), badge === 'critical' ? 'text-danger' : 'text-orange'),
          'badge styling must match the authoritative state')
      } else {
        api.failRead = !!recover
        await button(restored, 'restore').click()
        let whileRemounting
        if (recover) {
          await alerts.filter({ hasText: /^refresh failed/ }).waitFor()
          await ready()
          assert.ok((await alerts.allTextContents()).includes(unknown), 'failed automatic read must leave the write unknown')
          await restored.getByText('retired', { exact: true }).waitFor()
          api.failRead = false
          if (recover === 'manual') await refreshOnce()
          else if (recover === 'retry') {
            api.loseWriteResponse = false
            const finishRead = api.holdRead()
            try {
              const finishWrite = api.holdWrite()
              try {
                await Promise.all([
                  page.waitForRequest((request) => request.method() === 'PATCH' && new URL(request.url()).pathname.startsWith('/api/machines/')),
                  button(restored, 'restore').click(),
                ])
                await restored.getByText('checking', { exact: true }).waitFor()
                assert.equal(await alerts.and(page.getByText(unknown, { exact: true })).count(), 1,
                  'held retry PATCH must preserve exactly one unknown notice')
              } finally { finishWrite() }
              await button(page, 'refreshing…').waitFor()
              assert.deepEqual(await alerts.allTextContents(), [], 'confirmed retry must clear the notice before the read completes')
            } finally { finishRead() }
          } else {
            await nav.getByRole('link', { name: 'home', exact: true }).click()
            await page.getByRole('heading', { name: 'Machine health', exact: true }).waitFor({ state: 'detached' })
            const release = api.holdRead()
            try {
              await nav.getByRole('link', { name: 'machine health', exact: true }).click()
              await button(page, 'refreshing…').waitFor()
              whileRemounting = await alerts.allTextContents()
            } finally { release() }
          }
        }
        if (failWrite) await alerts.filter({ hasText: refused }).waitFor()
        await restored.getByText(failWrite ? 'retired' : 'healthy', { exact: true }).waitFor()
        await ready()
        assert.deepEqual(await alerts.allTextContents(), notice, 'settled read must show the expected write notice exactly once')
        assert.deepEqual(await restored.getByRole('alert').allTextContents(), notice, 'a write notice shows on its machine row')
        if (whileRemounting) assert.ok(whileRemounting.includes(unknown), 'remount before read success must still say unknown')
        assert.deepEqual(api.writes, recover === 'retry' ? [false, false] : [false])
        if (duplicate) {
          const original = await alerts.elementHandle()
          for (let i = 0; i < 2; i++) {
            await refreshOnce()
            assert.deepEqual(await alerts.allTextContents(), notice, 'duplicate reads must not duplicate or regress the notice')
            assert.equal(await alerts.evaluate((node, first) => node === first, original), true, 'duplicate reads must not reinsert the alert')
          }
          api.loseWriteResponse = false
          await button(card(page, 'desktop'), 'restore').click()
          await card(page, 'desktop').getByText('healthy', { exact: true }).waitFor()
          await refreshOnce()
          assert.deepEqual(await alerts.allTextContents(), [], 'a read after a new confirmed write must not revive the old notice')
        }
      }
      console.log(`PASS ${engine} /health :: ${name}`)
    } catch (error) {
      console.error(`FAIL ${engine} /health :: ${name}`, error)
      failures.push(name)
    }
  }
  const expired = 'lost PATCH + report expired'
  try {
    // A notice for a machine whose report is gone falls back to the page, once.
    Object.assign(api, { machines: healthFixture(), failRead: false, failWrite: false, loseWriteResponse: true, expire: true, writes: [] })
    await page.goto(`${base}/health`)
    await ready()
    await button(restored, 'restore').click()
    await alerts.filter({ hasText: refreshed }).waitFor()
    await restored.waitFor({ state: 'detached' })
    assert.deepEqual(await alerts.allTextContents(), [refreshed])
    assert.equal(await page.locator('main article [role=alert]').count(), 0)
    assert.deepEqual(api.writes, [false])
    console.log(`PASS ${engine} /health :: ${expired}`)
  } catch (error) {
    console.error(`FAIL ${engine} /health :: ${expired}`, error)
    failures.push(expired)
  } finally { api.expire = false }
  return failures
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
  await rows(page).getByText('fixture desktop', { exact: true }).waitFor()
  api.failRead = true
  const finish = api.holdRead()
  try {
    await refresh.press('Enter')
    const busy = button(page, 'refreshing…')
    await focused(busy)
    assert.equal(await busy.getAttribute('aria-disabled'), 'true')
    await rows(page).getByText('fixture desktop', { exact: true }).waitFor()
  } finally { finish() }
  await page.getByRole('alert').filter({ hasText: 'refresh failed' }).waitFor()
  await focused(refresh)
  await rows(page).first().waitFor()
  // Only retired machines: the empty-state note points at the retired rows, which stay visible.
  api.failRead = false
  api.machines = full.filter(({ state }) => state === 'retired')
  await refresh.click()
  await page.getByText('no active machines. restore a retired machine below.', { exact: true }).waitFor()
  await button(card(page, 'retired'), 'restore').waitFor()
}

const failures = []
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
        if (width === 1440 && theme === 'light') failures.push(...await behaviorCases(page, api, engine))
        if (width === 390 && theme === 'light') await readStates(page, api)
        assert.deepEqual(errors, [])
        console.log(`PASS ${engine} ${width} ${theme}`)
      } finally { await page.close() }
    }
  } finally { await browser.close() }
}
assert.deepEqual(failures, [], 'machine health behavior cases')
