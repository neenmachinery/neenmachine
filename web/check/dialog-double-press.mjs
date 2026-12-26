// After `bun run build`, run `node check/dialog-double-press.mjs`. Starts and stops its own Vite preview.
// A double press (double click, or double tap on touch) never dismisses a dialog: not on its advancing button, when the
// first press makes it shorter and the second lands on the backdrop, and not on its opener, when the first press opens it
// and the second lands on the new backdrop. A single backdrop press after the double-press window still closes it.
// Multi-step dialogs, whose advancing button keeps the dialog open: /pages publish (`continue`, step 1 to step 2).
// A later press on the continue spot (500-900 ms) writes nothing and keeps step 2 open: at 1440 the popup keeps its
// step-1 height so the press lands inside the dialog instead of on the backdrop (NM-214); at 390 it lands on publish
// page, which takes no press at the spot of continue (an advancing button) for 1 s (NM-210).
// Openers: every dialog opener sits outside the centered dialog (1440) or above the bottom sheet (390), so on the backdrop.
// The rows cover each opener place: a page header (publish page, add machine), the shell (search, menu), a toolbar (filters).
// Openers that need data first (row actions, trash, board, viewer) sit in the same places and share the one Dialog rule.
// A double press on a dialog's primary action sends its write once: the dialog ignores a press while it is closing, and a
// submit while busy or within a double press. The server answers at once. Two rows per primary action: a fast double
// press (the second press can land before a mutation's busy state renders), and a second press on the closing dialog.
// Two presses in one task (before a mutation's busy state renders) send one write.
// A failed write ends the double press: a quick retry after a failed write acts. A slow server takes no second Enter.
// An unknown result (503) may have written: its retry sends nothing until a refresh (add machine, NM-188). So does a
// write whose check read fails (add machine): the relay comes back, the retry still sends nothing. Cancel and reopen after
// an unknown result allows one new write: a double press on the reopened dialog sends it once (revoke machine, 20 runs).
// The window runs pointerdown to pointerdown: publish 500-501 ms after continue acts (1440, where publish is elsewhere).
// A held Enter on save view saves once, and its repeats do not open the view menu that gets focus back.
// The double press is per control or spot: presses on two rows' write buttons 300 ms apart each write once (NM-196).
// Only an advancing button (continue) holds its spot for 1 s: a note's reopen 600 or 900 ms after its resolve writes.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { settledExit, settledOpen } from './settled-overlay.mjs'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500
// Mirrors settle in src/onePress.ts: a press at the spot of continue reaches publish page only after it.
const settle = 1000

const now = '2026-12-07T12:00:00Z'
const project = { id: '1'.repeat(32), key: 'ZETA', name: 'dialog', description: '', archived: false, version: 1,
  ticket_count: 0, open_ticket_count: 0, doc_count: 0, arc_count: 0, created_at: now, updated_at: now,
  created_by: { name: 'dialog', login: null }, updated_by: { name: 'dialog', login: null } }
const relayEmpty = Object.fromEntries(['messages', 'joins', 'machines', 'enrollment-tokens'].map(name => [`/relay/api/admin/${name}`, { items: [], next_cursor: null }]))
const fixtures = {
  '/artifacts/api/pages': [], '/artifacts/api/limits': { max_bytes: 2_000_000 }, ...relayEmpty,
  '/tasks/api/projects': { items: [project], next_cursor: null, has_more: false, total: 1, limit: 50, offset: 0 },
  '/tasks/api/tickets': { items: [], next_cursor: null, has_more: false },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
  '/tasks/api/views': { items: [], next_cursor: null, has_more: false, total: 0, limit: 100, offset: 0 },
}
const button = name => page => page.getByRole('button', { name, exact: true })
const publish = {
  dialog: 'publish page', path: '/pages', opener: button('publish page'),
  ready: dialog => dialog.locator('input[type=file]').setInputFiles({ name: 'fixture.html', mimeType: 'text/html', buffer: Buffer.from('<p>fixture</p>') }),
  advance: 'continue', advanced: 'name the page',
}
const openers = [
  publish,
  { dialog: 'add machine', path: '/relay', opener: button('add machine') },
  // At 390 the palette sheet covers its opener, so a second tap lands inside it: no backdrop to reach.
  { dialog: 'go to a page or search', path: '/', opener: button('go to a page or search'), desktop: true },
  { dialog: 'main', path: '/', opener: button('open menu'), phone: true },
  { dialog: 'filter tickets', path: '/tasks', opener: page => page.getByRole('button', { name: /^filters/ }), phone: true },
]
const hex = n => n.toString(16).padStart(32, '0')
const who = { name: 'dialog', login: null }
const ticket = { id: hex(2), key: 'ZETA-1', number: 1, title: 'dialog ticket', status: 'todo', priority: 'none', labels: [], comment_count: 0,
  version: 1, created_at: now, updated_at: now, project: { id: project.id, key: project.key, name: project.name }, arc: null, body: '', links: [],
  created_by: who, updated_by: who }
const folder = { id: 'ux-folder', name: 'ux folder', parent_id: null, created_at: now }
const file = { id: 'ux-file', name: 'ux.txt', kind: 'text', mime: 'text/plain', size: 3, sha256: '0'.repeat(64), created_at: now, folder_id: null,
  raw_url: '/artifacts/api/files/ux-file/raw', download_url: '/artifacts/api/files/ux-file/raw?download=1' }
const trashed = { id: hex(3), root_type: 'file', root_id: file.id, name: file.name, kind: 'text', deleted_at: now, path: [], folders: 0, files: 1, size: 3 }
const published = { id: 'ux-page', title: 'ux page', url: 'https://pages.invalid/ux/', updated_at: now, version: 1, size: 1, file_count: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null,
  last_opened_at: null, done_at: null, progress: null, series: null }
const boards = [1, 2, 3].map(n => ({ id: `board-${n}`, title: `board ${n}`, revision: 1, updated_at: now }))
const note = { id: 7, page_id: published.id, version: 1, section: null, media: null, at: null, body: 'ux note', author: null, created_at: now,
  status: 'open', resolved_at: null, resolved_by: null, resolved_version: null }
