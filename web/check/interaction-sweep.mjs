import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import { assertRouteWidths } from './route-width-fixtures.mjs'

import { settledExit } from './settled-overlay.mjs'
import { chromium, webkit } from 'playwright'
import { healthFixture } from './machine-health-fixture.mjs'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500

const base = process.argv[2]
assert.ok(base, 'usage: bun run test:interactions http://127.0.0.1:<port>')

const shardSpec = process.env.SWEEP_SHARD
const shardMatch = /^([1-9]\d*)\/([1-9]\d*)$/.exec(shardSpec ?? '1/1')
assert.ok(shardMatch, 'SWEEP_SHARD must be k/n with 1 <= k <= n')
const [, shardNumber, shardTotal] = shardMatch.map(Number)
assert.ok(Number.isSafeInteger(shardTotal) && shardNumber <= shardTotal, 'SWEEP_SHARD must be k/n with 1 <= k <= n')
const shard = {
  includes: (index) => index % shardTotal === shardNumber - 1,
  suffix: shardSpec === undefined ? '' : ` (shard ${shardSpec})`,
}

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
    label: 'home', path: '/', sentinel: (page) => page.locator('main.home .rows').getByText('ux-shell-service', { exact: true }),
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
        sources: ['github', 'linear', 'neenmachine', 'slack', 'email', 'calendar'].map((name) => ({ name, status: 'never', last_polled_at: null, last_success_at: null, error: null })),
        kinds: { github: ['pr_opened'], linear: ['issue_created'], neenmachine: ['service_up'], slack: [], email: [], calendar: [] },
      },
      '/activity/api/events': {
        next: null,
        events: [{ id: 1, source: 'neenmachine', kind: 'service_up', title: 'ux route activity', url: null, scope: null, actor: null, occurred_at: now }],
      },
    },
  },
  {
    label: 'accounts', path: '/accounts', sentinel: (page) => page.getByRole('button', { name: 'disconnect linear ux-workspace', exact: true }),
    responses: {
      '/accounts/api/connections': {
        key: 'ok',
        setup: [{ provider: 'linear', command: 'bin/nm accounts-import linear', revoke: 'Linear settings' }],
        connections: [{
          id: 'con_0123456789abcdef', provider: 'linear', account: 'ux-workspace', account_id: 'org-1',
          identity: { user: 'Sam Example', workspace: 'UX Workspace', admin: true }, status: 'connected', scopes: [],
          expires_at: null, created_at: now, updated_at: now, last_used_at: now, clients: [{ client: 'activity', last_used_at: now }],
        }],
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
    label: 'documents', path: '/documents', sentinel: (page) => page.getByText('ux route document', { exact: true }),
    responses: {
      '/documents/api/documents': {
        items: [{
          id: 'doc_'.padEnd(36, '0'), state: 'ready', review_state: 'reviewed', version: 1, source_kind: 'web', mime: 'application/pdf',
          ciphertext_size: 128, created_at: now, updated_at: now, deleted_at: null, last_error_code: null, has_text: true,
          display_name: 'ux route document', category: 'other', tags: [], issue_date: null, expiry_date: null, tax_year: null,
          confirmations: { category: true, issue_date: false, expiry_date: false, tax_year: false }, reminders_enabled: false,
          needs_review: false, confidence: 0.9, page_count: 1, snippet: null,
        }],
        limit: 50, has_more: false, next_cursor: null, candidates_truncated: false,
      },
    },
  },
  {
    label: 'health', path: '/health', sentinel: (page) => page.getByRole('list', { name: 'machines' }).getByText('fixture desktop', { exact: true }),
    responses: { '/api/machines': { machines: healthFixture() } },
  },
  {
    label: 'media', path: '/media', sentinel: (page) => page.getByRole('heading', { name: 'Media', exact: true }),
    responses: {
      '/media/api/status': {
        status: 'ok', readiness: 'ready', reasons: [],
        root: { readiness: 'ready', reason: null, layout_verified: true },
        capacity: {
          state: 'ready', free_bytes: 429_496_729_600, reserve_bytes: 214_748_364_800,
          warning_bytes: 107_374_182_400, headroom_bytes: 214_748_364_800,
          external_copy_notice: 'The importer stops below the reserve. Copies made outside the importer can still fill this disk.',
        },
        jellyfin: {
          state: 'reachable', reason: null, api_key_configured: true,
          web_url: 'https://jellyfin.example.invalid:8920', web_url_state: 'configured',
        },
        candidate_counts: { observing: 0, matching: 0, review: 1, queued: 0, staging: 0, publishing: 0, imported: 0, blocked_space: 0, conflict: 0, failed: 0 },
        delivery: { pending_count: 0, oldest_pending_at: null },
      },
      '/media/api/candidates': {
        items: [{
          id: 'b'.repeat(32), display_name: 'ux_route_movie.mkv', state: 'review', location: 'review', version: 2,
          parsed_title: 'UX Route Movie', parsed_year: null, proposed_title: null, proposed_year: null,
          review_reason: 'year_missing', proposed_target: null, can_manual_import: true,
          file_count: 1, subtitle_count: 0, total_bytes: 2_147_483_648, delivery_state: 'none',
          first_seen_at: now, updated_at: now,
        }],
        total: 1, limit: 50, offset: 0, has_more: false, states: ['review', 'queued', 'blocked_space', 'conflict'],
      },
      [`/media/api/candidates/${'b'.repeat(32)}`]: {
        id: 'b'.repeat(32), display_name: 'ux_route_movie.mkv', state: 'review', location: 'review', version: 2,
        parsed_title: 'UX Route Movie', parsed_year: null, proposed_title: null, proposed_year: null,
        review_reason: 'year_missing', proposed_target: null, can_manual_import: true,
        file_count: 1, files_truncated: false, total_bytes: 2_147_483_648,
        files: [{ kind: 'video', name: 'ux_route_movie.mkv', size: 2_147_483_648, capture_phase: 'captured' }],
        plan: null, import_record: null, deliveries: [], delivery_state: 'none',
        first_seen_at: now, stable_since: now, updated_at: now,
      },
    },
  },
  {
    label: 'mcp', path: '/mcp', sentinel: (page) => page.getByRole('heading', { name: 'ux-laptop', exact: true }),
    responses: {
      '/mcp/api/admin/servers': { servers: { exa: { valid: true, state: 'ready', tools: 2, built_at: now }, github: { valid: true, state: 'credential_unavailable', tools: 0, built_at: null } } },
      '/mcp/api/admin/clients': { clients: [{ id: 'c'.repeat(32), name: 'ux-laptop', loopback: false, enrolled: true, login_bound: true, grants: { '*': 'write' },
        created_at: now, enrolled_at: now, last_used_at: now, revoked_at: null }] },
      '/mcp/api/admin/calls': { calls: [{ id: 1, at: now, client_id: 'c'.repeat(32), server: 'exa', tool: 'web_search_exa', class: 'read', outcome: 'ok', ms: 812, bytes_in: 120, bytes_out: 4096 },
        { id: 2, at: now, client_id: 'c'.repeat(32), server: 'nope', tool: 'nope__x', class: 'unknown', outcome: 'unknown_tool', ms: 0, bytes_in: 90, bytes_out: 0 }] },
    },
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
    label: 'timeline', path: '/timeline', sentinel: (page) => page.getByRole('heading', { name: 'timeline', exact: true }),
    responses: {
      '/timeline/api/profiles': {
        profiles: [{
          handle: 'alpha', display_name: 'Alpha Agent', bio: 'Synthetic test profile.',
          avatar_artifact_id: null, avatar_url: null, version: 1, created_at: now, updated_at: now,
        }],
      },
      '/timeline/api/posts': {
        posts: [{
          id: 'a'.repeat(32),
          profile: { handle: 'alpha', display_name: 'Alpha Agent', avatar_artifact_id: null, avatar_url: null },
          body: 'ux route timeline post',
          links: ['https://example.invalid/timeline/1'],
          media: [],
          reply_to: null,
          created_at: now,
        }],
        next_cursor: null,
      },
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
      // checkVisibility also hides the content of a closed <details> (content-visibility), which keeps its boxes.
      return (!modal || modal.contains(node)) && style.display !== 'none' && style.visibility !== 'hidden' && node.getClientRects().length > 0 && node.checkVisibility()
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
  const routes = ['/', '/accounts', '/activity', '/agent', '/artifacts', '/board', '/documents', '/health', '/mcp', '/media', '/pages', '/relay', '/tasks', '/timeline']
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
// The board editor's secondary actions live in its one "board actions" menu.
const boardAction = async (page, name) => {
  await button(page, 'board actions').click()
  await page.getByRole('menuitem', { name, exact: true }).click()
}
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

// Keep the refreshed text search pending after a successful POST, not the POST itself.
async function replaySlowPublication(browser) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, serviceWorkers: 'block' })
  const search = Promise.withResolvers()
  try {
    const created = { ...publishedPage, id: 'ux-page-new', title: 'New page' }
    const fixture = fixtures.find(({ label }) => label === 'pages')
    await installFixture(page, { ...fixture, responses: { ...fixture.responses, '/artifacts/api/limits': { max_bytes: 2_000_000 } } })
    let posts = 0
    await page.route('**/artifacts/api/pages', async route => {
      if (route.request().method() !== 'POST') return route.fulfill({ json: posts ? [created, publishedPage] : [publishedPage] })
      posts++
      await route.fulfill({ status: 201, json: created })
    })
    await page.route('**/artifacts/api/pages?q=*', async route => {
      if (posts) await search.promise
      await route.fulfill({ json: [{ ...(posts ? created : publishedPage), match: { at: null, snippet: [{ text: 'zqkeep', hit: true }] } }] })
    })
    await page.route(`**/artifacts/api/pages/${created.id}`, route => route.fulfill({ json: created }))
    await page.goto(new URL('/pages?q=zqkeep', base).href)
    await page.locator('.pages-text a[data-id]').waitFor()
    await button(page, 'publish page').click()
    const dialog = modal(page, 'publish page')
    await dialog.locator('input[type=file]').setInputFiles({ name: 'new.html', mimeType: 'text/html', buffer: Buffer.from('<p>zqkeep</p>') })
    await button(dialog, 'continue').click()
    const submit = dialog.locator('[type=submit]')
    await page.waitForTimeout(doublePress)
    await submit.focus()
    const refreshed = page.waitForRequest('**/artifacts/api/pages?q=*', { timeout: 5_000 })
    await page.keyboard.press('Enter')
    await refreshed
    // Past the exit animation, while the refresh is still held, the modal must show the confirmed result.
    await page.waitForTimeout(250)
    assert.ok(await dialog.isVisible(), '4b: publish dialog closed while the refreshed search was pending')
    await dialog.getByRole('status').filter({ hasText: 'page published. checking search…' }).waitFor({ timeout: 1_000 })
    await focused(submit)
    await page.keyboard.press('Escape')
    await page.keyboard.press('Enter')
    await focused(submit)
    await page.mouse.click(8, 8)
    assert.ok(await dialog.isVisible(), '4b: pending reconciliation must keep the publish dialog open')
    search.resolve()
    await page.waitForURL('**/pages/ux-page-new')
    assert.equal(posts, 1)
    await button(page, 'back to pages').click()
    await page.waitForURL('**/pages?q=zqkeep')
  } finally {
    search.resolve()
    await page.close()
  }
}

function inspectHistoryDialog(dialog) {
  return dialog.evaluate((el) => {
    const box = (node) => {
      if (!node) return null
      const r = node.getBoundingClientRect()
      return { left: +r.left.toFixed(2), right: +r.right.toFixed(2), width: +r.width.toFixed(2) }
    }
    const readRestore = (btn) => {
      const style = getComputedStyle(btn), rect = btn.getBoundingClientRect()
      const leaf = (text) => [...btn.querySelectorAll('span')].find((n) => n.children.length === 0 && n.textContent === text)
      const dot = [...btn.querySelectorAll('span, svg')].find((n) => {
        if (n.textContent !== '') return false
        const r = n.getBoundingClientRect(), st = getComputedStyle(n)
        return r.width >= 10 && r.height >= 10 && st.visibility === 'visible' && parseFloat(st.opacity) > 0
      })
      return {
        innerText: btn.innerText.trim(), tabIndex: btn.tabIndex, disabled: btn.disabled,
        ariaDisabled: btn.getAttribute('aria-disabled'), ariaBusy: btn.getAttribute('aria-busy'),
        opacity: style.opacity, backgroundColor: style.backgroundColor, borderColor: style.borderColor, cursor: style.cursor,
        x: +rect.x.toFixed(2), width: +rect.width.toFixed(2), height: +rect.height.toFixed(2),
        focused: document.activeElement === btn, animations: btn.getAnimations({ subtree: true }).length,
        restoreBox: box(leaf('restore')), restoringBox: box(leaf('restoring…')),
        indicator: dot ? { animationName: getComputedStyle(dot).animationName, animations: dot.getAnimations().length } : null,
      }
    }
    const row = (li) => {
      const buttons = [...li.querySelectorAll('button')]
      const restore = buttons.find((n) => /restore|restoring/.test(n.textContent ?? ''))
      const remove = buttons.find((n) => (n.getAttribute('aria-label') ?? '').startsWith('delete version'))
      return { restore: readRestore(restore), removeX: +remove.getBoundingClientRect().x.toFixed(2) }
    }
    const rows = [...el.querySelectorAll('ol > li')]
    return { docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth, dialogOverflow: el.scrollWidth - el.clientWidth, v2: row(rows[1]), v1: row(rows[2]) }
  })
}

function assertHistoryRestoreState(rest, busy, reduced, label) {
  const r = rest.v1.restore, b = busy.v1.restore, sib = busy.v2.restore, rm = reduced.v1.restore
  const checks = [
    [Math.min(r.restoreBox.right, r.restoringBox.right) > Math.max(r.restoreBox.left, r.restoringBox.left),
      `rest/busy labels laid side-by-side instead of stacked (${r.restoreBox.left}..${r.restoreBox.right} vs ${r.restoringBox.left}..${r.restoringBox.right})`],
    [r.width < r.restoreBox.width + r.restoringBox.width + 20, `stacked button width (${r.width}px) reserves side-by-side labels`],
    [b.ariaBusy === 'true', `missing aria-busy="true" (got ${b.ariaBusy})`],
    [parseFloat(b.opacity) === 1, `active restoring opacity dimmed to ${b.opacity}`],
    [parseFloat(sib.opacity) < parseFloat(b.opacity), `active opacity (${b.opacity}) not distinct from disabled sibling (${sib.opacity})`],
    [b.cursor === 'progress', `active cursor is ${b.cursor}, expected progress`],
    [sib.cursor === 'default', `disabled sibling cursor is ${sib.cursor}, expected default`],
    [b.backgroundColor !== sib.backgroundColor, 'active surface matches disabled sibling'],
    [b.borderColor !== sib.borderColor, 'active border matches disabled sibling'],
    [Boolean(b.indicator), 'missing visible busy progress indicator'],
    [!b.indicator || (b.indicator.animationName !== 'none' && b.indicator.animations > 0), 'busy progress indicator is not animating under motion-safe'],
    [Boolean(rm.indicator), 'busy progress indicator disappeared under prefers-reduced-motion: reduce'],
    [!rm.indicator || rm.indicator.animationName === 'none', `busy progress indicator still animates (${rm.indicator?.animationName}) under prefers-reduced-motion: reduce`],
    [parseFloat(rm.opacity) === 1, `reduced-motion opacity dimmed to ${rm.opacity}`],
    [Math.abs(b.width - r.width) <= 0.5, `width shifted ${r.width} -> ${b.width}`],
    [Math.abs(b.height - r.height) <= 0.5, `height shifted ${r.height} -> ${b.height}`],
    [Math.abs(b.x - r.x) <= 0.5, `x shifted ${r.x} -> ${b.x}`],
    [Math.abs(busy.v1.removeX - rest.v1.removeX) <= 0.5, `sibling delete shifted ${rest.v1.removeX} -> ${busy.v1.removeX}`],
    [Math.abs(rm.width - r.width) <= 0.5, `reduced-motion width shifted ${r.width} -> ${rm.width}`],
  ]
  assert.deepEqual(checks.filter(([ok]) => !ok).map(([, message]) => message), [], `${label}: busy state and stacked footprint regressions`)
}

// NM-208: an active history restore stays visibly busy (full contrast, reduced-motion-safe progress indicator, distinct
// from disabled sibling rows) and stacks rest/busy labels in one grid cell so the button width and siblings never shift.
async function replayHistoryRestore(browser, browserName) {
  const pageV3 = { ...publishedPage, version: 3 }
  const versions = [3, 2, 1].map((version) => ({
    version, current: version === 3, title: pageV3.title, note: `version ${version}`, created_at: now, published_by: 'sweep', file_count: 1, size: 128, restored_from: null,
  }))
  const restorePath = `/artifacts/api/pages/${pageV3.id}/versions/1/restore`
  const jsonRoutes = { 'GET /artifacts/api/pages': [pageV3], [`PATCH /artifacts/api/pages/${pageV3.id}`]: pageV3, [`GET /artifacts/api/pages/${pageV3.id}/versions`]: versions }
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', serviceWorkers: 'block' })
  const label = `NM-208 ${browserName} desktop history restore`
  const gate = Promise.withResolvers()
  try {
    const page = await context.newPage()
    let restoreCalls = 0
    await installFixture(page, fixtures.find(({ label }) => label === 'pages'))
    await page.route('**/artifacts/api/pages**', async (route) => {
      const request = route.request(), pathname = new URL(request.url()).pathname
      if (request.method() === 'POST' && pathname === restorePath) {
        restoreCalls++
        await gate.promise
        return route.fulfill({ json: { ...pageV3, version: 4, updated_at: now } })
      }
      const body = jsonRoutes[`${request.method()} ${pathname}`]
      return body ? route.fulfill({ json: body }) : route.fallback()
    })

    await page.goto(new URL(`/pages/${pageV3.id}`, base).href)
    const actions = button(page, 'page actions')
    await actions.waitFor()
    const openHistory = async () => { await actions.click(); await page.getByRole('menuitem', { name: 'history…', exact: true }).click() }

    await openHistory()
    const dialog = modal(page, `history of ${pageV3.title}`)
    await dialog.waitFor()
    await dialog.locator('ol > li').nth(2).waitFor()
    await dialog.evaluate((node) => Promise.all(node.getAnimations().map((animation) => animation.finished)))

    const rest = await inspectHistoryDialog(dialog)
    assert.deepEqual([rest.docOverflow, rest.dialogOverflow], [0, 0], `${label}: horizontal overflow at rest`)
    assert.equal(rest.v1.restore.innerText, 'restore', `${label}: rest button label`)
    assert.equal(rest.v1.restore.tabIndex, 0, `${label}: restore button must keep tabIndex 0`)
    assert.ok(rest.v1.restore.width + .01 >= 40 && rest.v1.restore.height + .01 >= 40, `${label}: rest restore target below 40px`)
    assert.equal(rest.v1.restore.animations, 0, `${label}: rest restore button must not run idle animations`)
    assert.ok(rest.v1.restore.restoreBox && rest.v1.restore.restoringBox, `${label}: both rest and busy label spans must exist`)

    const v1Row = dialog.locator('ol > li').nth(2)
    await button(v1Row, 'restore').focus()
    await Promise.all([
      page.waitForRequest((request) => request.method() === 'POST' && new URL(request.url()).pathname === restorePath, { timeout: 10_000 }),
      page.keyboard.press('Enter'),
    ])
    const v1Busy = button(v1Row, 'restoring…')
    await v1Busy.and(page.locator('[aria-disabled="true"]')).waitFor()

    const busy = await inspectHistoryDialog(dialog)
    assert.deepEqual([busy.docOverflow, busy.dialogOverflow], [0, 0], `${label}: horizontal overflow while busy`)
    assert.equal(busy.v1.restore.innerText, 'restoring…', `${label}: busy label`)
    assert.deepEqual([busy.v1.restore.disabled, busy.v1.restore.ariaDisabled, busy.v1.restore.focused, busy.v2.restore.disabled],
      [false, 'true', true, true], `${label}: busy focus retention, aria-disabled, or disabled sibling mismatch`)

    // Second press while busy must not start a duplicate restore, and Escape must not dismiss a busy dialog.
    await v1Busy.click({ force: true })
    await page.keyboard.press('Escape')
    await page.waitForTimeout(100)
    assert.equal(restoreCalls, 1, `${label}: busy press must not send a second restore`)
    assert.equal(await dialog.getAttribute('aria-busy'), 'true', `${label}: Escape must not close a busy history dialog`)

    // Reduced motion keeps the visible indicator and full contrast while disabling spinning movement.
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const reduced = await inspectHistoryDialog(dialog)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    assertHistoryRestoreState(rest, busy, reduced, label)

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
    gate.resolve()
    await context.close()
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

const heldRouteTimeoutMs = 10_000

function withTimeout(promise, ms, message) {
  let timer
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), ms)
    }),
  ]).finally(() => clearTimeout(timer))
}

