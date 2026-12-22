import assert from 'node:assert/strict'
import { assertRouteWidths } from './route-width-fixtures.mjs'

import { settledExit } from './settled-overlay.mjs'
import { chromium, webkit } from 'playwright'
import { healthFixture } from './machine-health-fixture.mjs'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500

const base = process.argv[2]
assert.ok(base, 'usage: bun run test:interactions http://127.0.0.1:<port>')

// The run's own time: a fixed date ages into the long absolute format and changes the layout under test.
const now = new Date().toISOString()
const emptyPage = { items: [], total: 0, limit: 50, offset: 0 }
const taskProject = { id: '1'.repeat(32), key: 'UX', name: 'interaction sweep', description: '', archived: false, version: 1,
  ticket_count: 24, open_ticket_count: 24, doc_count: 0, arc_count: 0, created_at: now, updated_at: now,
  created_by: { name: 'sweep', login: null }, updated_by: { name: 'sweep', login: null } }
const taskTickets = Array.from({ length: 24 }, (_, index) => ({
  id: index.toString(16).padStart(32, '0'), key: `UX-${index + 1}`, number: index + 1, title: `ux route ticket ${index + 1}`,
  status: 'todo', priority: 'none', labels: [], comment_count: 0, version: 1, created_at: now, updated_at: now,
  project: { id: taskProject.id, key: taskProject.key, name: taskProject.name }, arc: null,
}))
const artifact = {
  id: 'ux-artifact-id', name: 'ux-route-artifact.bin', mime: 'application/octet-stream', kind: 'other', size: 12,
  sha256: 'a'.repeat(64), created_at: now, folder_id: null,
  raw_url: '/artifacts/api/files/ux-artifact-id/raw', download_url: '/artifacts/api/files/ux-artifact-id/raw?download=1',
}
const folder = { id: 'ux-folder', name: 'ux folder', parent_id: null, created_at: now }
const image = { ...artifact, name: 'ux image.png', kind: 'image', mime: 'image/png' }
const publishedPage = { id: 'ux-page-id', title: 'ux route page', url: new URL('/ux-fixture-page.html', base).href, updated_at: now, size: 128, file_count: 1, version: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null }
const fixtures = [
  {
    label: 'agent', path: '/agent', sentinel: (page) => page.getByRole('heading', { name: 'main agent' }),
    responses: {
      '/agent/api/main': { conversation_id: 'main', messages: [], queue: [], active: null, warnings: [], status: { state: 'ready' }, has_older: false, last_event_id: 0 },
      '/agent/api/accounts': { resident_conversation_id: 'main', accounts: [], providers: [] },
      '/agent/api/main/events': { contentType: 'text/event-stream', body: ': fixture\n\n' },
    },
  },
  {
    label: 'home', path: '/', sentinel: (page) => page.getByText('ux-shell-service', { exact: true }),
    responses: {
      '/api/services': {
        checked_at: now, error: null, revision: 'ux-shell-revision',
        storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true },
        services: [{ name: 'ux-shell-service', route: '/ux-shell', health: { state: 'up', latency_ms: 2, detail: null }, schedule: [] }],
      },
    },
  },
  {
    label: 'activity', path: '/activity', sentinel: (page) => page.getByText('ux route activity', { exact: true }),
    responses: {
      '/activity/api/sources': {
        sources: ['github', 'linear', 'neenmachine'].map((name) => ({ name, status: 'never', last_polled_at: null, last_success_at: null, error: null })),
        kinds: { github: ['pr_opened'], linear: ['issue_created'], neenmachine: ['service_up'] },
      },
      '/activity/api/events': {
        next: null,
        events: [{ id: 1, source: 'neenmachine', kind: 'service_up', title: 'ux route activity', url: null, scope: null, actor: null, occurred_at: now }],
      },
    },
  },
  {
    label: 'artifacts', path: '/artifacts', sentinel: (page) => page.locator('.finder-rows, .list-column').getByText(artifact.name, { exact: true }),
    responses: {
      '/artifacts/api/files': { folders: [], path: [], items: [artifact], total: 1 },
      '/artifacts/api/limits': { max_bytes: 2_000_000 },
    },
  },
  {
    label: 'documents', path: '/documents', sentinel: (page) => page.getByRole('heading', { name: 'Documents', exact: true }),
    responses: {},
  },
  {
    label: 'health', path: '/health', sentinel: (page) => page.getByRole('article', { name: 'fixture desktop' }),
    responses: { '/api/machines': { machines: healthFixture() } },
  },
  {
    label: 'pages', path: '/pages', sentinel: (page) => page.getByText('ux route page', { exact: true }),
    responses: {
      '/artifacts/api/pages': [publishedPage],
      '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
    },
  },
  {
    label: 'relay', path: '/relay', sentinel: (page) => page.getByText(/^no conversations yet/),
    responses: Object.fromEntries(['messages', 'joins', 'machines', 'enrollment-tokens'].map(name => [`/relay/api/admin/${name}`, { items: [], next_cursor: null }])),
  },
  {
    label: 'tasks', path: '/tasks', sentinel: (page) => page.getByText('ux route ticket 1', { exact: true }),
    responses: {
      '/tasks/api/projects': { ...emptyPage, items: [taskProject], total: 1 },
      '/tasks/api/tickets': { items: taskTickets, next_cursor: null, has_more: false },
      '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
      '/tasks/api/views': { ...emptyPage, limit: 100 },
    },
  },
  {
    label: 'artifact detail', path: '/artifacts/ux-artifact-id', sentinel: (page) => page.getByRole('heading', { name: artifact.name, exact: true }),
    responses: { '/artifacts/api/files/ux-artifact-id': artifact, '/artifacts/api/files': { folders: [], path: [], items: [], total: 0 }, '/artifacts/api/limits': { max_bytes: 2_000_000 } },
  },
  {
    label: 'not found', path: '/ux-sweep-not-found', sentinel: (page) => page.getByRole('heading', { name: 'not found', exact: true }),
    responses: {},
  },
]

const matrices = [
  { name: 'desktop', viewport: { width: 1440, height: 900 }, minimum: 40, coarse: false },
  { name: 'phone', viewport: { width: 390, height: 844 }, minimum: 44, coarse: true },
  // Reuse the narrow layout cases to exercise the non-Mac shortcut on a Mac host.
  { name: 'narrow phone', viewport: { width: 320, height: 844 }, minimum: 44, coarse: true, platform: 'Linux x86_64' },
]
const themes = ['light', 'dark']
// CI sets SWEEP_BROWSER=chromium to run one engine; by hand both engines run.
const browsers = [['chromium', chromium], ['webkit', webkit]].filter(([name]) => !process.env.SWEEP_BROWSER || name === process.env.SWEEP_BROWSER)
assert.ok(browsers.length, `SWEEP_BROWSER must be chromium or webkit, not ${process.env.SWEEP_BROWSER}`)
const inventory = []
const brands = []
const minimumSidebar = []
const containment = []
let matrixCases = 0
let stateCount = 0

async function installFixture(page, fixture) {
  await page.route('**/*', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== new URL(base).origin) return route.continue()
    if (url.pathname === '/ux-fixture-page.html') return route.fulfill({ contentType: 'text/html', body: '<p>fixture</p>' })
    // The page reader records an open: its one write, answered with the page.
    if (request.method() === 'PATCH' && url.pathname === `/artifacts/api/pages/${publishedPage.id}` && request.postData() === '{"opened":true}') {
      return route.fulfill({ json: publishedPage })
    }
    if (!(url.pathname in fixture.responses)) {
      assert.ok(!url.pathname.includes('/api/') && url.pathname !== '/api/services', `missing fixture for ${url.pathname}`)
      return route.continue()
    }
    assert.equal(request.method(), 'GET', `unexpected mutation ${request.method()} ${url.pathname}`)
    if (url.pathname === '/api/services') await new Promise((resolve) => setTimeout(resolve, 75))
    const response = fixture.responses[url.pathname]
    // Like the route-width fixture, end the stream after a comment; this sweep needs no live updates.
    await route.fulfill(url.pathname === '/agent/api/main/events' ? response : { json: response })
  })
}

