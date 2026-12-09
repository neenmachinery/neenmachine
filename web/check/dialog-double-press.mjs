// After `bun run build`, run `node check/dialog-double-press.mjs`. Starts and stops its own Vite preview.
// A double press (double click, or double tap on touch) on a dialog's advancing button never dismisses the dialog, even
// when the first press makes it shorter and the second lands on the backdrop. A single backdrop press still closes it.
// Multi-step dialogs, whose advancing button keeps the dialog open: /pages publish (`continue`, step 1 to the shorter step 2).
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const fixtures = { '/artifacts/api/pages': [], '/artifacts/api/limits': { max_bytes: 2_000_000 } }
const publish = {
  dialog: 'publish page', path: '/pages',
  open: page => page.getByRole('button', { name: 'publish page', exact: true }).click(),
  ready: dialog => dialog.locator('input[type=file]').setInputFiles({ name: 'fixture.html', mimeType: 'text/html', buffer: Buffer.from('<p>fixture</p>') }),
  advance: 'continue', advanced: 'name the page',
}
const rows = [['double press on advance', doublePress], ['single backdrop press', backdropPress]]

const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 } })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
const results = []
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) {
        const touch = width < 700
        for (const [rule, run] of rows) {
          const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch, isMobile: touch && engine === chromium, serviceWorkers: 'block' })
          context.setDefaultTimeout(5000)
          await context.route('**/api/**', route => route.request().method() === 'GET'
            ? route.fulfill({ json: fixtures[new URL(route.request().url()).pathname] ?? { services: [] } }) : route.abort())
          const page = await context.newPage()
          const actual = await run(page, publish, touch).catch(error => `error: ${error.message.split('\n')[0]}`)
          results.push({ case: `${engine.name()} ${width}${touch ? ' touch' : ''}`, dialog: publish.dialog, rule, actual, ok: actual === 'ok' })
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

async function opened(page, row) {
  await page.goto(base + row.path)
  await row.open(page)
  const dialog = page.getByRole('dialog', { name: row.dialog, exact: true })
  await dialog.waitFor()
  await row.ready(dialog)
  return dialog
}

async function press(page, touch, x, y, count) {
  for (let index = 0; index < count; index++) {
    if (touch) await page.touchscreen.tap(x, y)
    else await page.mouse.click(x, y, { clickCount: index + 1 })
  }
}

async function doublePress(page, row, touch) {
  const dialog = await opened(page, row)
  const box = await dialog.getByRole('button', { name: row.advance, exact: true }).boundingBox()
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
  await page.waitForTimeout(700)
  await press(page, touch, 8, 8, 1)
  await dialog.waitFor({ state: 'hidden', timeout: 2000 }).catch(() => {})
  return await dialog.isVisible() ? 'dialog stayed open' : 'ok'
}
