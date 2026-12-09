// After `bun run build`, run `node check/dialog-double-press.mjs`. Starts and stops its own Vite preview.
// A double press (double click, or double tap on touch) never dismisses a dialog: not on its advancing button, when the
// first press makes it shorter and the second lands on the backdrop, and not on its opener, when the first press opens it
// and the second lands on the new backdrop. A single backdrop press after the double-press window still closes it.
// Multi-step dialogs, whose advancing button keeps the dialog open: /pages publish (`continue`, step 1 to the shorter step 2).
// Openers: every dialog opener sits outside the centered dialog (1440) or above the bottom sheet (390), so on the backdrop.
// The rows cover each opener place: a page header (publish page, add machine), the shell (search, menu), a toolbar (filters).
// Openers that need data first (row actions, trash, board, viewer) sit in the same places and share the one Dialog rule.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500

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
  { dialog: 'filter dialog', path: '/tasks', opener: page => page.getByRole('button', { name: /^filters/ }), phone: true },
]
const rows = [
  ...openers.map(row => ({ ...row, rule: 'double press on opener', run: openerPress })),
  { ...publish, rule: 'double press on advance', run: advancePress },
  { ...publish, rule: 'single backdrop press', run: backdropPress },
]

const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
const results = []
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) {
        const touch = width < 700
        for (const row of rows) {
          if ((row.phone && !touch) || (row.desktop && touch)) continue
          const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch, isMobile: touch && engine === chromium, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          await context.route('**/api/**', route => route.request().method() === 'GET'
            ? route.fulfill({ json: fixtures[new URL(route.request().url()).pathname] ?? { services: [] } }) : route.abort())
          const page = await context.newPage()
          const actual = await row.run(page, row, touch).catch(error => `error: ${error.message.split('\n')[0]}`)
          results.push({ case: `${engine.name()} ${width}${touch ? ' touch' : ''}`, dialog: row.dialog, rule: row.rule, actual, ok: actual === 'ok' })
          await context.close()
        }
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  console.table(results)
  await server.close()
}
assert.deepEqual(results.filter(({ ok }) => !ok), [], 'a double press keeps the dialog open; a single backdrop press closes it')

function dialogOf(page, row) {
  return row.dialog === 'filter dialog' ? page.locator('.dialog[data-open]') : page.getByRole('dialog', { name: row.dialog, exact: true })
}

async function opened(page, row) {
  await page.goto(base + row.path)
  await row.opener(page).click()
  const dialog = dialogOf(page, row)
  await dialog.waitFor()
  await row.ready(dialog)
  // Measure buttons only after the enter transition, or a press lands where the button was.
  await dialog.evaluate(node => Promise.all(node.getAnimations().map(animation => animation.finished)))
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
  await page.waitForLoadState('networkidle')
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
  if (!await dialog.isVisible()) return 'dialog closed'
  return await dialog.getByRole('heading', { name: row.advanced, exact: true }).isVisible() ? 'ok' : 'dialog did not advance'
}

async function backdropPress(page, row, touch) {
  const dialog = await opened(page, row)
  // A press inside first, then one on the backdrop after the double-press window: a separate press still closes.
  const title = await dialog.locator('.dialog-title').boundingBox()
  await press(page, touch, title.x + 2, title.y + 2, 1)
  await page.waitForTimeout(doublePress + 200)
  await press(page, touch, 8, 8, 1)
  await dialog.waitFor({ state: 'hidden', timeout: 2000 }).catch(() => {})
  return await dialog.isVisible() ? 'dialog stayed open' : 'ok'
}
