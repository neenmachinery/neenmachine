import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.ok(base, 'usage: node check/board-dialog.mjs http://127.0.0.1:<port>')
const id = 'a'.repeat(32)
const board = {
  id, title: 'modal regression board', version: 1, change_cursor: 1,
  turn: { state: 'human', turn_id: null, agent: null },
  elements: [], structure: { items: [] }, layout: { items: [], bounds: null },
}
const failures = []
const key = process.platform === 'darwin' ? 'Meta+k' : 'Control+k'
const serveBoard = route => {
  if (new URL(route.request().url()).pathname.endsWith('/document')) return route.fulfill({ json: board })
  return route.fulfill({ contentType: 'text/event-stream', body: ': heartbeat\n\n' })
}
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const canvasPage = await browser.newPage({ reducedMotion: 'reduce', serviceWorkers: 'block' })
    canvasPage.setDefaultTimeout(5000)
    try {
      await canvasPage.route('**/board/api/**', serveBoard)
      await canvasPage.goto(new URL(`/board/${id}`, base).href)
      const canvas = canvasPage.locator('canvas.interactive')
      await canvas.click({ position: { x: 100, y: 100 } })
      const opener = await canvas.elementHandle()
      assert.ok(opener, `${engine} ${key} canvas: interactive canvas must exist`)
      const paletteButton = canvasPage.locator('button[aria-label="go to a page or search"]')
      assert.equal(await paletteButton.getAttribute('aria-expanded'), 'false', `${engine} ${key} canvas: palette must start closed`)
      await canvasPage.keyboard.press(key)
      const palette = canvasPage.getByRole('dialog').filter({ hasText: 'go to a page or search' })
      await palette.waitFor()
      assert.equal(await paletteButton.getAttribute('aria-expanded'), 'true', `${engine} ${key} canvas: platform shortcut must open the palette`)
      assert.equal(await canvasPage.locator('.excalidraw').getByText(/^(Add|Edit) link$/).count(), 0, `${engine} ${key} canvas: Excalidraw hyperlink action must stay closed`)
      await canvasPage.keyboard.press('Escape')
      await palette.waitFor({ state: 'detached' })
      assert.equal(await opener.evaluate(node => node === document.activeElement), true, `${engine} ${key} canvas: first Escape must restore the exact interactive canvas opener`)
      console.log(`pass: ${engine} ${key} canvas palette opens without hyperlink UI and restores the exact canvas`)
    } catch (error) {
      failures.push(error)
      console.error(error)
    } finally {
      await canvasPage.close()
    }

    for (const [trigger, title] of [['details', 'board details'], ['hand to agent', 'hand to agent']]) {
      const label = `${engine} ${key} ${title}`
      const page = await browser.newPage({ reducedMotion: 'reduce', serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      try {
        await page.route('**/board/api/**', serveBoard)
        await page.goto(new URL(`/board/${id}`, base).href)
        const opener = page.getByRole('button', { name: trigger, exact: true })
        const dialogs = page.getByRole('dialog', { includeHidden: true })
        // Look in the DOM as well as the accessible tree: the old palette was mounted but hidden.
        const palette = dialogs.filter({ hasText: 'go to a page or search' })
        const modal = page.getByRole('dialog').filter({ has: page.getByRole('heading', { name: title, exact: true }) })
        await opener.focus()
        await page.keyboard.press('Enter')
        await modal.waitFor()
        const focused = await modal.locator(':focus').elementHandle()
        const ariaHidden = await modal.getAttribute('aria-hidden')
        const paletteButton = page.locator('button[aria-label="go to a page or search"]')
        assert.equal(await paletteButton.getAttribute('aria-expanded'), 'false', `${label}: palette must start closed`)
        await page.keyboard.press(key)
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
        assert.equal(await palette.count(), 0, `${label}: ${key} must not mount a palette behind the board dialog`)
        assert.equal(await paletteButton.getAttribute('aria-expanded'), 'false', `${label}: ${key} must not open or close the palette`)
        assert.equal(await modal.getAttribute('aria-hidden'), ariaHidden, `${label}: ${key} must not change aria-hidden`)
        assert.equal(await focused.evaluate(node => node === document.activeElement && !node.closest('[aria-hidden="true"]')), true, `${label}: focus must stay accessible inside the board dialog`)
        assert.equal(await modal.isVisible(), true, `${label}: ${key} must leave the board dialog visible`)
        await page.keyboard.press('Escape')
        await modal.waitFor({ state: 'hidden' })
        await opener.and(page.locator(':focus')).waitFor()
        assert.equal(await dialogs.count(), 0, `${label}: first Escape must close the visible board dialog`)
        assert.equal(await opener.evaluate(node => node.closest('[aria-hidden="true"]')), null, `${label}: restored focus must not be aria-hidden`)
        console.log(`pass: ${label}`)
      } catch (error) {
        failures.push(error)
        console.error(error)
      } finally {
        await page.close()
      }
    }
  } finally {
    await browser.close()
  }
}
assert.equal(failures.length, 0, 'board modal regression')
