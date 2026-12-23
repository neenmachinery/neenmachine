// After `bun run build`, run `node check/overlay-palette.mjs`. Starts and stops its own Vite preview.
// One table of ⌘K over each open overlay, in Chromium and WebKit, desktop and phone where the overlay exists. Then the
// dismiss layer's tap: a press on it, and the click that follows (WebKit's touch adjustment can send that click to the
// nearest option), closes the list and never picks an option; a press on it with no click does not eat the next click.
// FilterDisclosure also checks two separate Escape presses from search: clear, then dismiss with visible opener focus.
// Then a held Escape (keydown, repeats, keyup) on a nested layer closes only the top one, with focus on its opener; the
// next press closes the layer below (NM-207). With no layer open at the start, a held Escape acts once: on a new-ticket
// draft it opens "leave this draft?" once and never closes it, and in the phone artifact viewer it takes one step back (NM-211).
import assert from 'node:assert/strict'
import { settledExit, settledOpen, paint } from './settled-overlay.mjs'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const now = '2026-12-07T12:00:00Z'
const empty = { items: [], next_cursor: null, has_more: false, total: 0, limit: 50, offset: 0, events: [], next: null }
const project = { id: '1'.repeat(32), key: 'ZETA', name: 'overlay', description: '', archived: false, version: 1,
  ticket_count: 1, open_ticket_count: 1, doc_count: 0, arc_count: 0, created_at: now, updated_at: now,
  created_by: { name: 'overlay', login: null }, updated_by: { name: 'overlay', login: null } }
const ticket = { id: '2'.repeat(32), key: 'ZETA-1', number: 1, title: 'overlay ticket', status: 'todo', priority: 'none', labels: [],
  comment_count: 0, version: 1, created_at: now, updated_at: now, project: { id: project.id, key: project.key, name: project.name }, arc: null }
const file = { id: '3'.repeat(32), name: 'overlay.bin', kind: 'other', mime: 'application/octet-stream', size: 1, sha256: '0'.repeat(64),
  created_at: now, folder_id: null, raw_url: '/artifacts/api/files/raw', download_url: '/artifacts/api/files/raw' }
const memoryEntry = { id: 'm1', kind: 'people', summary: 'overlay fact', automatic: true, accepted: false, source_session_id: 'ses_overlay', created_at: now, updated_at: now }
const savedView = { id: '4'.repeat(32), name: 'overlay view', url: '/tasks?view=active', version: 1,
  created_at: now, updated_at: now, created_by: { name: 'overlay', login: null }, updated_by: { name: 'overlay', login: null } }
const fixtures = {
  '/agent/api/status': { engine: 'ready' },
  '/agent/api/accounts': { resident_conversation_id: 'main', accounts: [], providers: [] },
  '/agent/api/main': { conversation_id: 'main', messages: [], queue: [], active: null, warnings: [], status: { state: 'ready' }, has_older: false, last_event_id: 0 },
  '/agent/api/memory': { project_id: 'p_overlay', revision: '0'.repeat(64), profile: 'messaging', automatic: true,
    kinds: [{ key: 'people', name: 'People', description: 'People', entries: [memoryEntry] }], other: [] },
  '/agent/api/memory/entries/m1': { ...memoryEntry, body: 'overlay fact', truncated: false, sources: [], versions: [] },
  '/api/services': { checked_at: now, revision: 'fixture', error: null, storage: null, services: [] },
  '/activity/api/sources': {
    sources: [{ name: 'github', status: 'failed', last_polled_at: now, last_success_at: null, error: 'fixture failure' },
      ...['linear', 'neenmachine'].map((name) => ({ name, status: 'ok', last_polled_at: now, last_success_at: now, error: null }))],
    // Over 100 kinds, so the kind Select is a Combobox with its own popup.
    kinds: { github: Array.from({ length: 120 }, (_, index) => `kind_${index}`), linear: ['issue_created'], neenmachine: ['service_up'] },
  },
  '/activity/api/events': { next: null, events: [{ id: 1, source: 'neenmachine', kind: 'service_up', title: 'overlay event', url: null, scope: null, actor: null, occurred_at: now }] },
  '/activity/api/events/1/detail': { detail: null, error: null },
  '/artifacts/api/files': { folders: [], path: [], items: [file], total: 1 },
  [`/artifacts/api/files/${file.id}`]: file,
  '/artifacts/api/limits': { max_bytes: 2_000_000 },
  '/artifacts/api/pages': [{ id: 'overlay', title: 'overlay page', url: 'https://pages.invalid/p/overlay/', updated_at: now, version: 1, size: 1,
    file_count: 1, subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null,
    cover_url: null, last_opened_at: now, done_at: null, progress: null, series: null }],
  '/artifacts/api/pages/overlay/versions': [2, 1].map((version) => ({ version, current: version === 2, note: null, published_by: null,
    created_at: now, size: 1, file_count: 1, title: 'overlay page', restored_from: null })),
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  '/tasks/api/projects': { ...empty, items: [project], total: 1 },
  '/tasks/api/tickets': { items: [ticket], next_cursor: null, has_more: false },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
  '/tasks/api/views': { ...empty, items: [savedView], total: 1, limit: 100 },
}