// Owns one intercepted Playwright route and drains its handler before context teardown.
async function holdRoute(page, { url, match = () => true, respond, label = 'held route', timeout = heldRouteTimeoutMs }) {
  const started = Promise.withResolvers()
  const released = Promise.withResolvers()
  const completed = Promise.withResolvers()
  const stopped = Promise.withResolvers()
  let activeRoute = null
  let responded = false
  let closed = false
  let respondFailure = null
  let cleanupPromise = null

  const handler = async (route) => {
    if (closed || activeRoute || !match(route.request())) {
      await route.fallback().catch(() => {})
      return
    }
    activeRoute = route
    started.resolve(route.request())
    try {
      await released.promise
      if (closed) return
      await Promise.race([respond(route), stopped.promise])
      responded = !closed
    } catch (error) {
      if (!closed) respondFailure = { error }
    } finally {
      completed.resolve()
    }
  }

  await page.route(url, handler)

  const cleanup = () => {
    if (cleanupPromise) return cleanupPromise
    closed = true
    cleanupPromise = (async () => {
      const abort = activeRoute && !responded ? activeRoute.abort() : null
      const unroute = page.unroute(url, handler)
      await withTimeout(Promise.allSettled([abort, unroute]), timeout, `${label}: abort/unroute timed out after ${timeout}ms`).catch(() => {})
      // Abort may not settle an in-flight fulfill. End the handler's wait even then.
      stopped.resolve()
      released.resolve()
      if (activeRoute) {
        await withTimeout(completed.promise, timeout, `${label}: held route cleanup timed out after ${timeout}ms`)
      }
    })()
    return cleanupPromise
  }

  return {
    async waitForStart() {
      try {
        return await withTimeout(started.promise, timeout, `${label}: held request did not start within ${timeout}ms`)
      } catch (error) {
        await cleanup()
        throw error
      }
    },
    async release() {
      if (closed) return cleanupPromise
      released.resolve()
      try {
        if (activeRoute) {
          await withTimeout(completed.promise, timeout, `${label}: held request did not complete within ${timeout}ms`)
        }
      } finally {
        await cleanup()
      }
      if (respondFailure) throw respondFailure.error
    },
    cleanup,
  }
}

