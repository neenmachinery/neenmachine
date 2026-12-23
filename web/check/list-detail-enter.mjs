// node web/check/list-detail-enter.mjs  # ListDetail Enter focus-ownership contract (NM-132)
import assert from 'node:assert/strict'
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { staticType } from './served-assets.mjs'

const web = fileURLToPath(new URL('../', import.meta.url))
const harness = '/check/slice-8-harness.html'

const { build } = await import('vite')
const outDir = await mkdtemp(join(web, 'node_modules', '.list-detail-enter-'))
let server
try {
  await build({
    root: web,
    logLevel: 'error',
    build: {
      outDir,
      rolldownOptions: { input: [join(web, 'index.html'), join(web, harness)] },
    },
  })
  const paths = new Map()
  for (const file of await readdir(outDir, { recursive: true, withFileTypes: true })) {
    if (file.isFile()) {
      const path = join(file.parentPath, file.name)
      paths.set(path.slice(outDir.length), await readFile(path))
    }
  }
  server = createServer((req, res) => {
    const path = req.url.split('?')[0]
    if (req.method !== 'GET') return res.writeHead(403).end()
    const file = paths.has(path) || path.startsWith('/assets/') ? path : '/index.html'
    if (!paths.has(file)) return res.writeHead(404).end()
    res.writeHead(200, { 'Content-Type': staticType(file) })
    res.end(paths.get(file))
  })
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve))
  const origin = `http://127.0.0.1:${server.address().port}`

  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) {
        const hasTouch = width < 700
        const label = `${engine.name()} ${width}`
        const context = await browser.newContext({ viewport: { width, height: 800 }, reducedMotion: 'reduce', hasTouch, serviceWorkers: 'block' })
        try {
          const page = await context.newPage()
          const errors = []
          page.on('pageerror', (error) => errors.push(error.message))
          page.on('console', (msg) => { if (msg.type() === 'error') errors.push(msg.text()) })
          page.setDefaultTimeout(4000)

          await page.goto(`${origin}${harness}?single`)
          const row = (id) => page.getByRole('link', { name: `row ${id}`, exact: true })
          const detail = (id) => page.getByRole('heading', { name: `detail ${id}`, exact: true })

          await row(3).click()
          await detail(3).waitFor()
          if (hasTouch) await page.waitForFunction(() => document.activeElement?.matches('.detail-panel'))
          else await page.locator('.resize-handle').waitFor()

          // Arrow/j/k behavior remains unchanged.
          await page.keyboard.press('j')
          await detail(4).waitFor()
          await page.keyboard.press('ArrowUp')
          await detail(3).waitFor()

          // Body-focused Enter must NOT open the selected row.
          await page.evaluate(() => {
            if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
            document.body.focus()
          })
          assert.equal(await page.evaluate(() => document.activeElement === document.body), true, `${label}: body focused`)
          await page.keyboard.press('Enter')
          await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 50)))
          assert.equal(new URL(page.url()).hash, '', `${label}: body-focused Enter must not open the selected row`)
          assert.equal(new URL(page.url()).searchParams.get('id'), '3')

          // Panel-focused Enter must NOT open the selected row.
          await page.locator('.detail-panel').focus()
          assert.equal(await page.evaluate(() => document.activeElement?.matches('.detail-panel')), true, `${label}: panel focused`)
          await page.keyboard.press('Enter')
          await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 50)))
          assert.equal(new URL(page.url()).hash, '', `${label}: panel-focused Enter must not open the selected row`)
          assert.equal(new URL(page.url()).searchParams.get('id'), '3')

          const settle = () => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))))

          // A bubbling Enter can have a text node, not an Element, as its target.
          const beforeTextEnter = page.url()
          await row(3).locator('.row-title').evaluate((title) => {
            const text = title.firstChild
            if (!(text instanceof Text)) throw new Error('expected a row title text node')
            text.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
          })
          await settle()
          assert.deepEqual(errors, [], `${label}: text-node Enter must not cause a browser error`)
          assert.equal(page.url(), beforeTextEnter, `${label}: text-node Enter must not navigate`)

          // Another-row-focused Enter selects/opens that row instead of navigating to the previous row's href.
          await row(5).focus()
          await page.keyboard.press('Enter')
          await detail(5).waitFor()
          assert.equal(new URL(page.url()).hash, '', `${label}: Enter on another row must select it, not open the previously selected row`)
          assert.equal(new URL(page.url()).searchParams.get('id'), '5')

          // Return to row 3 via another-row Enter.
          await row(3).focus()
          await page.keyboard.press('Enter')
          await detail(3).waitFor()
          assert.equal(new URL(page.url()).searchParams.get('id'), '3')

          // List-container-focused Enter opens the selected row.
          await page.locator('.list-column').focus()
          await page.keyboard.press('Enter')
          await page.waitForFunction(() => location.hash === '#opened-3')
          await settle()
          await page.goBack()
          await page.waitForFunction(() => location.hash === '' && new URLSearchParams(location.search).get('id') === '3')
          await detail(3).waitFor()
          await settle()

          // Selected-row-focused Enter opens the selected row.
          await row(3).focus()
          await page.keyboard.press('Enter')
          await page.waitForFunction(() => location.hash === '#opened-3')
          await settle()
          await page.goBack()
          await page.waitForFunction(() => location.hash === '' && new URLSearchParams(location.search).get('id') === '3')
          await detail(3).waitFor()

          assert.deepEqual(errors, [], `${label}: browser errors`)
          console.log(`PASS ${label}`)
        } finally {
          await context.close()
        }
      }
    } finally {
      await browser.close()
    }
  }
  console.log('PASS 4/4 ListDetail Enter focus-ownership contract')
} finally {
  if (server?.listening) await new Promise((resolve) => server.close(resolve))
  await rm(outDir, { recursive: true, force: true })
}