const resolvedNote = { ...note, status: 'resolved', resolved_at: now }
const machine = { id: hex(4), slug: 'laptop', created_at: now, revoked_at: null }
const enrollment = { id: hex(5), created_at: now, expires_at: '2099-01-01T00:00:00Z' }
const writeFixtures = {
  ...fixtures,
  '/tasks/api/projects/ZETA': project,
  '/tasks/api/projects/ZETA/arcs': { items: [], total: 0, limit: 50, offset: 0 },
  '/tasks/api/tickets': { items: [ticket], next_cursor: null, has_more: false },
  '/tasks/api/tickets/ZETA-1': ticket,
  '/artifacts/api/files': { folders: [folder], folder_total: 1, items: [], path: [], total: 0 },
  '/artifacts/api/files?folder=ux-folder': { folders: [], folder_total: 0, items: [], path: [folder], total: 0 },
  '/artifacts/api/files/ux-file': file,
  '/artifacts/api/trash': { items: [trashed], total: 1 },
  '/artifacts/api/pages': [published],
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  '/board/api/boards': { items: [], total: 0, limit: 50, offset: 0 },
  '/board/api/trash': { items: [{ id: hex(8), title: 'ux board', deleted_at: now, purge_at: '2099-01-01T00:00:00Z' }], total: 1, offset: 0 },
  '/relay/api/admin/machines': { items: [machine], next_cursor: null },
  '/relay/api/admin/enrollment-tokens': { items: [enrollment], next_cursor: null },
}
const html = { name: 'ux.html', mimeType: 'text/html', buffer: Buffer.from('<title>ux</title><p>ux</p>') }
const click = name => page => page.getByRole('button', { name, exact: true }).click()
const menu = (trigger, item) => async page => {
  await trigger(page).click()
  await page.getByRole('menuitem', { name: item, exact: true }).click()
}
const pageActions = item => menu(button('page actions'), item)
// `open` reaches the dialog, `ready` fills it, `primary` names its primary action, `write` is the one request it sends.
// `desktop`: the row's opener needs a pointer modifier (shift-click selects a range), so it runs at 1440 only.
const primaries = [
  { dialog: 'add machine', path: '/relay?view=machines', open: click('add machine'), ready: dialog => dialog.getByLabel('machine name').fill('desk'),
    primary: 'create token', write: 'POST /relay/api/admin/enrollment-tokens', reply: { ...enrollment, id: hex(9), token: 'x'.repeat(43) },
    after: { '/relay/api/admin/enrollment-tokens': { items: [{ ...enrollment, id: hex(9) }, enrollment], next_cursor: null } } },
  // Relay checks the lists after its write before the dialog closes.
  { dialog: 'revoke laptop?', path: `/relay?view=machines&id=m-${machine.id}`, open: click('revoke machine…'), primary: 'confirm revoke',
    write: `DELETE /relay/api/admin/machines/${machine.id}`, reply: { ok: true },
    after: { '/relay/api/admin/machines': { items: [{ ...machine, revoked_at: now }], next_cursor: null } } },
  { dialog: 'publish page', path: '/pages', open: click('publish page'), ready: async dialog => {
    await dialog.locator('input[type=file]').setInputFiles(html)
    await dialog.getByRole('button', { name: 'continue', exact: true }).click()
    // At 390 publish page is where continue was: the user sees step 2 before pressing it.
    await dialog.page().waitForTimeout(settle)
  }, primary: 'publish page', write: 'POST /artifacts/api/pages', reply: published },
  { dialog: 'replace page', path: '/pages/ux-page', open: pageActions('replace…'), ready: async dialog => {
    await dialog.locator('input[type=file]').setInputFiles(html)
  }, primary: 'replace page', write: 'PUT /artifacts/api/pages/ux-page', reply: published },
  { dialog: 'revoke ux page?', path: '/pages/ux-page', open: pageActions('revoke…'), primary: 'revoke page', write: 'DELETE /artifacts/api/pages/ux-page', reply: null },
  { dialog: 'save view', path: '/tasks?status=todo', open: menu(page => page.locator('[data-task-view-trigger]'), 'save current filters'),
    ready: dialog => dialog.getByRole('textbox', { name: 'name' }).fill('ux view'), primary: 'save view', write: 'POST /tasks/api/views',
    reply: { id: hex(6), name: 'ux view', url: '/tasks?status=todo', filter: {}, version: 1, created_at: now, updated_at: now, created_by: who, updated_by: who } },
  { dialog: 'edit priority for 1 ticket', path: '/tasks', desktop: true, open: async page => {
    await page.getByRole('link', { name: /^ZETA-1/ }).click({ modifiers: ['Shift'] })
    await click('priority')(page)
  }, ready: async dialog => {
    await dialog.getByRole('combobox', { name: /priority/ }).click()
    await dialog.page().getByRole('option', { name: 'high', exact: true }).click()
  }, primary: 'apply', write: 'PATCH /tasks/api/tickets', reply: { items: [{ outcome: 'updated', key: ticket.key, ticket: { ...ticket, priority: 'high', version: 2 } }] } },
  { dialog: 'move project ZETA to trash?', path: '/tasks?view=projects&id=ZETA', open: click('move to trash'), primary: 'move ZETA to trash',
    write: 'DELETE /tasks/api/projects/ZETA', reply: { id: hex(7), root_id: project.id, root_type: 'project', key: 'ZETA', title: project.name,
      project: { id: project.id, key: 'ZETA', name: project.name }, deleted_at: now, counts: { arcs: 0, tickets: 1, docs: 0 } } },
  { dialog: 'rename ux folder', path: '/artifacts?folder=ux-folder', open: menu(button('ux folder folder actions'), 'rename'),
    ready: dialog => dialog.getByLabel('folder name').fill('ux renamed'), primary: 'save', write: 'PATCH /artifacts/api/folders/ux-folder', reply: { ...folder, name: 'ux renamed' } },
  { dialog: 'move ux.txt', path: '/artifacts/ux-file', open: menu(button('file actions'), 'move to folder'),
    ready: dialog => dialog.getByRole('button', { name: 'ux folder', exact: true }).click(), primary: 'move to ux folder',
    write: 'PATCH /artifacts/api/files/ux-file', reply: { ...file, folder_id: folder.id } },
  { dialog: 'delete ux.txt permanently?', path: `/artifacts?view=trash&id=${trashed.id}`, open: click('delete permanently'), primary: 'delete permanently',
    write: `DELETE /artifacts/api/trash/${trashed.id}`, reply: {} },
  { dialog: 'delete ux board permanently?', path: '/board/trash', open: click('delete ux board permanently'), primary: 'delete permanently',
    write: `DELETE /board/api/trash/${hex(8)}`, reply: {} },
]
const rows = [
  ...openers.map(row => ({ ...row, rule: 'double press on opener', run: openerPress })),
  { ...publish, rule: 'double press on advance', run: advancePress },
  { ...publish, rule: 'single backdrop press', run: backdropPress },
  // A late second press on the continue spot lands on whatever step 2 put there: it must keep step 2 open and never write.
  { ...publish, rule: 'continue, then its spot at 500, 700, 900 ms: stays open, 0 writes', run: latePress },
  ...primaries.map(row => ({ ...row, data: writeFixtures, rule: 'double press on primary: 1 write', run: primaryPress })),
  ...primaries.map(row => ({ ...row, data: writeFixtures, rule: 'second press as it closes: 1 write', closing: true, run: primaryPress })),
  { ...primaries.find(row => row.dialog === 'save view'), data: writeFixtures, rule: 'two presses in one task: 1 write', run: sameTaskPress },
  // A failed write ends the double press: a quick retry sends it again. Pages refuse with 409: a 503 leaves the result
  // unknown, and publish waits for a refresh.
  ...primaries.filter(row => ['save view', 'publish page', 'replace page'].includes(row.dialog))
    .map(row => ({ ...row, data: writeFixtures, fail: row.dialog.endsWith('page') ? 409 : 503, rule: 'retry 300 ms after a failed write: 2 writes', run: retryPress })),
  // An unknown result (503) may have created a token: create token stays disabled until a refresh (NM-188).
  { ...primaries.find(row => row.dialog === 'add machine'), data: writeFixtures, fail: 503, retried: 1, rule: 'retry after an unknown result: 1 write', run: retryPress },
  { ...primaries.find(row => row.dialog === 'add machine'), data: writeFixtures, unverified: true, rule: 'retry after an unverified write: 1 write', run: unverifiedPress },
  ...Array.from({ length: 5 }, () => ({ ...primaries.find(row => row.dialog === 'revoke laptop?'), data: writeFixtures, fail: 503,
    rule: '503, cancel, reopen, double press 150 ms: 1 write', run: reopenPress })),
  // A slow server: a second Enter while the write is out sends nothing.
  { ...primaries.find(row => row.dialog === 'save view'), data: writeFixtures, hold: 1000, rule: 'Enter twice, slow server: 1 write', run: enterTwice },
  { ...primaries.find(row => row.dialog === 'save view'), data: writeFixtures, hold: 220, rule: 'held Enter: 1 write, no menu', run: heldEnter },
  // At 390 publish page sits at the spot of continue: the late-press rows cover it.
  { ...primaries.find(row => row.dialog === 'publish page'), data: writeFixtures, desktop: true, rule: 'publish 500-501 ms after continue: 1 write', run: pressAfterWindow },
  // Not a dialog: two write buttons at two spots. The server holds the first write, so no row leaves in between.
  { dialog: 'board list', path: '/board', hold: 1000, rule: 'two rows 300 ms apart: 2 writes', run: twoRows,
    data: { ...writeFixtures, '/board/api/boards': { items: boards, total: boards.length, limit: 50, offset: 0 } },
    replies: Object.fromEntries(boards.map(board => [`DELETE /board/api/boards/${board.id}`, { ...board, deleted_at: now, purge_at: '2099-01-01T00:00:00Z' }])) },
  // A toggle does not advance a flow: reopen right after resolve, on the same button, is a deliberate press (NM-210).
  { dialog: 'page notes', path: `/pages/${published.id}`, rule: 'resolve, then reopen at 600, 900 ms: 2 writes', run: toggleTwice,
    data: { ...writeFixtures, '/artifacts/api/page-notes': { notes: [note], next_after: note.id, has_more: false, reset_required: false } },
    after: { '/artifacts/api/page-notes': { notes: [resolvedNote], next_after: note.id, has_more: false, reset_required: false } },
    replies: { [`PATCH /artifacts/api/page-notes/${note.id}`]: resolvedNote } },
  // WebKit does not focus a button on a mouse press: an opener that skips openDialog gets focus back nowhere near it.
  { dialog: 'delete ux.txt permanently?', path: `/artifacts?view=trash&id=${trashed.id}`, opener: button('delete permanently'), data: writeFixtures,
    desktop: true, rule: 'Escape returns focus to the opener', run: escapeToOpener },
]

