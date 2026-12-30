// Local browser check against a built Vite preview (see header-width.mjs for Playwright setup):
// node web/check/list-more-focus.mjs http://localhost:4173
// Each load-more list has three pages. Per list: a failed load keeps focus on its retry; a double press while busy
// sends one request; each load (middle page, then last page) moves focus to the first new row, never to the body.
// Then each write button that is busy while its request runs: focus stays on it (aria-disabled, not disabled), and is
// not on the body once the request settles.
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const per = 3
const at = (n) => new Date(Date.UTC(2026, 11, 7, 12, 0) - n * 60_000).toISOString()
const author = { name: 'ux test', login: null }
const project = (n) => ({
  id: n.toString(16).padStart(32, '0'), key: `UX${n}`, name: `project ${n}`, description: '', archived: false, version: 1,
  ticket_count: 0, open_ticket_count: 0, doc_count: 0, arc_count: 0,
  created_at: at(n), updated_at: at(n), created_by: author, updated_by: author,
})
const event = (n) => ({ id: n + 1, source: 'github', kind: 'pr_opened', title: `event ${n}`, url: null, scope: null, actor: null, occurred_at: at(n) })
const board = (n) => ({ id: `board-${n}`, title: `board ${n}`, revision: 1, updated_at: at(n) })
const hex = (n) => n.toString(16).padStart(32, '0')
const join = (n) => ({ id: hex(n + 1), machine_id: hex(99), address: `laptop/ux/join-${n}`, session_id: `s${n}`, lease_expires_at: at(-60), state: 'active' })
const range = (start) => Array.from({ length: per }, (_, i) => start + i)

// `page(url)` answers a list request with its page index (0-2) and body. `row(n)` is the focused row's identity.
// `empty`: a page that adds no row but keeps the cursor; focus stays on the button.
const lists = {
  tasks: {
    path: '/tasks?view=projects', button: /^show more/, list: '/tasks/api/projects',
    page(url) {
      const offset = Number(url.searchParams.get('offset') ?? 0)
      return [offset / per, { items: range(offset).map(project), total: per * 3, limit: 50, offset }]
    },
    row: (n) => `UX${n}`,
  },
  activity: {
    path: '/activity', button: 'show older', list: '/activity/api/events',
    page(url) {
      const index = Number(url.searchParams.get('before') ?? 0)
      return [index, { events: range(index * per).map(event), next: index < 2 ? String(index + 1) : null }]
    },
    empty: { events: [], next: '1' },
    row: (n) => String(n + 1),
  },
  boards: {
    path: '/board', button: 'older boards', list: '/board/api/boards',
    page(url) {
      const offset = Number(url.searchParams.get('offset') ?? 0)
      return [offset / per, { items: range(offset).map(board), total: per * 3, limit: 50, offset }]
    },
    row: (n) => `/board/board-${n}`,
  },
  relay: {
    path: '/relay?view=joins', button: 'load older joins', list: '/relay/api/admin/joins',
    page(url) {
      // Cursors count down: page 0 links to cursor 2 (page 1), which links to cursor 1 (page 2).
      const index = { null: 0, 2: 1, 1: 2 }[url.searchParams.get('cursor')]
      return [index, { items: range(index * per).map(join), next_cursor: index < 2 ? String(2 - index) : null }]
    },
    row: (n) => hex(n + 1),
  },
}
const fixtures = {
  '/api/services': { services: [] },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
  '/relay/api/admin/messages': { items: [], next_cursor: null },
  '/relay/api/admin/machines': { items: [], next_cursor: null },
  '/relay/api/admin/enrollment-tokens': { items: [], next_cursor: null },
  '/activity/api/sources': {
    sources: ['github', 'linear', 'neenmachine'].map(name => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: ['pr_opened'], linear: [], neenmachine: [] },
  },
}

const failures = []

// Write buttons that are busy while their request runs. Each row opens `path`, runs `open` (a menu or dialog), fills
// `fill` ([label, text]), focuses `button` (or the menu `item`) (or the field labelled `from`, whose Enter submits its form) and presses
// Enter while the request `write` (method and path, plus `match` for its query) is held, then answers it with `reply` (HTTP `status`, default 200). `fail` answers the first matching request with a 503, so the
// button is a retry. `leaves`: success navigates away, so only the busy state is checked here.
const now = at(0)
const future = '2099-01-01T00:00:00Z'
const who = { name: 'ux test', login: null }
const key = 'UX'
const uxProject = { id: hex(1), key, name: 'ux project', description: '', archived: false, version: 1, ticket_count: 1, open_ticket_count: 1,
  doc_count: 0, arc_count: 0, created_at: now, updated_at: now, created_by: who, updated_by: who }