// The overlay table: one row per overlay kind. A new overlay kind adds one row here and names its rule:
// - `palette` (a popup: Menu, Select, CheckMenu, Popover, Combobox): ⌘K closes the popup and opens the palette; the typed text is in
//   the palette's input; one Escape closes only the palette, the popup stays closed, and focus is on the popup's opener.
// - `modal` (a Dialog or sheet): ⌘K opens no palette; the modal stays open with focus inside it; the typed text goes to
//   the modal's focused field or nowhere, never to the page; one Escape closes the modal, and focus is on its opener.
// - `restore` (no overlay): ⌘K opens the palette; one Escape closes it and restores the focused control.
// `opener` finds the control that opens the overlay, `overlay` the open overlay; `phone` and `desktop` limit the widths.
const button = (name) => (page) => page.getByRole('button', { name, exact: true })
const overlays = [
  { kind: '⌘K with no overlay', rule: 'restore', path: '/agent', async check(page, { path }) {
    await page.addInitScript(() => Object.defineProperty(navigator, 'platform', { value: 'MacIntel' }))
    await page.goto(base + path)
    const composer = page.getByPlaceholder('write a message')
    await page.locator('textarea[placeholder="write a message"]:enabled').waitFor()
    const palette = page.getByRole('dialog', { name: 'go to a page or search' })
    for (let i = 1; i <= 20; i++) {
      await composer.focus()
      assert.ok(await composer.evaluate(el => document.activeElement === el), 'composer has focus before ⌘K')
      await page.keyboard.press('Meta+k')
      await palette.getByRole('combobox', { name: 'page or search text' }).waitFor()
      const popup = await palette.elementHandle()
      await settledOpen(page, popup)
      await page.keyboard.press('Escape')
      await settledExit(page, popup)
      const restored = await composer.evaluate(el => document.activeElement === el)
      if (!restored) return `press ${i}/20: focus on ${await active(page)}`
      assert.equal(await palette.count(), 0, 'one Escape closes the palette')
    }
    // P-01: on a settled route, the landing heading is not a control that opened the palette.
    await page.goto(base + '/')
    const home = page.getByRole('heading', { name: 'Home', exact: true })
    await home.waitFor()
    assert.equal(await active(page), 'h1 "Home"', 'Home has route landing focus before ⌘K')
    await page.keyboard.press('Meta+k')
    await palette.getByRole('combobox', { name: 'page or search text' }).waitFor()
    const popup = await palette.elementHandle()
    await settledOpen(page, popup)
    await page.keyboard.press('Escape')
    await settledExit(page, popup)
    assert.equal(await palette.count(), 0, 'one Escape closes the palette')
    const observed = await active(page)
    const opener = 'button "go to a page or search"'
    assert.equal(observed, opener, `P-01: Escape should return to the palette opener ${opener}; observed ${observed}`)
    return 'ok'
  } },
  { kind: 'Menu', rule: 'palette', path: '/tasks', opener: (page) => page.locator('[data-task-view-trigger]'), overlay: (page) => page.getByRole('menu', { name: 'ticket views' }) },
  { kind: 'Menu (submenu)', rule: 'palette', path: '/tasks', opener: (page) => page.locator('[data-task-view-trigger]'), overlay: (page) => page.getByRole('menu', { name: 'overlay view' }), check: checkMenuSubmenu },
  { kind: 'Menu (page actions)', rule: 'palette', path: '/pages/overlay', opener: button('page actions'), overlay: (page) => page.getByRole('menu', { name: 'page actions' }) },
  { kind: 'Select', rule: 'palette', path: '/activity', opener: (page) => page.getByRole('combobox', { name: 'source all sources', exact: true }), overlay: (page) => page.locator('.choice-popup [role=listbox]'), desktop: true },
  { kind: 'Combobox (Select over 100 options)', rule: 'palette', path: '/activity', opener: (page) => page.getByRole('combobox', { name: 'kind', exact: true }), overlay: (page) => page.locator('.choice-popup [role=listbox]'), desktop: true },
  { kind: 'FilterDisclosure popover', rule: 'palette', path: '/tasks', opener: (page) => page.getByRole('button', { name: /^filters/ }), overlay: (page) => page.getByRole('dialog', { name: 'filter tickets' }), desktop: true, check: checkFilter },
  { kind: 'Popover (failed source)', rule: 'palette', path: '/activity', opener: (page) => page.getByTitle('github poll failed'), overlay: (page) => page.getByRole('dialog', { name: 'github poll failed' }) },
  { kind: 'Popover (new folder)', rule: 'palette', path: '/artifacts', opener: button('new folder'), overlay: (page) => page.getByRole('dialog', { name: 'new folder' }) },
  { kind: 'Popover (upload with curl)', rule: 'palette', path: '/artifacts', opener: button('upload with curl'), overlay: (page) => page.getByRole('dialog', { name: 'upload with curl' }) },
  { kind: 'Popover (? shortcuts)', rule: 'palette', path: '/activity', opener: button('keyboard shortcuts'), overlay: (page) => page.getByRole('dialog', { name: 'keyboard shortcuts' }), desktop: true },
  { kind: 'Dialog (publish page)', rule: 'modal', path: '/pages', opener: button('publish page'), overlay: (page) => page.getByRole('dialog', { name: 'publish page' }) },
  { kind: 'Dialog (agent accounts)', rule: 'modal', path: '/agent', opener: button('accounts and limits'), overlay: (page) => page.getByRole('dialog', { name: 'accounts and limits' }) },
  { kind: 'Dialog (memory delete)', rule: 'modal', path: '/agent?memory', opener: button('delete “overlay fact”'), overlay: (page) => page.getByRole('dialog', { name: 'delete this memory?' }), check: checkMemoryDelete },
  { kind: 'FilterDisclosure sheet', rule: 'modal', path: '/tasks', opener: (page) => page.getByRole('button', { name: /^filters/ }), overlay: (page) => page.getByRole('dialog', { name: 'filter tickets' }), phone: true, check: checkFilter },
  { kind: 'sheet (page notes)', rule: 'modal', path: '/pages/overlay', opener: (page) => page.getByRole('button', { name: /^notes/ }), overlay: (page) => page.getByRole('dialog', { name: 'notes' }), phone: true },
  { kind: 'sheet (agent dock)', rule: 'modal', path: '/tasks', opener: button('agent dock'), overlay: (page) => page.getByRole('dialog', { name: 'agent', exact: true }), phone: true,
    check: checkDock },
  { kind: 'sheet (phone menu)', rule: 'modal', path: '/activity', opener: button('open menu'), overlay: (page) => page.getByRole('dialog', { name: 'main' }), phone: true },
]

