import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.ok(base, 'usage: bun run test:interactions http://127.0.0.1:<port>')

const now = '2026-12-03T12:00:00Z'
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
const fixtures = [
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
    label: 'artifacts', path: '/artifacts', sentinel: (page) => page.getByText(artifact.name, { exact: true }),
    responses: {
      '/artifacts/api/files': { folders: [], path: [], items: [artifact], total: 1 },
      '/artifacts/api/limits': { max_bytes: 2_000_000 },
    },
  },
  {
    label: 'hello', path: '/hello', sentinel: (page) => page.getByText('hello from neenmachine.', { exact: true }),
    responses: { '/hello/api/status': { server_time: now, last_run: null } },
  },
  {
    label: 'pages', path: '/pages', sentinel: (page) => page.getByText('ux route page', { exact: true }),
    responses: {
      '/artifacts/api/pages': [{ id: 'ux-page-id', title: 'ux route page', url: 'https://pages.invalid/p/ux', updated_at: now, size: 128, file_count: 1 }],
    },
  },
  {
    label: 'relay', path: '/relay', sentinel: (page) => page.getByText('no messages in the last 24 hours. messages appear here when a joined agent sends one.', { exact: true }),
    responses: { '/relay/api/admin/messages': { items: [], next_cursor: null } },
  },
  {
    label: 'tasks', path: '/tasks', sentinel: (page) => page.getByText('ux route ticket 1', { exact: true }),
    responses: {
      '/tasks/api/projects': { ...emptyPage, items: [taskProject], total: 1 },
      '/tasks/api/tickets': { ...emptyPage, items: taskTickets, total: taskTickets.length },
    },
  },
  {
    label: 'artifact detail', path: '/artifacts/ux-artifact-id', sentinel: (page) => page.getByRole('heading', { name: artifact.name, exact: true }),
    responses: { '/artifacts/api/files/ux-artifact-id': artifact },
  },
  {
    label: 'not found', path: '/ux-sweep-not-found', sentinel: (page) => page.getByRole('heading', { name: 'not found', exact: true }),
    responses: {},
  },
]

const matrices = [
  { name: 'desktop', viewport: { width: 1440, height: 900 }, minimum: 40, coarse: false },
  { name: 'phone', viewport: { width: 390, height: 844 }, minimum: 44, coarse: true },
  { name: 'narrow phone', viewport: { width: 320, height: 844 }, minimum: 44, coarse: true },
]
const themes = ['light', 'dark']
const browsers = [['chromium', chromium], ['webkit', webkit]]
const inventory = []
const brands = []
const containment = []
let matrixCases = 0
let stateCount = 0

async function installFixture(page, fixture) {
  await page.route('**/*', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== new URL(base).origin) return route.continue()
    if (!(url.pathname in fixture.responses)) {
      assert.ok(!url.pathname.includes('/api/') && url.pathname !== '/api/services', `missing fixture for ${url.pathname}`)
      return route.continue()
    }
    assert.equal(request.method(), 'GET', `unexpected mutation ${request.method()} ${url.pathname}`)
    if (url.pathname === '/api/services') await new Promise((resolve) => setTimeout(resolve, 75))
    await route.fulfill({ json: fixture.responses[url.pathname] })
  })
}

