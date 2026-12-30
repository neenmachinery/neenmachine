import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { settledOpen, settledExit } from './settled-overlay.mjs'
import { healthFixture } from './machine-health-fixture.mjs'
import { chromium, webkit } from 'playwright'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500

const [origin, expected, mode, config] = process.argv.slice(2)
assert.ok(origin && /^[a-f0-9]{40}$/.test(expected) && ['local', 'live'].includes(mode),
  'usage: node check/dialog-gate.mjs ORIGIN FULL_SHA local|live [fixture-overrides.json]')
const base = new URL(origin)
assert.ok(mode === 'local' ? base.protocol === 'http:' && base.hostname === '127.0.0.1' : base.protocol === 'https:', 'invalid origin for gate mode')
async function verifyRevision() {
  const revision = await fetch(new URL('/api/services', base), { cache: 'no-store', signal: AbortSignal.timeout(5000) })
  assert.ok(revision.ok, `revision endpoint returned HTTP ${revision.status}`)
  const { revision: actual } = await revision.json()
  assert.ok(actual === expected || mode === 'live' && actual === expected.slice(0, 7), `expected ${expected}, served ${actual}`)
  console.log(`${mode} ${base.origin} revision ${actual}`)
  return actual
}
const actual = await verifyRevision()

const now = '2026-12-03T12:00:00Z'
const id = 'a'.repeat(32)
const folder = { id: 'ux-folder', name: 'ux folder', parent_id: null, created_at: now }
const raw = '/artifacts/api/files/ux-image/raw'
const image = { id: 'ux-image', name: 'ux image.png', mime: 'image/png', kind: 'image', size: 12,
  sha256: 'a'.repeat(64), created_at: now, folder_id: null, raw_url: raw, download_url: `${raw}?download=1` }
const videoBytes = readFileSync(new URL('./dialog-video.mp4', import.meta.url))
const videoRaw = '/artifacts/api/files/ux-video/raw'
const video = { ...image, id: 'ux-video', name: 'ux video.mp4', mime: 'video/mp4', kind: 'video', size: videoBytes.length,
  raw_url: videoRaw, download_url: `${videoRaw}?download=1` }
const listing = { folders: [], items: [], path: [], total: 0 }
const emptyPage = { items: [], total: 0, limit: 50, offset: 0 }
const project = { id, key: 'UX', name: 'dialog gate', description: '', archived: false, version: 1,
  ticket_count: 1, open_ticket_count: 1, doc_count: 0, arc_count: 0, created_at: now, updated_at: now,
  created_by: { name: 'gate', login: null }, updated_by: { name: 'gate', login: null } }
const services = { checked_at: now, error: null, revision: actual, services: [],
  storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true } }
const machine = { id: 'b'.repeat(32), slug: 'laptop', created_at: now, revoked_at: null }
const token = { id: 'c'.repeat(32), created_at: now, expires_at: '2099-01-01T00:00:00Z' }
const cursorPage = { items: [], next_cursor: null, has_more: false }
const file = { ...image, id: 'ux-html', name: 'ux.html', mime: 'text/html', kind: 'html', preview_url: 'data:text/html,%3Cp%3Efixture%3C%2Fp%3E', raw_url: 'data:text/html,%3Cp%3Efixture%3C%2Fp%3E' }
const trash = { id: 'd'.repeat(32), root_type: 'file', root_id: file.id, name: file.name, kind: file.kind, deleted_at: now, path: [], folders: 0, files: 1, size: 12 }
const ticket = { id: 'e'.repeat(32), key: 'UX-1', number: 1, title: 'dialog ticket', status: 'todo', priority: 'none', labels: [], comment_count: 0,
  version: 1, created_at: now, updated_at: now, project: { id, key: 'UX', name: project.name }, arc: null }
