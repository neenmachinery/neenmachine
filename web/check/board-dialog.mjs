import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.ok(base, 'usage: node check/board-dialog.mjs http://127.0.0.1:<port>')
const id = 'a'.repeat(32)
const board = {
  id, title: 'modal regression board', version: 4, change_cursor: 4,
  turn: { state: 'human', turn_id: null, agent: null },
  elements: [], structure: { items: [] }, layout: { anchor: null, items: [], bounds: null },
}
const occurredAt = '2026-12-03T12:00:00Z'
const history = {
  items: [
    { id: 4, version: 4, kind: 'human_saved', turn_id: null, actor_kind: 'human', actor_name: 'human', summary: 'newer human work', occurred_at: '2026-12-03T12:01:00Z' },
    { id: 3, version: 3, kind: 'agent_finished', turn_id: 'turn-1', actor_kind: 'agent', actor_name: 'zeta-board', summary: 'removed a stale item', occurred_at: occurredAt },
  ],
  turns: [{ turn_id: 'turn-1', state: 'finished', agent: 'zeta-board', base_version: 1, last_version: 3, finished_version: 3, summary: 'removed a stale item', created_at: occurredAt, claimed_at: occurredAt, finished_at: occurredAt, undone_at: null, can_take_back: false, can_undo: false, apply_count: 2, changes: null, undo_unavailable_reason: 'newer work exists; this turn can no longer be undone.' }],
  next_before: null,
}
const failures = []
const evidenceDir = process.env.BOARD_EVIDENCE_DIR
if (evidenceDir) await mkdir(evidenceDir, { recursive: true })
const key = process.platform === 'darwin' ? 'Meta+k' : 'Control+k'
const serveBoard = route => {
  const path = new URL(route.request().url()).pathname
  if (path.endsWith('/document')) return route.fulfill({ json: board })
  if (path.endsWith('/history')) return route.fulfill({ json: history })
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

    for (const [trigger, title] of [['history', 'board review and history'], ['hand to agent', 'hand to agent']]) {
      const label = `${engine} ${key} ${title}`
      const page = await browser.newPage({ reducedMotion: 'reduce', serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      try {
        await page.route('**/board/api/**', serveBoard)
        await page.goto(new URL(`/board/${id}`, base).href)
        if (trigger === 'history') {
          await page.getByText('newer work exists; this turn can no longer be undone.', { exact: true }).waitFor()
          assert.equal(await page.getByText(/changed 0 items/).count(), 0, `${label}: unavailable semantic diff must not be presented as a zero-item change`)
          assert.equal(await page.getByRole('button', { name: 'review change', exact: true }).count(), 0, `${label}: unavailable semantic diff must not offer a review action`)
        }
        const opener = page.getByRole('button', { name: trigger, exact: true })
        const dialogs = page.getByRole('dialog', { includeHidden: true })
        // Look in the DOM as well as the accessible tree: the old palette was mounted but hidden.
        const palette = dialogs.filter({ hasText: 'go to a page or search' })
        const modal = page.getByRole('dialog').filter({ has: page.getByRole('heading', { name: title, exact: true }) })
        await opener.focus()
        await page.keyboard.press('Enter')
        await modal.waitFor()
        if (trigger === 'history') {
          const groups = await modal.locator('.board-event-groups > section h4').allTextContents()
          const time = modal.locator('time').first()
          const absolute = await page.evaluate(value => new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(value)), '2026-12-03T12:01:00Z')
          const visibleTime = await time.innerText()
          const historyFailures = []
          if (groups.join('|') !== 'Board activity|zeta-board turn') historyFailures.push(`group order was ${groups.join(', ')}`)
          if (!visibleTime.endsWith(` · ${absolute}`) || visibleTime.length <= absolute.length + 3) historyFailures.push(`visible time was ${visibleTime}`)
          assert.deepEqual(historyFailures, [], `${label}: history must preserve newest-first order and visibly include relative plus absolute time`)
        }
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

    for (const [size, viewport] of Object.entries({ phone: { width: 390, height: 844 }, desktop: { width: 1440, height: 900 } })) {
      const phone = size === 'phone'
      const options = { viewport, hasTouch: phone, isMobile: phone, reducedMotion: 'reduce', serviceWorkers: 'block' }
      for (const [row, search] of [['old link: History closed, canvas works', '?panel=history'], ['first Escape restores the History opener', '']]) {
        const label = `${engine} ${size} ${row}`
        const page = await browser.newPage(options)
        page.setDefaultTimeout(5000)
        try {
          await page.route('**/board/api/**', serveBoard)
          const url = new URL(`/board/${id}${search}`, base).href
          const sheet = page.locator('.board-history-sheet[role="dialog"]')
          await page.goto(url, { waitUntil: 'commit' })
          if (search) {
            const canvas = page.locator('canvas.interactive')
            await canvas.waitFor()
            assert.equal(await sheet.count(), 0, `${label}: loading the old link must not mount History`)
            const position = { x: 100, y: 100 }
            await (phone ? canvas.tap({ position }) : canvas.click({ position }))
            await page.keyboard.press('r')
            assert.equal(await page.getByTestId('toolbar-rectangle').isChecked(), true, `${label}: the canvas must accept a drawing shortcut`)
          } else {
            // Make this the first interaction after navigation, while the editor is still starting up.
            const opener = page.getByRole('button', { name: 'history', exact: true })
            await (phone ? opener.tap() : opener.click())
            assert.ok(await sheet.isVisible(), `${label}: the opener must show History`)
            assert.equal(page.url(), url, `${label}: opening History must not rewrite the URL`)
            await page.keyboard.press('Escape')
            await sheet.waitFor({ state: 'detached' })
            await opener.and(page.locator(':focus')).waitFor()
            assert.equal(await opener.evaluate(node => node.closest('[aria-hidden="true"], [inert]')), null, `${label}: focus must be accessible`)
          }
          assert.equal(page.url(), url, `${label}: History must not rewrite the URL`)
          console.log(`pass: ${label}`)
        } catch (error) {
          failures.push(error)
          console.error(`fail: ${label}`, error)
        } finally {
          await page.close()
        }
      }
      for (const colorScheme of ['light', 'dark']) {
        const label = `${engine} ${size} ${colorScheme} history`
        const page = await browser.newPage({ viewport, colorScheme, reducedMotion: 'reduce', serviceWorkers: 'block' })
        page.setDefaultTimeout(5000)
        try {
          await page.route('**/board/api/**', serveBoard)
          await page.goto(new URL(`/board/${id}`, base).href)
          await page.getByRole('button', { name: 'history', exact: true }).click()
          const modal = page.getByRole('dialog').filter({ has: page.getByRole('heading', { name: 'board review and history', exact: true }) })
          await modal.waitFor()
          const box = await modal.boundingBox()
          assert.ok(box, `${label}: dialog must have visible geometry`)
          if (size === 'phone') {
            assert.equal(box.width, viewport.width, `${label}: phone sheet must span the viewport width`)
            assert.equal(box.height, viewport.height, `${label}: phone sheet must span the viewport height`)
          } else {
            assert.equal(box.width, 320, `${label}: desktop dialog must preserve its compact width`)
          }
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), true, `${label}: page must not overflow horizontally`)
          await page.getByRole('tab', { name: 'Change' }).click()
          await modal.getByText('newer work exists; this turn can no longer be undone.').waitFor()
          if (evidenceDir) await page.screenshot({ path: `${evidenceDir}/${engine}-${size}-${colorScheme}.png`, fullPage: true })
          console.log(`pass: ${label}`)
        } catch (error) {
          failures.push(error)
          console.error(error)
        } finally {
          await page.close()
        }
      }
    }
  } finally {
    await browser.close()
  }
}
assert.equal(failures.length, 0, 'board modal regression')
