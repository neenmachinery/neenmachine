import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { chromium, webkit } from 'playwright'

const [origin, expected, mode, config] = process.argv.slice(2)
assert.ok(origin && /^[a-f0-9]{40}$/.test(expected) && ['local', 'live'].includes(mode),
  'usage: node check/dialog-gate.mjs ORIGIN FULL_SHA local|live [fixture-overrides.json]')
const base = new URL(origin)
assert.ok(mode === 'local' ? base.protocol === 'http:' && base.hostname === '127.0.0.1' : base.protocol === 'https:', 'invalid origin for gate mode')
const revision = await fetch(new URL('/api/services', base), { cache: 'no-store', signal: AbortSignal.timeout(5000) })
assert.ok(revision.ok, `revision endpoint returned HTTP ${revision.status}`)
const { revision: actual } = await revision.json()
assert.ok(actual === expected || mode === 'live' && actual === expected.slice(0, 7), `expected ${expected}, served ${actual}`)
console.log(`${mode} ${base.origin} revision ${actual}`)

const now = '2026-12-03T12:00:00Z'
const id = 'a'.repeat(32)
const folder = { id: 'ux-folder', name: 'ux folder', parent_id: null, created_at: now }
const raw = '/artifacts/api/files/ux-image/raw'
const image = { id: 'ux-image', name: 'ux image.png', mime: 'image/png', kind: 'image', size: 12,
  sha256: 'a'.repeat(64), created_at: now, folder_id: null, raw_url: raw, download_url: `${raw}?download=1` }
const listing = { folders: [], items: [], path: [], total: 0 }
const emptyPage = { items: [], total: 0, limit: 50, offset: 0 }
const project = { id, key: 'UX', name: 'dialog gate', description: '', archived: false, version: 1,
  ticket_count: 1, open_ticket_count: 1, doc_count: 0, arc_count: 0, created_at: now, updated_at: now,
  created_by: { name: 'gate', login: null }, updated_by: { name: 'gate', login: null } }
const services = { checked_at: now, error: null, revision: actual, services: [],
  storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true } }
const fixtures = {
  '/api/services': services,
  '/artifacts/api/files': listing,
  '/artifacts/api/files?folder=ux-folder': { ...listing, path: [folder] },
  '/artifacts/api/files/ux-image': image,
  '/artifacts/api/limits': { max_bytes: 2_000_000 },
  '/artifacts/api/pages': [{ id: 'ux-page', title: 'ux route page', url: new URL('/ux-fixture-page.html', base).href, updated_at: now, size: 128, file_count: 1 }],
  '/tasks/api/projects': { ...emptyPage, items: [project], total: 1 },
  '/tasks/api/projects/UX': project,
  '/tasks/api/projects/UX/arcs': emptyPage,
  '/tasks/api/tickets': emptyPage,
  [`/board/api/boards/${id}/document`]: { id, title: 'dialog gate board', version: 1, change_cursor: 1,
    turn: { state: 'human', turn_id: null, agent: null }, elements: [], structure: { items: [] }, layout: { items: [], bounds: null } },
  ...(config ? JSON.parse(readFileSync(config, 'utf8')) : {}),
}

const button = (scope, name) => scope.getByRole('button', { name, exact: true })
const focused = (locator) => locator.and(locator.page().locator(':focus')).waitFor()
const openLayers = '.dialog[data-open]'
const locked = () => [document.documentElement, document.body].some((node) => getComputedStyle(node).overflowY === 'hidden')
const palette = 'go to a page or search'
const folderActions = 'ux folder folder actions'
const routes = [
  { path: '/', trigger: palette, name: palette, style: 'palette', initial: ['combobox'] },
  { path: '/artifacts/ux-image', trigger: 'view ux image.png larger', name: image.name, style: 'viewer', initial: ['button', 'close viewer'] },
  ...[['rename', 'rename ux folder', ['textbox', 'folder name']], ['delete', 'delete ux folder?', ['button', 'cancel']],
    ['publish folder', 'publish folder', ['textbox', 'title'], 'publication']].map(([command, name, initial, style]) => ({
    path: '/artifacts?folder=ux-folder', trigger: folderActions, command, name, initial, style,
  })),
  { path: '/pages', trigger: 'publish page', name: 'publish page', style: 'publication', initial: ['textbox', 'title (optional)'] },
  { path: '/pages?id=ux-page', trigger: 'replace…', name: 'replace page', style: 'publication', initial: ['combobox', 'source upload file'], choice: true },
  { path: '/pages?id=ux-page', trigger: 'delete…', name: 'delete page ux route page?', style: 'publication', initial: ['button', 'cancel'] },
  { path: '/tasks?view=projects&id=UX', trigger: 'delete', name: 'delete project UX?', initial: ['button', 'cancel'] },
  { path: `/board/${id}`, trigger: 'details', name: 'board details', style: 'board-dialog', initial: ['button', 'close details'], one: true },
  { path: `/board/${id}`, trigger: 'hand to agent', name: 'hand to agent', style: 'board-dialog', initial: ['button', 'cancel'] },
]

