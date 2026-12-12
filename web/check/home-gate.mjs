import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

// Local: build first, then use HOME_GATE_ORIGIN=http://127.0.0.1:0 with local FULL_SHA.
// Live: supply the HTTPS Home origin in HOME_GATE_ORIGIN and pass live FULL_SHA.
const [mode, expected] = process.argv.slice(2)
const target = URL.parse(process.env.HOME_GATE_ORIGIN ?? '')
const local = mode === 'local'
const endpoint = '/api/services'
const timeout = 8000

async function run() {
  assert.ok((local || mode === 'live') && /^[a-f0-9]{40}$/.test(expected ?? '') &&
    target && !target.username && !target.password && target.href === `${target.origin}/`,
    'usage: HOME_GATE_ORIGIN=<origin> node check/home-gate.mjs local|live FULL_SHA')
  assert.ok(local ? target.protocol === 'http:' && target.hostname === '127.0.0.1' && target.port === '0'
    : target.protocol === 'https:', 'local requires HTTP loopback port 0; live requires HTTPS')

  let server
  try {
    if (local) {
      server = await preview({
        root: fileURLToPath(new URL('..', import.meta.url)),
        preview: { host: target.hostname, port: Number(target.port) },
        plugins: [{
          name: 'home-gate-fixture',
          configurePreviewServer({ middlewares }) {
            middlewares.use((request, response, next) => {
              if (request.url !== endpoint || request.method !== 'GET') return next()
              response.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
              response.end(JSON.stringify({
                checked_at: new Date().toISOString(), revision: expected, error: null,
                storage: { shared: true, data: { total: 2000, free: 1000 }, artifacts: null },
                services: ['dashboard', 'activity', 'artifacts', 'board', 'relay', 'tasks'].map((name) => ({
                  name, route: name === 'dashboard' ? '/' : `/${name}`, schedule: [],
                  health: { state: 'up', latency_ms: 1, detail: null },
                })),
              }))
            })
          },
        }],
      })
      target.port = server.httpServer.address().port
    }

    const response = await fetch(new URL(endpoint, target), {
      cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(timeout),
    })
    assert.ok(response.ok, `revision preflight returned HTTP ${response.status}`)
    const snapshot = await response.json()
    assert.ok(matchesRevision(snapshot.revision), `target does not serve the expected revision ${expected}`)
    assert.ok(!snapshot.error && snapshot.services?.length, 'target must serve a non-empty service snapshot')
    console.log(`${mode}: verified expected revision ${expected}`)

    for (const engine of [chromium, webkit]) {
      const browser = await engine.launch()
      try {
        for (const [width, reducedMotion] of [[390, 'no-preference'], [1440, 'no-preference'], [320, 'reduce']]) {
          for (const colorScheme of ['light', 'dark']) {
            const cell = `${engine.name()} ${width} ${colorScheme} ${reducedMotion}`
            const options = { viewport: { width, height: 844 }, colorScheme, reducedMotion }
            try {
              const ms = await loaded(browser, options, 'allow', success)
              await loaded(browser, options, 'block', offline)
              console.log(`PASS ${cell}: Checking ${ms.toFixed(1)} ms; worker success, focus/visibility, offline/error/Retry, layout/theme/focus`)
            } catch (error) {
              throw new Error(`${cell}: ${error.message}`)
            }
          }
        }
      } finally {
        await browser.close()
      }
    }
  } finally {
    await server?.close()
  }
}

const matchesRevision = (revision) => revision === expected || (!local && revision === expected.slice(0, 7))
const control = (page, name) => page.locator('.home').getByRole('button', { name: name[0].toUpperCase() + name.slice(1), exact: true })
const rows = (page) => page.locator('.home .rows .row-title')
const summary = (page) => page.locator('.home-summary')
const status = (page, role = 'alert') => page.locator('.home').getByRole(role).filter({ hasText: 'showing the last check.' })
const worker = (page) => page.waitForFunction(() => navigator.serviceWorker.controller?.scriptURL === `${location.origin}/sw.js`)