const ticket = { id: hex(2), key: 'UX-1', number: 1, title: 'ux ticket', status: 'todo', priority: 'none', labels: [], comment_count: 0, version: 1,
  created_at: now, updated_at: now, project: { id: uxProject.id, key, name: uxProject.name }, arc: null, body: '', links: [], created_by: who, updated_by: who }
const folder = { id: 'ux-folder', name: 'ux folder', parent_id: null, created_at: now }
const file = { id: 'ux-file', name: 'ux.txt', kind: 'text', mime: 'text/plain', size: 3, sha256: '0'.repeat(64), created_at: now, folder_id: null,
  raw_url: '/artifacts/api/files/ux-file/raw', download_url: '/artifacts/api/files/ux-file/raw?download=1' }
const trashed = { id: hex(3), root_type: 'file', root_id: file.id, name: file.name, kind: 'text', deleted_at: now, path: [], folders: 0, files: 1, size: 3 }
const published = { id: 'ux-page', title: 'ux page', url: 'https://pages.invalid/ux/', updated_at: now, size: 1, file_count: 1, version: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null,
  last_opened_at: null, done_at: null, progress: null, series: null }
const machine = { id: hex(4), slug: 'laptop', created_at: now, revoked_at: null }
const token = { id: hex(20), created_at: now, expires_at: future }
const message = (n) => ({ id: hex(10 + n), from: 'laptop/ux/a', to: 'desk/ux/b', from_session_id: hex(5), to_session_id: hex(6), kind: 'info',
  title: `message ${n}`, body: '', in_reply_to: null, created_at: at(n), expires_at: future, delivery_state: 'acknowledged', acknowledged_at: at(n) })
const writeFixtures = {
  ...fixtures,
  '/tasks/api/projects': { items: [uxProject], total: 1, limit: 50, offset: 0 },
  [`/tasks/api/projects/${key}`]: uxProject,
  [`/tasks/api/projects/${key}/arcs`]: { items: [], total: 0, limit: 50, offset: 0 },
  '/tasks/api/tickets': { items: [ticket], next_cursor: null, has_more: false },
  '/tasks/api/tickets/UX-1': ticket,
  '/tasks/api/tickets/UX-1/comments': { items: [], total: 0, limit: 500, offset: 0 },
  '/artifacts/api/files': { folders: [folder], items: [], path: [], total: 0 },
  '/artifacts/api/files?folder=ux-folder': { folders: [], items: [], path: [folder], total: 0 },
  '/artifacts/api/files/ux-file': file,
  '/artifacts/api/trash': { items: [trashed], total: 1 },
  '/artifacts/api/limits': { max_bytes: 2_000_000 },
  '/artifacts/api/pages': [published],
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  '/board/api/boards': { items: [hex(8), hex(9)].map((id, n) => ({ id, title: `ux board${n ? ' 2' : ''}`, revision: 1, updated_at: now })), total: 2, limit: 50, offset: 0 },
  '/board/api/trash': { items: [{ id: hex(8), title: 'ux board', deleted_at: now, purge_at: future }], total: 1, offset: 0 },
  '/relay/api/admin/machines': { items: [machine], next_cursor: null },
  '/relay/api/admin/enrollment-tokens': { items: [token], next_cursor: null },
  '/relay/api/admin/joins': { items: [], next_cursor: null },
  '/relay/api/admin/messages': { items: [message(0), message(1)], next_cursor: '5' },
}
const press = (name) => (page) => page.getByRole('button', { name, exact: true }).click()
const menu = (trigger, item) => async (page) => {
  await press(trigger)(page)
  await page.getByRole('menuitem', { name: item, exact: true }).click()
}
// Opens a menu from the keyboard, so its item has focus for the keyed write.
const keyMenu = (trigger) => async (page) => {
  await page.getByRole('button', { name: trigger, exact: true }).focus()
  await page.keyboard.press('Enter')
  await page.getByRole('menu', { name: trigger, exact: true }).waitFor()
}
const publish = { name: 'pages publish', path: '/pages', open: async (page) => {
  await press('publish page')(page)
  await page.locator('input[type=file]').setInputFiles({ name: 'ux.html', mimeType: 'text/html', buffer: Buffer.from('<title>ux</title>') })
  await press('continue')(page)
}, button: 'publish page', write: 'POST /artifacts/api/pages', status: 503, reply: { detail: 'unavailable' } }
// A save pressed within a few ms of opening the ticket form (faster than a person) can show an idle save button while
// its request runs; not covered here. The pause stands in for the time a person takes to reach a field.
const editTicket = async (page) => {
  await press('edit')(page)
  await page.waitForTimeout(300)
}
// The write is the refresh only: the page list's earlier loads pass.
// Arm only this page, so the next row cannot hold its initial reader load as a retry.

