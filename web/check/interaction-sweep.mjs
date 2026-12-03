// Public-interface interaction sweep. Run `bun run test:interactions http://<built-vite-preview>`.
import assert from 'node:assert/strict'
import { writeFile } from 'node:fs/promises'
import { performance } from 'node:perf_hooks'

const { chromium, webkit, devices } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
assert.ok(base, 'usage: bun run test:interactions http://<built-vite-preview>')
const inventoryPath = process.env.INVENTORY
const now = '2026-12-03T12:00:00Z'
const author = { name: 'ux-test-zeta', login: null }
const audit = { created_at: now, updated_at: now, created_by: author, updated_by: author }
const project = { id: 'a'.repeat(32), key: 'NM', name: 'ux-test-project', description: '', archived: false, version: 1,
  ticket_count: 1, open_ticket_count: 1, doc_count: 0, arc_count: 1, ...audit }
const arcRef = { id: 'c'.repeat(32), title: 'ux-test-arc', status: 'active' }
const arc = { ...arcRef, description: 'deterministic arc', version: 1, progress: { done: 0, total: 1 },
  project: { id: project.id, key: project.key, name: project.name }, ...audit }
const ticketSummary = { id: 'b'.repeat(32), key: 'NM-1', number: 1, title: 'ux-test-ticket', status: 'todo', priority: 'high',
  labels: ['ux-test-label'], comment_count: 0, version: 1, created_at: now, updated_at: now,
  project: { id: project.id, key: project.key, name: project.name }, arc: arcRef }
const ticket = { ...ticketSummary, ...audit, body: 'deterministic body', links: [] }
const folderPath = [
  { id: 'folder-a', name: 'a', parent_id: null, created_at: now },
  { id: 'folder-b', name: 'ux-test-reports', parent_id: 'folder-a', created_at: now },
]
const file = { id: 'sample', name: 'x', kind: 'text', mime: 'text/plain', size: 7, sha256: '0'.repeat(64), created_at: now,
  folder_id: 'folder-b', folder_path: folderPath, raw_url: '/artifacts/api/files/sample/raw', download_url: '/artifacts/api/files/sample/raw?download=1' }
const pageRecord = { id: 'd'.repeat(32), title: 'ux-test-page', url: 'about:blank', updated_at: now, size: 10, file_count: 1 }
const activityEvent = { id: 1, source: 'neenmachine', kind: 'artifact_uploaded', title: 'ux-test-uploaded x', url: null, occurred_at: now }
const message = { id: 'e'.repeat(32), from: 'ux-test-mini/project/zeta', to: 'ux-test-air/project/henry', title: 'ux-test-message', body: 'deterministic relay body',
  kind: 'info', in_reply_to: null, from_session_id: '1'.repeat(32), to_session_id: '2'.repeat(32), delivery_state: 'acknowledged',
  acknowledged_at: now, created_at: now, expires_at: '2026-12-04T12:00:00Z' }
const machine = { id: 'f'.repeat(32), slug: 'ux-test-machine', created_at: now, revoked_at: null }
const join = { id: '3'.repeat(32), machine_id: machine.id, address: 'ux-test-mini/project/zeta', session_id: '4'.repeat(32),
  lease_expires_at: '2026-12-04T12:00:00Z', state: 'active' }
const pageOf = (items) => ({ items, total: items.length, limit: 50, offset: 0 })
const cursorPage = (items) => ({ items, next_cursor: null })