const uploadEvent = kind => ({ id: kind === 'image' ? 1 : 2, source: 'neenmachine', kind: 'artifact_uploaded', title: `uploaded ux ${kind}`, url: null, occurred_at: now })
const fixtures = {
  '/agent/api/status': { engine: 'ready', host_context: false },
  '/agent/api/accounts': { revision: 1, accounts: [], providers: [], resident_conversation_id: null },
  '/agent/api/conversations': { conversations: [] },
  '/api/services': services,
  '/api/machines': { machines: healthFixture() },
  '/activity/api/events': { events: ['image', 'video'].map(uploadEvent), next: null },
  '/activity/api/events/1/detail': { event: uploadEvent('image'), error: null, detail: { type: 'neenmachine', artifact_id: image.id } },
  '/activity/api/events/2/detail': { event: uploadEvent('video'), error: null, detail: { type: 'neenmachine', artifact_id: video.id } },
  '/activity/api/sources': { sources: [{ name: 'github', status: 'failed', last_polled_at: now, last_success_at: null, error: 'fixture failure' }, ...['linear', 'neenmachine'].map(name => ({ name, status: 'ok', last_polled_at: now }))], kinds: { github: [], linear: [], neenmachine: ['artifact_uploaded'] } },
  '/relay/api/admin/messages': cursorPage,
  '/relay/api/admin/joins': cursorPage,
  '/relay/api/admin/machines': { ...cursorPage, items: [machine] },
  '/relay/api/admin/enrollment-tokens': { ...cursorPage, items: [token] },
  '/artifacts/api/files': { ...listing, items: [image, file, video], total: 3 },
  '/artifacts/api/files/ux-html': file,
  '/artifacts/api/trash': { items: [trash], total: 1 },
  '/artifacts/api/pages/ux-page/versions': [2, 1].map(version => ({ version, current: version === 2, note: null, published_by: null, restored_from: null, created_at: now, size: 128, file_count: 1, title: 'ux route page' })),
  '/artifacts/api/files?folder=ux-folder': { ...listing, path: [folder] },
  '/artifacts/api/files/ux-image': image,
  '/artifacts/api/files/ux-video': video,
  '/artifacts/api/limits': { max_bytes: 2_000_000 },
  '/artifacts/api/pages': [{ id: 'ux-page', title: 'ux route page', url: new URL('/ux-fixture-page.html', base).href, updated_at: now, size: 128, file_count: 1, version: 1,
    subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null }],
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  '/tasks/api/projects': { ...emptyPage, items: [project], total: 1 },
  '/tasks/api/projects/UX': project,
  '/tasks/api/projects/UX/arcs': emptyPage,
  '/tasks/api/projects/UX/docs': emptyPage,
  '/tasks/api/tickets': { ...cursorPage, items: [ticket] },
  '/tasks/api/tickets/UX-1': ticket,
  '/tasks/api/changes': { ...cursorPage, next_cursor: 0, reset_required: false },
  '/tasks/api/views': { ...emptyPage, items: [{ id, name: 'ux saved view', url: '/tasks?status=todo', version: 1, created_at: now, updated_at: now, created_by: project.created_by, updated_by: project.updated_by }], total: 1 },
  [`/board/api/boards/${id}/presence`]: { presence_id: 'gate', cursor: 0, presence: { presence_id: 'gate', actor: { kind: 'human', name: 'gate', login: null }, connected: false, status: 'editing', focus: [], target: null } },
  [`/board/api/boards/${id}/presence/gate`]: {},
  [`/board/api/boards/${id}/scene`]: { id, title: 'dialog gate board', revision: 0, cursor: 0, updated_at: now, elements: [], tombstones: [], presence: [] },
  [`/board/api/boards/${id}/history`]: { items: [], next_before: null },
  ...(config ? JSON.parse(readFileSync(config, 'utf8')) : {}),
}