const refreshing = new WeakSet()
const refresh = { name: 'pages replace refresh', path: '/pages/ux-page', open: async (page) => {
  await menu('page actions', 'replace…')(page)
  await page.locator('input[type=file]').setInputFiles({ name: 'ux.html', mimeType: 'text/html', buffer: Buffer.from('<title>ux</title>') })
  // Later routes win over the row's own: the replace conflicts, then the page list's refresh fails.
  const reply = (method, status, detail) => route => route.request().method() === method ? route.fulfill({ status, json: { detail } }) : route.fallback()
  const routes = [['**/artifacts/api/pages', reply('GET', 503, 'unavailable')], ['**/artifacts/api/pages/ux-page', reply('PUT', 409, 'page changed')]]
  for (const [url, handler] of routes) await page.route(url, handler)
  await press('replace page')(page)
  await page.getByRole('button', { name: 'retry page refresh', exact: true }).waitFor()
  for (const [url, handler] of routes) await page.unroute(url, handler)
  refreshing.add(page)
}, button: 'retry page refresh', write: 'GET /artifacts/api/pages', match: (_url, page) => refreshing.has(page), reply: [published] }
const revoke = { name: 'pages revoke', path: '/pages/ux-page', open: menu('page actions', 'revoke…'), button: 'revoke page', write: 'DELETE /artifacts/api/pages/ux-page', reply: null }
let reloadArmed = false
const writes = [
  { name: 'tasks archive', path: `/tasks?view=projects&id=${key}`, button: 'archive', write: `PATCH /tasks/api/projects/${key}`, reply: { ...uxProject, archived: true, version: 2 } },
  { name: 'tasks overview retry', path: `/tasks?view=projects&id=${key}`, button: 'retry', write: `GET /tasks/api/projects/${key}/arcs`, fail: true,
    reply: writeFixtures[`/tasks/api/projects/${key}/arcs`] },
  { name: 'tasks project save', path: `/tasks?view=projects&id=${key}`, open: press('edit'), button: 'save', write: `PATCH /tasks/api/projects/${key}`, reply: { ...uxProject, version: 2 } },
  { name: 'tasks project save from field', path: `/tasks?view=projects&id=${key}`, open: press('edit'), from: 'name', button: 'save',
    write: `PATCH /tasks/api/projects/${key}`, reply: { ...uxProject, version: 2 } },
  // An archive that meets a newer version offers `reload current`; the reload removes that button, so focus goes to `edit`.
  // `idle`: the control has no busy state.
  { name: 'tasks reload current', path: `/tasks?view=projects&id=${key}`, open: async (page) => {
    reloadArmed = false
    await page.route(`**/tasks/api/projects/${key}`, route => route.request().method() === 'PATCH'
      ? route.fulfill({ status: 409, json: { detail: 'project changed', code: 'stale_update', current: { ...uxProject, version: 2 } } })
      : route.fallback())
    await press('archive')(page)
    await page.getByRole('button', { name: 'reload current', exact: true }).waitFor()
    reloadArmed = true
  }, button: 'reload current', idle: true, write: `GET /tasks/api/projects/${key}`, match: () => reloadArmed, reply: { ...uxProject, version: 2 } },
  // Ticket edit saves through its own mutation, not the form write helper. A conflict keeps the form open.
  { name: 'tasks ticket save from title 409', path: '/tasks?view=tickets&id=UX-1', open: editTicket, from: 'title', button: 'save',
    write: 'PATCH /tasks/api/tickets/UX-1', status: 409, reply: { detail: 'ticket changed' } },
  // A save closes the form (NM-83 owns focus after that), so only the busy state is checked.
  { name: 'tasks ticket save from description', path: '/tasks?view=tickets&id=UX-1', open: editTicket, from: /^description/, key: 'ControlOrMeta+Enter',
    button: 'save', write: 'PATCH /tasks/api/tickets/UX-1', reply: { ...ticket, title: 'ux ticket', version: 2 }, leaves: true },
  { name: 'tasks ticket trash', path: '/tasks?view=tickets&id=UX-1', button: 'move to trash', write: 'DELETE /tasks/api/tickets/UX-1',
    reply: { id: hex(7), root_id: ticket.id, root_type: 'ticket', key: 'UX-1', title: ticket.title, project: ticket.project, deleted_at: now, counts: { arcs: 0, tickets: 0, docs: 0 } } },
  { name: 'tasks project trash', path: `/tasks?view=projects&id=${key}`, open: press('move to trash'), button: `move ${key} to trash`,
    write: `DELETE /tasks/api/projects/${key}`, reply: { id: hex(7), root_id: uxProject.id, root_type: 'project', key, title: uxProject.name,
      project: ticket.project, deleted_at: now, counts: { arcs: 0, tickets: 1, docs: 0 } } },
  { name: 'artifacts new folder', path: '/artifacts', open: press('new folder'), fill: ['folder name', 'ux new'], button: 'create folder', write: 'POST /artifacts/api/folders',
    reply: { id: 'ux-new', name: 'ux new', parent_id: null, created_at: now } },
  { name: 'artifacts rename', path: '/artifacts?folder=ux-folder', open: menu('ux folder folder actions', 'rename'), fill: ['folder name', 'ux renamed'], button: 'save',
    write: 'PATCH /artifacts/api/folders/ux-folder', reply: { ...folder, name: 'ux renamed' } },
  { name: 'artifact move', path: '/artifacts/ux-file', open: async (page) => {
    await menu('file actions', 'move to folder')(page)
    await page.getByRole('dialog').getByRole('button', { name: 'ux folder' }).click()
  }, button: 'move to ux folder', write: 'PATCH /artifacts/api/files/ux-file', reply: { ...file, folder_id: folder.id } },
  { name: 'artifacts trash restore', path: `/artifacts?view=trash&id=${trashed.id}`, button: 'restore', write: `POST /artifacts/api/trash/${trashed.id}/restore`,
    reply: { root_type: 'file', id: file.id, name: file.name, renamed_from: null, parent_id: null, path: [] } },
  { name: 'artifacts trash purge', path: `/artifacts?view=trash&id=${trashed.id}`, open: press('delete permanently'), button: 'delete permanently',
    write: `DELETE /artifacts/api/trash/${trashed.id}`, reply: {} },
  publish,
  // Enter in the title field (step 2 starts there) is the usual way to publish.
  { ...publish, name: 'pages publish from title 503', from: /^title/ },
  { ...publish, name: 'pages publish from title 409', from: /^title/, status: 409, reply: { detail: 'page changed' } },
  // A replace that conflicts while the page list cannot load leaves "retry page refresh"; a refresh that loads removes it.
  // `landing`: the text of the element that must hold focus once the write is done.
  // While the modal replace dialog is open, Base UI marks the background reader `aria-hidden`, so check its DOM directly.
  { ...refresh,
    beforeRelease: async page => {
      if (await page.locator('.page-reader-bar a', { hasText: 'open live page' }).count() !== 1) return 'failed refresh hid open live page while cached page existed'
    },
    afterDone: async page => {
      if (await page.locator('.page-reader-bar a', { hasText: 'open live page' }).count() !== 1) return 'still-published page lost open live page after refresh'
    },
    landing: /^server conflict: page changed\. your draft is kept\.current published page: ux page,/ },
  { ...refresh, name: 'pages replace refresh, page gone', reply: [], landing: /^this page is no longer published\./,
    afterDone: async (page) => {
      if (await page.locator('.page-reader-bar a', { hasText: 'open live page' }).count() !== 0) return 'gone page still offered open live page'
      const ring = await page.evaluate(() => {
        const active = document.activeElement
        const style = getComputedStyle(active)
        const root = getComputedStyle(document.documentElement)
        const minOffset = parseFloat(root.getPropertyValue('--focus-ring-width')) + parseFloat(root.getPropertyValue('--focus-ring-offset'))
        return { offset: parseFloat(style.outlineOffset), minOffset }
      })
      if (!(ring.offset >= ring.minOffset)) return `gone notice focus offset ${ring.offset}px < --focus-space (${ring.minOffset}px)`
      const failLater = route => route.request().method() === 'GET' ? route.fulfill({ status: 503, json: { detail: 'unavailable' } }) : route.fallback()
      await page.route('**/artifacts/api/pages', failLater)
      await page.evaluate(() => window.dispatchEvent(new Event('focus')))
      await page.getByRole('button', { name: 'retry page refresh', exact: true }).waitFor()
      const dialog = page.getByRole('dialog', { name: 'replace page', exact: true })
      const alertText = (await dialog.locator('[role="alert"]').allTextContents()).join(' ')
      await page.unroute('**/artifacts/api/pages', failLater)
      if (!alertText.includes('page list refresh failed. your draft is kept.')) return `gone + refresh failure alert read: "${alertText.trim()}"`
      if (alertText.includes('server conflict')) return `gone + refresh failure still said server conflict: "${alertText.trim()}"`
      if (await page.locator('.page-reader-bar a', { hasText: 'open live page' }).count() !== 0) return 'gone + refresh failure restored open live page'
    } },
  // `pointer`: WebKit only; a click (a tap at 390) focuses the button's nearest focusable ancestor, not the button.
  { ...refresh, name: 'pages replace refresh, page gone, pointer', reply: [], landing: /^this page is no longer published\./, pointer: true,
    afterDone: async page => {
      if (await page.locator('.page-reader-bar a', { hasText: 'open live page' }).count() !== 0) return 'gone page (pointer) still offered open live page'
      if (await page.evaluate(() => document.activeElement.matches(':focus-visible'))) return 'gone notice (pointer) showed focus-visible ring'
    } },
  revoke,
  { ...revoke, name: 'pages revoke unknown result', status: 503, reply: { detail: 'unavailable' } },
  { name: 'board create', path: '/board', fill: ['create a board', 'ux board'], button: 'create board', write: 'POST /board/api/boards',
    reply: { id: hex(8), title: 'ux board', revision: 0, updated_at: now }, leaves: true },
  // `next`: the control that must hold focus once the write is done; a second Enter there must not leave the page.
  // The row's menu item writes; focus returns to the row's menu trigger, which stays busy until the write ends.
  { name: 'board list trash', path: '/board', open: keyMenu('ux board actions'), item: 'move to trash', write: `DELETE /board/api/boards/${hex(8)}`,
    reply: { id: hex(8), title: 'ux board', deleted_at: now, purge_at: future }, next: 'ux board 2 actions' },
  { name: 'board trash purge', path: '/board/trash', open: press('delete ux board permanently'), button: 'delete permanently',
    write: `DELETE /board/api/trash/${hex(8)}`, reply: {} },
  // `after`: the lists the server returns once the write is done. A revoke removes its own opener from the panel.
  { name: 'relay revoke machine', path: `/relay?view=machines&id=m-${machine.id}`, open: press('revoke machine…'), button: 'confirm revoke',
    write: `DELETE /relay/api/admin/machines/${machine.id}`, reply: { ok: true },
    after: { '/relay/api/admin/machines': { items: [{ ...machine, revoked_at: now }], next_cursor: null } } },
  { name: 'relay revoke token', path: `/relay?view=machines&id=t-${token.id}`, open: press('revoke token…'), button: 'confirm revoke',
    write: `DELETE /relay/api/admin/enrollment-tokens/${token.id}`, reply: { ok: true },
    after: { '/relay/api/admin/enrollment-tokens': { items: [], next_cursor: null } } },
  // The token is shown once: focus lands on its notice, not on the add machine opener.
  { name: 'relay enroll', path: '/relay?view=machines', open: press('add machine'), fill: ['machine name', 'desk'], button: 'create token',
    write: 'POST /relay/api/admin/enrollment-tokens', reply: { id: hex(9), created_at: now, expires_at: future, token: 'x'.repeat(43) }, next: 'enroll desk',
    after: { '/relay/api/admin/enrollment-tokens': { items: [token, { id: hex(9), created_at: now, expires_at: future }], next_cursor: null } } },
  // The chat loads older messages as its start shows; the failed load leaves a retry there.
  { name: 'relay chat retry', path: '/relay', open: (page) => page.locator('.relay-chats [data-id]').first().click(), button: 'retry',
    write: 'GET /relay/api/admin/messages', match: (url) => url.searchParams.has('cursor'), fail: true, reply: { items: [message(2)], next_cursor: null } },
]