async function inspect(page, label, minimum, tabKey) {
  stateCount++
  const items = await page.locator('[data-ui]').evaluateAll((nodes, { label, minimum }) => {
    const modal = document.querySelector('dialog:modal')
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
  containment.push({ label, scrollers: scrollers.map(({ name }) => name), ...size })
}

async function exercise(page, fixture, matrix, label, tabKey, realWheel) {
  await fixture.sentinel(page).waitFor({ state: 'visible' })
  if (!matrix.coarse) {
    const brand = await page.locator('.brand .nav-label').evaluate((node) => ({ width: node.clientWidth, fullWidth: node.scrollWidth }))
    assert.ok(brand.width + .01 >= brand.fullWidth, `${label}: neenmachine brand is clipped`)
    brands.push({ label, ...brand })
  }
  await inspect(page, `${label} loaded`, matrix.minimum, tabKey)
  await assertScrollContainment(page, label, realWheel)

  await page.getByRole('button', { name: 'go to a page or search' }).click()
  await page.getByRole('dialog', { name: 'go to a page or search' }).waitFor()
  await page.getByRole('option', { name: /home/ }).waitFor()
  await inspect(page, `${label} command palette`, matrix.minimum, tabKey)
  await page.keyboard.press('Escape')
  await page.getByRole('dialog', { name: 'go to a page or search' }).waitFor({ state: 'hidden' })

  if (matrix.coarse) {
    await page.getByRole('button', { name: 'open menu' }).click()
    await page.getByRole('navigation', { name: 'pages' }).getByRole('link', { name: 'tasks' }).waitFor()
    await inspect(page, `${label} navigation menu`, matrix.minimum, tabKey)
    await page.keyboard.press('Escape')
  } else {
    await page.getByRole('button', { name: 'keyboard shortcuts' }).click()
    await page.getByRole('dialog', { name: 'keyboard shortcuts' }).waitFor()
    await inspect(page, `${label} shortcuts menu`, matrix.minimum, tabKey)
    await page.keyboard.press('Escape')

    await page.evaluate(() => localStorage.setItem('nm.sidebar-collapsed', '1'))
    await page.reload()
    await fixture.sentinel(page).waitFor({ state: 'visible' })
    assert.equal(await page.evaluate(() => localStorage.getItem('nm.sidebar-collapsed')), '1', `${label}: collapsed state was not persisted`)
    await page.locator('.app.collapsed').waitFor()
    await inspect(page, `${label} persisted collapsed shell`, matrix.minimum, tabKey)
  }
}

// NM-24/R6 (f07): the docs project popup must not send Tab focus to the page body.
async function replayPopupTab(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
  try {
    const page = await context.newPage()
    await installFixture(page, fixtures.find(({ label }) => label === 'tasks'))
    await page.goto(new URL('/tasks?view=docs', base).href)
    const name = 'project choose a project'
    await page.getByRole('combobox', { name, exact: true }).or(page.getByRole('button', { name, exact: true })).click()
    const popup = page.getByRole('listbox')
    await popup.waitFor({ timeout: 5000 })
    await page.keyboard.press('Tab')
    await popup.waitFor({ state: 'hidden', timeout: 5000 })
    const focus = await page.evaluate(() => document.activeElement?.textContent?.trim() === 'browse projects'
      && document.activeElement?.getAttribute('href') === '/tasks?view=projects')
    assert.equal(focus, true, 'NM-24/R6: Tab must land on browse projects, the next tab stop after the project picker')
  } finally {
    await context.close()
  }
}

for (const [browserName, browserType] of browsers) {
  const browser = await browserType.launch()
  try {
    await replayPopupTab(browser)
    for (const matrix of matrices) for (const colorScheme of themes) for (const fixture of fixtures) {
      const context = await browser.newContext({ viewport: matrix.viewport, colorScheme, hasTouch: matrix.coarse, isMobile: matrix.coarse, serviceWorkers: 'block' })
      const page = await context.newPage()
      const errors = []
      page.on('console', (message) => message.type() === 'error' && errors.push(`console: ${message.text()}`))
      page.on('pageerror', (error) => errors.push(`page: ${error.message}`))
      await installFixture(page, fixture)
      await page.goto(new URL(fixture.path, base).href)
      const coarse = await page.evaluate(() => matchMedia('(pointer: coarse)').matches)
      assert.equal(coarse, matrix.coarse, `${browserName} ${matrix.name}: pointer fixture mismatch`)
      const label = `${browserName} ${matrix.name} ${colorScheme} ${fixture.label}`
      matrixCases++
      await exercise(page, fixture, matrix, label, browserName === 'webkit' ? 'Alt+Tab' : 'Tab', browserName !== 'webkit' || !matrix.coarse)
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
    await inspect(failurePage, `${browserName} desktop light failed API`, 40, browserName === 'webkit' ? 'Alt+Tab' : 'Tab')
    await failureContext.close()
  } finally {
    await browser.close()
  }
}

const smallestWidth = Math.min(...inventory.map(({ width }) => width))
const smallestHeight = Math.min(...inventory.map(({ height }) => height))
const narrowestBrand = Math.min(...brands.map(({ width }) => width))
const widestBrandText = Math.max(...brands.map(({ fullWidth }) => fullWidth))
console.log(`PASS interaction sweep: ${matrixCases} route/browser/viewport/theme cases, ${stateCount} loaded/conditional states, ${inventory.length} primitive instances`)
console.log(`targets: ${smallestWidth.toFixed(2)}px minimum width, ${smallestHeight.toFixed(2)}px minimum height`)
console.log(`expanded desktop brand: ${narrowestBrand}px available for ${widestBrandText}px neenmachine label`)
console.log(`scroll containment: ${containment.length}/${matrixCases} routes kept the document at the viewport height`)