const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: Number(process.env.OVERLAY_PALETTE_PORT ?? 0), strictPort: true },
  plugins: [{ name: 'composer-stream', configurePreviewServer(server) {
    server.middlewares.use('/agent/api/main/events', (_req, res) => {
      res.writeHead(200, { 'Content-Type': 'text/event-stream' }).write(': ready\n\n')
    })
  } }] })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
const results = []
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) {
        const touch = width < 700
        for (const row of overlays) {
          if ((row.desktop && touch) || (row.phone && !touch)) continue
          const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch,
            isMobile: touch && row.check === checkDock, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          await context.route('**/api/**', (route) => {
            if (route.request().method() !== 'GET') return route.abort()
            if (new URL(route.request().url()).pathname === '/agent/api/main/events') return route.continue()
            return route.fulfill({ json: fixtures[new URL(route.request().url()).pathname] ?? empty })
          })
          const page = await context.newPage()
          const actual = await (row.check ?? check)(page, row).catch((error) => `error: ${error.message.split('\n')[0]}`)
          results.push({ case: `${engine.name()} ${width}`, overlay: row.kind, rule: row.rule, actual, ok: actual === 'ok' })
          await context.close()
        }
      }
      // A real tap 2-6 px below the list: WebKit's touch adjustment moves its mouse events and click into the list.
      // Chromium moves the whole tap, pointerdown included, onto the option: the layer never sees it, so no row there.
      if (engine === webkit) for (const width of [1440, 390]) for (const below of [2, 4, 6]) {
        const context = await browser.newContext({ viewport: { width, height: 900 }, hasTouch: true, isMobile: width < 700, serviceWorkers: 'block' })
        await context.route('**/api/**', (route) => route.fulfill({ json: fixtures[new URL(route.request().url()).pathname] ?? empty }))
        const page = await context.newPage()
        const actual = await dismissTouch(page, below).catch((error) => `error: ${error.message.split('\n')[0]}`)
        results.push({ case: `${engine.name()} ${width} touch`, overlay: 'Select dismiss layer', rule: `tap +${below}px`, actual, ok: actual === 'ok' })
        await context.close()
      }
      for (const [rule, run] of [['cancelled press, then a click', cancelledPress], ['right-click, then Enter on a button', rightClickThenKey]]) {
        const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
        context.setDefaultTimeout(5000)
        await context.route('**/api/**', (route) => route.fulfill({ json: fixtures[new URL(route.request().url()).pathname] ?? empty }))
        const actual = await run(await context.newPage()).catch((error) => `error: ${error.message.split('\n')[0]}`)
        results.push({ case: `${engine.name()} 1440`, overlay: 'Select dismiss layer', rule, actual, ok: actual === 'ok' })
        await context.close()
      }
      for (const [width, overlay, run] of [[1440, 'delete confirm over page history', heldOverHistory], [390, 'Select over phone filters sheet', heldOverFilters],
        [1440, 'no layer: new-ticket draft', heldOnDraft], [390, 'no layer: artifact viewer', heldInViewer]]) {
        const context = await browser.newContext({ viewport: { width, height: 900 }, hasTouch: width < 700, serviceWorkers: 'block' })
        context.setDefaultTimeout(5000)
        await context.route('**/api/**', (route) => {
          if (route.request().method() !== 'GET') return route.abort()
          return route.fulfill({ json: fixtures[new URL(route.request().url()).pathname] ?? empty })
        })
        const actual = await run(await context.newPage()).catch((error) => `error: ${error.message.split('\n')[0]}`)
        results.push({ case: `${engine.name()} ${width}`, overlay, rule: 'held Escape', actual, ok: actual === 'ok' })
        await context.close()
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  console.table(results)
  await server.close()
}
assert.deepEqual(results.filter(({ ok }) => !ok), [], 'each open overlay follows its rule: ⌘K, Escape, a held Escape')