async function pressWrite(browser, engine, viewport, row) {
  if (row.pointer && engine !== 'webkit') return
  const touch = row.pointer && viewport.width < 600
  const page = await browser.newPage({ viewport, serviceWorkers: 'block', hasTouch: touch, isMobile: touch })
  page.setDefaultTimeout(5000)
  const [method, path] = row.write.split(' ')
  const label = `${engine} ${viewport.width} ${row.name}`
  let failed = !row.fail
  let sent = 0
  let written = false
  let release
  const held = new Promise(resolve => { release = resolve })
  await page.route('**/api/**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (request.method() === method && url.pathname === path && (row.match?.(url, page) ?? true)) {
      if (!failed) {
        failed = true
        return route.fulfill({ status: 503, json: { detail: 'unavailable' } })
      }
      sent++
      await held
      written = true
      return route.fulfill({ status: row.status ?? 200, json: row.reply })
    }
    if (request.method() !== 'GET') return route.abort()
    return route.fulfill({ json: (written && row.after?.[url.pathname]) || writeFixtures[`${url.pathname}?folder=${url.searchParams.get('folder')}`] || writeFixtures[url.pathname] || {} })
  })
  const focus = () => page.evaluate(async () => {
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    const active = document.activeElement
    return active === document.body ? 'BODY' : `${active.tagName} ${active.getAttribute('aria-disabled') === 'true' ? 'busy' : 'idle'}`
  })
  try {
    await page.goto(base + row.path)
    await row.open?.(page)
    if (row.fill) await page.getByLabel(row.fill[0], { exact: true }).fill(row.fill[1])
    // `item`: the write is an item of the menu `open` opened; once chosen, focus is back on the menu's trigger.
    const button = row.item ? page.getByRole('menuitem', { name: row.item, exact: true }) : page.getByRole('button', { name: row.button, exact: true })
    if (row.pointer) await (touch ? button.tap() : button.click())
    else {
      await (row.from ? page.getByLabel(row.from, { exact: typeof row.from === 'string' }) : button).focus()
      await page.keyboard.press(row.key ?? 'Enter')
    }
    for (let wait = 0; !sent && wait < 100; wait++) await page.waitForTimeout(50)
    const busy = await focus()
    if (!row.pointer && busy !== (row.idle ? 'BUTTON idle' : 'BUTTON busy')) failures.push(`${label} busy: expected the busy button, got ${busy}`)
    if (sent !== 1) failures.push(`${label}: expected 1 request, got ${sent}`)
    const beforeIssue = await row.beforeRelease?.(page)
    if (beforeIssue) failures.push(`${label} before release: ${beforeIssue}`)
    release()
    if (row.leaves) return
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-disabled') !== 'true')
    await page.waitForTimeout(300)
    const done = await focus()
    if (done === 'BODY') failures.push(`${label} done: focus on BODY`)
    // A keyed write must show where focus lands; a pointer press shows no ring.
    // The focused list link draws its ring on the same pseudo-element as its full-row hit area.
    else if (!row.pointer && !await page.evaluate(() => {
      const active = document.activeElement
      if (!active.matches(':focus-visible')) return false
      const ring = getComputedStyle(active, active.matches('.row > a, .list-select-row') ? '::after' : null)
      return ring.outlineStyle === 'solid' && parseFloat(ring.outlineWidth) >= 2
    })) failures.push(`${label} done: no visible focus on ${done}`)
    if (row.landing) {
      const text = await page.evaluate(() => document.activeElement.textContent.trim())
      if (!row.landing.test(text)) failures.push(`${label} done: expected focus on ${row.landing}, got ${done} "${text.slice(0, 80)}"`)
    }
    const afterIssue = await row.afterDone?.(page)
    if (afterIssue) failures.push(`${label} after done: ${afterIssue}`)
    if (row.next) {
      const name = await page.evaluate(() => document.activeElement.getAttribute('aria-label') ?? document.activeElement.textContent.trim())
      if (name !== row.next) failures.push(`${label} done: expected focus on ${row.next}, got ${name}`)
      await page.keyboard.press('Enter')
      await page.waitForTimeout(300)
      const path = new URL(row.path, base).pathname
      if (new URL(page.url()).pathname !== path) failures.push(`${label}: the next Enter left ${path} for ${new URL(page.url()).pathname}`)
    }
  } catch (error) {
    failures.push(`${label}: ${error.message.split('\n')[0]}`)
  } finally {
    release()
    await page.close()
  }
}