async function inspect(page, label, minimum, tabKey) {
  stateCount++
  const items = await page.locator('[data-ui]').evaluateAll((nodes, { label, minimum }) => {
    const modal = document.querySelector('.dialog[data-open]')
    const visible = (node) => {
      const style = getComputedStyle(node)
      return (!modal || modal.contains(node)) && style.display !== 'none' && style.visibility !== 'hidden' && node.getClientRects().length > 0
    }
    const failures = []
    const measured = []
    const expectedFocus = []
    for (const [index, node] of nodes.filter(visible).entries()) {
      node.dataset.sweepFocus = String(index)
      const rect = node.getBoundingClientRect()
      const name = node.getAttribute('aria-label') || node.textContent?.trim().replace(/\s+/g, ' ').slice(0, 60) || node.getAttribute('data-ui')
      measured.push({ label, primitive: node.getAttribute('data-ui'), name, width: +rect.width.toFixed(2), height: +rect.height.toFixed(2) })
      if (rect.width + .01 < minimum || rect.height + .01 < minimum) failures.push(`${name}: ${rect.width.toFixed(1)}×${rect.height.toFixed(1)} below ${minimum}`)
      if (node instanceof HTMLElement && node.tabIndex >= 0 && !node.matches(':disabled')) expectedFocus.push(String(index))
    }
    return { failures, measured, expectedFocus, overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth }
  }, { label, minimum })

  const seen = new Set()
  for (let step = 0; step < 120 && seen.size < items.expectedFocus.length; step++) {
    await page.keyboard.press(tabKey)
    const focus = await page.evaluate(() => {
      const node = document.activeElement
      const id = node?.getAttribute('data-sweep-focus')
      const popup = document.querySelector('.dialog[data-open]')
      if (popup && (!popup.contains(node) || node.matches('[data-dialog-edge], [data-base-ui-focus-guard]'))) {
        return { escaped: node?.outerHTML.slice(0, 180) }
      }
      if (!id || !(node instanceof HTMLElement)) return null
      const rect = node.getBoundingClientRect()
      const style = getComputedStyle(node)
      const ring = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset)
      const name = node.getAttribute('aria-label') || node.textContent?.trim().replace(/\s+/g, ' ').slice(0, 60) || node.getAttribute('data-ui')
      const failures = []
      if (style.outlineStyle === 'none' || ring < 3) failures.push(`${name}: missing 2px + 1px focus ring`)
      const painted = { left: rect.left - ring, top: rect.top - ring, right: rect.right + ring, bottom: rect.bottom + ring }
      for (let parent = node.parentElement; parent; parent = parent.parentElement) {
        const parentStyle = getComputedStyle(parent)
        if (!/(auto|scroll|hidden|clip)/.test(`${parentStyle.overflowX} ${parentStyle.overflowY}`)) continue
        const clip = parent.getBoundingClientRect()
        if (painted.left < clip.left - .01 || painted.top < clip.top - .01 || painted.right > clip.right + .01 || painted.bottom > clip.bottom + .01) {
          failures.push(`${name}: focus ring clipped by ${parent.className || parent.tagName.toLowerCase()}`)
          break
        }
      }
      return { id, failures }
    })
    assert.ok(!focus?.escaped, `${label}: ${tabKey} escaped the modal to ${focus?.escaped}`)
    if (focus && !seen.has(focus.id)) {
      seen.add(focus.id)
      items.failures.push(...focus.failures)
    }
  }
  await page.locator('[data-sweep-focus]').evaluateAll((nodes) => nodes.forEach((node) => node.removeAttribute('data-sweep-focus')))
  assert.equal(items.overflow, 0, `${label}: horizontal document overflow`)
  assert.deepEqual([...seen].sort(), items.expectedFocus.sort(), `${label}: keyboard did not reach every visible primitive`)
  assert.deepEqual(items.failures, [], `${label}: interaction contract failures`)
  assert.ok(items.measured.length > 0, `${label}: no primitive instances measured`)
  inventory.push(...items.measured)
}

async function assertScrollContainment(page, label, realWheel) {
  const scrollers = await page.locator('*').evaluateAll((nodes) => nodes.flatMap((node, index) => {
    const style = getComputedStyle(node)
    const rect = node.getBoundingClientRect()
    if (!/(auto|scroll)/.test(style.overflowY) || rect.width <= 0 || rect.height <= 0) return []
    node.dataset.sweepScroller = String(index)
    node.scrollTop = node.scrollHeight
    return [{ id: String(index), name: node.className || node.tagName.toLowerCase() }]
  }))

  for (const { id } of realWheel ? scrollers : []) {
    const scroller = page.locator(`[data-sweep-scroller="${id}"]`)
    const box = await scroller.boundingBox()
    if (!box) continue
    await page.mouse.move(box.x + box.width / 2, box.y + Math.min(box.height - 1, box.height / 2))
    await page.mouse.wheel(0, 1000)
  }

  const size = await page.evaluate(() => {
    document.querySelectorAll('[data-sweep-scroller]').forEach((node) => node.removeAttribute('data-sweep-scroller'))
    return { scrollHeight: document.scrollingElement?.scrollHeight, innerHeight }
  })
  assert.equal(size.scrollHeight, size.innerHeight, `${label}: document grew after scrolling app scrollers to their end`)
  // Only the sidebar and the page area are grid tracks: side by side in one row, or stacked in two once the shell has one column.
  const tracks = await page.locator('.app').evaluate((node) => ({ columns: getComputedStyle(node).gridTemplateColumns.split(' ').length, rows: getComputedStyle(node).gridTemplateRows.split(' ').length }))
  assert.equal(tracks.rows, tracks.columns === 1 ? 2 : 1, `${label}: an in-flow child added a band to the app grid`)
  containment.push({ label, scrollers: scrollers.map(({ name }) => name), ...size })
}