async function stub(route) {
  const request = route.request()
  if (!['GET', 'HEAD'].includes(request.method())) return route.abort()
  const url = new URL(request.url())
  const path = url.pathname
  if (path === file.raw_url) return route.fulfill({ body: 'ux test\n', contentType: 'text/plain' })
  if (path === '/api/services') return route.fulfill({ json: { checked_at: now, error: null, revision: 'ux-test-revision',
    storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true },
    services: [{ name: 'artifacts', route: '/artifacts', health: { state: 'up', latency_ms: 2, detail: null }, schedule: [] }] } })
  if (path === '/hello/api/status') return route.fulfill({ json: { server_time: now, last_run: null } })
  if (path === '/activity/api/sources') return route.fulfill({ json: { sources: [{ name: 'neenmachine', status: 'ok', last_polled_at: now }], kinds: { neenmachine: ['artifact_uploaded'] } } })
  if (path === '/activity/api/events') return route.fulfill({ json: { events: [activityEvent], next: null } })
  if (path === '/activity/api/events/1/detail') return route.fulfill({ json: { event: activityEvent, error: null, detail: { type: 'neenmachine', artifact_id: file.id } } })
  if (path === '/artifacts/api/limits') return route.fulfill({ json: { max_bytes: 1048576 } })
  if (path === '/artifacts/api/files') {
    const folder = url.searchParams.get('folder')
    const depth = folderPath.findIndex(({ id }) => id === folder) + 1
    const folders = folder ? [] : [folderPath[0]]
    return route.fulfill({ json: { path: folderPath.slice(0, depth), folders, items: folder === 'folder-b' ? [file] : [], total: folder === 'folder-b' ? 1 : 0 } })
  }
  if (path === '/artifacts/api/files/sample') return route.fulfill({ json: file })
  if (path === '/artifacts/api/pages') return route.fulfill({ json: [pageRecord] })
  if (path.startsWith('/relay/api/admin/messages')) return route.fulfill({ json: cursorPage([message]) })
  if (path.startsWith('/relay/api/admin/joins')) return route.fulfill({ json: cursorPage([join]) })
  if (path.startsWith('/relay/api/admin/machines')) return route.fulfill({ json: cursorPage([machine]) })
  if (path.startsWith('/relay/api/admin/tokens')) return route.fulfill({ json: cursorPage([]) })
  if (path === '/tasks/api/projects') return route.fulfill({ json: pageOf([project]) })
  if (path === '/tasks/api/tickets') return route.fulfill({ json: pageOf([ticketSummary]) })
  if (path === '/tasks/api/tickets/NM-1') return route.fulfill({ json: ticket })
  if (path === '/tasks/api/projects/NM/arcs') return route.fulfill({ json: pageOf([arc]) })
  if (path === '/tasks/api/projects/NM') return route.fulfill({ json: project })
  return route.fulfill({ json: {} })
}

const interactive = 'a[href], button, input:not([type="hidden"]), select, textarea, summary, [role="button"], [role="option"], [role="tab"], [role="listbox"], [role="separator"], [tabindex]:not([tabindex="-1"])'
const routeCases = [
  ['home', '/'], ['activity', '/activity?id=1'], ['artifacts', '/artifacts?folder=folder-b&id=sample'],
  ['artifact detail', '/artifacts/sample'], ['hello', '/hello'], ['pages', `/pages?id=${pageRecord.id}`],
  ['relay conversations', '/relay'], ['relay joins', `/relay?view=joins&id=${join.id}`],
  ['relay machines', `/relay?view=machines&id=${machine.id}`], ['tasks', '/tasks?project=NM&id=NM-1'],
  ['not found', '/ux-test-not-found'],
]