const round = value => Math.round(value * 100) / 100
const roundRect = rect => ({
  x: round(rect.x), y: round(rect.y), width: round(rect.width), height: round(rect.height),
  top: round(rect.top), right: round(rect.right), bottom: round(rect.bottom), left: round(rect.left),
})

const geometryArtifact = {
  id: 'fixture-html', name: 'fixture.html', kind: 'html', mime: 'text/html', size: 35, sha256: 'a'.repeat(64),
  created_at: now, folder_id: null, folder_path: [],
  raw_url: '/artifacts/api/files/fixture-html/raw',
  download_url: '/artifacts/api/files/fixture-html/raw?download=1',
  preview_url: '/artifacts/api/files/fixture-html/preview',
}
const geometryFolder = { id: 'fixture-folder', name: 'fixture folder', parent_id: null, created_at: now }
const geometryFolderIndex = {
  id: 'fixture-index', name: 'index.html', kind: 'html', mime: 'text/html', size: 35, sha256: 'b'.repeat(64),
  created_at: now, folder_id: geometryFolder.id,
  raw_url: '/artifacts/api/files/fixture-index/raw',
  download_url: '/artifacts/api/files/fixture-index/raw?download=1',
  preview_url: '/artifacts/api/files/fixture-index/preview',
}
const geometryProfiles = [
  { name: 'desktop', viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1, touch: false, mode: 'desktop' },
  { name: 'phone', viewport: { width: 390, height: 844 }, deviceScaleFactor: 1, touch: true, mode: 'phone' },
  { name: 'breakpoint-below', viewport: { width: 700, height: 844 }, deviceScaleFactor: 1, touch: true, mode: 'phone' },
  { name: 'breakpoint-exact', viewport: { width: 701, height: 900 }, deviceScaleFactor: 1, touch: false, mode: 'desktop' },
  { name: 'zoom-200', viewport: { width: 720, height: 450 }, deviceScaleFactor: 2, touch: false, mode: 'desktop' },
  { name: 'short-desktop', viewport: { width: 701, height: 450 }, deviceScaleFactor: 1, touch: false, mode: 'desktop' },
]
const geometrySources = [
  {
    name: 'upload',
    setup: async dialog => {
      await publish.ready(dialog)
      await dialog.getByRole('status').filter({ hasText: 'fixture.html' }).waitFor()
    },
    sourceControl: dialog => dialog.getByRole('button', { name: 'choose a different file', exact: true }),
  },
  {
    name: 'artifact',
    setup: async (dialog, page) => {
      await dialog.getByRole('radio', { name: 'artifact', exact: true }).click()
      const combo = dialog.getByRole('combobox', { name: 'artifact file', exact: true })
      await combo.click()
      await page.getByRole('option', { name: /fixture\.html/ }).click()
      assert.equal(await combo.inputValue(), 'fixture.html')
      await dialog.locator('.publication-picker [role=status]').filter({ hasText: '1 file.' }).waitFor()
    },
    sourceControl: dialog => dialog.getByRole('combobox', { name: 'artifact file', exact: true }),
  },
  {
    name: 'folder',
    setup: async (dialog, page) => {
      await dialog.getByRole('radio', { name: 'folder', exact: true }).click()
      const combo = dialog.getByRole('combobox', { name: 'browse folders', exact: true })
      await combo.click()
      await page.getByRole('option', { name: 'fixture folder', exact: true }).click()
      await dialog.getByRole('button', { name: 'use this folder', exact: true }).click()
      await dialog.getByRole('button', { name: 'using this folder', exact: true }).waitFor()
    },
    sourceControl: dialog => dialog.getByRole('button', { name: 'using this folder', exact: true }),
  },
]