async function check(page, { rule, path, opener, overlay }) {
  await page.goto(base + path)
  const trigger = opener(page)
  await trigger.click()
  return checkOpenOverlay(page, rule, overlay(page), trigger)
}

async function checkMenuSubmenu(page, { rule, path, opener, overlay }) {
  await page.goto(base + path)
  const trigger = opener(page)
  await trigger.click()
  const rootMenu = page.getByRole('menu', { name: 'ticket views' })
  await rootMenu.waitFor()
  await rootMenu.getByRole('menuitem', { name: 'overlay view' }).click()
  const submenu = overlay(page)
  await submenu.waitFor()
  const result = await checkOpenOverlay(page, rule, submenu, trigger)
  if (result !== 'ok') return result
  if (await rootMenu.isVisible()) return 'root menu still open after submenu ⌘K + Escape'
  return 'ok'
}

async function checkMemoryDelete(page, { rule, path, opener, overlay }) {
  await page.goto(base + path)
  await page.getByRole('button', { name: /overlay fact/ }).click()
  const trigger = opener(page)
  await trigger.click()
  return checkOpenOverlay(page, rule, overlay(page), trigger)
}

async function checkFilter(page, { rule, path, opener, overlay }) {
  await page.goto(base + path)
  const trigger = opener(page)
  await trigger.click()
  const disclosure = overlay(page)
  const popup = await disclosure.elementHandle()
  await settledOpen(page, popup)
  const search = await disclosure.getByRole('searchbox', { name: 'search tickets', exact: true }).elementHandle()
  const query = 'overlay'
  await search.fill(query)
  // The controlled search writes q after a debounce. Wait for that commit, then check the value and focus at keydown.
  await page.waitForURL(url => url.searchParams.get('q') === query)
  await paint(page)
  const keys = await search.evaluateHandle(input => {
    const events = []
    const record = event => {
      if (event.key !== 'Escape') return
      events.push(event.type === 'keydown'
        ? [event.type, event.repeat, event.target === input && document.activeElement === input ? input.value : null]
        : [event.type, event.repeat])
    }
    window.addEventListener('keydown', record, { capture: true })
    window.addEventListener('keyup', record, { capture: true })
    return events
  })
  await page.keyboard.press('Escape')
  await paint(page)
  assert.deepEqual(await keys.jsonValue(), [['keydown', false, query], ['keyup', false]],
    'Escape 1 is one non-repeat press from the focused, non-empty filter search')
  assert.equal(await search.inputValue(), '', 'Escape 1 clears the filter search')
  assert.ok(await popup.evaluate(node => node.isConnected && node.hasAttribute('data-open')) && await disclosure.isVisible(),
    'Escape 1 keeps FilterDisclosure open')
  assert.ok(await search.evaluate(node => node === document.activeElement), 'Escape 1 keeps focus in the filter search')
  await page.waitForURL(url => !url.searchParams.has('q'))
  await paint(page)

  await page.keyboard.press('Escape')
  await settledExit(page, popup)
  await paint(page)
  assert.deepEqual(await keys.jsonValue(), [['keydown', false, query], ['keyup', false], ['keydown', false, ''], ['keyup', false]],
    'Escape 2 is one non-repeat press from the focused, empty filter search')
  assert.ok(!await disclosure.isVisible(), 'Escape 2 closes FilterDisclosure')
  assert.ok(await trigger.isVisible() && await trigger.evaluate(node => node.matches(':focus-visible')),
    'Escape 2 restores visible focus to the filters trigger')

  // Reopen for the existing palette/modal checks, including Escape from Done on the sheet.
  await trigger.click()
  return checkOpenOverlay(page, rule, disclosure, trigger)
}