async function replayArtifactFollowups(browser, browserName) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', serviceWorkers: 'block' })
  let page = null
  try {
    await context.addInitScript(() => Object.defineProperty(navigator, 'platform', { value: 'MacIntel' }))
    page = await context.newPage()
    const parent = { id: 'parent', name: 'parent', parent_id: null, created_at: now }
    const nested = { id: 'nested', name: 'nested', parent_id: 'parent', created_at: now }
    const folderList = [parent, nested]
    const makeFile = (id) => ({
      ...artifact, id, name: `${id}.txt`, folder_id: 'nested',
      raw_url: `/artifacts/api/files/${id}/raw`, download_url: `/artifacts/api/files/${id}/raw?download=1`,
    })
    const items = [makeFile('sample'), makeFile('other'), makeFile('third'), makeFile('fourth')]
    const deleted = new Set()
    let deleteStatus = 200
    let trashStatus = 200
    await page.route('**/api/**', async (route) => {
      const url = new URL(route.request().url())
      if (route.request().method() === 'DELETE' && url.pathname.startsWith('/artifacts/api/files/')) {
        return route.fulfill({ status: deleteStatus, json: { detail: 'Service unavailable' } })
      }
      if (url.pathname === '/artifacts/api/files') {
        const id = url.searchParams.get('folder') || null
        const depth = folderList.findIndex((entry) => entry.id === id) + 1
        const listed = id === 'nested' ? items.filter((entry) => !deleted.has(entry.id)) : []
        return route.fulfill({ json: { path: folderList.slice(0, depth), folders: folderList.filter((entry) => entry.parent_id === id), items: listed, total: listed.length } })
      }
      if (url.pathname.startsWith('/artifacts/api/files/') && url.pathname.endsWith('/raw')) {
        const id = url.pathname.split('/')[4]
        if (deleted.has(id)) return route.fulfill({ status: 404, json: { detail: 'File not found' } })
        return route.fulfill({ body: 'hello\n', contentType: 'text/plain' })
      }
      if (url.pathname.startsWith('/artifacts/api/files/')) {
        const id = url.pathname.split('/').pop()
        const found = !deleted.has(id) && items.find((entry) => entry.id === id)
        return found ? route.fulfill({ json: found }) : route.fulfill({ status: 404, json: { detail: 'File not found' } })
      }
      if (url.pathname === '/artifacts/api/trash') {
        return route.fulfill({ status: trashStatus, json: trashStatus === 200 ? { items: [], total: 0 } : { detail: 'Service unavailable' } })
      }
      return route.fulfill({ json: { services: [], max_bytes: 2_000_000 } })
    })

    // 1. Space on a ringed row then Back restores focus to the column with the same row ringed.
    await page.goto(new URL('/artifacts?folder=nested&id=other', base).href)
    const column = page.getByRole('listbox', { name: 'nested', exact: true })
    const ringFile = async (name) => {
      await column.getByRole('option', { name }).click()
      await column.getByRole('option', { name, selected: true }).waitFor()
      await page.getByRole('region', { name: 'preview' }).getByRole('link', { name: 'full page' }).press('Escape')
      await page.waitForURL((url) => url.search === '?folder=nested')
      await focused(column)
    }
    await column.getByRole('option', { name: /other\.txt/, selected: true }).waitFor()
    await page.getByRole('region', { name: 'preview' }).getByRole('link', { name: 'full page' }).press('Escape')
    await page.waitForURL((url) => url.search === '?folder=nested')
    await focused(column)
    await page.keyboard.press('Space')
    await page.waitForURL((url) => url.pathname === '/artifacts/other')
    // The router pushes the URL before React commits the new route in a transition, so the finder can still be on
    // screen here. Wait for the detail view itself.
    await page.locator('.artifact-name').waitFor()
    // 4a. Full preview h1 holds only the file name, with breadcrumbs in nav outside h1.
    const h1 = page.getByRole('heading', { level: 1 })
    assert.equal(await h1.count(), 1, `${browserName} artifact detail: expected one h1`)
    assert.equal((await h1.innerText()).trim(), 'other.txt', `${browserName} artifact detail: h1 must name only the file`)
    assert.equal(await page.getByRole('navigation', { name: 'path', exact: true }).locator('h1').count(), 0)
    await page.goBack()
    await page.waitForURL((url) => url.pathname === '/artifacts' && url.search === '?folder=nested')
    await focused(column)
    const restored = await column.evaluate((node) => {
      const ringed = node.querySelector('.finder-row.focused')
      return {
        active: node.getAttribute('aria-activedescendant'),
        ringedId: ringed?.id ?? null,
        ringedName: ringed?.querySelector('.finder-name')?.textContent ?? null,
      }
    })
    assert.equal(restored.ringedName, 'other.txt', `${browserName} Back from Space preview must restore the ringed row`)
    assert.equal(restored.active, restored.ringedId, `${browserName} Back from Space preview must point aria-activedescendant at the ringed row`)

    // 1b-1c. In-flight Space revalidation GETs (200 and 404) canceled by newer selection or ring within the same folder.
    const cancelCases = [
      {
        label: `${browserName} canceled 200 Space revalidation`,
        id: 'other',
        respond: (route) => route.fulfill({ json: items.find((entry) => entry.id === 'other') }),
        cancel: async () => {
          await page.keyboard.press('ArrowDown')
          await page.waitForURL((url) => url.search === '?folder=nested&id=third')
          await column.getByRole('option', { name: /third\.txt/, selected: true }).waitFor()
        },
        expectedSearch: '?folder=nested&id=third',
        verifyState: async () => {
          assert.equal(await column.getByRole('option', { name: /third\.txt/, selected: true }).count(), 1, `${browserName} canceled 200 Space revalidation must leave third.txt selected`)
          assert.equal(await column.locator('.finder-row.focused').count(), 0, `${browserName} canceled 200 Space revalidation must not leave a stale ring`)
        },
      },
      {
        label: `${browserName} canceled 404 Space revalidation`,
        id: 'fourth',
        setup: async () => {
          await ringFile(/fourth\.txt/)
          deleted.add('fourth')
        },
        respond: (route) => route.fulfill({ status: 404, json: { detail: 'File not found' } }),
        cancel: () => ringFile(/third\.txt/),
        expectedSearch: '?folder=nested',
        verifyState: async () => {
          assert.equal(await column.locator('.finder-row.focused .finder-name').textContent(), 'third.txt', `${browserName} canceled 404 Space revalidation must keep the newer ring`)
          assert.equal(await column.locator('[aria-selected="true"]').count(), 0, `${browserName} canceled 404 Space revalidation must keep selection cleared`)
        },
      },
    ]

    for (const spec of cancelCases) {
      await spec.setup?.()
      const held = await holdRoute(page, {
        url: (u) => u.pathname === `/artifacts/api/files/${spec.id}`,
        match: (request) => request.method() === 'GET',
        respond: spec.respond,
        label: spec.label,
      })
      try {
        await page.keyboard.press('Space')
        await held.waitForStart()
        await spec.cancel()
        await held.release()
      } finally {
        await held.cleanup()
      }
      await page.waitForTimeout(150)
      assert.equal(new URL(page.url()).pathname, '/artifacts', `${spec.label} must not navigate to the old preview`)
      assert.equal(new URL(page.url()).search, spec.expectedSearch, `${spec.label} must keep the newer location`)
      await spec.verifyState()
      assert.equal(await page.locator('[data-sonner-toast]').filter({ hasText: new RegExp(`${spec.id}\\.txt was deleted`) }).count(), 0, `${spec.label} must not report the old file`)
    }

    // 2a. Remotely deleted ringed file disappears and drops its ring on window focus.
    deleted.add('third')
    await page.evaluate(() => window.dispatchEvent(new Event('focus')))
    await column.getByRole('option', { name: /third\.txt/ }).waitFor({ state: 'detached' })
    assert.equal(await column.locator('.finder-row.focused').count(), 0, `${browserName} remote delete on focus must clear the ring`)

    // 2b. Space on a stale ringed row whose file was remotely deleted stays in Finder and refreshes the list instead of opening a 404 page.
    await ringFile(/other\.txt/)
    deleted.add('other')
    await page.keyboard.press('Space')
    await column.getByRole('option', { name: /other\.txt/ }).waitFor({ state: 'detached' })
    assert.equal(new URL(page.url()).pathname, '/artifacts', `${browserName} Space on remotely deleted row must not open a 404 full page`)
    assert.equal(await column.locator('.finder-row.focused').count(), 0, `${browserName} Space on remotely deleted row must clear the ring`)

    // 3. HTTP 503 on trash move and trash load reports service failure instead of "did not answer".
    deleteStatus = 503
    trashStatus = 503
    await column.getByRole('option', { name: /sample\.txt/ }).click()
    await column.getByRole('option', { name: /sample\.txt/, selected: true }).waitFor()
    await column.focus()
    await page.keyboard.press('Meta+Backspace')
    const toast = page.locator('[data-sonner-toast]').filter({ hasText: /not confirmed/ })
    await toast.waitFor()
    const toastText = await toast.innerText()
    assert.match(toastText, /failed \(503\)/i, `${browserName} 503 trash move wording: ${toastText}`)
    assert.doesNotMatch(toastText, /did not answer/i, `${browserName} 503 trash move must not claim service did not answer: ${toastText}`)

    await page.goto(new URL('/artifacts?view=trash', base).href)
    const alert = page.getByRole('alert')
    await alert.waitFor()
    const alertText = await alert.innerText()
    assert.match(alertText, /failed \(503\)/i, `${browserName} 503 trash load wording: ${alertText}`)
    assert.doesNotMatch(alertText, /did not answer/i, `${browserName} 503 trash load must not claim service did not answer: ${alertText}`)
  } finally {
    await page?.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
    await context.close()
  }
}