const geometryEvidenceDir = process.env.PAGES_GEOMETRY_EVIDENCE
const geometryRevision = process.env.PAGES_GEOMETRY_REVISION
const runGeometryEvidence = geometryEvidenceDir !== undefined || geometryRevision !== undefined
const webRoot = fileURLToPath(new URL('..', import.meta.url))
if (runGeometryEvidence) {
  assert.ok(geometryEvidenceDir && geometryRevision, 'set both PAGES_GEOMETRY_EVIDENCE and PAGES_GEOMETRY_REVISION')
  assert.match(geometryRevision, /^[a-f0-9]{40}$/, 'PAGES_GEOMETRY_REVISION must be a full 40-char lowercase SHA')
  const git = (...args) => execFileSync('git', args, { cwd: webRoot, encoding: 'utf8', timeout: 5000 }).trim()
  assert.equal(git('status', '--porcelain'), '', 'geometry evidence requires a clean checkout')
  assert.equal(git('rev-parse', 'HEAD'), geometryRevision, 'checkout HEAD differs from PAGES_GEOMETRY_REVISION')
  if (existsSync(geometryEvidenceDir)) {
    assert.deepEqual(readdirSync(geometryEvidenceDir), [], 'PAGES_GEOMETRY_EVIDENCE directory must be empty')
  } else {
    mkdirSync(geometryEvidenceDir, { recursive: true })
  }
}

const selectedEngines = process.env.ENGINES && !runGeometryEvidence
  ? [chromium, webkit].filter(engine => new RegExp(process.env.ENGINES).test(engine.name()))
  : [chromium, webkit]
const selectedWidths = process.env.WIDTHS && !runGeometryEvidence
  ? [1440, 390].filter(width => new RegExp(process.env.WIDTHS).test(String(width)))
  : [1440, 390]

const publishTimingRuns = new Set([advancePress, backdropPress, latePress, pressAfterWindow])
const activeRows = runGeometryEvidence ? rows.filter(row => publishTimingRuns.has(row.run)) : rows

const actionMs = 5000
const caseMs = 30_000 // includes the worst-case 8 attempts at the 500–501 ms boundary
const shutdown = new AbortController()
const onSignal = signal => shutdown.abort(new Error(`interrupted by ${signal}`))
process.once('SIGINT', onSignal)
process.once('SIGTERM', onSignal)