async function inspect(page, label, minimum) {
  await page.locator('main').waitFor()
  await page.waitForLoadState('networkidle')
  const result = await page.locator(interactive).evaluateAll((nodes, { label, minimum }) => {
    const modal = document.querySelector('dialog:modal')
    const visible = (node) => {
      const style = getComputedStyle(node)
      return (!modal || modal.contains(node)) && style.visibility !== 'hidden' && style.display !== 'none' && node.getClientRects().length > 0
    }
    const name = (node) => node.getAttribute('aria-label') || node.getAttribute('title') || node.textContent?.trim().replace(/\s+/g, ' ').slice(0, 80) || node.tagName.toLowerCase()
    const selector = (node) => {
      const parts = []
      for (let at = node; at && at !== document.body; at = at.parentElement) {
        let part = at.tagName.toLowerCase()
        if (at.id) part += `#${at.id}`
        else if (at.classList.length) part += `.${[...at.classList].slice(0, 2).join('.')}`
        parts.unshift(part)
      }
      return parts.join(' > ')
    }
    const inventory = []
    const failures = []
    for (const node of nodes.filter(visible)) {
      const rect = node.getBoundingClientRect()
      const role = node.getAttribute('role') || node.tagName.toLowerCase()
      const item = { route: label, selector: selector(node), role, name: name(node), width: +rect.width.toFixed(2), height: +rect.height.toFixed(2) }
      inventory.push(item)
      const style = getComputedStyle(node)
      const top = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2)
      const hitTestable = style.pointerEvents !== 'none' && !!top && (node === top || node.contains(top))
      const isContainer = role === 'separator' || role === 'listbox' || node.matches('pre[tabindex], [role="region"]') || (node instanceof HTMLInputElement && ['radio', 'file'].includes(node.type) && (style.opacity === '0' || node.hidden))
      const isInlineContent = node.matches('.markdown a, .event-detail p a:not(.button), .tasks-links a')
      if (hitTestable && !isContainer && !isInlineContent && (rect.width + .01 < minimum || rect.height + .01 < minimum)) failures.push(item)
    }
    return { inventory, failures }
  }, { label, minimum })
  assert.deepEqual(result.failures, [], `${label}: interactive boxes below ${minimum}px:\n${JSON.stringify(result.failures, null, 2)}`)

  const overlaps = await page.locator(interactive).evaluateAll((nodes) => {
    const modal = document.querySelector('dialog:modal')
    const actions = nodes.filter(node => {
      if ((modal && !modal.contains(node)) || !node.getClientRects().length || node.matches('[role="separator"], [role="listbox"], [role="region"], pre[tabindex], input[type="radio"], input[type="file"], .markdown a, .event-detail p a:not(.button), .tasks-links a')) return false
      const rect = node.getBoundingClientRect(), top = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2)
      return !!top && (node === top || node.contains(top))
    })
    const failures = []
    for (let i = 0; i < actions.length; i++) for (let j = i + 1; j < actions.length; j++) {
      const a = actions[i].getBoundingClientRect(), b = actions[j].getBoundingClientRect()
      const width = Math.min(a.right, b.right) - Math.max(a.left, b.left)
      const height = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top)
      if (width > .5 && height > .5 && !actions[i].contains(actions[j]) && !actions[j].contains(actions[i])) {
        failures.push([
          actions[i].getAttribute('aria-label') || actions[i].getAttribute('title') || actions[i].textContent?.trim(),
          actions[j].getAttribute('aria-label') || actions[j].getAttribute('title') || actions[j].textContent?.trim(),
          actions[i].outerHTML.slice(0, 180), actions[j].outerHTML.slice(0, 180), +width.toFixed(2), +height.toFixed(2),
        ])
      }
    }
    return failures
  })
  assert.deepEqual(overlaps, [], `${label}: overlapping hit regions: ${JSON.stringify(overlaps)}`)
  return result.inventory
}