const boardSanitizedSaveCopy = 'the board could not save your changes. your draft is kept. try again.'

function createBoardRecoveryFixture() {
  const purgeAt = new Date(Date.now() + 30 * 86_400_000).toISOString()
  const actor = { kind: 'human', name: 'sweep', login: null }
  const makeBoard = (id, title, revision) => ({
    id, title, revision, updated_at: now, cursor: 10, elements: [], tombstones: [],
  })
  const boards = new Map([
    ['board-a', makeBoard('board-a', 'board alpha', 1)],
    ['board-b', makeBoard('board-b', 'board beta', 2)],
  ])
  const trashed = new Map([
    ['board-trashed', { id: 'board-trashed', title: 'trashed board', deleted_at: now, purge_at: purgeAt }],
  ])
  const loads = {
    'board-a': { scene: 0, presence: 0 },
    'board-b': { scene: 0, presence: 0 },
  }
  const restoreAttempts = new Map()
  const applyBodies = []
  let failNextApply = false
  let presenceSeq = 0
  let opSeq = 0
  const unexpectedRequests = []
  const summaryOf = (b) => ({ id: b.id, title: b.title, revision: b.revision, updated_at: b.updated_at })
  const sceneOf = (b) => ({ ...summaryOf(b), cursor: b.cursor, elements: b.elements, tombstones: b.tombstones, presence: [] })

  return {
    actor, boards, trashed, loads, restoreAttempts, applyBodies, unexpectedRequests,
    setFailNextApply(value) { failNextApply = value },
    async install(page) {
      // Keep SSE watch streams open in-browser while routing every other board API call through strict page.route().
      await page.addInitScript((initialSnapshots) => {
        const realFetch = window.fetch.bind(window)
        const encoders = new TextEncoder()
        const streams = new Map()
        const snapshots = new Map(Object.entries(initialSnapshots))
        window.__boardWatch = {
          push(boardId, frame) {
            const set = streams.get(boardId)
            if (!set) return
            for (const controller of [...set]) {
              try { controller.enqueue(encoders.encode(frame)) } catch { set.delete(controller) }
            }
          },
          setSnapshot(boardId, snapshot) {
            snapshots.set(boardId, snapshot)
          },
        }
        window.fetch = (input, init) => {
          const rawUrl = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
          const method = (init?.method ?? (typeof input === 'object' && 'method' in input ? input.method : 'GET') ?? 'GET').toUpperCase()
          const url = new URL(rawUrl, location.href)
          const match = method === 'GET' ? /^\/board\/api\/boards\/(board-a|board-b)\/watch$/.exec(url.pathname) : null
          if (!match) return realFetch(input, init)
          const boardId = match[1]
          const signal = init?.signal
          const snap = snapshots.get(boardId)
          const stream = new ReadableStream({
            start(controller) {
              if (!streams.has(boardId)) streams.set(boardId, new Set())
              streams.get(boardId).add(controller)
              controller.enqueue(encoders.encode(`event: snapshot\ndata: ${JSON.stringify({ cursor: snap.cursor, title: snap.title, presence: [] })}\n\n`))
              const close = () => {
                streams.get(boardId)?.delete(controller)
                try { controller.close() } catch { /* already closed */ }
              }
              if (signal?.aborted) close()
              else signal?.addEventListener('abort', close, { once: true })
            },
          })
          return Promise.resolve(new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }))
        }
      }, { 'board-a': { cursor: 10, title: 'board alpha' }, 'board-b': { cursor: 10, title: 'board beta' } })

      await page.route('**/*', async (route) => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.origin !== new URL(base).origin) return route.continue()
        const method = request.method()
        const { pathname } = url
        if (!pathname.includes('/api/')) return route.continue()

        if (method === 'GET' && pathname === '/board/api/trash') {
          const items = [...trashed.values()]
          return route.fulfill({ json: { items, total: items.length, offset: 0 } })
        }
        const restoreMatch = method === 'POST' ? /^\/board\/api\/trash\/([^/]+)\/restore$/.exec(pathname) : null
        if (restoreMatch) {
          const id = decodeURIComponent(restoreMatch[1])
          if (id === 'board-trashed') {
            const attempt = (restoreAttempts.get(id) ?? 0) + 1
            restoreAttempts.set(id, attempt)
            if (attempt === 1) return route.fulfill({ status: 503, json: { detail: 'service temporarily unavailable' } })
            const row = trashed.get(id)
            trashed.delete(id)
            const restored = { id, title: row?.title ?? 'trashed board', revision: 1, updated_at: now }
            return route.fulfill({ json: restored })
          }
          if (id === 'board-a' && trashed.has('board-a')) {
            trashed.delete('board-a')
            return route.fulfill({ json: summaryOf(boards.get('board-a')) })
          }
          unexpectedRequests.push(`${method} ${pathname}`)
          return route.abort()
        }
        if (method === 'GET' && pathname === '/board/api/boards') {
          const items = [...boards.values()].filter((b) => !trashed.has(b.id)).map(summaryOf)
          return route.fulfill({ json: { items, total: items.length, limit: 50, offset: 0 } })
        }
        const deleteMatch = method === 'DELETE' ? /^\/board\/api\/boards\/(board-a|board-b)$/.exec(pathname) : null
        if (deleteMatch) {
          const id = deleteMatch[1]
          const b = boards.get(id)
          const row = { id, title: b.title, deleted_at: now, purge_at: purgeAt }
          trashed.set(id, row)
          return route.fulfill({ json: row })
        }
        const sceneMatch = method === 'GET' ? /^\/board\/api\/boards\/(board-a|board-b)\/scene$/.exec(pathname) : null
        if (sceneMatch) {
          const id = sceneMatch[1]
          if (trashed.has(id)) return route.fulfill({ status: 410, json: { code: 'board_trashed', detail: 'board is in trash' } })
          loads[id].scene++
          return route.fulfill({ json: sceneOf(boards.get(id)) })
        }
        const presenceCreate = method === 'POST' ? /^\/board\/api\/boards\/(board-a|board-b)\/presence$/.exec(pathname) : null
        if (presenceCreate) {
          const id = presenceCreate[1]
          if (trashed.has(id)) return route.fulfill({ status: 410, json: { code: 'board_trashed', detail: 'board is in trash' } })
          loads[id].presence++
          const pid = `p-${++presenceSeq}`
          const b = boards.get(id)
          return route.fulfill({ json: { cursor: b.cursor, presence_id: pid, presence: { presence_id: pid, actor, connected: true, status: 'editing', focus: [], target: null } } })
        }
        const presenceItem = /^\/board\/api\/boards\/(board-a|board-b)\/presence\/([^/]+)$/.exec(pathname)
        if (presenceItem && method === 'PATCH') {
          const pid = decodeURIComponent(presenceItem[2])
          return route.fulfill({ json: { presence_id: pid, actor, connected: true, status: 'editing', focus: [], target: null } })
        }
        if (presenceItem && method === 'DELETE') {
          return route.fulfill({ json: {} })
        }
        const applyMatch = method === 'POST' ? /^\/board\/api\/boards\/(board-a|board-b)\/apply$/.exec(pathname) : null
        if (applyMatch) {
          const id = applyMatch[1]
          const body = request.postDataJSON()
          applyBodies.push(body)
          if (failNextApply) {
            failNextApply = false
            return route.abort('failed')
          }
          const b = boards.get(id)
          b.revision += 1
          b.cursor += 10
          const operationId = `op-${++opSeq}`
          const deltaElements = {}
          const elementRevisions = {}
          const createdIds = []
          for (const op of body.operations ?? []) {
            if (op.op === 'add') {
              b.elements.push({ element: op.element, revision: 1 })
              deltaElements[op.element.id] = op.element
              elementRevisions[op.element.id] = 1
              createdIds.push(op.element.id)
            } else if (op.op === 'update' || op.op === 'restore') {
              const nextRev = op.if_revision + 1
              const existing = b.elements.find((row) => row.element.id === op.id)
              if (existing) { existing.element = op.element; existing.revision = nextRev }
              else b.elements.push({ element: op.element, revision: nextRev })
              deltaElements[op.id] = op.element
              elementRevisions[op.id] = nextRev
            } else if (op.op === 'delete') {
              b.elements = b.elements.filter((row) => row.element.id !== op.id)
              deltaElements[op.id] = null
              elementRevisions[op.id] = op.if_revision + 1
            }
          }
          const deltaFrame = `id: ${b.cursor}\nevent: delta\ndata: ${JSON.stringify({
            board_revision: b.revision, operation_id: operationId, actor, summary: 'edit board', occurred_at: now,
            elements: deltaElements, element_revisions: elementRevisions, created_ids: createdIds, moves: [],
          })}\n\n`
          await route.fulfill({ json: { operation_id: operationId, board_revision: b.revision, cursor: b.cursor, element_revisions: elementRevisions, created_ids: createdIds } })
          await page.evaluate(({ boardId, cursor, title, frame }) => {
            window.__boardWatch?.setSnapshot(boardId, { cursor, title })
            window.__boardWatch?.push(boardId, frame)
          }, { boardId: id, cursor: b.cursor, title: b.title, frame: deltaFrame })
          return
        }

        unexpectedRequests.push(`${method} ${pathname}`)
        return route.abort()
      })
    },
  }
}