// Playwright's default timeout does not cover all protocol calls or the Promise returned by evaluate.
async function bounded(work, label, ms = actionMs) {
  let timer
  try {
    return await Promise.race([work, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${label} timed out after ${ms} ms`)), ms)
    })])
  } finally {
    clearTimeout(timer)
  }
}

async function withBrowser(engine, run) {
  shutdown.signal.throwIfAborted()
  // Own a killable process even if the Playwright connection stops answering.
  const browserServer = await engine.launchServer({ host: '127.0.0.1', timeout: 15_000, handleSIGINT: false, handleSIGTERM: false })
  try {
    const browser = await engine.connect(browserServer.wsEndpoint(), { timeout: actionMs })
    return await run(browser)
  } finally {
    await bounded(browserServer.close(), `${engine.name()} browser shutdown`).catch(async error => {
      await bounded(browserServer.kill(), `${engine.name()} browser kill`)
      throw error
    })
  }
}

// A case deadline covers protocol methods that take no timeout (mouse, keyboard, evaluate, routing).
// A route deadline fails the owning case; closing the context cancels outstanding browser requests.
async function withCase(browser, options, label, handleApi, run) {
  shutdown.signal.throwIfAborted()
  const context = await bounded(browser.newContext({ ...options, serviceWorkers: 'block' }), `${label} context creation`)
  context.setDefaultTimeout(actionMs)
  context.setDefaultNavigationTimeout(actionMs)
  const stop = new AbortController()
  const signal = AbortSignal.any([stop.signal, shutdown.signal])
  try {
    const interrupted = new Promise((_, reject) => {
      if (signal.aborted) reject(signal.reason)
      else signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    })
    const work = async () => {
      // No external DNS or navigation requests: the reader uses this synthetic frame.
      await context.route('**/*', async route => {
        if (signal.aborted) return // context is closing
        const request = route.request()
        const url = new URL(request.url())
        try {
          const response = url.origin === base
            ? url.pathname.includes('/api/') ? handleApi(route, signal) : route.continue()
            : url.origin === 'https://pages.invalid'
              ? route.fulfill({ body: '<title>fixture page</title>', contentType: 'text/html' }) : route.abort()
          await bounded(response, `${request.method()} ${url.pathname}`)
        } catch (error) {
          stop.abort(error)
        }
      })
      signal.throwIfAborted()
      return run(await context.newPage())
    }
    return await bounded(Promise.race([interrupted, work()]), label, caseMs)
  } finally {
    stop.abort()
    await bounded(context.close(), `${label} context shutdown`)
  }
}

async function runBoth(run) {
  // Await both finally blocks even if one engine fails; neither may outlive the preview.
  const outcomes = await Promise.allSettled(selectedEngines.map(run))
  const errors = outcomes.filter(outcome => outcome.status === 'rejected').map(outcome => outcome.reason)
  if (errors.length) throw new AggregateError(errors, 'browser matrix failed')
  return outcomes.map(outcome => outcome.value)
}

const server = await bounded(preview({ root: webRoot, configFile: false,
  preview: { host: '127.0.0.1', port: Number(process.env.DIALOG_DOUBLE_PRESS_PORT ?? 0), strictPort: true },
}), 'Vite preview startup')
const base = `http://127.0.0.1:${server.httpServer.address().port}`
const results = []
const geometryFailures = []
try {
  const runEngineRows = engine => withBrowser(engine, async browser => {
    const engineResults = []
    for (const width of selectedWidths) {
      const touch = width < 700
      console.log(`dialog-double-press: ${engine.name()} ${width}${touch ? ' touch' : ''}...`)
      for (const row of activeRows) {
        if ((row.phone && !touch) || (row.desktop && touch)) continue
        const label = `${engine.name()} ${width} ${row.dialog} | ${row.rule}`
        const writes = []
        // `unverified`: the relay reads that check the write fail.
        let failReads = 0
        const handleApi = async (route, signal) => {
          const request = route.request()
          const url = new URL(request.url())
          if (request.method() === 'GET' && failReads && url.pathname.startsWith('/relay/')) {
            failReads--
            return route.fulfill({ status: 500, json: { detail: 'down' } })
          }
          // A failed first write changed nothing: the lists stay as they were.
          if (request.method() === 'GET') return route.fulfill({ json: read(row, url, writes.length > (row.fail ? 1 : 0)) ?? { services: [] } })
          // The reader marks a page opened; that is not the dialog's write.
          if (request.postData() === '{"opened":true}') return route.fulfill({ json: published })
          const write = `${request.method()} ${url.pathname}`
          writes.push(write)
          // Its check reads the four relay lists.
          if (row.unverified) failReads = 4
          if (row.fail && writes.length === 1) return route.fulfill({ status: row.fail, json: { detail: 'refused' } })
          if (row.hold) await delay(row.hold, undefined, { signal })
          if (write === row.write) return route.fulfill({ json: row.reply })
          return write in (row.replies ?? {}) ? route.fulfill({ json: row.replies[write] }) : route.abort()
        }
        const actual = await withCase(browser, { viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch,
          isMobile: touch && engine === chromium }, label, handleApi, async page => {
          page.writes = writes
          return row.run(page, row, touch)
        }).catch(error => {
          shutdown.signal.throwIfAborted()
          return `error: ${error.message.split('\n')[0]}`
        })
        if (actual !== 'ok') console.log(`  FAIL ${label}: ${actual}`)
        engineResults.push({ case: `${engine.name()} ${width}${touch ? ' touch' : ''}`, dialog: row.dialog, rule: row.rule, actual, ok: actual === 'ok' })
      }
    }
    return engineResults
  })
  // Keep the normal sweep serial; the revision-only gate runs its much smaller timing subset.
  if (runGeometryEvidence) {
    for (const list of await runBoth(runEngineRows)) results.push(...list)
    await collectGeometryEvidence(geometryEvidenceDir, geometryRevision, geometryFailures)
  } else {
    for (const engine of selectedEngines) results.push(...await runEngineRows(engine))
  }
} finally {
  try {
    const closing = server.close()
    server.httpServer.closeAllConnections()
    await bounded(closing, 'Vite preview shutdown')
  } finally {
    process.removeListener('SIGINT', onSignal)
    process.removeListener('SIGTERM', onSignal)
  }
  console.table(results)
}
assert.deepEqual(results.filter(({ ok }) => !ok), [], 'a double press keeps the dialog open and writes once; a single backdrop press closes it')
assert.deepEqual(geometryFailures, [], `publication geometry matrix failures:\n${geometryFailures.join('\n')}`)

// `data`: the row's GET fixtures (default `fixtures`); `after`: what it lists once its write is done.
function read({ data = fixtures, after }, url, written) {
  return (written && after?.[url.pathname]) || (data[`${url.pathname}?folder=${url.searchParams.get('folder')}`] ?? data[url.pathname])
}

function dialogOf(page, row) {
  return page.getByRole('dialog', { name: row.dialog, exact: true })
}

async function waitForDialogAnimations(dialog) {
  const node = await dialog.elementHandle()
  await dialog.page().waitForFunction(node => node.isConnected && !node.hasAttribute('data-starting-style') &&
    node.getAnimations().every(animation => !animation.pending && animation.playState !== 'running'), node,
  { timeout: 2000 })
}

async function opened(page, row) {
  await page.goto(base + row.path)
  await row.opener(page).click()
  const dialog = dialogOf(page, row)
  await dialog.waitFor()
  await row.ready(dialog)
  // Measure buttons only after the enter transition, or a press lands where the button was.
  await waitForDialogAnimations(dialog)
  return dialog
}

// The page can re-render its header after load and detach the element between waitFor and boundingBox.
async function boxOf(page, locator) {
  for (let attempt = 0; attempt < 20; attempt++) {
    const box = await locator.boundingBox()
    if (box) return box
    await page.waitForTimeout(100)
  }
  throw new Error('no bounding box')
}

async function press(page, touch, x, y, count) {
  for (let index = 0; index < count; index++) {
    if (touch) await page.touchscreen.tap(x, y)
    else await page.mouse.click(x, y, { clickCount: index + 1 })
  }
}

async function openerPress(page, row, touch) {
  await page.goto(base + row.path)
  const opener = row.opener(page)
  await opener.waitFor()
  const box = await boxOf(page, opener)
  const [x, y] = [box.x + box.width / 2, box.y + box.height / 2]
  await press(page, touch, x, y, 2)
  const dialog = dialogOf(page, row)
  await page.waitForTimeout(400)
  if (!await dialog.isVisible()) return 'dialog closed'
  // Only an opener the open dialog leaves on the backdrop tests the rule.
  const open = await dialog.boundingBox()
  return x >= open.x && x <= open.x + open.width && y >= open.y && y <= open.y + open.height ? 'opener under the dialog' : 'ok'
}

async function advancePress(page, row, touch) {
  const dialog = await opened(page, row)
  // Past the open's window, only the press inside (on advance) can make the second press part of a double press.
  await page.waitForTimeout(doublePress + 100)
  const box = await boxOf(page, dialog.getByRole('button', { name: row.advance, exact: true }))
  await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 2)
  // Base UI closes after its exit transition: wait past it before reading the state.
  await page.waitForTimeout(400)
  if (page.writes.length) return `writes: ${page.writes.join(', ')}`
  if (!await dialog.isVisible()) return 'dialog closed'
  return await dialog.getByRole('heading', { name: row.advanced, exact: true }).isVisible() ? 'ok' : 'dialog did not advance'
}

// continue, then one press on the same spot after the double-press window. Each delay opens the dialog in a new tab, so
// no draft carries over. Step 2 must stay open and send zero writes at every delay.
async function latePress(first, row, touch) {
  const found = []
  for (const [index, delay] of [500, 700, 900].entries()) {
    const page = index ? await first.context().newPage() : first
    page.writes = first.writes
    const dialog = await opened(page, row)
    await page.waitForTimeout(doublePress + 100)
    const box = await boxOf(page, dialog.getByRole('button', { name: row.advance, exact: true }))
    await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 1)
    await page.waitForTimeout(delay)
    await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 1)
    await page.waitForTimeout(800)
    if (page.writes.length) found.push(`${delay} ms writes: ${page.writes.join(', ')}`)
    if (!await dialog.isVisible()) found.push(`${delay} ms: dialog closed`)
    else if (!await dialog.getByRole('heading', { name: row.advanced, exact: true }).isVisible()) found.push(`${delay} ms: step 2 not visible`)
    page.writes.length = 0
    if (page !== first) await page.close()
  }
  return found.length ? found.join('; ') : 'ok'
}

async function primaryPress(page, row, touch) {
  const dialog = await primaryOpen(page, row)
  const box = await boxOf(page, dialog.getByRole('button', { name: row.primary, exact: true }))
  const [x, y] = [box.x + box.width / 2, box.y + box.height / 2]
  if (row.closing) {
    // The server answers at once: the second press of the double press lands on the closing dialog.
    const start = Date.now()
    await press(page, touch, x, y, 1)
    await page.waitForFunction(() => document.querySelector('.dialog[data-ending-style]'), null, { polling: 'raf', timeout: 2000 })
    if (touch) await page.touchscreen.tap(x, y)
    else await page.mouse.click(x, y, { clickCount: 2 })
    if (Date.now() - start >= doublePress) return 'not a double press: the dialog closed too late'
  } else await press(page, touch, x, y, 2)
  await page.waitForTimeout(800)
  return writesAre(page, row, 1)
}

async function primaryOpen(page, row) {
  await page.goto(base + row.path)
  await row.open(page)
  const dialog = page.getByRole('dialog', { name: row.dialog, exact: true })
  await dialog.waitFor()
  await waitForDialogAnimations(dialog)
  await row.ready?.(dialog)
  // Past the window of any earlier press, so only the presses under test count.
  await page.waitForTimeout(doublePress + 100)
  return dialog
}

function writesAre(page, row, count) {
  return page.writes.length === count && page.writes.every(write => write === row.write) ? 'ok' : `writes: ${page.writes.join(', ') || 'none'}`
}

async function retryPress(page, row, touch) {
  const dialog = await primaryOpen(page, row)
  const box = await boxOf(page, dialog.getByRole('button', { name: row.primary, exact: true }))
  const [x, y] = [box.x + box.width / 2, box.y + box.height / 2]
  const start = Date.now()
  await press(page, touch, x, y, 1)
  await dialog.getByRole('alert').filter({ hasText: /\S/ }).waitFor({ timeout: 2000 })
  // The error can move the button (publish at 1440): retry where it is now.
  const moved = await boxOf(page, dialog.getByRole('button', { name: row.primary, exact: true }))
  await page.waitForTimeout(Math.max(0, 300 - (Date.now() - start)))
  // Within the OS double-click time, so a mouse press counts as the second click.
  const [rx, ry] = [moved.x + moved.width / 2, moved.y + moved.height / 2]
  if (touch) await page.touchscreen.tap(rx, ry)
  else await page.mouse.click(rx, ry, { clickCount: rx === x && ry === y ? 2 : 1 })
  if (Date.now() - start >= doublePress) return 'not a quick retry: the error showed too late'
  await page.waitForTimeout(800)
  return writesAre(page, row, row.retried ?? 2)
}

// The write went through, and the reads that check it failed: the relay shows as unreachable until its next refresh.
// After that, the error still blocks the retry (it would create a second token).
async function unverifiedPress(page, row, touch) {
  const dialog = await primaryOpen(page, row)
  const box = await boxOf(page, dialog.getByRole('button', { name: row.primary, exact: true }))
  await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 1)
  await dialog.getByRole('alert').filter({ hasText: /\S/ }).waitFor({ timeout: 2000 })
  await page.locator('.relay-feedback').waitFor({ state: 'detached', timeout: 8000 })
  await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 1)
  await page.waitForTimeout(800)
  return writesAre(page, row, 1)
}