const button = (scope, name) => scope.getByRole('button', { name, exact: true })
const focused = (locator) => locator.and(locator.page().locator(':focus')).waitFor()
const openLayers = '.dialog[data-open]'
const locked = () => [document.documentElement, document.body].some((node) => getComputedStyle(node).overflowY === 'hidden')
const palette = 'go to a page or search'
const folderActions = 'ux folder folder actions'
const boardHistoryStyle = 'board-history-sheet'
const routes = [
  { path: '/', trigger: palette, name: palette, style: 'palette', initial: ['combobox'] },
  { path: '/artifacts/ux-image', trigger: 'view ux image.png larger', name: image.name, style: 'viewer', initial: ['button', 'close viewer'] },
  { path: '/artifacts/ux-video', trigger: 'open larger', name: video.name, style: 'viewer', initial: ['button', 'close viewer'], video: true },
  ...[['rename', 'rename ux folder', ['textbox', 'folder name']],
    ['publish folder', 'publish page', ['radio', 'folder'], 'publication']].map(([command, name, initial, style]) => ({
    path: '/artifacts?folder=ux-folder', trigger: folderActions, command, name, initial, style,
  })),
  { path: '/pages', trigger: 'publish page', name: 'publish page', style: 'publication', initial: ['radio', 'upload file'] },
  { path: '/pages/ux-page', trigger: 'page actions', item: 'replace…', name: 'replace page', style: 'publication', initial: ['radio', 'upload file'] },
  { path: '/pages/ux-page', trigger: 'page actions', item: 'revoke…', name: 'revoke ux route page?', style: 'publication', initial: ['button', 'cancel'] },
  { path: '/tasks?view=projects&id=UX', trigger: 'move to trash', name: 'move project UX to trash?', initial: ['button', 'cancel'] },
  { path: `/board/${id}`, trigger: 'board actions', item: 'history…', name: 'board history', style: boardHistoryStyle, initial: ['button', 'close'] },
]

// The traversal rows above also use the one-Escape contract. These rows add the
// remaining real dialogs without repeating the palette, Tab, or outside-press matrix.
const pageActions = 'page actions'
const reader = '/pages/ux-page'
const relay = '/relay?view=machines'
const saved = page => page.locator('[data-task-view-trigger]')
const pressItem = (page, name) => page.getByRole('menuitem', { name, exact: true }).press('Enter')
const history = async (page, activate) => {
  await activate(button(page, pageActions))
  await pressItem(page, 'history…')
}
const pagesLink = page => page.locator('#site-nav').getByRole('link', { name: 'pages', exact: true })
const draftValue = 'scratch draft'
const publicationTitle = page => page.getByRole('textbox', { name: 'title (optional)' })
const selectTicket = page => page.getByRole('link', { name: /^UX-1/ }).click({ modifiers: ['Shift'] })
const escapeRoutes = [
  { path: '/tasks', trigger: 'agent dock', name: 'agent', phone: true },
  { path: '/activity?id=1', trigger: 'view ux image.png larger', name: image.name, initial: ['button', 'close viewer'] },
  { path: '/activity?id=2', trigger: 'open larger', name: video.name, initial: ['button', 'close viewer'] },
  { path: '/health', setup: page => page.locator('main details > summary').click(), trigger: 'retire machine', pointer: true, initial: ['button', 'cancel'], opener: page => button(page.getByRole('article', { name: 'fixture desktop' }), 'retire machine'), name: 'retire machine?' },
  { path: '/activity', trigger: 'github poll failed', opener: page => page.getByTitle('github poll failed'), name: 'github poll failed', keyboard: true },
  { path: '/activity', trigger: 'keyboard shortcuts', name: 'keyboard shortcuts', keyboard: true },
  { path: '/activity', trigger: 'open menu', name: 'main', phone: true },
  { path: '/artifacts', trigger: 'new folder', name: 'new folder' },
  { path: '/artifacts', trigger: 'upload with curl', name: 'upload with curl', keyboard: true },
  { path: '/artifacts', trigger: 'move selected', keyboard: true, name: 'move 2 selected', setup: async page => {
    await button(page, 'organize').click()
    await page.getByRole('button', { name: /ux image\.png/ }).click()
    await page.getByRole('button', { name: /ux\.html/ }).click()
  } },
  { path: '/artifacts/ux-image', trigger: 'file actions', item: 'move to folder', name: 'move ux image.png' },
  { path: '/artifacts/ux-html', trigger: 'file actions', item: 'publish page', name: 'publish page' },
  { path: '/artifacts?id=ux-image', trigger: 'file actions', item: 'move to folder', name: 'move ux image.png' },
  { path: '/artifacts?id=ux-html', setup: page => page.frameLocator('iframe').getByText('fixture', { exact: true }).first().waitFor(), trigger: 'file actions', item: 'publish page', name: 'publish page' },
  { path: '/artifacts?id=ux-image', trigger: 'view ux image.png larger', name: image.name, initial: ['button', 'close viewer'] },
  { path: '/artifacts?id=ux-video', trigger: 'open larger', name: video.name, keyboard: true, initial: ['button', 'close viewer'], modality: true },
  { path: `/artifacts?view=trash&id=${trash.id}`, trigger: 'delete permanently', name: 'delete ux.html permanently?' },
  { path: reader, trigger: pageActions, item: 'history…', name: 'history of ux route page' },
  { path: reader, trigger: 'delete version 1…', setup: history, name: 'delete version 1?' },
  { path: reader, opener: page => page.getByRole('button', { name: /^notes/ }), name: 'notes', phone: true },
  { path: '/tasks', opener: page => page.getByRole('button', { name: /^filters/ }), name: 'filter tickets', phone: true },
  { path: '/pages', opener: page => page.getByRole('button', { name: /^filters/ }), name: 'filter pages', phone: true },
  { path: '/tasks', opener: saved, item: 'save current filters', name: 'save view' },
  ...[['rename view', 'rename view'], ['delete view', 'delete saved view']].map(([item, name]) => ({
    path: '/tasks', opener: saved, item, name, submenu: 'ux saved view',
  })),
  ...['priority', 'status', 'arc', 'labels', 'edit'].map(action => ({
    path: '/tasks', trigger: action, keyboard: true, phone: action === 'edit', setup: selectTicket, name: action === 'edit' ? 'edit 1 ticket' : `edit ${action} for 1 ticket`,
  })),
  ...[['/tasks', 'new ticket', '#ticket-title'],
    ['/tasks?view=projects', 'new project', '#project-name'],
    ['/tasks?view=docs&project=UX', 'new doc', '#doc-title']].map(([path, create, field]) => ({
    path, opener: pagesLink, name: 'leave this draft?', keyboard: true, draft: page => page.locator(field),
    async setup(page) {
      await button(page, create).click()
      await page.locator(field).fill(draftValue)
    },
  })),
  ...[false, true].map(pending => ({ path: '/', pending,
    opener: pending ? page => button(page, 'publishing…') : publicationTitle,
    draft: publicationTitle, name: pending ? 'publication in progress' : 'leave this draft?',
    open: page => page.goBack(), async setup(page) {
      await pagesLink(page).click()
      await button(page, 'publish page').click()
      const publish = page.getByRole('dialog', { name: 'publish page', exact: true })
      await publish.locator('input[type=file]').setInputFiles({ name: 'ux.html', mimeType: 'text/html', buffer: Buffer.from('<p>scratch draft</p>') })
      await button(publish, 'continue').click()
      await publicationTitle(page).fill(draftValue)
      if (pending) {
        const posted = page.waitForRequest(request => request.method() === 'POST' && new URL(request.url()).pathname === '/artifacts/api/pages')
        await button(publish, 'publish page').press('Enter')
        await posted
        await publish.and(page.locator('[aria-busy=true]')).waitFor()
      }
    },
  })),
  { path: relay, trigger: 'add machine', name: 'add machine' },
  { path: `${relay}&id=m-${machine.id}`, trigger: 'revoke machine…', name: 'revoke laptop?' },
  { path: `${relay}&id=t-${token.id}`, trigger: 'revoke token…', name: 'revoke enrollment token?' },
]