async function cycle(page, popup, label, keys) {
  // Sample at keyup, before any subsequent Playwright query can give the focus guard time to recover.
  const count = await popup.evaluate((node) => {
    window.tabProbe?.abort()
    window.tabProbe = new AbortController()
    window.tabSamples = []
    const stops = [...node.querySelectorAll('input, button, select, textarea, a[href], [tabindex]')].filter((target) =>
      target.tabIndex >= 0 && !target.matches(':disabled, input[type="hidden"]') && !target.closest('[hidden], [inert]') &&
      target.getClientRects().length && getComputedStyle(target).visibility === 'visible')
    document.addEventListener('keyup', (event) => {
      if (event.key !== 'Tab') return
      const active = document.activeElement
      window.tabSamples.push({ inside: node.hasAttribute('data-open') && node.contains(active) && !active.matches('[data-base-ui-focus-guard], [data-dialog-edge]'),
        popup: active === node, stop: stops.indexOf(active),
        focus: active?.getAttribute('aria-label') || active?.outerHTML.slice(0, 180) })
    }, { capture: true, signal: window.tabProbe.signal })
    return stops.length
  })
  const samples = () => page.evaluate(() => window.tabSamples.splice(0))
  const failures = []
  for (const key of keys) {
    const visited = new Set()
    for (let step = 1; step <= count + 2; step++) {
      await page.keyboard.press(key)
      const [sample] = await samples()
      if (sample?.stop >= 0) visited.add(sample.stop)
      if (!sample?.inside || count === 0 && !sample.popup) failures.push(`${key} immediate ${step}: ${sample?.focus}`)
    }
    for (let step = 0; step < count + 2; step++) await page.keyboard.press(key)
    const burst = await samples()
    assert.equal(burst.length, count + 2, `${label}: captured every rapid ${key}`)
    for (const [step, sample] of burst.entries()) {
      if (!sample.inside || count === 0 && !sample.popup) failures.push(`${key} rapid ${step + 1}: ${sample.focus}`)
    }
    if ((!label.startsWith('webkit') || key.startsWith('Alt+')) && visited.size !== count) {
      failures.push(`${key} immediate: reached ${visited.size}/${count} tabbable descendants`)
    }
  }
  await page.evaluate(() => window.tabProbe.abort())
  assert.deepEqual(failures, [], `${label}: real Tab must keep focus inside the open dialog after every key`)
  return count
}

async function exercise(page, spec, touch, label, keys) {
  const activate = (locator) => touch ? locator.tap() : locator.click()
  const opener = button(page, spec.trigger)
  const dialog = page.getByRole('dialog', { name: spec.name, exact: true }).and(page.locator(openLayers))
  const initial = dialog.getByRole(spec.initial[0], { name: spec.initial[1], exact: true })
  await page.goto(new URL(spec.path, base).href)
  await opener.waitFor()
  const wasLocked = await page.evaluate(locked)
  const open = async () => {
    await activate(opener)
    if (spec.command) await activate(button(page.getByRole('dialog', { name: folderActions, exact: true }), spec.command))
    await focused(initial)
    assert.equal(await dialog.getAttribute('aria-modal'), 'true')
    assert.equal(await dialog.evaluate((node) => [...node.classList].sort().join(' ')), ['dialog', spec.style].filter(Boolean).sort().join(' '))
    assert.equal(await page.locator(openLayers).count(), 1)
    return dialog.elementHandle()
  }
  const closed = async (popup) => {
    await page.waitForFunction(node => !node.isConnected, popup)
    assert.equal(await page.locator(openLayers).count(), 0)
    await focused(opener)
    assert.equal(await opener.evaluate(node => !!node.closest('[aria-hidden="true"]')), false)
    await page.waitForFunction(was => [document.documentElement, document.body].some(node => getComputedStyle(node).overflowY === 'hidden') === was, wasLocked)
    await popup.dispose()
  }

  const popup = await open()
  if (spec.one) await popup.evaluate(node => {
    node.insertAdjacentHTML('afterbegin', '<button hidden>hidden</button><div inert><button>inert</button></div>')
    node.insertAdjacentHTML('beforeend', '<button disabled>disabled</button><button style="display:none">unrendered</button>')
  })
  const count = await cycle(page, popup, label, keys)
  if (spec.one) assert.equal(count, 1, `${label}: one enabled control`)
  await page.waitForFunction(locked)
  if (spec.choice) {
    await activate(initial)
    const list = page.getByRole('listbox')
    await list.waitFor()
    await page.keyboard.press('ArrowDown')
    assert.ok(await list.evaluate(node => node.contains(document.activeElement) && !node.closest('.dialog')), 'portaled choice owns arrow traversal')
    await page.keyboard.press('Escape')
    await list.waitFor({ state: 'detached' })
    assert.ok(await popup.evaluate(node => node.hasAttribute('data-open')), 'first Escape belongs to the choice')
    await focused(initial)
  }
  const before = await popup.evaluateHandle(node => ({ node, focus: document.activeElement,
    layers: [...document.querySelectorAll('.dialog[data-open]')], ariaHidden: node.getAttribute('aria-hidden') }))
  await before.evaluate(({ node, focus }) => {
    if (!node.contains(focus)) throw new Error('shortcut stopper must be naturally focused inside the modal')
    focus.addEventListener('keydown', function stop(event) {
      if (event.key.toLowerCase() !== 'k') return
      event.stopPropagation()
      focus.removeEventListener('keydown', stop)
    })
  })
  const shortcut = await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k')
  await page.keyboard.press(shortcut)
  assert.ok(await before.evaluate(({ node, focus, layers, ariaHidden }) => {
    const after = [...document.querySelectorAll('.dialog[data-open]')]
    return focus === document.activeElement && !focus.closest('[aria-hidden="true"]') && ariaHidden === node.getAttribute('aria-hidden') &&
      layers.length === after.length && layers.every((layer, i) => layer === after[i])
  }), `${shortcut} changed the open modal, accessibility, layer order or focus`)
  await before.dispose()
  if (spec.one) {
    await initial.evaluate(node => { node.disabled = true })
    await activate(dialog.getByRole('heading', { name: spec.name, exact: true }))
    assert.ok(await popup.evaluate(node => document.activeElement === node), `${label}: real pointer focuses empty popup`)
    assert.equal(await cycle(page, popup, `${label} zero controls`, keys), 0)
  }
  await page.keyboard.press('Escape')
  await closed(popup)

  const outside = await open()
  await dialog.and(page.locator(':not([data-starting-style])')).waitFor()
  await outside.evaluate(node => Promise.all(node.getAnimations().map(animation => animation.finished)))
  const pointOutside = await outside.evaluate(node => !node.contains(document.elementFromPoint(4, 4)))
  assert.equal(pointOutside, !(touch && spec.style === 'viewer'), `${label}: pointer hit contract`)
  await (touch ? page.touchscreen.tap(4, 4) : page.mouse.click(4, 4))
  if (!pointOutside) {
    assert.ok(await outside.evaluate(node => node.hasAttribute('data-open') && node.contains(document.activeElement)), 'full-screen viewer blocks a corner press')
    await page.keyboard.press('Escape')
  }
  await closed(outside)
  return count
}