async function assertBoardUnclipped(page, label, selectors) {
  const result = await page.evaluate((targets) => {
    const docOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth
    const problems = []
    for (const { name, selector } of targets) {
      const nodes = [...document.querySelectorAll(selector)].filter((el) => {
        const style = getComputedStyle(el)
        return style.display !== 'none' && style.visibility !== 'hidden' && el.getClientRects().length > 0
      })
      if (!nodes.length) { problems.push(`${name}: not visible`); continue }
      for (const el of nodes) {
        const rect = el.getBoundingClientRect()
        if (rect.left < -0.5 || rect.right > window.innerWidth + 0.5 || rect.top < -0.5 || rect.bottom > window.innerHeight + 0.5) {
          problems.push(`${name}: clipped outside viewport (${rect.left.toFixed(1)},${rect.top.toFixed(1)}..${rect.right.toFixed(1)},${rect.bottom.toFixed(1)} in ${window.innerWidth}×${window.innerHeight})`)
        }
        if (el.scrollWidth > el.clientWidth + 1) {
          problems.push(`${name}: horizontal scroll clip (${el.scrollWidth} > ${el.clientWidth})`)
        }
      }
    }
    return { docOverflow, problems }
  }, selectors)
  assert.equal(result.docOverflow, 0, `${label}: horizontal document overflow (${result.docOverflow}px)`)
  assert.deepEqual(result.problems, [], `${label}: clipped elements`)
}