// An unknown result, then cancel and reopen: the reopened dialog allows one write, and a double press sends it once.
async function reopenPress(page, row, touch) {
  const dialog = await primaryOpen(page, row)
  const primary = dialog.getByRole('button', { name: row.primary, exact: true })
  let box = await boxOf(page, primary)
  await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 1)
  await dialog.getByRole('alert').filter({ hasText: /\S/ }).waitFor({ timeout: 2000 })
  const popup = await dialog.elementHandle()
  await dialog.getByRole('button', { name: 'cancel', exact: true }).click()
  await settledExit(page, popup)
  await row.open(page)
  await dialog.waitFor()
  await waitForDialogAnimations(dialog)
  await page.waitForTimeout(doublePress + 100)
  box = await boxOf(page, primary)
  const [x, y] = [box.x + box.width / 2, box.y + box.height / 2]
  if (touch) await page.touchscreen.tap(x, y)
  else await page.mouse.click(x, y)
  await page.waitForTimeout(150)
  if (touch) await page.touchscreen.tap(x, y)
  else await page.mouse.click(x, y, { clickCount: 2 })
  await page.waitForTimeout(800)
  return page.writes.length === 2 && page.writes.every(write => write === row.write) ? 'ok' : `writes: ${page.writes.join(', ')}`
}

// Synthetic presses: a person cannot press twice within one task, but a busy state can render a task late.
async function sameTaskPress(page, row) {
  const dialog = await primaryOpen(page, row)
  await dialog.getByRole('button', { name: row.primary, exact: true }).evaluate(button => {
    for (const detail of [1, 2]) {
      button.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, composed: true, isPrimary: true }))
      button.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, composed: true, isPrimary: true }))
      button.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, composed: true, detail }))
    }
  })
  await page.waitForTimeout(800)
  return writesAre(page, row, 1)
}

async function enterTwice(page, row) {
  const dialog = await primaryOpen(page, row)
  await dialog.getByRole('textbox', { name: 'name' }).focus()
  await page.keyboard.press('Enter')
  await page.waitForTimeout(80)
  await page.keyboard.press('Enter')
  await page.waitForTimeout(row.hold + 800)
  return writesAre(page, row, 1)
}

// A held Enter: a keydown, then repeats every 35 ms for 1 s. The save closes the dialog, and focus goes back to the view
// menu's trigger while the key is still down.
async function heldEnter(page, row) {
  const dialog = await primaryOpen(page, row)
  await dialog.getByRole('textbox', { name: 'name' }).focus()
  await page.keyboard.down('Enter')
  for (let repeat = 0; repeat < 28; repeat++) {
    await page.waitForTimeout(35)
    await page.keyboard.down('Enter')
  }
  await page.keyboard.up('Enter')
  await page.waitForTimeout(800)
  if (await page.locator('[role="menu"]:visible').count()) return 'the view menu opened'
  return writesAre(page, row, 1)
}

// continue, then publish page just past the window, the gap taken between the two pointerdowns in the page. Each try
// opens the dialog in a new tab (a dropped publish leaves a draft in the first); the first gap of 500-501 ms counts.
async function pressAfterWindow(first, row, touch) {
  const gaps = []
  let aim = doublePress
  for (let attempt = 0; attempt < 8; attempt++) {
    const page = attempt ? await first.context().newPage() : first
    page.writes = first.writes
    page.writes.length = 0
    const dialog = await opened(page, publish)
    await page.waitForTimeout(doublePress + 100)
    await page.evaluate(() => {
      window.downs = []
      addEventListener('pointerdown', event => window.downs.push(event.timeStamp), true)
    })
    const advance = await boxOf(page, dialog.getByRole('button', { name: 'continue', exact: true }))
    await press(page, touch, advance.x + advance.width / 2, advance.y + advance.height / 2, 1)
    // After step 2 has settled, then a busy wait in the page up to the aimed time.
    await page.waitForFunction(() => window.downs.length && performance.now() >= window.downs[0] + 300, null, { polling: 'raf', timeout: 1000 })
    const target = await boxOf(page, dialog.getByRole('button', { name: row.primary, exact: true }))
    await page.evaluate(until => { while (performance.now() < window.downs[0] + until); }, Math.min(600, Math.max(350, aim)))
    await press(page, touch, target.x + target.width / 2, target.y + target.height / 2, 1)
    await page.waitForTimeout(800)
    const gap = await page.evaluate(() => window.downs[1] - window.downs[0])
    if (page !== first) await page.close()
    gaps.push(gap.toFixed(1))
    const writes = writesAre(page, row, 1)
    if (gap >= doublePress && gap <= doublePress + 1) return writes === 'ok' ? 'ok' : `gap ${gap.toFixed(1)} ms: ${writes}`
    aim += doublePress + 0.5 - gap
  }
  return `no gap of 500-501 ms: ${gaps.join(', ')}`
}