async function checkPageGoneAndStale(browser, engine, viewport, colorScheme) {
  const label = `${engine} ${viewport.width} ${colorScheme}`
  // 1. Slow held reader removes live-link header action and slow-note live-page sentence once page list proves page gone.
  const slowPage = await browser.newPage({ viewport, colorScheme, serviceWorkers: 'block' })
  slowPage.setDefaultTimeout(5000)
  const pendingFrame = []
  try {
    let pagesReply = [published]
    await slowPage.route('https://pages.invalid/**', route => { pendingFrame.push(route) })
    await slowPage.route('**/api/**', route => {
      const request = route.request()
      const url = new URL(request.url())
      if (request.method() === 'PUT' && url.pathname === '/artifacts/api/pages/ux-page') {
        pagesReply = []
        return route.fulfill({ status: 409, json: { detail: 'page changed' } })
      }
      if (request.method() === 'PATCH' && url.pathname === '/artifacts/api/pages/ux-page') {
        return route.fulfill({ json: published })
      }
      if (request.method() !== 'GET') return route.abort()
      if (url.pathname === '/artifacts/api/pages') return route.fulfill({ json: pagesReply })
      return route.fulfill({ json: writeFixtures[url.pathname] ?? {} })
    })
    await slowPage.clock.install()
    await slowPage.goto(base + '/pages/ux-page')
    await slowPage.locator('.page-reader iframe').waitFor()
    await slowPage.clock.fastForward(8200)
    await slowPage.getByRole('button', { name: 'retry reader', exact: true }).waitFor()
    if (await slowPage.getByRole('link', { name: /open live page/ }).count() !== 1) {
      failures.push(`${label} slow-live: expected open live page while published`)
    }
    if (await slowPage.getByText('you can retry the reader or open the live page above.', { exact: true }).count() !== 1) {
      failures.push(`${label} slow-live: expected live-page hint while published`)
    }
    await menu('page actions', 'replace…')(slowPage)
    await slowPage.locator('input[type=file]').setInputFiles({ name: 'ux.html', mimeType: 'text/html', buffer: Buffer.from('<title>ux</title>') })
    await press('replace page')(slowPage)
    await slowPage.getByRole('alert').filter({ hasText: 'this page is no longer published.' }).waitFor()
    if (await slowPage.locator('.page-reader-bar a', { hasText: 'open live page' }).count() !== 0) {
      failures.push(`${label} slow-gone: open live page still rendered after list proved page gone`)
    }
    if (await slowPage.locator('.page-reader button', { hasText: 'retry reader' }).count() !== 1) {
      failures.push(`${label} slow-gone: retry reader button missing while held reader slow`)
    }
    if (await slowPage.locator('.page-reader').evaluate(node => node.textContent.includes('open the live page above'))) {
      failures.push(`${label} slow-gone: slow note still promises open live page above`)
    }
    const overflow = await slowPage.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)
    if (overflow) failures.push(`${label} slow-gone: horizontal overflow`)
  } catch (error) {
    failures.push(`${label} slow-gone: ${error.message.split('\n')[0]}`)
  } finally {
    for (const route of pendingFrame) await route.abort().catch(() => {})
    await slowPage.close()
  }

  // 2. Stale-draft first sentence uses normal wrap (not global pretty) with wrap-anywhere inherited and no horizontal overflow.
  const stalePage = await browser.newPage({ viewport, colorScheme, serviceWorkers: 'block' })
  stalePage.setDefaultTimeout(5000)
  try {
    const freshPublished = { ...published, updated_at: new Date().toISOString() }
    await stalePage.route('**/api/**', route => {
      const request = route.request()
      const url = new URL(request.url())
      if (request.method() === 'PATCH' && url.pathname === '/artifacts/api/pages/ux-page') return route.fulfill({ json: freshPublished })
      if (request.method() !== 'GET') return route.abort()
      if (url.pathname === '/artifacts/api/pages') return route.fulfill({ json: [freshPublished] })
      return route.fulfill({ json: writeFixtures[url.pathname] ?? {} })
    })
    await stalePage.addInitScript(() => {
      sessionStorage.setItem('nm:publication:["/pages/ux-page","replace:ux-page"]', JSON.stringify({
        kind: 'upload', source: '', name: 'ux.html', title: '', step: 1,
        version: '2026-12-06T12:00:00Z', savedAt: Date.now() - 60_000,
      }))
    })
    await stalePage.goto(base + '/pages/ux-page')
    await menu('page actions', 'replace…')(stalePage)
    const dialog = stalePage.getByRole('dialog', { name: 'replace page', exact: true })
    await dialog.getByRole('button', { name: 'apply saved draft', exact: true }).waitFor()
    const wrap = await dialog.evaluate(node => {
      const p = [...node.querySelectorAll('p')].find(el => el.textContent.includes('its server version differs from the current page.'))
      const style = getComputedStyle(p)
      const pRect = p.getBoundingClientRect()
      const lines = []
      const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT)
      for (let textNode; (textNode = walker.nextNode());) {
        for (let i = 0; i < textNode.length; i++) {
          const r = document.createRange()
          r.setStart(textNode, i)
          r.setEnd(textNode, i + 1)
          const rect = r.getBoundingClientRect()
          if (!rect.width) continue
          let line = lines.find(entry => Math.abs(entry.top - rect.top) < 4)
          if (!line) { line = { top: rect.top, right: rect.right, left: rect.left, text: '' }; lines.push(line) }
          line.right = Math.max(line.right, rect.right)
          line.text += textNode.data[i]
        }
      }
      let earlyBreak = false
      if (lines.length >= 2) {
        const firstWord = lines[1].text.trim().split(/\s+/)[0]
        const probe = document.createElement('span')
        probe.style.font = style.font
        probe.style.visibility = 'hidden'
        probe.style.position = 'absolute'
        probe.style.whiteSpace = 'pre'
        probe.textContent = ` ${firstWord}`
        document.body.append(probe)
        const nextWidth = probe.getBoundingClientRect().width
        probe.remove()
        const line1Fill = lines[0].right - pRect.left
        if (line1Fill + nextWidth <= pRect.width - 1) earlyBreak = true
      }
      return {
        textWrap: style.textWrap,
        overflowWrap: style.overflowWrap,
        earlyBreak,
        docOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
        dialogOverflow: node.scrollWidth > node.clientWidth,
      }
    })
    if (wrap.textWrap !== 'wrap') failures.push(`${label} stale-wrap: expected text-wrap: wrap, got ${wrap.textWrap}`)
    if (wrap.overflowWrap !== 'anywhere') failures.push(`${label} stale-wrap: expected overflow-wrap: anywhere, got ${wrap.overflowWrap}`)
    if (wrap.earlyBreak) failures.push(`${label} stale-wrap: line 1 broke early before column edge`)
    if (wrap.docOverflow || wrap.dialogOverflow) failures.push(`${label} stale-wrap: horizontal overflow ${JSON.stringify(wrap)}`)
  } catch (error) {
    failures.push(`${label} stale-wrap: ${error.message.split('\n')[0]}`)
  } finally {
    await stalePage.close()
  }
}