async function checkDock(page, { rule, path, opener, overlay }) {
  const problems = []
  const preview = page.locator('.detail-panel')
  for (const route of [path, '/activity?id=1']) for (const mode of ['tap', '] from body', '] from focused element']) {
    const inPreview = route !== path
    await page.goto(base + route)
    if (!inPreview) await page.getByText('overlay ticket', { exact: true }).waitFor()
    const trigger = inPreview ? preview.getByRole('button', { name: 'agent dock', exact: true }) : opener(page)
    await trigger.waitFor()
    const focused = inPreview ? preview : button('open menu')(page)
    const open = async () => {
      if (mode === 'tap') return trigger.tap()
      if (mode === '] from body') await page.evaluate(() => document.activeElement?.blur())
      else await focused.focus()
      await page.keyboard.press(']')
    }
    const target = mode === '] from focused element' ? focused : trigger
    const sheet = overlay(page)
    if (mode !== 'tap') {
      // Test Escape without ⌘K first, so a stacked palette cannot mask a focus-return failure.
      await open()
      await sheet.waitFor()
      const failure = await escapeOverlay(page, sheet, target)
      if (failure) problems.push(`${route} ${mode}, Escape alone: ${failure}`)
    }
    await open()
    await sheet.waitFor()
    const composer = sheet.locator('textarea:enabled')
    await composer.fill('draft ')
    const result = await checkOpenOverlay(page, rule, sheet, target, composer)
    if (result !== 'ok') problems.push(`${route} ${mode}, ⌘K then Escape: ${result}`)
  }
  return problems.join('; ') || 'ok'
}