// Trash board 1, then board 2 (the next row down) 300 ms later, by pointer: another control at another spot is a new
// press, not the second half of a double press.
async function twoRows(page, row, touch) {
  await page.goto(base + row.path)
  const buttons = ['board 1', 'board 2'].map(title => page.getByRole('button', { name: `move ${title} to trash`, exact: true }))
  await buttons[1].waitFor()
  await page.waitForTimeout(doublePress + 100)
  const [first, second] = [await boxOf(page, buttons[0]), await boxOf(page, buttons[1])]
  const start = Date.now()
  await press(page, touch, first.x + first.width / 2, first.y + first.height / 2, 1)
  await page.waitForTimeout(Math.max(0, 300 - (Date.now() - start)))
  await press(page, touch, second.x + second.width / 2, second.y + second.height / 2, 1)
  if (Date.now() - start >= doublePress) return 'not within the window: the second press came too late'
  await page.waitForTimeout(row.hold + 800)
  const expected = boards.slice(0, 2).map(board => `DELETE /board/api/boards/${board.id}`)
  return page.writes.join(', ') === expected.join(', ') ? 'ok' : `writes: ${page.writes.join(', ') || 'none'}`
}

// resolve on a note, then the same button (now reopen) `gap` ms later, the gap taken between the two presses. Each gap
// opens the page in a new tab.
async function toggleTwice(first, row, touch) {
  const found = []
  for (const [index, gap] of [600, 900].entries()) {
    const page = index ? await first.context().newPage() : first
    page.writes = first.writes
    await page.goto(base + row.path)
    await page.locator('.page-reader-notes').click()
    const toggle = page.locator('.page-note-controls button').first()
    await toggle.waitFor()
    await page.waitForTimeout(doublePress + 100)
    const box = await boxOf(page, toggle)
    const start = Date.now()
    await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 1)
    await page.waitForTimeout(Math.max(0, gap - (Date.now() - start)))
    await press(page, touch, box.x + box.width / 2, box.y + box.height / 2, 1)
    if (Date.now() - start >= settle) return `${gap} ms: the second press came too late`
    await page.waitForTimeout(800)
    if (page.writes.length !== 2) found.push(`${gap} ms: ${page.writes.join(', ') || 'none'}`)
    page.writes.length = 0
    if (page !== first) await page.close()
  }
  return found.length ? `writes: ${found.join('; ')}` : 'ok'
}

async function escapeToOpener(page, row) {
  await page.goto(base + row.path)
  const opener = row.opener(page)
  await opener.click()
  const dialog = page.getByRole('dialog', { name: row.dialog, exact: true })
  const popup = await dialog.elementHandle()
  await settledOpen(page, popup)
  await page.keyboard.press('Escape')
  await settledExit(page, popup)
  return await opener.evaluate(node => node === document.activeElement) ? 'ok'
    : `focus on ${await page.evaluate(() => (document.activeElement?.textContent?.trim() || document.activeElement?.tagName)?.slice(0, 40))}`
}

async function backdropPress(page, row, touch) {
  const dialog = await opened(page, row)
  // A press inside first, then one on the backdrop after the double-press window: a separate press still closes.
  const title = await dialog.locator('.dialog-title').boundingBox()
  await press(page, touch, title.x + 2, title.y + 2, 1)
  await page.waitForTimeout(doublePress + 200)
  const popup = await dialog.elementHandle()
  await press(page, touch, 8, 8, 1)
  await settledExit(page, popup)
  return 'ok'
}

async function measureDialog(dialog) {
  await waitForDialogAnimations(dialog)
  return dialog.evaluate(node => {
    const r = node.getBoundingClientRect()
    const doc = document.documentElement
    const limits = node.querySelector('details')
    return {
      dialogRect: { x: r.x, y: r.y, width: r.width, height: r.height, top: r.top, right: r.right, bottom: r.bottom, left: r.left },
      overflow: {
        documentScrollWidth: doc.scrollWidth,
        documentClientWidth: doc.clientWidth,
        dialogScrollWidth: node.scrollWidth,
        dialogClientWidth: node.clientWidth,
        dialogScrollHeight: node.scrollHeight,
        dialogClientHeight: node.clientHeight,
        horizontalOverflow: doc.scrollWidth > doc.clientWidth || node.scrollWidth > node.clientWidth,
      },
      limitsOpen: limits ? limits.open : null,
      viewport: { width: window.innerWidth, height: window.innerHeight },
    }
  })
}

async function checkControlsReachable(dialog, entries) {
  const out = {}
  for (const [name, locator] of Object.entries(entries)) {
    const visible = await locator.isVisible()
    if (!visible) {
      out[name] = { visible: false, reachable: false, rect: null }
      continue
    }
    await locator.scrollIntoViewIfNeeded()
    const measured = await locator.evaluate(node => {
      const box = node.getBoundingClientRect()
      const popup = node.closest('[role="dialog"]').getBoundingClientRect()
      const reachable = box.width > 0 && box.height > 0
        && box.left >= popup.left - 1 && box.right <= popup.right + 1
        && box.top >= popup.top - 1 && box.bottom <= popup.bottom + 1
        && box.left >= -1 && box.right <= window.innerWidth + 1
        && box.top >= -1 && box.bottom <= window.innerHeight + 1
      return { rect: { x: box.x, y: box.y, width: box.width, height: box.height, top: box.top, right: box.right, bottom: box.bottom, left: box.left }, reachable }
    })
    out[name] = { visible: true, reachable: measured.reachable, rect: roundRect(measured.rect) }
  }
  await dialog.evaluate(node => { node.scrollTop = 0 })
  return out
}