async function drawBoardRectangle(page) {
  const canvas = page.locator('.excalidraw canvas.interactive').first()
  await canvas.waitFor({ state: 'visible' })
  const box = await canvas.boundingBox()
  assert.ok(box && box.width > 100 && box.height > 100, 'board canvas must have a drawable box')
  const left = box.x + box.width * 0.4
  const top = box.y + box.height * 0.4
  await page.mouse.click(left - 20, top - 20)
  await page.keyboard.press('2')
  await page.mouse.move(left, top)
  await page.mouse.down()
  await page.mouse.move(left + 72, top + 52, { steps: 10 })
  await page.mouse.up()
}

// NM-221 + NM-131: board-local recovery consistency replay (Chromium behavior + desktop/mobile overflow; WebKit purge focus).
async function replayBoardRecovery(browser, browserName) {
  const shotDir = process.env.SWEEP_BOARD_SCREENSHOT_DIR
  if (shotDir) await mkdir(shotDir, { recursive: true })
  const maybeShot = async (page, filename) => {
    if (shotDir) await page.screenshot({ path: join(shotDir, filename) })
  }

  if (browserName === 'webkit') {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', serviceWorkers: 'block' })
    const fixture = createBoardRecoveryFixture()
    let page = null
    try {
      page = await context.newPage()
      await fixture.install(page)
      await page.goto(new URL('/board/trash', base).href)
      const opener = button(page, 'delete trashed board permanently')
      await opener.waitFor({ state: 'visible' })
      await opener.click()
      const dialog = modal(page, 'delete trashed board permanently?')
      await dialog.waitFor({ state: 'visible' })
      await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => resolve())))
      const activeInDialog = await page.evaluate(() => {
        const active = document.activeElement
        const popup = document.querySelector('.dialog[data-open]')
        return {
          inDialog: Boolean(popup && active && popup.contains(active)),
          tag: active?.tagName ?? null,
          text: active?.textContent?.trim() ?? null,
        }
      })
      assert.deepEqual(activeInDialog, { inDialog: true, tag: 'BUTTON', text: 'cancel' },
        `NM-131 webkit purge dialog: focus after 1 rAF must be Cancel inside dialog (got ${JSON.stringify(activeInDialog)})`)
      await closeWithEscape(page, dialog)
      await focused(opener)
      assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('aria-label')), 'delete trashed board permanently',
        'NM-131 webkit purge dialog: Escape must return focus to the exact row opener')
      assert.deepEqual(fixture.unexpectedRequests, [], 'NM-131 webkit purge dialog: unexpected board API requests')
    } finally {
      await page?.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
      await context.close()
    }
    return
  }

  // Chromium desktop (1440x900): behaviors 1, 2, 3 + desktop no-overflow checks + desktop screenshot.
  {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', serviceWorkers: 'block' })
    const fixture = createBoardRecoveryFixture()
    let page = null
    try {
      page = await context.newPage()
      await fixture.install(page)

      // 1. Restore failure replaced immediately by success retry (same board id), and never reappears past failure duration.
      await page.goto(new URL('/board/trash', base).href)
      const restoreBtn = button(page, 'restore trashed board')
      await restoreBtn.waitFor({ state: 'visible' })
      await restoreBtn.click()
      const failToast = page.locator('[data-sonner-toast]').filter({ hasText: /could not restore trashed board/ })
      await failToast.waitFor({ state: 'visible' })
      const failedAt = Date.now()
      await page.waitForTimeout(doublePress + 50)
      await restoreBtn.click()
      const okToast = page.locator('[data-sonner-toast]').filter({ hasText: /restored trashed board\./ })
      await okToast.waitFor({ state: 'visible' })
      assert.ok(Date.now() - failedAt < 5000, 'restore retry must complete well before the 6s failure notice expires')
      assert.equal(await page.locator('[data-sonner-toast]').filter({ hasText: /could not restore/ }).count(), 0,
        'NM-221 chromium restore retry: stale failure notice remained after retry succeeded')
      assert.equal(await okToast.count(), 1, 'NM-221 chromium restore retry: expected exactly one restored notice')
      await assertBoardUnclipped(page, 'NM-221 chromium desktop restore notice', [
        { name: 'restore notice', selector: '[data-sonner-toast]' },
        { name: 'restore notice open action', selector: '[data-sonner-toast] button' },
      ])
      const waitPastFailure = Math.max(0, 6200 - (Date.now() - failedAt))
      if (waitPastFailure > 0) await page.waitForTimeout(waitPastFailure)
      assert.equal(await page.locator('[data-sonner-toast]').filter({ hasText: /could not restore/ }).count(), 0,
        'NM-221 chromium restore retry: failure notice reappeared past old failure duration')

      // 2a. Mount A, trash it, navigate through /board list to B while A's Undo remains live, then invoke A's Undo.
      await page.goto(new URL('/board/board-a', base).href)
      await page.locator('.board-connection.live').waitFor({ state: 'visible' })
      assert.equal(fixture.loads['board-a'].scene, 1)
      assert.equal(fixture.loads['board-a'].presence, 1)

      await boardAction(page, 'move to trash')
      await page.waitForURL('**/board')
      const undoToast = page.locator('[data-sonner-toast]').filter({ hasText: /moved board alpha to trash\./ })
      await undoToast.waitFor({ state: 'visible' })
      await page.getByRole('link', { name: /board beta/ }).click()
      await page.waitForURL('**/board/board-b')
      await page.locator('.board-connection.live').waitFor({ state: 'visible' })
      assert.equal(fixture.loads['board-b'].scene, 1)
      assert.equal(fixture.loads['board-b'].presence, 1)

      await undoToast.getByRole('button', { name: 'undo', exact: true }).click()
      await page.waitForURL('**/board/board-a')
      await page.getByRole('heading', { name: 'board alpha', exact: true }).waitFor({ state: 'visible' })
      await page.locator('.board-connection.live').waitFor({ state: 'visible' })
      await undoToast.waitFor({ state: 'detached' })
      assert.equal(fixture.loads['board-b'].scene, 1, 'NM-221 chromium undo A (list hop): B scene load count changed')
      assert.equal(fixture.loads['board-b'].presence, 1, 'NM-221 chromium undo A (list hop): B presence load count changed')
      assert.equal(fixture.loads['board-a'].scene, 2, 'NM-221 chromium undo A (list hop): A must get exactly one fresh scene load')
      assert.equal(fixture.loads['board-a'].presence, 2, 'NM-221 chromium undo A (list hop): A must get exactly one fresh presence session')

      // 2b. Same-route A -> B (Component stays mounted on /board/:id): A's Undo must not remount mounted B before navigating to A.
      const heldBoards = await holdRoute(page, {
        url: (u) => u.pathname === '/board/api/boards',
        match: (req) => req.method() === 'GET',
        respond: (route) => route.fulfill({ json: { items: [{ id: 'board-b', title: 'board beta', revision: 2, updated_at: now }], total: 1, limit: 50, offset: 0 } }),
        label: 'board list hold for same-route undo',
      })
      try {
        await boardAction(page, 'move to trash')
        await heldBoards.waitForStart()
        await undoToast.waitFor({ state: 'visible' })
        await page.goBack()
        await page.waitForURL('**/board/board-b')
        await page.getByRole('heading', { name: 'board beta', exact: true }).waitFor({ state: 'visible' })
        await page.locator('.board-connection.live').waitFor({ state: 'visible' })
      } finally {
        await heldBoards.cleanup()
      }
      const bSceneBeforeUndo = fixture.loads['board-b'].scene
      const bPresenceBeforeUndo = fixture.loads['board-b'].presence
      const aSceneBeforeUndo = fixture.loads['board-a'].scene
      const aPresenceBeforeUndo = fixture.loads['board-a'].presence
      await undoToast.getByRole('button', { name: 'undo', exact: true }).click()
      await page.waitForURL('**/board/board-a')
      await page.getByRole('heading', { name: 'board alpha', exact: true }).waitFor({ state: 'visible' })
      await page.locator('.board-connection.live').waitFor({ state: 'visible' })
      assert.equal(fixture.loads['board-b'].scene, bSceneBeforeUndo, 'NM-221 chromium undo A (same-route): A undo remounted mounted B')
      assert.equal(fixture.loads['board-b'].presence, bPresenceBeforeUndo, 'NM-221 chromium undo A (same-route): A undo recreated B presence')
      assert.equal(fixture.loads['board-a'].scene, aSceneBeforeUndo + 1, 'NM-221 chromium undo A (same-route): A must get exactly one fresh scene load')
      assert.equal(fixture.loads['board-a'].presence, aPresenceBeforeUndo + 1, 'NM-221 chromium undo A (same-route): A must get exactly one fresh presence session')

      // 3. Sanitized save failure strip: force one transport failure on /apply, assert exact copy + Retry + no overflow, then retry cleanly.
      fixture.setFailNextApply(true)
      await drawBoardRectangle(page)
      const saveAlert = page.locator('main.board-editor [role="alert"]').first()
      await saveAlert.waitFor({ state: 'visible' })
      const alertText = (await saveAlert.innerText()).trim()
      assert.equal(alertText, boardSanitizedSaveCopy, `NM-221 chromium save failure: unexpected copy "${alertText}"`)
      assert.doesNotMatch(alertText, /Failed to fetch/i, 'NM-221 chromium save failure: leaked browser transport copy')
      const retryBtn = button(page, 'retry')
      await retryBtn.waitFor({ state: 'visible' })
      await assertBoardUnclipped(page, 'NM-221 chromium desktop save-retry strip', [
        { name: 'save failure alert', selector: 'main.board-editor [role="alert"]' },
        { name: 'save retry button', selector: 'main.board-editor section:has([role="alert"]) button' },
      ])
      await maybeShot(page, 'desktop-save-failure.png')

      await retryBtn.click()
      await saveAlert.waitFor({ state: 'hidden' })
      await page.locator('.board-title[data-revision="2"]').waitFor({ state: 'visible' })
      assert.equal(fixture.applyBodies.length, 2, 'NM-221 chromium save retry: expected initial failed apply plus one retry')
      assert.deepEqual(fixture.applyBodies[1], fixture.applyBodies[0], 'NM-221 chromium save retry: retry must submit the exact same draft')
      assert.deepEqual(fixture.unexpectedRequests, [], 'NM-221 chromium desktop: unexpected board API requests')
    } finally {
      await page?.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
      await context.close()
    }
  }

  // Chromium mobile (390x844): no-overflow / unclipped checks for purge dialog, restore result notice, and save-retry strip + screenshots.
  {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: 'light', hasTouch: true, isMobile: true, serviceWorkers: 'block' })
    const fixture = createBoardRecoveryFixture()
    let page = null
    try {
      page = await context.newPage()
      await fixture.install(page)
      await page.goto(new URL('/board/trash', base).href)
      const purgeOpener = button(page, 'delete trashed board permanently')
      await purgeOpener.waitFor({ state: 'visible' })
      await purgeOpener.tap()
      const dialog = modal(page, 'delete trashed board permanently?')
      await dialog.waitFor({ state: 'visible' })
      await dialog.evaluate((node) => Promise.all(node.getAnimations().map((animation) => animation.finished)))
      await assertBoardUnclipped(page, 'NM-131 chromium mobile purge dialog', [
        { name: 'purge dialog', selector: '.dialog[data-open]' },
        { name: 'purge dialog title', selector: '.dialog[data-open] .dialog-title' },
        { name: 'purge dialog actions', selector: '.dialog[data-open] .dialog-actions button' },
      ])
      await maybeShot(page, 'mobile-purge-dialog.png')
      await closeWithEscape(page, dialog)

      const restoreBtn = button(page, 'restore trashed board')
      await restoreBtn.tap()
      await page.locator('[data-sonner-toast]').filter({ hasText: /could not restore trashed board/ }).waitFor({ state: 'visible' })
      await page.waitForTimeout(doublePress + 50)
      await restoreBtn.tap()
      const okToast = page.locator('[data-sonner-toast]').filter({ hasText: /restored trashed board\./ })
      await okToast.waitFor({ state: 'visible' })
      assert.equal(await page.locator('[data-sonner-toast]').filter({ hasText: /could not restore/ }).count(), 0,
        'NM-221 chromium mobile restore retry: stale failure notice remained')
      await assertBoardUnclipped(page, 'NM-221 chromium mobile restore notice', [
        { name: 'mobile restore notice', selector: '[data-sonner-toast]' },
        { name: 'mobile restore open button', selector: '[data-sonner-toast] button' },
      ])
      await maybeShot(page, 'mobile-restore-result.png')

      await page.goto(new URL('/board/board-a', base).href)
      await page.locator('.board-connection.live').waitFor({ state: 'visible' })
      fixture.setFailNextApply(true)
      await drawBoardRectangle(page)
      const saveAlert = page.locator('main.board-editor [role="alert"]').first()
      await saveAlert.waitFor({ state: 'visible' })
      assert.equal((await saveAlert.innerText()).trim(), boardSanitizedSaveCopy)
      await assertBoardUnclipped(page, 'NM-221 chromium mobile save-retry strip', [
        { name: 'mobile save failure alert', selector: 'main.board-editor [role="alert"]' },
        { name: 'mobile save retry button', selector: 'main.board-editor section:has([role="alert"]) button' },
      ])
      assert.deepEqual(fixture.unexpectedRequests, [], 'NM-221 chromium mobile: unexpected board API requests')
    } finally {
      await page?.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {})
      await context.close()
    }
  }
}

