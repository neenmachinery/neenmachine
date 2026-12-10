// Local browser check against a built Vite preview (see header-width.mjs for Playwright setup):
// node web/check/search-field-keys.mjs http://127.0.0.1:4173
// One table for the shared SearchField keys (`searchFieldKey` in ui.tsx) on every page that has the field:
// page x state (text, empty, zero results) x key (Escape, ↓) -> where focus goes, and, for Escape in an empty field
// with a panel open, whether the next Escape closes it.
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
assert.ok(base, 'usage: node check/search-field-keys.mjs http://127.0.0.1:<port>')
const now = new Date().toISOString()
// A query no fixture row matches: the mock answers any request that carries it with the page's empty list.
const none = 'zzq'

const file = {
  id: 'ux-file', name: 'ux file.txt', kind: 'text', mime: 'text/plain', size: 12, sha256: 'a'.repeat(64), created_at: now, folder_id: null,
  raw_url: '/artifacts/api/files/ux-file/raw', download_url: '/artifacts/api/files/ux-file/raw?download=1',
}
const files = (items) => ({ '/artifacts/api/files': { folders: [], path: [], items, total: items.length }, '/artifacts/api/files/ux-file': file, '/artifacts/api/limits': { max_bytes: 2_000_000 } })
const project = { id: '1'.repeat(32), key: 'UX', name: 'ux', description: '', archived: false, version: 1, ticket_count: 2, open_ticket_count: 2,
  doc_count: 0, arc_count: 0, created_at: now, updated_at: now, created_by: { name: 'ux', login: null }, updated_by: { name: 'ux', login: null } }
const ticket = (n) => ({ id: n.toString(16).padStart(32, '0'), key: `UX-${n}`, number: n, title: `ux ticket ${n}`, status: 'todo', priority: 'none',
  labels: [], comment_count: 0, version: 1, created_at: now, updated_at: now, project: { id: project.id, key: 'UX', name: 'ux' }, arc: null, body: '', comments: [] })
const conversation = { id: 'c1', title: 'ux conversation', preview: 'hi', updated_at: now, created_at: now, archived_at: null, running: false, pending_approvals: 0 }
const entry = { id: 'e1', root_type: 'file', root_id: 'f1', name: 'ux trashed.txt', kind: 'text', deleted_at: now, path: [], folders: 0, files: 1, size: 3 }
const published = { id: 'ux-page', title: 'ux page', url: new URL('/ux-page.html', base).href, updated_at: now, size: 128, file_count: 1, version: 1, subtitle: null,
  kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null }