async function collectGeometryEvidence(evidenceDir, revision, failures) {
  const playwrightVersion = JSON.parse(readFileSync(join(webRoot, 'node_modules/playwright/package.json'), 'utf8')).version
  const engines = {}
  const records = []
  const runEngine = engine => withBrowser(engine, async browser => {
    const engineRecords = []
    const engineFailures = []
    engines[engine.name()] = browser.version()
    for (const profile of geometryProfiles) {
      console.log(`geometry: ${engine.name()} ${profile.name} (${profile.viewport.width}x${profile.viewport.height})...`)
      for (const theme of ['light', 'dark']) {
        for (const source of geometrySources) {
          const label = `${engine.name()}/${profile.name}/${theme}/${source.name}`
          const writes = []
          const handleApi = route => {
            const request = route.request()
            const url = new URL(request.url())
            if (request.method() !== 'GET') {
              writes.push(`${request.method()} ${url.pathname}`)
              return route.abort()
            }
            if (url.pathname === '/artifacts/api/files' && url.searchParams.get('folder') === geometryFolder.id) {
              return route.fulfill({ json: { folders: [], folder_total: 0, items: [geometryFolderIndex], path: [geometryFolder], total: 1 } })
            }
            if (url.pathname === '/artifacts/api/files') {
              return route.fulfill({ json: { folders: [geometryFolder], folder_total: 1, items: [geometryArtifact], path: [], total: 1 } })
            }
            if (url.pathname === `/artifacts/api/files/${geometryArtifact.id}/raw`) {
              return route.fulfill({ body: '<title>Fixture</title><p>fixture</p>', contentType: 'text/html' })
            }
            return route.fulfill({ json: fixtures[url.pathname] ?? { services: [] } })
          }
          try {
            await withCase(browser, { viewport: profile.viewport, deviceScaleFactor: profile.deviceScaleFactor,
              colorScheme: theme, hasTouch: profile.touch, isMobile: profile.touch && engine === chromium }, label, handleApi, async page => {
              await page.goto(base + '/pages')
              await button('publish page')(page).click()
              const dialog = page.getByRole('dialog', { name: 'publish page', exact: true })
              await dialog.waitFor()
              await waitForDialogAnimations(dialog)
              await source.setup(dialog, page)
              const continueBtn = dialog.getByRole('button', { name: 'continue', exact: true })
              assert.equal(await continueBtn.isEnabled(), true, `${label}: continue must be enabled`)

              const s1 = await measureDialog(dialog)
              const shot1 = `${engine.name()}-${profile.name}-${theme}-${source.name}-step-1.png`
              await page.screenshot({ path: join(evidenceDir, shot1) })
              const s1Controls = await checkControlsReachable(dialog, {
                sourceControl: source.sourceControl(dialog),
                continue: continueBtn,
              })
              if (s1.limitsOpen !== false) engineFailures.push(`${label} step 1: publishing limits must stay collapsed`)

              await continueBtn.scrollIntoViewIfNeeded()
              await continueBtn.click()
              const titleField = dialog.getByRole('textbox', { name: 'title (optional)', exact: true })
              await titleField.waitFor()
              const s2 = await measureDialog(dialog)
              const shot2 = `${engine.name()}-${profile.name}-${theme}-${source.name}-step-2.png`
              await page.screenshot({ path: join(evidenceDir, shot2) })
              const s2Controls = await checkControlsReachable(dialog, {
                title: titleField,
                back: dialog.getByRole('button', { name: 'back', exact: true }),
                publishPage: dialog.getByRole('button', { name: 'publish page', exact: true }),
              })

              const stepDelta = {
                x: round(Math.abs(s2.dialogRect.x - s1.dialogRect.x)),
                y: round(Math.abs(s2.dialogRect.y - s1.dialogRect.y)),
                width: round(Math.abs(s2.dialogRect.width - s1.dialogRect.width)),
                height: round(Math.abs(s2.dialogRect.height - s1.dialogRect.height)),
              }
              for (const [stepNum, measured, controls, shot, delta] of [
                [1, s1, s1Controls, shot1, null],
                [2, s2, s2Controls, shot2, stepDelta],
              ]) {
                const rect = roundRect(measured.dialogRect)
                if (measured.overflow.horizontalOverflow) {
                  engineFailures.push(`${label} step ${stepNum}: horizontal overflow ${JSON.stringify(measured.overflow)}`)
                }
                for (const [ctrlName, info] of Object.entries(controls)) {
                  if (!info.visible || !info.reachable) {
                    engineFailures.push(`${label} step ${stepNum}: control ${ctrlName} unreachable ${JSON.stringify(info)}`)
                  }
                }
                if (profile.mode === 'desktop') {
                  if (rect.top < -1 || rect.bottom > profile.viewport.height + 1 || rect.left < -1 || rect.right > profile.viewport.width + 1) {
                    engineFailures.push(`${label} step ${stepNum}: desktop dialog escapes viewport ${JSON.stringify(rect)} in ${JSON.stringify(profile.viewport)}`)
                  }
                  if (rect.width > 561 || rect.left <= 0) {
                    engineFailures.push(`${label} step ${stepNum}: desktop rule not active ${JSON.stringify(rect)}`)
                  }
                } else {
                  if (Math.abs(rect.width - profile.viewport.width) > 1 || Math.abs(rect.bottom - profile.viewport.height) > 1) {
                    engineFailures.push(`${label} step ${stepNum}: phone sheet rule not active ${JSON.stringify(rect)}`)
                  }
                }
                engineRecords.push({
                  revision,
                  engine: engine.name(),
                  profile: profile.name,
                  viewport: profile.viewport,
                  deviceScaleFactor: profile.deviceScaleFactor,
                  theme,
                  source: source.name,
                  step: stepNum,
                  dialogRect: rect,
                  stepDelta: delta,
                  overflow: measured.overflow,
                  controls,
                  writes: writes.length,
                  screenshot: shot,
                })
              }
              if (profile.mode === 'desktop' && Object.values(stepDelta).some(diff => diff > 1)) {
                engineFailures.push(`${label}: desktop step delta exceeded 1px ${JSON.stringify(stepDelta)}`)
              }
              if (writes.length) engineFailures.push(`${label}: unexpected writes ${writes.join(', ')}`)
            })
          } catch (error) {
            shutdown.signal.throwIfAborted()
            engineFailures.push(`${label}: ${error.message.split('\n')[0]}`)
          }
        }
      }
    }
    return { engineRecords, engineFailures }
  })
  const perEngine = await runBoth(runEngine)
  for (const { engineRecords, engineFailures } of perEngine) {
    records.push(...engineRecords)
    failures.push(...engineFailures)
  }
  const expectedRecords = selectedEngines.length * geometryProfiles.length * 2 * geometrySources.length * 2
  if (records.length !== expectedRecords) failures.push(`expected ${expectedRecords} geometry rows, got ${records.length}`)
  const manifest = {
    revision,
    script: 'web/check/dialog-double-press.mjs',
    runAt: new Date().toISOString(),
    playwrightVersion,
    engines,
    profiles: geometryProfiles,
    recordCount: records.length,
    failureCount: failures.length,
  }
  writeFileSync(join(evidenceDir, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`)
  writeFileSync(join(evidenceDir, 'geometry.jsonl'), `${records.map(record => JSON.stringify(record)).join('\n')}\n`)
  console.log(`geometry evidence: ${records.length} rows written to ${evidenceDir} (${failures.length} failures)`)
}