// #362: an exiting overlay can be hidden from the accessibility tree while
// still mounted. Wait for actual detachment, then check focus; never sample
// open state or focus a fixed number of milliseconds after Escape.
async function assertDetached(page, popup, opener) {
  await settledExit(page, popup)
  const focus = await opener.evaluate(node => {
    const active = document.activeElement
    return active === node ? null : JSON.stringify({ active: active?.outerHTML.slice(0, 400), opener: node.outerHTML.slice(0, 400), connected: node.isConnected })
  })
  assert.equal(focus, null, 'settled exit must focus the exact opener')
}

async function exerciseEscape(page, spec, touch) {
  const activate = locator => spec.keyboard ? locator.press('Enter') : touch ? locator.tap() : locator.click()
  await page.goto(new URL(spec.path, base).href)
  await spec.setup?.(page, activate)
  const trigger = spec.opener?.(page) ?? button(page, spec.trigger)
  const sourceUrl = page.url()
  let opener
  if (spec.open) {
    opener = await trigger.elementHandle()
    assert.ok(await opener.evaluate(node => node === document.activeElement), 'the draft opener must already have focus before Back')
    await spec.open(page)
  } else {
    // Record the node that actually receives activation, not a stale handle from
    // before a responsive preview finishes mounting. This never moves focus.
    await page.evaluate(() => document.addEventListener('click', event => {
      window.dialogGateOpener = event.target.closest('button, a, [role=button]')
    }, { capture: true, once: true }))
    await activate(trigger)
    opener = (await page.evaluateHandle(() => window.dialogGateOpener)).asElement()
    assert.ok(opener, 'the named opener must receive activation')
  }
  if (spec.submenu) await page.getByRole('menuitem', { name: spec.submenu, exact: true }).press('ArrowRight')
  if (spec.item) await pressItem(page, spec.item)
  const dialog = page.getByRole('dialog', { name: spec.name, exact: true })
  await dialog.waitFor()
  let popup = await dialog.elementHandle()
  await settledOpen(page, popup)
  assert.ok(await popup.evaluate(node => node.contains(document.activeElement)), 'settled open must focus inside the dialog')
  if (spec.initial) assert.ok(await dialog.getByRole(spec.initial[0], { name: spec.initial[1], exact: true }).evaluate(node => node === document.activeElement), 'settled initial focus must match the declared target')
  if (spec.pointer && !touch) {
    assert.equal(await opener.evaluate(node => node.matches(':focus, :focus-visible')), false, 'the opener must not have focus behind the modal')
    await button(dialog, 'cancel').click()
    await assertDetached(page, popup, opener)
    assert.equal(await opener.evaluate(node => node.matches(':focus-visible')), false, 'pointer restoration must not force a keyboard ring')
    await activate(trigger)
    popup = await dialog.elementHandle()
    await settledOpen(page, popup)
  }
  await page.keyboard.press('Escape')
  await assertDetached(page, popup, opener)
  if (spec.modality) assert.ok(await opener.evaluate(node => node.matches(':focus-visible')), 'keyboard restoration must show a focus ring')
  assert.equal(page.url(), sourceUrl, 'Escape must keep the source URL')
  if (spec.draft) assert.equal(await spec.draft(page).inputValue(), draftValue, 'Escape must retain the draft')
}