async function exercise(page, fixture, matrix, label, tabKey, realWheel) {
  await fixture.sentinel(page).waitFor({ state: 'visible' })
  if (!matrix.coarse) {
    assert.equal((await page.locator('.sidebar').boundingBox()).width, 220, `${label}: default rail width`)
    await assertSidebarFits(page, label)
    await assertNav(page.locator('#site-nav'), fixture.path)
  } else {
    assert.equal(await page.locator('.sidebar-top').count(), 1)
    assert.equal((await page.locator('.sidebar-top').boundingBox()).height, 60)
  }
  await inspect(page, `${label} loaded`, matrix.minimum, tabKey)
  await assertScrollContainment(page, label, realWheel)
  const alreadyLocked = await page.evaluate(scrollLockIs, true)

  await button(page, 'go to a page or search').focus()
  await pressPaletteShortcut(page, await paletteShortcut(page))
  const palette = modal(page, 'go to a page or search')
  await palette.waitFor({ timeout: 5000 })
  await page.getByRole('option', { name: /home/ }).waitFor()
  assert.equal(await palette.getByRole('option').first().getAttribute('data-highlighted'), '', `${label}: the palette opens with its Enter target highlighted`)
  await page.locator('.dialog[data-open]:not([data-starting-style])').evaluate((node) => Promise.all(node.getAnimations().map((animation) => animation.finished)))
  await inspect(page, `${label} command palette`, matrix.minimum, tabKey)
  await closeWithEscape(page, palette)

  if (matrix.coarse) {
    const menu = modal(page, 'main')
    await page.getByRole('button', { name: 'open menu' }).click()
    await page.getByRole('navigation', { name: 'main' }).getByRole('link', { name: 'tasks' }).waitFor()
    // Base UI moves focus into the sheet a frame after it opens; a Tab before that starts from the opener behind it.
    await focused(menu.getByRole('link', { name: 'home' }))
    await assertNav(menu.getByRole('navigation'), fixture.path)
    // Measure the sheet at rest: mid-slide its scaled rows read under 44px and focus can still be outside it.
    await page.locator('.dialog[data-open]:not([data-starting-style])').evaluate((node) => Promise.all(node.getAnimations({ subtree: true }).map((animation) => animation.finished)))
    await inspect(page, `${label} navigation menu`, matrix.minimum, tabKey)
    // The scroll lock lasts until the sheet's exit ends; later dismiss checks compare against the unlocked page.
    await closeWithEscape(page, menu)
    await focused(button(page, 'open menu'))
  } else {
    await page.getByRole('button', { name: 'keyboard shortcuts' }).click()
    const shortcuts = await modal(page, 'keyboard shortcuts').elementHandle()
    await inspect(page, `${label} shortcuts menu`, matrix.minimum, tabKey)
    await page.keyboard.press('Escape')
    await settledExit(page, shortcuts, true)

    // The minimum sidebar, once per browser and theme: a saved width below it (the old 180px minimum) clamps up on load, and every label still fits.
    if (fixture.label === 'home') {
      const started = performance.now()
      await page.evaluate(() => localStorage.setItem('nm.sidebar-width', '180'))
      await page.reload()
      await fixture.sentinel(page).waitFor({ state: 'visible' })
      await assertSidebarFits(page, `${label} minimum sidebar`)
      const sidebar = await page.locator('.sidebar').evaluate((node) => ({
        width: node.getBoundingClientRect().width, min: parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--sidebar-min')),
        valueNow: Number(node.querySelector('[role=separator]').getAttribute('aria-valuenow')),
      }))
      assert.deepEqual([sidebar.width, sidebar.valueNow], [sidebar.min, sidebar.min], `${label}: a saved width below the minimum did not clamp to --sidebar-min`)
      await inspect(page, `${label} minimum sidebar`, matrix.minimum, tabKey)
      await page.evaluate(() => localStorage.removeItem('nm.sidebar-width'))
      minimumSidebar.push({ width: sidebar.width, ms: performance.now() - started })
    }
  }
  // Base UI can release the shell overlay's scroll lock after the popup exits.
  await waitForScrollLock(page, alreadyLocked)
}

async function assertNav(nav, path) {
  const routes = ['/', '/activity', '/agent', '/artifacts', '/board', '/documents', '/health', '/pages', '/relay', '/tasks']
  const current = path === '/' ? '/' : routes.slice(1).find(route => path === route || path.startsWith(`${route}/`))
  assert.deepEqual(await nav.locator('a').evaluateAll(links => links.map(link => [link.getAttribute('href'), link.querySelectorAll('svg[aria-hidden=true] path[d]').length,
    link.getAttribute('aria-current')])),
  routes.map(route => [route, 1, route === current ? 'page' : null]))
}

// Every sidebar label (the brand and each nav link) shows in full: no ellipsis, no cut.
// The brand label shrinks to fit its text, so its own box has no margin to measure; the brand's slack is the free
// space between the brand link and the next visible control in its row, and it must not be negative (no overlap).
async function assertSidebarFits(page, label) {
  const labels = await page.locator('.sidebar .brand, #site-nav a').evaluateAll((nodes) => nodes.map((node) => ({
    name: node.closest('.brand') ? 'neenmachine brand' : node.textContent, width: node.clientWidth, fullWidth: node.scrollWidth,
  })))
  const clipped = labels.filter(({ width, fullWidth }) => width + .01 < fullWidth).map(({ name, width, fullWidth }) => `${name} shows ${width} of ${fullWidth}px`)
  assert.deepEqual(clipped, [], `${label}: sidebar labels are clipped`)
  const slack = await page.locator('.sidebar-top .brand').evaluate((brand) => {
    const next = [...brand.parentElement.children].find((node) => node !== brand && node.getBoundingClientRect().width > 0)
    return next.getBoundingClientRect().left - brand.getBoundingClientRect().right
  })
  assert.ok(slack >= 0, `${label}: the brand overlaps the next sidebar control by ${-slack}px`)
  brands.push({ label, slack, text: labels[0].fullWidth })
}

const focused = (target) => target.and(target.page().locator(':focus')).waitFor({ timeout: 5000 })
const button = (scope, name) => scope.getByRole('button', { name, exact: true })
const modal = (page, name) => page.getByRole('dialog', { name, exact: true })
const paletteShortcut = (page) => page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k')

async function pressPaletteShortcut(page, shortcut) {
  // Model a focused editor that keeps the keydown from reaching window in bubble phase.
  await page.locator(':focus').evaluate((node) => node.addEventListener('keydown', function stop(event) {
    if (event.key.toLowerCase() !== 'k') return
    event.stopPropagation()
    node.removeEventListener('keydown', stop)
  }))
  await page.keyboard.press(shortcut)
}

async function closeWithEscape(page, dialog) {
  const popup = await dialog.elementHandle()
  await page.keyboard.press('Escape')
  await settledExit(page, popup)
}

const scrollLockIs = (locked) => [document.documentElement, document.body].some((el) => getComputedStyle(el).overflowY === 'hidden') === locked
const waitForScrollLock = (page, locked) => page.waitForFunction(scrollLockIs, locked, { timeout: 5000 })

// `open` presses the opener; a menu item opens the dialog through its menu and returns focus to the menu button (the opener).
async function checkDismiss(page, dialog, opener, initial, matrix, outside = false, open = (target) => matrix.coarse ? target.tap() : target.click()) {
  await opener.waitFor()
  const scrollShim = await page.evaluateHandle(() => {
    const spacer = document.createElement('div')
    spacer.style.height = '120vh'
    document.body.append(spacer)
    return spacer
  })
  const alreadyLocked = await page.evaluate(scrollLockIs, true)
  await open(opener)
  await focused(initial)
  await dialog.evaluate((node) => Promise.all(node.getAnimations().map((animation) => animation.finished)))
  const box = await dialog.boundingBox()
  const { width, height } = matrix.viewport
  if (matrix.coarse) {
    assert.equal(box.width, width)
    assert.equal(box.y + box.height, height)
  } else {
    assert.equal(Math.round(box.x + box.width / 2), width / 2)
    // The publish dialog is top-anchored, so its height can change between steps without moving its top edge.
    if (await dialog.evaluate((node) => node.classList.contains('publication'))) assert.equal(Math.round(box.y), Math.round(Math.min(height * .12, 96)))
    else assert.equal(Math.round(box.y + box.height / 2), height / 2)
    assert.ok(box.width <= 560 || await dialog.evaluate((node) => node.classList.contains('viewer')))
  }
  await waitForScrollLock(page, true)
  await closeWithEscape(page, dialog)
  await focused(opener)
  await waitForScrollLock(page, alreadyLocked)
  if (outside) {
    await open(opener)
    await focused(initial)
    // The Dialog ignores a backdrop press within its double-press window after open: a single press comes later.
    await page.waitForTimeout(doublePress + 100)
    const popup = await dialog.elementHandle()
    if (matrix.coarse) await page.touchscreen.tap(4, 4)
    else await page.mouse.click(4, 4)
    await settledExit(page, popup)
    await focused(opener)
    await waitForScrollLock(page, alreadyLocked)
  }
  await scrollShim.evaluate((node) => node.remove())
  await scrollShim.dispose()
}