const viewports = [{ width: 1440, height: 900 }, { width: 390, height: 844 }]
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const viewport of viewports) for (const [name, spec] of Object.entries(lists)) {
      const page = await browser.newPage({ viewport, serviceWorkers: 'block' })
      const later = [] // list requests after the first page
      const served = new Set() // a page served again is a background refresh, not a load
      let fail = false
      let empty = false
      let hold = null
      await page.route('**/api/**', async route => {
        const request = route.request()
        if (request.method() !== 'GET') return route.abort()
        const url = new URL(request.url())
        if (url.pathname !== spec.list) return route.fulfill({ json: fixtures[url.pathname] ?? {} })
        const [index, json] = spec.page(url)
        if (index === 0 || served.has(index)) return route.fulfill({ json })
        later.push(index)
        if (empty) return route.fulfill({ json: spec.empty })
        if (fail) return route.fulfill({ status: 503, json: { detail: 'unavailable' } })
        if (hold) await hold
        served.add(index)
        return route.fulfill({ json })
      })
      const focus = () => page.evaluate(async () => {
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        const active = document.activeElement
        return active === document.body ? 'BODY' : active.dataset.id ?? active.getAttribute('href') ?? active.textContent.trim()
      })
      const check = (label, actual, expected) => {
        if (actual !== expected) failures.push(`${engine} ${viewport.width} ${name} ${label}: expected ${expected}, got ${actual}`)
      }
      try {
        await page.goto(base + spec.path)
        const more = page.getByRole('button', { name: spec.button })
        await more.focus()

        if (spec.empty) {
          empty = true
          await page.keyboard.press('Enter')
          for (let wait = 0; !later.length && wait < 100; wait++) await page.waitForTimeout(50)
          await page.waitForTimeout(300)
          check('empty page: focus', await focus(), spec.button)
          empty = false
          later.length = 0
        }

        fail = true
        await page.keyboard.press('Enter')
        await page.getByRole('button', { name: 'retry', exact: true }).waitFor()
        check('failure: focus', await focus(), 'retry')
        check('failure: requests', later.length, 1)

        fail = false
        let release
        hold = new Promise(resolve => { release = resolve })
        await page.keyboard.press('Enter')
        await page.waitForFunction(() => document.activeElement?.getAttribute('aria-disabled') === 'true')
        await page.keyboard.press('Enter')
        check('busy: requests', later.length, 2)
        release()
        hold = null
        await page.waitForFunction(() => document.activeElement?.getAttribute('aria-disabled') !== 'true')
        check('middle page: focus', await focus(), spec.row(per))
        check('middle page: requests', later.length, 2)

        await more.focus()
        await page.keyboard.press('Enter')
        await more.waitFor({ state: 'detached' })
        check('last page: focus', await focus(), spec.row(per * 2))
        check('last page: requests', later.length, 3)
      } catch (error) {
        failures.push(`${engine} ${viewport.width} ${name}: ${error.message.split('\n')[0]}`)
      } finally {
        await page.close()
      }
    }
    for (const viewport of viewports) for (const row of writes) await pressWrite(browser, engine, viewport, row)
    for (const viewport of viewports) for (const colorScheme of ['light', 'dark']) {
      await checkPageGoneAndStale(browser, engine, viewport, colorScheme)
    }
  } finally {
    await browser.close()
  }
}
assert.equal(failures.join('\n'), '', 'load-more lists and busy write buttons keep focus off the body')
console.log(`list-more focus: ${Object.keys(lists).join(', ')} and ${writes.length} write buttons pass in chromium and webkit at 1440 and 390`)