// Compare dialog kinds, not the utility classes that paint them.
const dialogKinds = ['dialog', ...new Set(routes.flatMap(spec => spec.style?.split(' ') ?? []))]

const readKeyups = (page) => page.evaluate(() => window.tabSamples.splice(0))

async function pressAndSample(page, key, nativeMedia) {
  await page.keyboard.press(key)
  return page.evaluate((media) => {
    // Native media controls can consume keyup before it reaches the document.
    return window.tabSamples.shift() ?? (media ? window.readTabFocus() : null)
  }, nativeMedia)
}

async function rapidSamples(page, key, steps, nativeMedia) {
  const samples = []
  for (let step = 0; step < steps; step++) {
    if (nativeMedia) samples.push(await pressAndSample(page, key, true))
    else await page.keyboard.press(key)
  }
  return nativeMedia ? samples : readKeyups(page)
}

async function runDirection(page, key, count, fullTraversal, nativeMedia) {
  // A media host counts once in the DOM, but its native controls take several keys to traverse.
  const steps = count + 2 + (nativeMedia ? 10 : 0)
  const failures = []
  const visited = new Set()
  const record = (sample, phase, step) => {
    if (!sample?.inside) failures.push(`${key} ${phase} ${step}: ${sample?.focus ?? 'no keyup in document'}`)
  }
  for (let step = 1; step <= steps; step++) {
    const sample = await pressAndSample(page, key, nativeMedia)
    record(sample, 'immediate', step)
    if (sample?.stop >= 0) visited.add(sample.stop)
  }
  const burst = await rapidSamples(page, key, steps, nativeMedia)
  for (let i = 0; i < steps; i++) record(burst[i], 'rapid', i + 1)
  if (fullTraversal && visited.size !== count) failures.push(`${key} immediate: reached ${visited.size}/${count} tabbable descendants`)
  return failures
}

