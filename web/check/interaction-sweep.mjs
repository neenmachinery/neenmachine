import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.ok(base, 'usage: bun run test:interactions http://127.0.0.1:<port>')

const now = '2026-12-03T12:00:00Z'
const fixtures = [{
  label: 'home shell',
  path: '/',
  sentinel: (page) => page.getByText('ux-shell-service', { exact: true }),
  responses: {
    '/api/services': {
      checked_at: now,
      error: null,
      revision: 'ux-shell-revision',
      storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true },
      services: [{ name: 'ux-shell-service', route: '/ux-shell', health: { state: 'up', latency_ms: 2, detail: null }, schedule: [] }],
    },
  },
}]

const matrices = [
  { name: 'desktop', viewport: { width: 1440, height: 900 }, minimum: 40, coarse: false },
  { name: 'phone', viewport: { width: 390, height: 844 }, minimum: 44, coarse: true },
]
const themes = ['light', 'dark']
const browsers = [['chromium', chromium], ['webkit', webkit]]
const inventory = []

async function installFixture(page, fixture) {
  await page.route('**/*', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.origin !== new URL(base).origin || !url.pathname.startsWith('/api/')) return route.continue()
    assert.equal(request.method(), 'GET', `unexpected mutation ${request.method()} ${url.pathname}`)
    assert.ok(url.pathname in fixture.responses, `missing fixture for ${url.pathname}`)
    await route.fulfill({ json: fixture.responses[url.pathname] })
  })
}

async function inspect(page, label, minimum, tabKey) {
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

async function exercise(page, fixture, matrix, label, tabKey) {
  await fixture.sentinel(page).waitFor({ state: 'visible' })
  await inspect(page, `${label} loaded`, matrix.minimum, tabKey)

  await page.getByRole('button', { name: 'go to a page or search' }).click()
  await page.getByRole('dialog', { name: 'go to a page or search' }).waitFor()
  await page.getByRole('option', { name: /home/ }).waitFor()
  await inspect(page, `${label} command palette`, matrix.minimum, tabKey)
  await page.keyboard.press('Escape')

  if (matrix.coarse) {
    await page.getByRole('button', { name: 'open menu' }).click()
    await page.getByRole('navigation', { name: 'pages' }).getByRole('link', { name: 'tasks' }).waitFor()
    await inspect(page, `${label} navigation menu`, matrix.minimum, tabKey)
  } else {
    await page.getByRole('button', { name: 'keyboard shortcuts' }).click()
    await page.getByRole('dialog', { name: 'keyboard shortcuts' }).waitFor()
    await inspect(page, `${label} shortcuts menu`, matrix.minimum, tabKey)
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
      await exercise(page, fixture, matrix, label, browserName === 'webkit' ? 'Alt+Tab' : 'Tab')
      assert.deepEqual(errors, [], `${label}: browser errors`)
      await context.close()
    }
  } finally {
    await browser.close()
  }
}

console.log(`PASS interaction sweep: 8 matrix cases, 24 loaded/conditional states, ${inventory.length} primitive instances`)