async function loaded(browser, options, serviceWorkers, check) {
  const context = await browser.newContext({ ...options, serviceWorkers })
  context.setDefaultTimeout(timeout)
  try {
    const page = await context.newPage()
    await page.addInitScript((endpoint) => {
      const nativeFetch = window.fetch.bind(window)
      window.fetch = async (input, init) => {
        const request = new Request(input, init)
        if (request.method !== 'GET' || request.url !== new URL(endpoint, location.origin).href) {
          throw new Error('Home gate only permits same-origin service reads')
        }
        const hold = window.homeHold
        window.homeHold = null
        const response = await nativeFetch(request, { redirect: 'error' })
        // Hold delivery to Query, not the network; both engines use the real response and worker.
        if (hold) {
          window.homeHeld = response.ok
          await hold
        }
        if (response.ok) {
          window.homeSnapshot = await response.clone().json()
          window.homeReads = (window.homeReads ?? 0) + 1
        }
        return response
      }
    }, endpoint)
    const now = Date.now()
    await page.clock.setFixedTime(now)
    await page.goto(target.origin)
    await page.getByRole('heading', { name: 'Home', exact: true }).waitFor()
    await control(page, 'refresh').waitFor()
    const snapshot = await page.evaluate(() => window.homeSnapshot)
    assert.ok(matchesRevision(snapshot.revision) && !snapshot.error && snapshot.services?.length, 'browser snapshot revision or data is invalid')
    const names = snapshot.services.map(({ name }) => name).sort()
    assert.ok(await rows(page).first().isVisible() && await summary(page).isVisible(), 'Home rows and summary must be visible')
    assert.deepEqual((await rows(page).allTextContents()).sort(), names, 'Home rows must match the snapshot')
    const down = snapshot.services.filter(({ health }) => health.state === 'down').length
    const up = snapshot.services.filter(({ health }) => health.state === 'up').length
    const health = `${down ? `${down} down · ` : ''}${up} of ${names.length} services up`
    assert.equal(await summary(page).innerText(), health, 'Home summary must match the snapshot')
    await page.evaluate(() => {
      const visible = (node) => node?.getClientRects().length && getComputedStyle(node).visibility === 'visible'
      const rowCount = document.querySelectorAll('.home .rows .row-title').length
      window.homeCovered = () => {
        const titles = [...document.querySelectorAll('.home .rows .row-title')]
        return titles.length === rowCount && titles.every(visible) && visible(document.querySelector('.home-summary'))
      }
      window.homeGap = false
      const observer = new MutationObserver(() => { window.homeGap ||= !window.homeCovered() })
      observer.observe(document.body, { subtree: true, childList: true, attributes: true, characterData: true })
      window.stopHomeObserver = () => observer.disconnect()
    })
    try {
      const result = await check(page, now, options)
      assert.ok(await page.evaluate(() => !window.homeGap && window.homeCovered()), 'no blank gap after Home loaded')
      return result
    } finally {
      if (!page.isClosed()) await page.evaluate(() => window.stopHomeObserver())
    }
  } finally {
    await context.close()
  }
}

async function success(page, now, options) {
  await worker(page)
  await page.evaluate(() => {
    document.addEventListener('click', () => {
      const start = performance.now()
      const frame = () => {
        const checking = document.querySelector('.home > header button')
        if (checking?.textContent.trim() === 'Checking…' && checking.getClientRects().length && window.homeCovered()) {
          window.homeCheckingMs = performance.now() - start
        } else if (performance.now() - start < 100) requestAnimationFrame(frame)
        else window.homeCheckingMs = Infinity
      }
      requestAnimationFrame(frame)
    }, { capture: true, once: true })
  })
  const ms = await successfulRefresh(page, () => control(page, 'refresh').click(), true)
  for (const [index, event] of ['focus', 'visibilitychange'].entries()) {
    // Age Query's snapshot without waiting for the poller or mocking visibility state.
    await page.clock.setFixedTime(now + (index + 1) * 16_000)
    await successfulRefresh(page, () => page.evaluate((event) => {
      if (document.visibilityState !== 'visible') throw new Error('Home must be visible')
      const target = event === 'focus' ? window : document
      target.dispatchEvent(new Event(event))
    }, event))
  }
  await layout(page, 'refresh', options)
  const refresh = control(page, 'refresh')
  // The pointer refresh can leave focus on the button without making its focus ring visible.
  // Leave it first, then reach it by keyboard (Option+Tab includes links in WebKit).
  if (await refresh.evaluate((node) => node === document.activeElement)) await page.keyboard.press('Shift+Tab')
  for (let i = 0; i < 32 && !(await refresh.evaluate((node) => node === document.activeElement)); i++) {
    await page.keyboard.press(page.context().browser().browserType().name() === 'webkit' ? 'Alt+Tab' : 'Tab')
  }
  assert.ok(await refresh.evaluate((node) => node === document.activeElement && node.matches(':focus-visible') &&
    getComputedStyle(node).outlineStyle === 'solid' && parseFloat(getComputedStyle(node).outlineWidth) > 0),
  'keyboard must reach Refresh and show its focus ring')
  return ms
}