async function cycle(page, popup, label, keys, nativeMedia = false) {
  // Sample at keyup, before any subsequent Playwright query can give the focus guard time to recover.
  const count = await popup.evaluate((node) => {
    window.tabProbe = new AbortController()
    window.tabSamples = []
    const stops = [...node.querySelectorAll('input, button, select, textarea, a[href], [tabindex]')].filter((target) =>
      target.tabIndex >= 0 && !target.matches(':disabled, input[type="hidden"]') && !target.closest('[hidden], [inert]') &&
      target.getClientRects().length && getComputedStyle(target).visibility === 'visible')
    // WebKit exposes native video controls in full traversal even when video.tabIndex is -1.
    stops.push(...node.querySelectorAll('video[controls]'))
    window.readTabFocus = () => {
      const active = document.activeElement
      const inside = stops.length === 0 ? active === node : node.contains(active)
      return { inside: inside && node.hasAttribute('data-open') && !active.matches('[data-base-ui-focus-guard], [data-dialog-edge]'),
        stop: stops.indexOf(active), focus: active?.getAttribute('aria-label') || active?.outerHTML.slice(0, 180) }
    }
    document.addEventListener('keyup', (event) => {
      if (event.key === 'Tab') window.tabSamples.push(window.readTabFocus())
    }, { capture: true, signal: window.tabProbe.signal })
    return stops.length
  })
  const failures = []
  try {
    for (const key of keys) {
      const fullTraversal = !label.startsWith('webkit') || key.startsWith('Alt+')
      failures.push(...await runDirection(page, key, count, fullTraversal, nativeMedia))
    }
    assert.deepEqual(failures, [], `${label}: real Tab must stay inside the open dialog and reach every stop in full traversal`)
    return count
  } finally {
    await page.evaluate(() => window.tabProbe.abort())
  }
}