async function exercisePublication(page, matrix) {
  const upload = modal(page, 'publish page')
  await checkDismiss(page, upload, button(page, 'publish page'), upload.getByRole('radio', { name: 'upload file' }), matrix, true)
  await page.goto(new URL('/pages?id=ux-page-id', base).href)
  await page.waitForURL('**/pages/ux-page-id')
  const actions = button(page, 'page actions')
  const fromMenu = (name) => async (trigger) => {
    await (matrix.coarse ? trigger.tap() : trigger.click())
    const item = page.getByRole('menuitem', { name, exact: true })
    await (matrix.coarse ? item.tap() : item.click())
  }
  const replace = modal(page, 'replace page')
  const source = replace.getByRole('radio', { name: 'upload file' })
  await fromMenu('replace…')(actions)
  await focused(source)

  let attempt = 0
  await page.route('**/artifacts/api/files?*', async (route) => {
    await new Promise((resolve) => setTimeout(resolve, 200))
    await route.fulfill({ json: attempt++ ? { folders: [], path: [], items: [], total: 0 } : {} })
  })
  await replace.getByRole('radio', { name: 'artifact' }).click()
  await replace.getByRole('alert').waitFor()
  await button(replace, 'retry files').click()
  await replace.getByText('no HTML or ZIP files in artifacts yet.').waitFor()
  await closeWithEscape(page, replace)
  await focused(actions)

  const remove = modal(page, 'revoke ux route page?')
  await checkDismiss(page, remove, actions, button(remove, 'cancel'), matrix, true, fromMenu('revoke…'))
}

async function exerciseArtifacts(page) {
  await page.route('**/artifacts/api/files?*', (route) => route.fulfill({ json: { folders: [], items: [], path: [folder], total: 0 } }))
  await page.goto(new URL('/artifacts?folder=ux-folder', base).href)
  const trigger = button(page, 'ux folder folder actions')
  const menu = page.getByRole('menu', { name: 'ux folder folder actions', exact: true })
  for (const [action, name, initial] of [['rename', 'rename ux folder', 'textbox'], ['publish folder', 'publish page', 'radio']]) {
    await trigger.click()
    await menu.getByRole('menuitem', { name: action, exact: true }).click()
    const dialog = modal(page, name)
    await focused(dialog.getByRole(initial, { name: /^folder( name)?$/ }))
    await closeWithEscape(page, dialog)
    await focused(trigger)
  }
}

async function exerciseViewer(page, matrix) {
  await page.route(`**/artifacts/api/files/${artifact.id}`, (route) => route.fulfill({ json: image }))
  await page.route(`**${image.raw_url}`, (route) => route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"><rect width="200" height="100" fill="green"/></svg>' }))
  await page.reload()
  const opener = button(page, `view ${image.name} larger`)
  const viewer = modal(page, image.name)
  await checkDismiss(page, viewer, opener, button(viewer, 'close viewer'), matrix, !matrix.coarse)
  const broken = { ...image, id: 'broken', name: 'broken.png', raw_url: '/artifacts/api/files/broken/raw' }
  await page.route('**/artifacts/api/files?*', (route) => route.fulfill({ json: { folders: [], path: [], items: [image, broken], total: 2 } }))
  // The viewer can preload its neighbor before we advance to it.
  const responseGate = Promise.withResolvers()
  await page.route(`**${broken.raw_url}`, async (route) => {
    await responseGate.promise
    await route.fulfill({ contentType: 'image/png', body: '' })
  })
  const brokenViewer = modal(page, broken.name)
  try {
    await opener.click()
    await viewer.getByText('1 of 2').waitFor()
    if (matrix.coarse) {
      // WebKit can leave focus on the opener while the viewer becomes visible.
      await focused(button(viewer, 'close viewer'))
      await page.keyboard.press('ArrowRight')
    } else await button(viewer, 'next image').click()
    await brokenViewer.getByText('loading…', { exact: true }).waitFor()
  } finally {
    responseGate.resolve()
  }
  await brokenViewer.getByRole('alert').waitFor()
  const popup = await brokenViewer.elementHandle()
  await button(brokenViewer, 'close viewer').click()
  await settledExit(page, popup)
  await focused(opener)
}

async function exerciseProject(page, matrix, errors) {
  await page.route('**/tasks/api/projects/UX*', async (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: taskProject })
    await new Promise((resolve) => setTimeout(resolve, 700))
    await route.fulfill({ status: 409, json: { code: 'stale_update', current: { ...taskProject, version: 2, ticket_count: 25 } } })
  })
  await page.route('**/tasks/api/projects/UX/arcs?*', (route) => route.fulfill({ json: emptyPage }))
  await page.goto(new URL('/tasks?view=projects&id=UX', base).href)
  const dialog = modal(page, 'move project UX to trash?')
  const opener = button(page, 'move to trash')
  const cancel = button(dialog, 'cancel')
  await checkDismiss(page, dialog, opener, cancel, matrix)
  await opener.click()
  await focused(cancel)
  await button(dialog, 'move UX to trash').click()
  await button(dialog, 'moving…').waitFor()
  await page.keyboard.press('Escape')
  await page.mouse.click(4, 4)
  assert.equal(await dialog.getAttribute('aria-busy'), 'true')
  await dialog.getByText(/changed since you opened/).waitFor()
  await dialog.getByText(/25 tickets/).waitFor()
  const popup = await dialog.elementHandle()
  await cancel.click()
  await settledExit(page, popup)
  await focused(opener)
  const expected = errors.findIndex((line) => /409|Conflict/.test(line))
  if (expected !== -1) errors.splice(expected, 1)
}

// NM-24/R6 (f07): the docs project popup must not send Tab focus to the page body.
async function replayPopupTab(browser, linkTab) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    await installFixture(page, fixtures.find(({ label }) => label === 'tasks'))
    await page.goto(new URL('/tasks?view=docs', base).href)
    await page.getByRole('button', { name: /^filters/ }).click()
    const name = 'project choose a project'
    await page.getByRole('combobox', { name, exact: true }).or(page.getByRole('button', { name, exact: true })).click()
    const popup = page.getByRole('listbox')
    await popup.waitFor({ timeout: 5000 })
    const node = await popup.evaluateHandle(node => node.closest('.choice-popup') ?? node)
    await page.keyboard.press(linkTab)
    await settledExit(page, node, true)
    const focus = await page.evaluate(() => document.activeElement?.closest('[role=dialog]')?.getAttribute('aria-label') === 'filter docs')
    assert.equal(focus, true, 'NM-24/R6: Tab must stay in the filter popover')
  } finally {
    await context.close()
  }
}