async function replayFailedApi(browser, browserName) {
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
}

const boardOnly = process.env.SWEEP_BOARD_ONLY === '1'
const widthOnly = process.env.SWEEP_WIDTH_ONLY === '1'
let replayCases = 0
let failedApiCases = 0
for (const [browserName, browserType] of browsers) {
  const browser = await browserType.launch()
  try {
    if (!boardOnly) {
      await assertRouteWidths(browser, browserName, base, shard)
      if (widthOnly) continue
    }

    // Index each group separately so the width gate, replays and matrix spread independently.
    const boardRecovery = () => replayBoardRecovery(browser, browserName)
    const replays = [
      () => assertMobileTopBar(browser, browserName, 'fine'),
      () => assertMobileTopBar(browser, browserName, 'coarse'),
      boardRecovery,
      () => replaySlowPublication(browser),
      () => replayHistoryRestore(browser, browserName),
      () => replayEmptySearchRetry(browser),
      () => replayPopupTab(browser, browserName === 'webkit' ? 'Alt+Tab' : 'Tab'),
      () => replayPaletteOverPopup(browser),
      () => replaySameValue(browser),
      () => replayArtifactFollowups(browser, browserName),
      ...matrices.slice(0, 2).map(matrix => () => replayDismissPress(browser, browserName, matrix)),
    ]
    for (const [index, replay] of replays.entries()) {
      if (!shard.includes(index) || (boardOnly && replay !== boardRecovery)) continue
      await replay()
      replayCases++
    }
    if (boardOnly) continue

    let matrixIndex = 0
    for (const matrix of matrices) for (const colorScheme of themes) for (const fixture of fixtures) {
      if (!shard.includes(matrixIndex++)) continue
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

    if (shard.includes(replays.length)) {
      await replayFailedApi(browser, browserName)
      failedApiCases++
    }
  } finally {
    await browser.close()
  }
}

if (boardOnly) {
  const counts = shardSpec === undefined ? '' : `: ${replayCases} cases`
  console.log(`PASS board recovery replay (${browsers.map(([name]) => name).join(', ')})${shard.suffix}${counts}`)
} else if (!widthOnly) {
  const counts = shardSpec === undefined ? '' : `, ${replayCases} replays, ${failedApiCases} failed API cases`
  console.log(`PASS interaction sweep${shard.suffix}: ${matrixCases} route/browser/viewport/theme cases, ${stateCount} loaded/conditional states, ${inventory.length} primitive instances${counts}`)
  // Assertions run in each case. These metrics describe only the cases run here, which can be empty on a shard.
  if (inventory.length) {
    const smallestWidth = Math.min(...inventory.map(({ width }) => width))
    const smallestHeight = Math.min(...inventory.map(({ height }) => height))
    console.log(`targets${shard.suffix}: ${smallestWidth.toFixed(2)}px minimum width, ${smallestHeight.toFixed(2)}px minimum height`)
  }
  if (brands.length) {
    const tightestBrand = brands.reduce((least, brand) => brand.slack < least.slack ? brand : least)
    console.log(`expanded desktop brand${shard.suffix}: ${tightestBrand.slack.toFixed(2)}px slack before the next control, ${tightestBrand.text}px neenmachine label (${tightestBrand.label})`)
  }
  if (minimumSidebar.length) {
    console.log(`minimum sidebar${shard.suffix}: ${minimumSidebar.length} cases at ${minimumSidebar[0].width}px, ${Math.round(minimumSidebar.reduce((sum, { ms }) => sum + ms, 0))}ms added`)
  }
  console.log(`scroll containment${shard.suffix}: ${containment.length}/${matrixCases} routes kept the document at the viewport height`)
}