async function successfulRefresh(page, trigger, timed = false) {
  const reads = await page.evaluate(() => window.homeReads)
  await page.evaluate(() => {
    window.homeHeld = false
    window.homeHold = new Promise((release) => { window.releaseHome = release })
  })
  let ms
  try {
    await trigger()
    const checking = control(page, 'checking…')
    await checking.waitFor()
    assert.ok(await checking.isDisabled() && await page.evaluate(() => window.homeCovered()), 'Checking must retain the rows and summary')
    if (timed) {
      await page.waitForFunction(() => window.homeCheckingMs !== undefined)
      ms = await page.evaluate(() => window.homeCheckingMs)
      assert.ok(ms < 100, `Checking did not render under 100 ms (${ms} ms)`)
    }
    await page.waitForFunction(() => window.homeHeld === true)
    assert.ok(await checking.isVisible(), 'Checking must last until the real response is released')
  } finally {
    await page.evaluate(() => window.releaseHome())
  }
  await control(page, 'refresh').waitFor()
  assert.ok(await control(page, 'refresh').isEnabled() && !await status(page).count(), 'successful read must return to Refresh without an alert')
  await freshSnapshot(page, reads)
  await worker(page)
  return ms
}

async function offline(page, _now, options) {
  const context = page.context()
  const url = new URL(endpoint, target).href
  // A separate worker-blocked context makes abort deterministic. Do not wait for requestfailed.
  let aborted = false
  await page.route(url, (route) => {
    aborted = true
    return route.abort('internetdisconnected')
  })
  const stale = await rows(page).allTextContents()
  try {
    await context.setOffline(true)
    await control(page, 'refresh').click()
    await status(page, 'status').filter({ hasText: 'offline.' }).waitFor()
    assert.ok(await control(page, 'offline').isDisabled(), 'paused refresh must expose disabled Offline')
    assert.deepEqual(await rows(page).allTextContents(), stale)
    await context.setOffline(false)
    await status(page).waitFor()
    assert.ok(aborted && !await status(page, 'status').count() && await control(page, 'retry').isEnabled(), 'failed read must expose an alert and enabled Retry, not Offline')
    assert.deepEqual(await rows(page).allTextContents(), stale)
    await layout(page, 'retry', options)
  } finally {
    await context.setOffline(false)
    await page.unrouteAll({ behavior: 'wait' })
  }
  const reads = await page.evaluate(() => window.homeReads)
  await control(page, 'retry').click()
  await control(page, 'refresh').waitFor()
  assert.ok(await control(page, 'refresh').isEnabled() && !await status(page).count(), 'Retry must clear the error and return to Refresh')
  await freshSnapshot(page, reads)
}

async function freshSnapshot(page, reads) {
  const { count, revision } = await page.evaluate(() => ({ count: window.homeReads, revision: window.homeSnapshot.revision }))
  assert.ok(count > reads && matchesRevision(revision), 'recovery must follow a fresh successful read from the expected revision')
}

async function layout(page, name, { colorScheme, reducedMotion }) {
  await page.mouse.move(0, 0)
  const result = await control(page, name).evaluate((node) => {
    const css = getComputedStyle(node)
    const root = document.documentElement
    return {
      themed: css.display.includes('flex') && parseFloat(css.borderTopWidth) === 0 &&
        css.backgroundColor === getComputedStyle(root).color && css.color === getComputedStyle(root).backgroundColor &&
        node.dataset.ui === 'button',
      background: getComputedStyle(root).backgroundColor,
      reduced: css.transitionDuration === '0s',
      fits: [root, document.querySelector('.home'), document.querySelector('.home .list-column')]
        .every((element) => element.scrollWidth <= element.clientWidth + 1),
    }
  })
  const background = colorScheme === 'dark' ? 'rgb(23, 23, 23)' : 'rgb(232, 232, 232)'
  assert.ok(result.themed && result.background === background, `${name} must use the themed primary control`)
  assert.ok(result.fits, 'Home must not overflow horizontally')
  if (reducedMotion === 'reduce') assert.ok(result.reduced, 'reduced motion must remove the control transition')
}

try {
  await run()
} catch (error) {
  // Playwright call logs can include the origin or page data. Print only the first line.
  console.error(String(error.message).split('\n')[0].replaceAll(target?.origin ?? '\0', '<origin>'))
  process.exitCode = 1
}