let failures = 0
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  console.log(`${engine} ${browser.version()}`)
  try {
    for (const [width, height] of [[1440, 1000], [390, 844]]) for (const spec of routes) {
      const label = `${engine} ${width} ${spec.name}`
      const touch = width === 390
      const page = await browser.newPage({ viewport: { width, height }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
      page.setDefaultTimeout(4000)
      const errors = []
      page.on('pageerror', error => errors.push(`page: ${error.message}`))
      const known = new Set()
      page.on('console', msg => {
        if (msg.type() !== 'error') return
        if (spec.style === 'board-dialog' && msg.text() === 'Permissions policy violation: unload is not allowed in this document.') known.add(msg.text())
        else errors.push(`console: ${msg.text()}`)
      })
      page.on('requestfailed', request => errors.push(`request: ${request.url()} ${request.failure().errorText}`))
      page.on('response', response => response.status() >= 400 && errors.push(`HTTP ${response.status()}: ${response.url()}`))
      await page.route('**/*', async route => {
        const request = route.request()
        const url = new URL(request.url())
        if (!['GET', 'HEAD'].includes(request.method())) {
          errors.push(`unexpected mutation blocked: ${request.method()} ${url.pathname}`)
          return route.abort()
        }
        if (url.origin !== base.origin) return route.continue()
        if (url.pathname === '/ux-fixture-page.html') return route.fulfill({ contentType: 'text/html', body: '<p>fixture</p>' })
        if (url.pathname === raw) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"/>' })
        if (url.pathname === '/board/api/stream') return route.fulfill({ contentType: 'text/event-stream', body: ': heartbeat\n\n' })
        const fixture = fixtures[url.pathname + url.search] ?? fixtures[url.pathname + '?folder=' + url.searchParams.get('folder')] ?? fixtures[url.pathname]
        if (fixture !== undefined) return route.fulfill({ json: fixture })
        if (url.pathname.includes('/api/')) {
          errors.push(`missing fixture: ${url.pathname}`)
          return route.abort()
        }
        return route.continue()
      })
      try {
        const keys = engine === 'webkit' ? ['Tab', 'Shift+Tab', 'Alt+Tab', 'Alt+Shift+Tab'] : ['Tab', 'Shift+Tab']
        const count = await exercise(page, spec, touch, label, keys)
        assert.deepEqual(errors, [], `${label}: console/network errors`)
        console.log(`PASS ${label} (${count} tabbable${spec.one ? ' + zero' : ''}; ${known.size} known console errors; no unexpected console/network errors)`)
      } catch (error) {
        failures++
        console.error(`FAIL ${label}: ${error.stack}\n${JSON.stringify(errors)}`)
      } finally {
        for (const warning of known) console.log(`NOTE ${label}: ${warning}`)
        await page.context().close()
      }
    }
  } finally {
    await browser.close()
  }
}
assert.equal(failures, 0, 'shared dialog gate failures')
