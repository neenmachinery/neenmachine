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
    if (url.pathname === '/tasks/api/tickets' && url.searchParams.get('label') === 'long typed draft that should not vanish') {
      return route.fulfill({ status: 422, json: { detail: 'label: String should match pattern ^[a-z0-9][a-z0-9_-]{0,31}$', code: 'invalid_request' } })
    }
    if (!(url.pathname in fixture.responses)) {
      assert.ok(!url.pathname.includes('/api/') && url.pathname !== '/api/services', `missing fixture for ${url.pathname}`)
      return route.continue()
    }
    assert.equal(request.method(), 'GET', `unexpected mutation ${request.method()} ${url.pathname}`)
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

async function inspectNativeTaskFilters(page, label, widths) {
  const original = page.viewportSize()
  const failures = []
  for (const width of widths) {
    await page.setViewportSize({ width, height: original.height })
    const result = await page.getByRole('search', { name: 'tickets' }).locator('button, input, select, textarea, a[href]').evaluateAll((nodes) => {
      const visible = (node) => {
        const style = getComputedStyle(node)
        return style.display !== 'none' && style.visibility !== 'hidden' && node.getClientRects().length > 0
      }
      const controls = nodes.filter(visible).map((node) => {
        const rect = node.getBoundingClientRect()
        const name = node.getAttribute('aria-label') || node.getAttribute('title') || node.textContent?.trim().replace(/\s+/g, ' ').slice(0, 60) || node.tagName.toLowerCase()
        return { node, name, rect }
      })
      const failures = []
      for (const control of controls) {
        if (control.rect.width + .01 < 44 || control.rect.height + .01 < 44) failures.push(`${control.name}: ${control.rect.width.toFixed(1)}×${control.rect.height.toFixed(1)} below 44`)
        const top = document.elementFromPoint(control.rect.left + control.rect.width / 2, control.rect.top + control.rect.height / 2)
        if (top && top !== control.node && !control.node.contains(top) && !top.contains(control.node)) failures.push(`${control.name}: center covered by ${top.tagName}.${top.className}`)
      }
      for (let left = 0; left < controls.length; left++) for (let right = left + 1; right < controls.length; right++) {
        const a = controls[left]
        const b = controls[right]
        const overlapX = Math.min(a.rect.right, b.rect.right) - Math.max(a.rect.left, b.rect.left)
        const overlapY = Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top)
        if (overlapX > .01 && overlapY > .01) failures.push(`${a.name}: overlaps ${b.name} by ${overlapX.toFixed(1)}×${overlapY.toFixed(1)}`)
      }
      const project = controls.find(({ node }) => node.getAttribute('aria-label') === 'all active projects')?.node
      const value = project?.querySelector('.filter-value')
      if (!project) failures.push('project filter accessible name is not all active projects')
      if (value?.textContent !== 'live') failures.push(`project filter visible value is ${value?.textContent ?? 'missing'}, not live`)
      if (value) {
        const box = value.getBoundingClientRect()
        const range = document.createRange()
        range.selectNodeContents(value)
        const text = range.getBoundingClientRect()
        if (text.left < box.left - .01 || text.right > box.right + .01) failures.push(`project filter visible value is truncated (${text.width.toFixed(2)}/${box.width.toFixed(2)})`)
      }
      return failures
    })
    failures.push(...result.map((failure) => `${width}px ${failure}`))
  }
  await page.setViewportSize(original)
  assert.deepEqual(failures, [], `${label}: native task filter targets`)
}

async function checkInvalidTaskLabel(page, fixture, errors, label, phone) {
  const invalid = 'long typed draft that should not vanish'
  const requests = []
  const failures = []
  page.on('request', (request) => {
    const url = new URL(request.url())
    if (url.pathname === '/tasks/api/tickets' && url.searchParams.get('label') === invalid) requests.push(url.pathname + url.search)
  })
  page.on('response', (response) => {
    if (response.status() >= 400 && response.status() < 500) failures.push(`${response.status()} ${new URL(response.url()).pathname}`)
  })

  const projectFilter = page.getByRole('button', { name: 'all active projects', exact: true })
  assert.equal(await projectFilter.locator('.filter-value').textContent(), 'live', `${label}: desktop project filter copy`)

  const field = page.getByRole('searchbox', { name: 'label' })
  await field.fill(invalid)
  await field.press('Enter')
  await Promise.race([
    page.getByText('use 1–32 letters, numbers, underscores, or hyphens; start with a letter or number.', { exact: true }).waitFor(),
    page.getByText('cannot reach this service. check the connection, then retry.', { exact: true }).waitFor(),
  ])

  const fieldPresent = await field.count() > 0
  const describedBy = fieldPresent ? await field.getAttribute('aria-describedby') : null
  const result = {
    requests,
    failures,
    consoleErrors: errors.slice(),
    url: new URL(page.url()).search,
    filterVisible: await page.getByRole('search', { name: 'tickets' }).isVisible().catch(() => false),
    value: fieldPresent ? await field.inputValue() : null,
    error: describedBy ? await page.locator(`#${describedBy}`).textContent() : null,
    contentVisible: await fixture.sentinel(page).isVisible().catch(() => false),
  }
  assert.deepEqual(result, {
    requests: [], failures: [], consoleErrors: [], url: '', filterVisible: true, value: invalid,
    error: 'use 1–32 letters, numbers, underscores, or hyphens; start with a letter or number.', contentVisible: true,
  }, `${label}: invalid task label stays a field draft`)
  if (phone) await inspectNativeTaskFilters(page, label, [390, 320])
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

async function exercise(page, fixture, matrix, label, tabKey, errors, realWheel) {
  await fixture.sentinel(page).waitFor({ state: 'visible' })
  if (fixture.label === 'tasks') await checkInvalidTaskLabel(page, fixture, errors, label, matrix.coarse)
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

for (const [browserName, browserType] of browsers) {
  const browser = await browserType.launch()
  try {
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
      await exercise(
        page, fixture, matrix, label, browserName === 'webkit' ? 'Alt+Tab' : 'Tab', errors,
        browserName !== 'webkit' || !matrix.coarse,
      )
      assert.deepEqual(errors, [], `${label}: browser errors`)
      await context.close()
    }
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