// NM-130: the press that closes a menu, list or popover only closes it. It never opens, focuses or follows what is under it.
async function replayDismissPress(browser, browserName, matrix) {
  const context = await browser.newContext({ viewport: matrix.viewport, hasTouch: matrix.coarse, isMobile: matrix.coarse, serviceWorkers: 'block' })
  const named = (page, role, name) => page.getByRole(role, { name, exact: true })
  const either = (page, roles, name) => named(page, roles[0], name).or(named(page, roles[1], name))
  const cases = [
    { fixture: 'tasks', what: 'tasks arc filter → project list', disclosure: true, search: '?project=UX',
      routes: async (page) => {
        await page.route('**/tasks/api/projects/UX', (route) => route.fulfill({ json: taskProject }))
        await page.route('**/tasks/api/projects/UX/arcs?*', (route) => route.fulfill({ json: emptyPage }))
      },
      opener: (page) => either(page, ['combobox', 'button'], 'arc all arcs'), popup: (page) => page.getByRole('listbox'),
      under: (page) => either(page, ['combobox', 'button'], 'project interaction sweep') },
    { fixture: 'activity', what: 'activity source filter → kind filter',
      opener: (page) => either(page, ['combobox', 'button'], 'source all sources'), popup: (page) => page.getByRole('listbox'),
      under: (page) => either(page, ['combobox', 'button'], 'kind key activity') },
    { fixture: 'artifacts', what: 'artifacts new folder → file row',
      opener: (page) => named(page, 'button', 'new folder'), popup: (page) => named(page, 'dialog', 'new folder'),
      under: (page) => page.locator('.finder-rows, .list-column').locator('a, [role=option]')
        .filter({ has: page.getByText(artifact.name, { exact: true }) }) },
  ]
  try {
    for (const spec of cases) {
      const fixture = fixtures.find(({ label }) => label === spec.fixture)
      const page = await context.newPage()
      const label = `NM-130 ${browserName} ${matrix.name}: ${spec.what}`
      await installFixture(page, fixture)
      await spec.routes?.(page)
      await page.goto(new URL(fixture.path + (spec.search ?? ''), base).href)
      await fixture.sentinel(page).waitFor({ state: 'visible' })
      // A point of the target well clear of any open popup (touch adjustment snaps a tap near an edge onto it): on a
      // phone the popup can open over part of the target.
      const press = async (target, outside) => {
        const [x, y] = await target.evaluate((node, outside) => {
          const box = node.getBoundingClientRect()
          const popups = outside ? [outside.getBoundingClientRect()] : []
          const clear = (px, py) => popups.every((rect) => px < rect.left - 24 || px > rect.right + 24 || py < rect.top - 24 || py > rect.bottom + 24)
          for (const fy of [.5, .25, .75]) for (const fx of [.5, .75, .9, .25, .1]) {
            const [px, py] = [box.left + box.width * fx, box.top + box.height * fy]
            if (clear(px, py)) return [px, py]
          }
          throw new Error('the open popup covers the whole target')
        }, outside)
        if (matrix.coarse) await page.touchscreen.tap(x, y)
        else await page.mouse.click(x, y)
      }
      // Presses land where a person would press: after the sheet and the popup have finished moving in.
      const settle = (target) => target.first().evaluate((node) => Promise.all(node.getAnimations({ subtree: true }).map((animation) => animation.finished)))
      if (spec.disclosure) {
        await page.getByRole('button', { name: /^filters/ }).press('Enter')
        await settle(page.getByRole('dialog', { name: 'filter tickets' }))
      }
      const under = spec.under(page)
      await under.waitFor()
      const url = page.url()
      const popups = page.getByRole('listbox').or(page.getByRole('menu'))
      const shown = await popups.count()
      const opener = spec.opener(page)
      if (matrix.coarse) await opener.tap()
      else await opener.click()
      await spec.popup(page).waitFor({ timeout: 4000 }).catch(() => assert.fail(`${label}: popup did not open`))
      await settle(spec.popup(page))
      const node = await spec.popup(page).first().evaluateHandle(node => node.closest('.choice-popup') ?? node)
      await under.scrollIntoViewIfNeeded()
      await press(under, node)
      await settledExit(page, node, true)
      assert.equal(await popups.count(), shown, `${label}: the closing press opened the control under it`)
      assert.equal(page.url(), url, `${label}: the closing press followed a link under it`)
      assert.equal(await under.evaluate((node) => (node.closest('a, button, [role="combobox"], [role="option"]') ?? node).contains(document.activeElement)), false, `${label}: the closing press focused the control under it`)
      await page.close()
    }
  } finally {
    await context.close()
  }
}