async function exercise(page, spec, touch, label, keys) {
  const activate = (locator) => touch ? locator.tap() : locator.click()
  const opener = button(page, spec.trigger)
  const dialog = page.getByRole('dialog', { name: spec.name, exact: true }).and(page.locator(openLayers))
  const initial = dialog.getByRole(spec.initial[0], { name: spec.initial[1], exact: true })
  const historySheet = spec.style === boardHistoryStyle
  const closeHistory = button(dialog, 'close')
  await page.goto(new URL(spec.path, base).href)
  await opener.waitFor()
  const wasLocked = await page.evaluate(locked)
  const sourceUrl = page.url()
  const open = async () => {
    await activate(opener)
    if (spec.command) await activate(page.getByRole('menu', { name: folderActions, exact: true }).getByRole('menuitem', { name: spec.command, exact: true }))
    if (spec.item) await activate(page.getByRole('menuitem', { name: spec.item, exact: true }))
    await focused(initial)
    assert.equal(await dialog.getAttribute('aria-modal'), 'true')
    assert.equal(await dialog.evaluate((node, kinds) => kinds.filter(kind => node.classList.contains(kind)).sort().join(' '), dialogKinds), ['dialog', ...(spec.style?.split(' ') ?? [])].sort().join(' '))
    assert.equal(await page.locator(openLayers).count(), 1)
    return dialog.elementHandle()
  }
  const closed = async (popup, trigger) => {
    await assertDetached(page, popup, trigger)
    assert.equal(page.url(), sourceUrl, 'dismissal must keep the source URL')
    assert.equal(await page.locator(openLayers).count(), 0)
    await focused(opener)
    assert.equal(await opener.evaluate(node => !!node.closest('[aria-hidden="true"]')), false)
    await page.waitForFunction(was => [document.documentElement, document.body].some(node => getComputedStyle(node).overflowY === 'hidden') === was, wasLocked)
    await popup.dispose()
  }

  const trigger = await opener.elementHandle()
  const popup = await open()
  await settledOpen(page, popup)
  if (spec.video) await page.waitForFunction(node => node.querySelector('video[controls]')?.readyState >= 1, popup)
  const count = await cycle(page, popup, label, keys, spec.video)
  await page.waitForFunction(locked)
  if (spec.choice) {
    await activate(initial)
    const list = page.getByRole('listbox')
    const listNode = await list.elementHandle()
    await page.keyboard.press('ArrowDown')
    assert.ok(await list.evaluate(node => node.contains(document.activeElement) && !node.closest('.dialog')), 'portaled choice owns arrow traversal')
    await page.keyboard.press('Escape')
    await settledExit(page, listNode, true)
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
  if (historySheet) {
    // Keep the one/zero-stop probes without replacing traversal of the real sheet.
    await popup.evaluate(node => {
      node.insertAdjacentHTML('afterbegin', '<button hidden>hidden</button><div inert><button>inert</button></div>')
      node.insertAdjacentHTML('beforeend', '<button disabled>disabled</button><button style="display:none">unrendered</button>')
    })
    await closeHistory.focus()
    assert.equal(await cycle(page, popup, `${label} one control`, keys), 1)
    await closeHistory.evaluate(node => { node.disabled = true })
    await activate(dialog.getByRole('heading', { name: spec.name, exact: true }))
    assert.ok(await popup.evaluate(node => document.activeElement === node), `${label}: real pointer focuses empty popup`)
    assert.equal(await cycle(page, popup, `${label} zero controls`, keys), 0)
  }
  await page.keyboard.press('Escape')
  await closed(popup, trigger)

  const outsideTrigger = await opener.elementHandle()
  const outside = await open()
  await settledOpen(page, outside)
  const outsideY = touch && spec.style === 'palette' ? page.viewportSize().height - 4 : 4
  const pointOutside = await outside.evaluate((node, y) => !node.contains(document.elementFromPoint(4, y)), outsideY)
  assert.equal(pointOutside, !(touch && spec.style === 'viewer'), `${label}: pointer hit contract`)
  // An outside press inside the Dialog's double-press window after it opens does not close it.
  await page.waitForTimeout(doublePress + 100)
  await (touch ? page.touchscreen.tap(4, outsideY) : page.mouse.click(4, outsideY))
  if (!pointOutside) {
    assert.ok(await outside.evaluate(node => node.hasAttribute('data-open') && node.contains(document.activeElement)), 'full-screen viewer blocks a corner press')
    await page.keyboard.press('Escape')
  }
  await closed(outside, outsideTrigger)
  return count
}

function serveVideo(route) {
  const contentType = 'video/mp4'
  const range = /^bytes=(\d+)-(\d*)$/.exec(route.request().headers().range ?? '')
  if (!range) return route.fulfill({ contentType, body: videoBytes })
  const start = Number(range[1])
  const end = range[2] ? Number(range[2]) : videoBytes.length - 1
  return route.fulfill({ status: 206, contentType, body: videoBytes.subarray(start, end + 1),
    headers: { 'content-range': `bytes ${start}-${end}/${videoBytes.length}` } })
}

const selected = process.env.DIALOG_GATE_ROW
const path = process.env.DIALOG_GATE_PATH
const repeat = Number(process.env.DIALOG_GATE_REPEAT ?? 1)
assert.ok(Number.isSafeInteger(repeat) && repeat > 0)
// NM-236: keep standalone board/history and palette traversal/pointer probes
// runnable, but separate from the migrated-route Escape contract. The palette
// still runs its real Escape + exact-opener row in the default table.
const standalone = routes.filter(spec => spec.style === 'palette' || spec.style === boardHistoryStyle || spec.video)
const legacy = process.env.DIALOG_GATE_SCOPE === 'standalone'
const cases = (legacy ? standalone : [...routes.filter(spec => spec.style !== boardHistoryStyle), ...escapeRoutes]).filter(spec => (!selected || spec.name === selected) && (!path || spec.path === path))
assert.ok(cases.length, `no dialog row matched ${selected}`)
console.log(`${cases.length} dialog rows`)
let failures = 0
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  if (process.env.DIALOG_GATE_BROWSER && engine !== process.env.DIALOG_GATE_BROWSER) continue
  const browser = await type.launch()
  console.log(`${engine} ${browser.version()}`)
  try {
    for (const [width, height] of [[1440, 1000], [390, 844]]) for (const spec of cases) for (let run = 1; run <= repeat; run++) {
      const escapeOnly = escapeRoutes.includes(spec) || (!legacy && (spec.name === palette || spec.video))
      if (escapeRoutes.includes(spec) && width !== (spec.phone ? 390 : 1440)) continue
      const label = `${engine} ${width} ${spec.path} :: ${spec.name}${repeat > 1 ? ` [${run}/${repeat}]` : ''}`
      const touch = width === 390
      for (let attempt = 1; attempt <= (mode === 'live' ? 2 : 1); attempt++) {
        if (attempt === 2) await verifyRevision()
        const page = await browser.newPage({ viewport: { width, height }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
        page.setDefaultTimeout(4000)
        const errors = []
        page.on('pageerror', error => errors.push(`page: ${error.message}`))
        const known = new Set()
        page.on('console', msg => {
          if (msg.type() !== 'error') return
          if (spec.style === boardHistoryStyle && msg.text() === 'Permissions policy violation: unload is not allowed in this document.') known.add(msg.text())
          else errors.push(`console: ${msg.text()}`)
        })
        page.on('requestfailed', request => errors.push(`request: ${request.url()} ${request.failure().errorText}`))
        page.on('response', response => response.status() >= 400 && errors.push(`HTTP ${response.status()}: ${response.url()}`))
        if (spec.style === boardHistoryStyle) await page.addInitScript(board => {
          const fetchRequest = window.fetch
          window.fetch = (url, options) => {
            if (!String(url).startsWith(`/board/api/boards/${board}/watch?`)) return fetchRequest(url, options)
            return Promise.resolve(new Response(new ReadableStream({ start(controller) {
              controller.enqueue(new TextEncoder().encode('event: snapshot\ndata: {"cursor":0,"title":"dialog gate board","presence":[]}\n\n'))
              options.signal.addEventListener('abort', () => controller.error(options.signal.reason), { once: true })
            } }), { headers: { 'Content-Type': 'text/event-stream' } }))
          }
        }, id)
        // Hold one intercepted publication until the row closes. It never reaches the origin.
        const { promise: finishRow, resolve: finish } = Promise.withResolvers()
        let posts = 0
        await page.route('**/*', async route => {
          const request = route.request()
          const url = new URL(request.url())
          if (spec.pending && url.origin === base.origin && url.pathname === '/artifacts/api/pages' && request.method() === 'POST' && ++posts === 1) {
            await finishRow
            return route.abort().catch(() => {})
          }
          const boardPresence = spec.style === boardHistoryStyle && (request.method() === 'POST' && url.pathname === `/board/api/boards/${id}/presence` || ['PATCH', 'DELETE'].includes(request.method()) && url.pathname === `/board/api/boards/${id}/presence/gate`)
          // The page reader records an open: its one write, answered with the page.
          const readerOpen = request.method() === 'PATCH' && url.pathname.startsWith('/artifacts/api/pages/') && request.postData() === '{"opened":true}'
          if (readerOpen) return route.fulfill({ json: fixtures['/artifacts/api/pages'].find(row => url.pathname.endsWith(`/${row.id}`)) })
          if (!boardPresence && !['GET', 'HEAD'].includes(request.method())) {
            errors.push(`unexpected mutation blocked: ${request.method()} ${url.pathname}`)
            return route.abort()
          }
          if (url.origin !== base.origin) return route.continue()
          if (url.pathname === '/ux-fixture-page.html') return route.fulfill({ contentType: 'text/html', body: '<p>fixture</p>' })
          if (url.pathname === videoRaw) return serveVideo(route)
          if (url.pathname === raw) return route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"/>' })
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
          const count = escapeOnly ? await exerciseEscape(page, spec, touch) : await exercise(page, spec, touch, label, keys)
          assert.equal(posts, spec.pending ? 1 : 0)
          assert.deepEqual(errors, [], `${label}: console/network errors`)
          console.log(escapeOnly ? `PASS ${label} (settled Escape)` : `PASS ${label} (${count} tabbable${spec.style === boardHistoryStyle ? ' + one/zero' : ''}; ${known.size} known console errors; no unexpected console/network errors)`)
          break
        } catch (error) {
          if (mode === 'live' && attempt === 1) {
            console.error(`RETRY ${label}: ${error.stack}\n${JSON.stringify(errors)}`)
          } else {
            failures++
            console.error(`FAIL ${label}: ${error.stack}\n${JSON.stringify(errors)}`)
          }
        } finally {
          for (const warning of known) console.log(`NOTE ${label}: ${warning}`)
          try { await page.context().close() } finally { finish() }
        }
      }
    }
  } finally {
    await browser.close()
  }
}
assert.equal(failures, 0, 'shared dialog gate failures')