async function checkOpenOverlay(page, rule, overlay, trigger, composer) {
  const layer = await overlay.evaluateHandle(node => node.closest('.choice-popup') ?? node)
  await settledOpen(page, layer)
  const palette = page.locator('.dialog.palette')
  const paletteInput = page.getByRole('combobox', { name: 'page or search text' })
  await page.keyboard.press(await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
  const problems = []
  if (rule === 'palette') {
    await paletteInput.waitFor()
    await page.keyboard.type('zq')
    const typed = await paletteInput.inputValue()
    if (typed !== 'zq') problems.push(`palette input "${typed}" (focus: ${await active(page)})`)
    await settledExit(page, layer, true)
  } else {
    await paint(page)
    if (await palette.count()) problems.push('palette opened')
    await page.keyboard.type('zq')
    if (!await overlay.isVisible()) problems.push('modal closed on ⌘K')
    else {
      if (!(await overlay.evaluate((node) => node.contains(document.activeElement)))) problems.push(`focus left the modal (${await active(page)})`)
      if (composer && await composer.inputValue() !== 'draft zq') problems.push('typed text did not stay in the dock composer')
    }
    const leaked = await page.evaluate(() => [...document.querySelectorAll('input, textarea')]
      .filter((field) => field.value.includes('zq') && !field.closest('.dialog[data-open]')).length)
    if (leaked) problems.push('typed text reached the page')
  }
  // A filter search owns the first Escape with a query. Move to Done to test the modal's Escape separately.
  if (rule === 'modal' && await overlay.getByRole('searchbox', { name: 'search tickets' }).count()) {
    if (await overlay.getByRole('searchbox', { name: 'search tickets' }).inputValue() !== 'zq') problems.push('typed text did not stay in the search')
    await overlay.getByRole('button', { name: 'done', exact: true }).focus()
  }
  const failure = await escapeOverlay(page, overlay, trigger)
  if (failure) problems.push(failure)
  return problems.join('; ') || 'ok'
}

async function escapeOverlay(page, overlay, trigger) {
  const node = await (await page.locator('.dialog.palette').count() ? page.locator('.dialog.palette') : overlay).elementHandle()
  await page.keyboard.press('Escape')
  await settledExit(page, node)
  const problems = []
  if (await page.locator('.dialog.palette').count()) problems.push('palette still open after one Escape')
  if (await overlay.isVisible()) problems.push('overlay open after one Escape')
  if (!(await trigger.evaluate((node) => node === document.activeElement))) problems.push(`focus on ${await active(page)}, not the opener`)
  return problems.join('; ')
}

// Open layers: dialogs, sheets and open lists.
function layers(page) {
  return page.locator('.dialog[data-open], .choice-popup[data-open]').count()
}

// The delete confirm over page history (two dialogs).
async function heldOverHistory(page) {
  await page.goto(base + '/pages/overlay')
  const actions = page.getByRole('button', { name: 'page actions' })
  await actions.click()
  await page.getByRole('menuitem', { name: 'history…' }).click()
  const history = page.getByRole('dialog', { name: 'history of overlay page' })
  const remove = history.getByRole('button', { name: 'delete version 1…' })
  await remove.click()
  await page.getByRole('dialog', { name: 'delete version 1?' }).waitFor()
  return heldEscape(page, history, remove, actions)
}

// The project Select over the phone filters sheet (a popup over a modal).
async function heldOverFilters(page) {
  await page.goto(base + '/tasks')
  const filters = page.getByRole('button', { name: /^filters/ })
  await filters.click()
  const sheet = page.locator('.dialog[data-open]')
  const select = sheet.getByRole('combobox').first()
  await select.click()
  await page.locator('.choice-popup[data-open] [role=listbox]').waitFor()
  return heldEscape(page, sheet, select, filters)
}

// Escape down, four repeats, up: only the top layer closes, and focus is on its opener. Then one press closes `lower`.
async function heldEscape(page, lower, upperOpener, lowerOpener) {
  await page.evaluate(() => {
    window.repeats = 0
    window.addEventListener('keydown', (event) => { if (event.key === 'Escape' && event.repeat) window.repeats++ }, true)
  })
  const upper = await page.locator('.dialog[data-open]:not(:has(~.dialog[data-open])), .choice-popup[data-open]').last().elementHandle()
  await page.keyboard.down('Escape')
  for (let repeat = 0; repeat < 4; repeat++) {
    await paint(page)
    await page.keyboard.down('Escape')
  }
  await page.keyboard.up('Escape')
  await settledExit(page, upper, true)
  const problems = []
  const repeats = await page.evaluate(() => window.repeats)
  if (repeats < 4) problems.push(`${repeats} repeat keydowns sent, not 4`)
  const open = await layers(page)
  if (open !== 1) problems.push(`${open} layers open after a held Escape, not 1`)
  if (!await lower.isVisible()) problems.push('the lower layer closed')
  else if (!(await upperOpener.evaluate((node) => node === document.activeElement))) problems.push(`focus on ${await active(page)}, not the top layer's opener`)
  if (problems.length) return problems.join('; ')
  const failure = await escapeOverlay(page, lower, lowerOpener)
  return failure ? `second press: ${failure}` : 'ok'
}

// Escape down, four repeats, up. Returns a problem when the page did not get the four repeats.
async function holdEscape(page) {
  await page.evaluate(() => {
    window.repeats = 0
    window.addEventListener('keydown', (event) => { if (event.key === 'Escape' && event.repeat) window.repeats++ }, true)
  })
  await page.keyboard.down('Escape')
  for (let repeat = 0; repeat < 4; repeat++) {
    await paint(page)
    await page.keyboard.down('Escape')
  }
  await page.keyboard.up('Escape')
  await paint(page)
  const repeats = await page.evaluate(() => window.repeats)
  return repeats < 4 ? [`${repeats} repeat keydowns sent, not 4`] : []
}

// A typed new-ticket draft: one press asks "leave this draft?"; a held press asks once, and no repeat answers it.
async function heldOnDraft(page) {
  await page.goto(base + '/tasks')
  await button('new ticket')(page).click()
  await page.locator('#ticket-title').fill('draft')
  // Each time the dialog opens or closes, as it happens: a repeat that closes it and the next that opens it again.
  await page.evaluate(() => {
    window.flips = []
    let open = false
    new MutationObserver(() => {
      const now = [...document.querySelectorAll('.dialog[data-open]')].some(popup => popup.querySelector('h2')?.textContent === 'leave this draft?')
      if (now === open) return
      open = now
      window.flips.push(open ? 'open' : 'closed')
    }).observe(document.body, { subtree: true, childList: true, attributes: true })
  })
  const problems = await holdEscape(page)
  const flips = await page.evaluate(() => window.flips.join(', '))
  if (flips !== 'open') problems.push(`"leave this draft?" ${flips || 'never opened'}, not opened once`)
  const draft = page.getByRole('dialog', { name: 'leave this draft?' })
  if (await draft.count()) await settledOpen(page, await draft.elementHandle())
  const keep = draft.getByRole('button', { name: 'keep editing' })
  if (!await keep.isVisible()) problems.push('"leave this draft?" is not open after the hold')
  else if (!(await keep.evaluate((node) => node === document.activeElement))) problems.push(`focus on ${await active(page)}, not keep editing`)
  return problems.join('; ') || 'ok'
}

// The phone artifact viewer: one press goes back to the file's folder with the file selected; a held press goes there too.
async function heldInViewer(page) {
  await page.goto(`${base}/artifacts/${file.id}`)
  await page.locator('.artifact-name').waitFor()
  const problems = await holdEscape(page)
  const url = new URL(page.url())
  if (url.pathname + url.search !== `/artifacts?id=${file.id}`) problems.push(`at ${url.pathname + url.search}, not /artifacts?id=${file.id}`)
  return problems.join('; ') || 'ok'
}

// A tap a few px below the open list: nothing of it may reach the list, and no option is picked.
async function dismissTouch(page, below) {
  await page.goto(base + '/activity')
  await page.getByRole('combobox', { name: 'source all sources', exact: true }).tap()
  const popup = page.locator('.choice-popup')
  await popup.locator('[role=listbox]').waitFor()
  const box = await popup.boundingBox()
  // Registered on the document, so it sees what passes the dismiss layer's window listener.
  await page.evaluate(() => {
    window.reached = []
    for (const type of ['pointerdown', 'mousedown', 'mouseup', 'click']) document.addEventListener(type, (event) => {
      if (event.target.closest?.('.choice-popup')) window.reached.push(`${type} on ${event.target.className}`)
    }, true)
  })
  const node = await popup.elementHandle()
  await page.touchscreen.tap(box.x + 20, box.y + box.height + below)
  await settledExit(page, node, true)
  const problems = await page.evaluate(() => window.reached)
  if (new URL(page.url()).searchParams.has('source')) problems.push(`picked ${new URL(page.url()).search}`)
  // A Select keeps its closed list mounted, marked data-closed.
  if (await page.locator('.choice-popup[data-open]').count()) problems.push('list still open')
  return problems.join('; ') || 'ok'
}

// A press on the layer that ends with no click (a cancelled touch, a swipe): the user's next click, within the tap's
// 1 s, still works, because its own press ends the swallow.
async function cancelledPress(page) {
  await page.goto(base + '/activity')
  await page.getByRole('combobox', { name: 'source all sources', exact: true }).click()
  const node = await page.locator('.choice-popup[data-open]').elementHandle()
  await page.locator('.choice-backdrop').evaluate((layer) => {
    layer.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerType: 'touch', isPrimary: true }))
    layer.dispatchEvent(new PointerEvent('pointercancel', { bubbles: true, pointerType: 'touch', isPrimary: true }))
  })
  await page.keyboard.press('Escape')
  await settledExit(page, node, true)
  await page.locator('#site-nav').getByRole('link', { name: 'pages', exact: true }).click()
  return page.waitForURL('**/pages', { timeout: 500 }).then(() => 'ok', () => `click dropped, still at ${new URL(page.url()).pathname}`)
}

// A right-click on the layer (a press with no click), then a key activates a focused button within the tap's 1 s: the
// key's click is the user's, not the tap's, so it works.
async function rightClickThenKey(page) {
  await page.goto(base + '/activity')
  await page.getByRole('combobox', { name: 'source all sources', exact: true }).click()
  const node = await page.locator('.choice-popup[data-open]').elementHandle()
  const box = await page.locator('.choice-popup').boundingBox()
  await page.mouse.click(box.x + 20, box.y + box.height + 40, { button: 'right' })
  // WebKit keeps the list open after a right-click.
  if (await page.locator('.choice-popup[data-open]').count()) await page.keyboard.press('Escape')
  await settledExit(page, node, true)
  await button('keyboard shortcuts')(page).press('Enter')
  return page.getByRole('dialog', { name: 'keyboard shortcuts' }).waitFor({ timeout: 500 })
    .then(() => 'ok', async () => `Enter dropped (focus on ${await active(page)})`)
}

function active(page) {
  return page.evaluate(() => {
    const el = document.activeElement
    return el ? `${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') ?? el.textContent ?? '').trim().slice(0, 30)}"` : 'none'
  })
}