// NM-130: picking the value a list already has is no change: the ticket panel sends no write.
async function replaySameValue(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    const label = `NM-130 ${browser.browserType().name()} ticket status: picking the current value`
    const ticket = { ...taskTickets[0], body: '', links: [], created_by: { name: 'sweep', login: null }, updated_by: { name: 'sweep', login: null } }
    const fixture = fixtures.find(({ label }) => label === 'tasks')
    const writes = []
    await installFixture(page, { ...fixture, responses: { ...fixture.responses,
      '/tasks/api/tickets/UX-1': ticket, '/tasks/api/tickets/UX-1/comments': { ...emptyPage, limit: 50 },
      '/tasks/api/projects/UX/arcs': emptyPage } })
    await page.route('**/tasks/api/tickets/UX-1', (route) => {
      if (route.request().method() === 'GET') return route.fallback()
      writes.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`)
      return route.abort()
    })
    await page.goto(new URL('/tasks?id=UX-1', base).href)
    const status = page.locator('.detail-panel').getByRole('combobox', { name: 'status todo', exact: true })
    await status.click()
    const node = await page.getByRole('listbox').evaluateHandle(node => node.closest('.choice-popup') ?? node)
    await page.getByRole('option', { name: 'todo', exact: true }).click()
    await settledExit(page, node, true)
    assert.deepEqual(writes, [], `${label}: sent a write`)
  } finally {
    await context.close()
  }
}

// NM-130: every popup trigger marks itself open (aria-haspopup, aria-expanded="true"), so ⌘K over its open popup
// takes the trigger as the palette's opener and Escape from the palette returns focus to it.
async function replayPaletteOverPopup(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
  const fixture = (name) => fixtures.find(({ label }) => label === name)
  const folderView = { ...fixture('artifacts'), responses: { ...fixture('artifacts').responses, '/artifacts/api/files': { folders: [], items: [], path: [folder], total: 0 } } }
  const cases = [
    [fixture('artifact detail'), '/artifacts/ux-artifact-id', (page) => button(page, 'file actions')],
    [folderView, '/artifacts?folder=ux-folder', (page) => button(page, 'ux folder folder actions')],
    [folderView, '/artifacts?folder=ux-folder', (page) => button(page, 'new folder')],
    [folderView, '/artifacts?folder=ux-folder', (page) => button(page, 'upload with curl')],
    [fixture('pages'), '/pages/ux-page-id', (page) => button(page, 'page actions')],
    [fixture('activity'), '/activity', (page) => page.getByRole('combobox', { name: /^source / })],
    [fixture('activity'), '/activity', (page) => page.getByRole('combobox', { name: /^kind / })],
    [fixture('tasks'), '/tasks', (page) => page.locator('[data-task-view-trigger]')],
    [fixture('tasks'), '/tasks', (page) => button(page, 'filters')],
  ]
  try {
    for (const [fixture, path, opener] of cases) {
      const page = await context.newPage()
      await installFixture(page, fixture)
      await page.goto(new URL(path, base).href)
      const trigger = opener(page)
      const label = `NM-130 ${browser.browserType().name()} palette over ${path} ${await trigger.getAttribute('aria-label') ?? await trigger.innerText()}`
      await trigger.click()
      await trigger.and(page.locator('[aria-haspopup][aria-expanded="true"]')).waitFor({ timeout: 5000 }).catch(() => assert.fail(`${label}: the open trigger lacks aria-haspopup or aria-expanded="true"`))
      await page.keyboard.press(await paletteShortcut(page))
      const palette = modal(page, 'go to a page or search')
      await palette.waitFor({ timeout: 5000 })
      await closeWithEscape(page, palette)
      await focused(trigger).catch(() => assert.fail(`${label}: Escape from the palette did not return focus to the trigger`))
      await page.close()
    }
  } finally {
    await context.close()
  }
}

// NM-208: an active history restore stays visibly busy (full contrast, reduced-motion-safe progress indicator, distinct
// from disabled sibling rows) and stacks rest/busy labels in one grid cell so the button width and siblings never shift.
async function replayHistoryRestore(browser, browserName) {
  const cases = [
    { name: 'desktop light', viewport: { width: 1440, height: 900 }, colorScheme: 'light', coarse: false, minimum: 40, keyboard: true },
    { name: 'wide dark', viewport: { width: 1920, height: 1080 }, colorScheme: 'dark', coarse: false, minimum: 40, keyboard: false },
    { name: 'phone light', viewport: { width: 390, height: 844 }, colorScheme: 'light', coarse: true, minimum: 44, keyboard: false },
  ]
  const pageV3 = { ...publishedPage, version: 3 }
  const versions = [
    { version: 3, current: true, title: pageV3.title, note: 'latest version', created_at: now, published_by: 'sweep', file_count: 1, size: 128, restored_from: null },
    { version: 2, current: false, title: pageV3.title, note: 'second version', created_at: now, published_by: 'sweep', file_count: 1, size: 128, restored_from: null },
    { version: 1, current: false, title: pageV3.title, note: 'first version', created_at: now, published_by: 'sweep', file_count: 1, size: 128, restored_from: null },
  ]
  const pagesFixture = fixtures.find(({ label }) => label === 'pages')

  for (const spec of cases) {
    const context = await browser.newContext({
      viewport: spec.viewport,
      colorScheme: spec.colorScheme,
      hasTouch: spec.coarse,
      isMobile: spec.coarse,
      serviceWorkers: 'block',
    })
    const label = `NM-208 ${browserName} ${spec.name} history restore`
    let releaseRestore = () => {}
    try {
      const page = await context.newPage()
      let restoreCalls = 0
      const started = Promise.withResolvers()
      const gate = Promise.withResolvers()
      releaseRestore = gate.resolve
      await installFixture(page, pagesFixture)
      await page.route('**/artifacts/api/pages**', async (route) => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.pathname === '/artifacts/api/pages' && request.method() === 'GET') return route.fulfill({ json: [pageV3] })
        if (url.pathname === `/artifacts/api/pages/${pageV3.id}` && request.method() === 'PATCH') return route.fulfill({ json: pageV3 })
        if (url.pathname === `/artifacts/api/pages/${pageV3.id}/versions` && request.method() === 'GET') return route.fulfill({ json: versions })
        if (url.pathname === `/artifacts/api/pages/${pageV3.id}/versions/1/restore` && request.method() === 'POST') {
          restoreCalls++
          started.resolve()
          await gate.promise
          return route.fulfill({ json: { ...pageV3, version: 4, updated_at: now } })
        }
        return route.fallback()
      })

      await page.goto(new URL(`/pages/${pageV3.id}`, base).href)
      const actions = button(page, 'page actions')
      await actions.waitFor()
      const openHistory = async () => {
        if (spec.coarse) await actions.tap()
        else await actions.click()
        const item = page.getByRole('menuitem', { name: 'history…', exact: true })
        if (spec.coarse) await item.tap()
        else await item.click()
      }

      await openHistory()
      const dialog = modal(page, `history of ${pageV3.title}`)
      await dialog.waitFor()
      await dialog.locator('ol > li').nth(2).waitFor()
      await dialog.evaluate((node) => Promise.all(node.getAnimations().map((animation) => animation.finished)))

      const inspectDialog = () => dialog.evaluate((el) => {
        const rows = [...el.querySelectorAll('ol > li')]
        const inspectButton = (btn) => {
          const style = getComputedStyle(btn)
          const rect = btn.getBoundingClientRect()
          const leaf = (text) => [...btn.querySelectorAll('span')].find((node) => node.children.length === 0 && node.textContent === text)
          const restoreLeaf = leaf('restore')
          const restoringLeaf = leaf('restoring…')
          const box = (node) => {
            if (!node) return null
            const r = node.getBoundingClientRect()
            return { left: +r.left.toFixed(2), right: +r.right.toFixed(2), top: +r.top.toFixed(2), width: +r.width.toFixed(2), height: +r.height.toFixed(2) }
          }
          const indicator = [...btn.querySelectorAll('span, svg')].find((node) => {
            if (node.textContent !== '') return false
            const r = node.getBoundingClientRect()
            const st = getComputedStyle(node)
            return r.width >= 10 && r.height >= 10 && st.visibility === 'visible' && parseFloat(st.opacity) > 0
          })
          return {
            innerText: btn.innerText.trim(),
            tabIndex: btn.tabIndex,
            disabled: btn.disabled,
            ariaDisabled: btn.getAttribute('aria-disabled'),
            ariaBusy: btn.getAttribute('aria-busy'),
            opacity: style.opacity,
            color: style.color,
            backgroundColor: style.backgroundColor,
            borderColor: style.borderColor,
            cursor: style.cursor,
            x: +rect.x.toFixed(2),
            y: +rect.y.toFixed(2),
            width: +rect.width.toFixed(2),
            height: +rect.height.toFixed(2),
            focused: document.activeElement === btn,
            animations: btn.getAnimations({ subtree: true }).length,
            restoreBox: box(restoreLeaf),
            restoringBox: box(restoringLeaf),
            indicator: indicator ? {
              width: +indicator.getBoundingClientRect().width.toFixed(2),
              height: +indicator.getBoundingClientRect().height.toFixed(2),
              animationName: getComputedStyle(indicator).animationName,
              animations: indicator.getAnimations().length,
            } : null,
          }
        }
        const rowControls = (li) => {
          const buttons = [...li.querySelectorAll('button')]
          return {
            restore: inspectButton(buttons.find((node) => /restore|restoring/.test(node.textContent ?? ''))),
            remove: inspectButton(buttons.find((node) => (node.getAttribute('aria-label') ?? '').startsWith('delete version'))),
          }
        }
        return {
          docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
          dialogOverflow: el.scrollWidth - el.clientWidth,
          v2: rowControls(rows[1]),
          v1: rowControls(rows[2]),
        }
      })

      const rest = await inspectDialog()
      assert.equal(rest.docOverflow, 0, `${label}: horizontal document overflow at rest`)
      assert.equal(rest.dialogOverflow, 0, `${label}: horizontal dialog overflow at rest`)
      assert.equal(rest.v1.restore.innerText, 'restore', `${label}: rest button label`)
      assert.equal(rest.v1.restore.tabIndex, 0, `${label}: restore button must keep tabIndex 0`)
      assert.ok(rest.v1.restore.width + .01 >= spec.minimum && rest.v1.restore.height + .01 >= spec.minimum,
        `${label}: rest restore target ${rest.v1.restore.width}x${rest.v1.restore.height} below ${spec.minimum}px`)
      assert.equal(rest.v1.restore.animations, 0, `${label}: rest restore button must not run idle animations`)
      assert.ok(rest.v1.restore.restoreBox && rest.v1.restore.restoringBox, `${label}: both rest and busy label spans must exist`)

      const v1Row = dialog.locator('ol > li').nth(2)
      const v1Restore = button(v1Row, 'restore')
      if (spec.keyboard) {
        await v1Restore.focus()
        await page.keyboard.press('Enter')
      } else if (spec.coarse) {
        await v1Restore.tap()
      } else {
        await v1Restore.click()
      }
      await started.promise
      const v1Busy = button(v1Row, 'restoring…')
      await v1Busy.and(page.locator('[aria-disabled="true"]')).waitFor()

      const busy = await inspectDialog()
      assert.equal(busy.docOverflow, 0, `${label}: horizontal document overflow while busy`)
      assert.equal(busy.dialogOverflow, 0, `${label}: horizontal dialog overflow while busy`)
      assert.equal(busy.v1.restore.innerText, 'restoring…', `${label}: busy label`)
      assert.equal(busy.v1.restore.disabled, false, `${label}: active restoring button must stay focusable (not disabled)`)
      assert.equal(busy.v1.restore.ariaDisabled, 'true', `${label}: active restoring button must keep aria-disabled="true" for onePress`)
      assert.equal(busy.v2.restore.disabled, true, `${label}: sibling history row must be disabled while restoring`)
      if (spec.keyboard) assert.equal(busy.v1.restore.focused, true, `${label}: focus must stay on the active restoring button`)

      // Second press while busy must not start a duplicate restore, and Escape must not dismiss a busy dialog.
      await v1Busy.click({ force: true })
      await page.keyboard.press('Escape')
      await page.waitForTimeout(100)
      assert.equal(restoreCalls, 1, `${label}: busy press must not send a second restore`)
      assert.equal(await dialog.getAttribute('aria-busy'), 'true', `${label}: Escape must not close a busy history dialog`)

      // Reduced motion keeps the visible indicator and full contrast while disabling spinning movement.
      await page.emulateMedia({ reducedMotion: 'reduce' })
      const reduced = await inspectDialog()
      await page.emulateMedia({ reducedMotion: 'no-preference' })

      const failures = []
      if (!(Math.min(rest.v1.restore.restoreBox.right, rest.v1.restore.restoringBox.right) > Math.max(rest.v1.restore.restoreBox.left, rest.v1.restore.restoringBox.left))) {
        failures.push(`rest/busy labels laid side-by-side instead of stacked (${rest.v1.restore.restoreBox.left}..${rest.v1.restore.restoreBox.right} vs ${rest.v1.restore.restoringBox.left}..${rest.v1.restore.restoringBox.right})`)
      }
      if (!(rest.v1.restore.width < rest.v1.restore.restoreBox.width + rest.v1.restore.restoringBox.width + 20)) {
        failures.push(`stacked button width (${rest.v1.restore.width}px) reserves side-by-side labels`)
      }
      if (busy.v1.restore.ariaBusy !== 'true') failures.push(`missing aria-busy="true" (got ${busy.v1.restore.ariaBusy})`)
      if (parseFloat(busy.v1.restore.opacity) !== 1) failures.push(`active restoring opacity dimmed to ${busy.v1.restore.opacity}`)
      if (!(parseFloat(busy.v2.restore.opacity) < parseFloat(busy.v1.restore.opacity))) {
        failures.push(`active opacity (${busy.v1.restore.opacity}) not distinct from disabled sibling (${busy.v2.restore.opacity})`)
      }
      if (busy.v1.restore.cursor !== 'progress') failures.push(`active cursor is ${busy.v1.restore.cursor}, expected progress`)
      if (busy.v2.restore.cursor !== 'default') failures.push(`disabled sibling cursor is ${busy.v2.restore.cursor}, expected default`)
      if (busy.v1.restore.backgroundColor === busy.v2.restore.backgroundColor) failures.push('active surface matches disabled sibling')
      if (busy.v1.restore.borderColor === busy.v2.restore.borderColor) failures.push('active border matches disabled sibling')
      if (!busy.v1.restore.indicator) failures.push('missing visible busy progress indicator')
      else {
        if (busy.v1.restore.indicator.animationName === 'none' || busy.v1.restore.indicator.animations === 0) {
          failures.push('busy progress indicator is not animating under motion-safe')
        }
      }
      if (!reduced.v1.restore.indicator) failures.push('busy progress indicator disappeared under prefers-reduced-motion: reduce')
      else if (reduced.v1.restore.indicator.animationName !== 'none') {
        failures.push(`busy progress indicator still animates (${reduced.v1.restore.indicator.animationName}) under prefers-reduced-motion: reduce`)
      }
      if (parseFloat(reduced.v1.restore.opacity) !== 1) failures.push(`reduced-motion opacity dimmed to ${reduced.v1.restore.opacity}`)
      if (Math.abs(busy.v1.restore.width - rest.v1.restore.width) > 0.5) failures.push(`width shifted ${rest.v1.restore.width} -> ${busy.v1.restore.width}`)
      if (Math.abs(busy.v1.restore.height - rest.v1.restore.height) > 0.5) failures.push(`height shifted ${rest.v1.restore.height} -> ${busy.v1.restore.height}`)
      if (Math.abs(busy.v1.restore.x - rest.v1.restore.x) > 0.5) failures.push(`x shifted ${rest.v1.restore.x} -> ${busy.v1.restore.x}`)
      if (Math.abs(busy.v1.remove.x - rest.v1.remove.x) > 0.5) failures.push(`sibling delete shifted ${rest.v1.remove.x} -> ${busy.v1.remove.x}`)
      if (Math.abs(reduced.v1.restore.width - rest.v1.restore.width) > 0.5) failures.push(`reduced-motion width shifted ${rest.v1.restore.width} -> ${reduced.v1.restore.width}`)
      assert.deepEqual(failures, [], `${label}: busy state and stacked footprint regressions`)

      const popup = await dialog.elementHandle()
      gate.resolve()
      await settledExit(page, popup)
      assert.equal(restoreCalls, 1, `${label}: restore must run once`)
      await focused(actions)

      // Idle history dialog still dismisses on Escape and restores focus to page actions.
      await openHistory()
      await dialog.waitFor()
      await closeWithEscape(page, dialog)
      await focused(actions)
    } finally {
      releaseRestore()
      await context.close()
    }
  }
}

// A successful retry with no results removes the whole text region, including its retry button.
async function replayEmptySearchRetry(browser) {
  const page = await browser.newPage({ serviceWorkers: 'block' })
  try {
    await installFixture(page, fixtures.find(({ label }) => label === 'pages'))
    let fail = true
    await page.route(url => url.pathname === '/artifacts/api/pages' && url.searchParams.has('q'), route =>
      route.fulfill(fail ? { status: 500, json: {} } : { json: [] }))
    await page.goto(new URL('/pages?q=missing', base).href)
    const retry = button(page, 'retry text search')
    await retry.waitFor()
    fail = false
    await retry.focus()
    await retry.press('Enter')
    const empty = page.getByText('no pages match “missing”.', { exact: true })
    assert.equal(await empty.waitFor({ timeout: 4000 }).then(() => true, () => false), true,
      'empty retry must show the library’s no-match state instead of a route error')
    await focused(button(page, 'filters'))
  } finally { await page.close() }
}

async function exerciseFilters(page, name) {
  const header = page.locator('main > header')
  const band = name === 'tasks' ? page.locator('main [data-task-group]').first() : page.locator('main')
  const trigger = band.getByRole('button', { name: /^filters/ })
  assert.equal(await trigger.count(), 1)
  assert.equal(await header.locator('.primary:visible').count(), 1)
  assert.equal(await band.getByRole('radio').count(), 0)
  if (name === 'pages') {
    assert.ok(await page.locator('a[data-id]:has(.page-card-title)').count())
    assert.equal(await page.locator('a[data-id]:not(:has(.page-card-title))').count(), 0)
  }
  const noun = name === 'tasks' ? 'tickets' : 'pages'
  const alreadyLocked = await page.evaluate(scrollLockIs, true)
  await page.keyboard.press('/')
  const overlay = page.getByRole('dialog', { name: `filter ${noun}` })
  const search = overlay.getByRole('searchbox', { name: `search ${noun}`, exact: true })
  await focused(search)
  const layer = await overlay.elementHandle()
  await search.fill('test')
  await page.keyboard.press('Escape')
  assert.equal(await search.inputValue(), '')
  await focused(search)
  await page.keyboard.press('Escape')
  await settledExit(page, layer, true)
  await focused(trigger)
  // Base UI can release the filter's scroll lock after exit and focus restoration.
  await waitForScrollLock(page, alreadyLocked)
  await page.keyboard.press('/')
  await focused(search)
  const reopened = await overlay.elementHandle()
  await page.keyboard.press('ArrowDown')
  await settledExit(page, reopened, true)
  await focused(name === 'pages' ? page.locator('a[data-id]').first() : page.locator('.list-column [tabindex="0"]'))
  await waitForScrollLock(page, alreadyLocked)
}

// Narrow windows can have a fine pointer; touch emulation alone hides sizing regressions.
async function assertMobileTopBar(browser, browserName, pointer) {
  const coarse = pointer === 'coarse'
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: 'dark',
    hasTouch: coarse, isMobile: coarse, serviceWorkers: 'block' })
  const label = `${browserName} 390x844 ${pointer}-pointer Home`
  try {
    const page = await context.newPage()
    const home = fixtures.find(({ label }) => label === 'home')
    await installFixture(page, home)
    await page.goto(new URL(home.path, base).href)
    await home.sentinel(page).waitFor({ state: 'visible' })
    assert.ok(await page.evaluate((type) => matchMedia(`(pointer: ${type})`).matches, pointer), `${label}: pointer fixture mismatch`)
    const bar = page.locator('.sidebar-top')
    assert.equal((await bar.boundingBox())?.height, 60, `${label}: .sidebar-top must be exactly 60px high`)
    const targets = []
    for (const name of ['go to a page or search', 'agent dock', 'open menu']) {
      const box = await button(bar, name).boundingBox()
      assert.ok(box, `${label}: ${name} must be visible`)
      assert.deepEqual([box.width, box.height], [44, 44], `${label}: ${name} must be exactly 44x44px`)
      for (const other of targets) {
        const overlaps = box.x < other.x + other.width && other.x < box.x + box.width &&
          box.y < other.y + other.height && other.y < box.y + box.height
        assert.ok(!overlaps, `${label}: ${name} overlaps ${other.name}`)
      }
      targets.push({ name, ...box })
    }
  } finally {
    await context.close()
  }
}

for (const [browserName, browserType] of browsers) {
  const browser = await browserType.launch()
  try {
    await assertRouteWidths(browser, browserName, base)
    if (process.env.SWEEP_WIDTH_ONLY === '1') continue

    for (const pointer of ['fine', 'coarse']) await assertMobileTopBar(browser, browserName, pointer)
    await replayHistoryRestore(browser, browserName)
    await replayEmptySearchRetry(browser)
    await replayPopupTab(browser, browserName === 'webkit' ? 'Alt+Tab' : 'Tab')
    await replayPaletteOverPopup(browser)
    await replaySameValue(browser)
    for (const matrix of matrices.slice(0, 2)) await replayDismissPress(browser, browserName, matrix)
    for (const matrix of matrices) for (const colorScheme of themes) for (const fixture of fixtures) {
      const context = await browser.newContext({ viewport: matrix.viewport, colorScheme, hasTouch: matrix.coarse, isMobile: matrix.coarse, serviceWorkers: 'block' })
      if (matrix.platform) await context.addInitScript((platform) => Object.defineProperty(navigator, 'platform', { value: platform }), matrix.platform)
      const page = await context.newPage()
      const errors = []
      page.on('console', (message) => message.type() === 'error' && errors.push(`console: ${message.text()}`))
      page.on('pageerror', (error) => errors.push(`page: ${error.message}`))
      await installFixture(page, fixture)
      if (fixture.label === 'pages') await page.addInitScript(() => { if (window === window.top) localStorage.setItem('nm:pages:view', 'list') })
      await page.goto(new URL(fixture.path, base).href)
      const coarse = await page.evaluate(() => matchMedia('(pointer: coarse)').matches)
      assert.equal(coarse, matrix.coarse, `${browserName} ${matrix.name}: pointer fixture mismatch`)
      const label = `${browserName} ${matrix.name} ${colorScheme} ${fixture.label}`
      matrixCases++
      await exercise(page, fixture, matrix, label, browserName === 'webkit' ? 'Alt+Tab' : 'Tab', browserName !== 'webkit' || !matrix.coarse)
      if (['tasks', 'pages'].includes(fixture.label)) await exerciseFilters(page, fixture.label)
      if (fixture.label === 'pages') await exercisePublication(page, matrix)
      if (fixture.label === 'artifacts') await exerciseArtifacts(page)
      if (fixture.label === 'artifact detail') await exerciseViewer(page, matrix)
      if (fixture.label === 'tasks') await exerciseProject(page, matrix, errors)
      assert.deepEqual(errors, [], `${label}: browser errors`)
      await context.close()
    }

    const failureContext = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', serviceWorkers: 'block' })
    const failurePage = await failureContext.newPage()
    await installFixture(failurePage, {
      responses: { '/api/services': { checked_at: now, error: 'fixture failure', revision: 'ux-shell-revision', storage: { data: null, artifacts: null, shared: null }, services: [] } },
    })
    await failurePage.goto(new URL('/', base).href)
    await failurePage.getByRole('alert').waitFor()
    assert.match(await failurePage.getByRole('alert').innerText(), /fixture failure/, `${browserName}: failed API state was not visible`)
    await failurePage.emulateMedia({ reducedMotion: 'reduce' })
    const palette = modal(failurePage, 'go to a page or search')
    const search = button(failurePage, 'go to a page or search')
    await search.click()
    assert.equal(await palette.evaluate((node) => getComputedStyle(node).transitionDuration), '0s')
    await failurePage.keyboard.press('Escape')
    await focused(search)
    await inspect(failurePage, `${browserName} desktop light failed API`, 40, browserName === 'webkit' ? 'Alt+Tab' : 'Tab')
    await failureContext.close()
  } finally {
    await browser.close()
  }
}

if (process.env.SWEEP_WIDTH_ONLY !== '1') {
const smallestWidth = Math.min(...inventory.map(({ width }) => width))
const smallestHeight = Math.min(...inventory.map(({ height }) => height))
const tightestBrand = brands.reduce((least, brand) => brand.slack < least.slack ? brand : least)
console.log(`PASS interaction sweep: ${matrixCases} route/browser/viewport/theme cases, ${stateCount} loaded/conditional states, ${inventory.length} primitive instances`)
console.log(`targets: ${smallestWidth.toFixed(2)}px minimum width, ${smallestHeight.toFixed(2)}px minimum height`)
console.log(`expanded desktop brand: ${tightestBrand.slack.toFixed(2)}px slack before the next control, ${tightestBrand.text}px neenmachine label (${tightestBrand.label})`)
console.log(`minimum sidebar: ${minimumSidebar.length} cases at ${minimumSidebar[0].width}px, ${Math.round(minimumSidebar.reduce((sum, { ms }) => sum + ms, 0))}ms added`)
console.log(`scroll containment: ${containment.length}/${matrixCases} routes kept the document at the viewport height`)
}