// `first`: the list's first row target (`results` when a typed query shows another list). `panel`: the page opens a
// panel or preview for that row.
const pages = [
  { name: 'artifacts Finder', path: '/artifacts', width: 1440, responses: files([file]), empty: files([]),
    first: (page) => page.getByRole('listbox', { name: 'artifacts', exact: true }), row: (page) => page.locator('.finder-row', { hasText: 'ux file.txt' }),
    results: (page) => page.locator('[data-id="ux-file"]'), panel: true },
  { name: 'artifacts list', path: '/artifacts', width: 1000, responses: files([file]), empty: files([]),
    first: (page) => page.locator('[data-id="ux-file"]'), panel: true },
  { name: 'artifacts trash', path: '/artifacts?view=trash', width: 1440,
    responses: { '/artifacts/api/trash': { items: [entry], total: 1 }, '/artifacts/api/limits': { max_bytes: 2_000_000 } }, empty: { '/artifacts/api/trash': { items: [], total: 0 } },
    first: (page) => page.locator('[data-id="e1"]'), panel: true },
  { name: 'tasks', path: '/tasks', width: 1440,
    responses: {
      '/tasks/api/projects': { items: [project], total: 1, limit: 50, offset: 0 }, '/tasks/api/tickets': { items: [ticket(1), ticket(2)], next_cursor: null, has_more: false },
      '/tasks/api/tickets/UX-1': ticket(1), '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false }, '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
    },
    empty: { '/tasks/api/tickets': { items: [], next_cursor: null, has_more: false } },
    first: (page) => page.locator('[data-id="UX-1"]'), panel: true },
  { name: 'agent', path: '/agent', width: 1440,
    responses: {
      '/agent/api/status': { engine: 'ready', approval_mode: 'auto', zeta_revision: '0', protocol_version: '1.2', capabilities: [], last_reconnect_at: now, degraded_cause: null,
        resident: { controllers: 1, controller_limit: 1, sessions: 1, session_limit: 1 }, limits: { rate: { used: 0, limit: 20 }, daily: { requests: 0, request_limit: 200, tokens: 0, token_limit: 1000000, reset_at: now, blocked: false } } },
      '/agent/api/approvals': { approvals: [] }, '/agent/api/conversations': { conversations: [conversation] },
      '/agent/api/conversations/c1': { ...conversation, messages: [], approvals: [], last_event_id: 0 }, '/agent/api/accounts': { revision: 1, accounts: [], resident_conversation_id: null, providers: [] },
    },
    empty: { '/agent/api/conversations': { conversations: [] } },
    first: (page) => page.locator('[data-id="c1"]'), panel: true },
  { name: 'activity', path: '/activity', width: 1440,
    responses: {
      '/activity/api/sources': {
        sources: ['github', 'linear', 'neenmachine'].map((name) => ({ name, status: 'never', last_polled_at: null, last_success_at: null, error: null })),
        kinds: { github: ['pr_opened'], linear: ['issue_created'], neenmachine: ['service_up'] },
      },
      '/activity/api/events': { next: null, events: [{ id: 1, source: 'neenmachine', kind: 'service_up', title: 'ux event', url: null, scope: null, actor: null, occurred_at: now }] },
    },
    empty: { '/activity/api/events': { next: null, events: [] } },
    first: (page) => page.locator('[data-id="1"]'), panel: true },
  // No `focusList` target: ↓ is the page's own key, and Escape in an empty field leaves the field (to the body, as
  // on main), since there is no panel to close.
  { name: 'pages', path: '/pages', width: 1440,
    responses: { '/artifacts/api/pages': [published], '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false } },
    empty: { '/artifacts/api/pages': [] },
    first: (page) => page.locator('[data-id="ux-page"]'), panel: false, blur: true },
]

// Where focus must be after the key, and whether the row opens the first row's panel first (Escape in an empty field).
const table = []
for (const spec of pages) {
  const field = (page) => page.locator('.search-field input')
  const body = (page) => page.locator('body')
  for (const [state, key, target, panel] of [
    ['text', 'Escape', field],
    ['text', 'ArrowDown', spec.results ?? spec.first],
    ['empty', 'Escape', spec.blur ? body : spec.first, spec.panel],
    ['empty', 'ArrowDown', spec.first],
    ['zero results', 'Escape', field],
    ['zero results', 'ArrowDown', field],
  ]) table.push({ spec, state, key, target, panel })
}

const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const { spec, state, key, target, panel } of table) {
      const page = await browser.newPage({ viewport: { width: spec.width, height: 900 }, serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      await page.addInitScript(() => Object.defineProperty(navigator, 'platform', { value: 'MacIntel' }))
      await page.route('**/*', (route) => {
        const url = new URL(route.request().url())
        if (url.origin !== new URL(base).origin) return route.continue()
        if (route.request().method() !== 'GET') return route.abort()
        const empty = [...url.searchParams.values()].some((value) => value.includes(none))
        const responses = empty ? { ...spec.responses, ...spec.empty } : spec.responses
        if (url.pathname in responses) return route.fulfill({ json: responses[url.pathname] })
        if (url.pathname.endsWith('/events') || url.pathname.endsWith('/stream')) return route.fulfill({ status: 204, body: '' })
        if (url.pathname.includes('/api/')) return route.fulfill({ json: {} })
        return route.continue()
      })
      const label = `${engine} ${spec.name} ${state} ${key === 'ArrowDown' ? '↓' : key}`
      try {
        await page.goto(base + spec.path)
        const first = spec.first(page)
        await (spec.row?.(page) ?? first).waitFor()
        const search = page.locator('.search-field input')
        const preview = page.getByRole('region', { name: 'preview' })
        if (panel) {
          await (spec.row?.(page) ?? first).click()
          await preview.waitFor()
        }
        await search.click()
        if (state === 'text') await page.keyboard.type('ux')
        if (state === 'zero results') await page.keyboard.type(none)
        // The query reaches the list (URL, then a filtered or refetched list) before the key.
        await page.waitForTimeout(state === 'empty' ? 100 : 600)
        await page.keyboard.press(key)
        const want = target(page)
        await want.and(page.locator(':focus')).waitFor({ timeout: 1500 }).catch(() => {})
        const actual = await page.evaluate(() => {
          const node = document.activeElement
          return node === document.body ? 'BODY' : `${node.tagName}${node.getAttribute('aria-label') ? `[${node.getAttribute('aria-label')}]` : ''}${node.dataset.id ? `#${node.dataset.id}` : ''}`
        })
        const focused = await want.evaluate((node) => node === document.activeElement || (node === document.body && document.activeElement === null))
        assert.ok(focused, `${label}: focus on the expected target (actual: ${actual})`)
        if (key === 'Escape' && state !== 'empty') assert.equal(await search.inputValue(), '', `${label}: the field is cleared`)
        let closes = ''
        if (panel) {
          assert.equal(await preview.isVisible(), true, `${label}: the first Escape leaves the panel open`)
          await page.keyboard.press('Escape')
          await preview.waitFor({ state: 'hidden', timeout: 2000 }).catch(() => {})
          assert.equal(await preview.isVisible(), false, `${label}: the second Escape closes the panel`)
          closes = ', second Escape closes the panel'
        }
        console.log(`ok ${label}: focus ${actual}${closes}`)
      } catch (error) {
        const message = error.message.startsWith(label) ? error.message.split('\n')[0] : `${label}: ${error.message.split('\n')[0]}`
        failures.push(message)
        console.log(`FAIL ${message}`)
      } finally {
        await page.close()
      }
    }
  } finally {
    await browser.close()
  }
}
assert.deepEqual(failures, [], `${failures.length} of ${table.length * 2} rows failed`)