async function checkFocus(page, label) {
  // Programmatic focus after keyboard input avoids WebKit's macOS "tab through controls" preference.
  await page.keyboard.press('Tab')
  const candidates = page.locator('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])')
  let checked = 0
  for (let index = 0; index < Math.min(await candidates.count(), 160); index++) {
    const candidate = candidates.nth(index)
    if (!await candidate.evaluate((node) => {
      const modal = document.querySelector('dialog:modal')
      const style = getComputedStyle(node)
      return (!modal || modal.contains(node)) && style.visibility !== 'hidden' && style.display !== 'none' && node.getClientRects().length > 0
    })) continue
    await candidate.focus()
    const result = await page.evaluate(() => {
      const active = document.activeElement
      if (!(active instanceof HTMLElement) || active === document.body) return null
      const key = `${active.tagName}:${active.getAttribute('aria-label') || active.textContent?.trim().slice(0, 50)}`
      let owner = active
      while (owner && getComputedStyle(owner).outlineStyle === 'none') owner = owner.parentElement
      if (!owner) return { key, failure: 'no visible focus ring owner' }
      const style = getComputedStyle(owner)
      const width = parseFloat(style.outlineWidth), offset = parseFloat(style.outlineOffset)
      if (width !== 2 || offset !== 1) return { key, failure: `ring is ${width}px + ${offset}px offset` }
      const ring = owner.getBoundingClientRect()
      const spread = width + offset
      for (let ancestor = owner.parentElement; ancestor; ancestor = ancestor.parentElement) {
        const overflow = getComputedStyle(ancestor)
        if ([overflow.overflowX, overflow.overflowY].some(value => ['auto', 'scroll', 'hidden', 'clip'].includes(value))) {
          const box = ancestor.getBoundingClientRect()
          if (ring.left - spread < box.left - .5 || ring.right + spread > box.right + .5 || ring.top - spread < box.top - .5 || ring.bottom + spread > box.bottom + .5) {
            return { key, failure: `ring ${[ring.left, ring.top, ring.right, ring.bottom].map(Math.round)} clipped by ${ancestor.className || ancestor.tagName} ${[box.left, box.top, box.right, box.bottom].map(Math.round)}` }
          }
        }
        if (overflow.position === 'fixed') break
      }
      return { key, failure: null }
    })
    if (!result) continue
    checked++
    assert.equal(result.failure, null, `${label}: ${result.key}: ${result.failure}`)
  }
  assert.ok(checked > 0, `${label}: focus sweep found no controls`)
}
const started = performance.now()
const inventory = []
for (const [engineName, engine] of Object.entries({ chromium, webkit })) {
  const browser = await engine.launch()
  try {
    for (const [width, height, coarse] of [[1440, 900, false], [390, 844, true], [320, 844, true]]) {
      for (const colorScheme of ['light', 'dark']) {
        const profile = coarse ? devices['iPhone 13'] : {}
        const context = await browser.newContext({ ...profile, viewport: { width, height }, colorScheme, serviceWorkers: 'block' })
        await context.route('**/api/**', stub)
        const page = await context.newPage()
        for (const [name, route] of routeCases) {
          await page.goto(`${base}${route}`)
          const label = `${engineName} ${width} ${colorScheme} ${name}`
          inventory.push(...await inspect(page, label, coarse ? 44 : 40))
          await checkFocus(page, label)
        }
        await page.goto(`${base}/artifacts?folder=folder-b&id=sample`)
        await page.goto(base)
        await page.getByRole('button', { name: 'go to a page or search' }).click()
        await page.getByRole('dialog', { name: 'go to a page or search' }).waitFor()
        inventory.push(...await inspect(page, `${engineName} ${width} ${colorScheme} palette`, coarse ? 44 : 40))
        await context.close()
      }
    }
  } finally { await browser.close() }
}

// A 1440×900 display at 200% exposes a 720×450 CSS-pixel viewport.
const browser = await chromium.launch()
try {
  const context = await browser.newContext({ viewport: { width: 720, height: 450 }, deviceScaleFactor: 2, serviceWorkers: 'block' })
  await context.route('**/api/**', stub)
  const page = await context.newPage()
  await page.goto(`${base}/artifacts?folder=folder-b&id=sample`)
  inventory.push(...await inspect(page, 'chromium 1440 200% artifacts', 40))
  await checkFocus(page, 'chromium 1440 200% artifacts')
  await context.close()
} finally { await browser.close() }

if (inventoryPath) await writeFile(inventoryPath, `${JSON.stringify(inventory, null, 2)}\n`)
console.log(`PASS interaction sweep: ${inventory.length} visible interactive instances in ${((performance.now() - started) / 1000).toFixed(1)}s`)
