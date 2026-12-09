// Focused regression for the publish dialog's artifact file search, against worktree Vite and routed responses.
// Results belong to their query: Enter before the typed query's results arrive picks nothing (no stale pick), and the
// field is select-like (a blur or Escape names the chosen file again; the chosen file stays checked among the options).
// Any typed text searches, same-name files page with show more, and a failed search shows its failure.
// The field never holds a choice its text does not name: an edit drops the choice, Enter with nothing to pick does
// nothing, and closing the list (caret, outside) names the chosen file again; with the list closed on a choice, Enter
// continues. Discard and resume show the draft's file. Usage: node check/pages-file-search.mjs http://127.0.0.1:<vite port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const [base] = process.argv.slice(2)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const file = (id, name) => ({
  id, name, kind: 'html', mime: 'text/html', size: 10, sha256: 'x', created_at: '2026-12-01T00:00:00Z', folder_id: null,
  folder_path: [], raw_url: `/raw/${id}`, download_url: `/raw/${id}`, preview_url: `/preview/${id}`,
})
const newest = [file('a1', 'emoji-launch.html'), file('a2', 'notes.html')]
// 120 files named index.html in their own folders, as agents save bundles.
const index = Array.from({ length: 120 }, (_, at) => ({ ...file(`i${at}`, 'index.html'), folder_path: [{ id: `f${at}`, name: `web-${at}` }] }))
const listing = (items, total = items.length) => ({ items, total, folders: [], path: [] })
const slow = () => new Promise(resolve => setTimeout(resolve, 1200))

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 850 }, colorScheme: 'light', serviceWorkers: 'block' })
    page.setDefaultTimeout(5000)
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.route('**/api/**', async route => {
      const url = new URL(route.request().url())
      if (url.pathname === '/artifacts/api/files' && url.searchParams.get('publishable')) {
        const q = url.searchParams.get('q')
        if (!q) return route.fulfill({ json: listing(newest) })
        // A slow search, as on the tailnet: the typed query's results arrive 1.2 s later.
        await slow()
        if (q === 'down') return route.fulfill({ status: 500, json: { detail: 'down' } }).catch(() => {})
        const offset = Number(url.searchParams.get('offset')), limit = Number(url.searchParams.get('limit'))
        if (q === 'index.html') return route.fulfill({ json: listing(index.slice(offset, offset + limit), index.length) }).catch(() => {})
        return route.fulfill({ json: listing(q === 'harness-5' ? [file('h5', 'harness-5.html')] : []) }).catch(() => {})
      }
      const one = newest.find(item => url.pathname === `/artifacts/api/files/${item.id}`)
      if (one) return route.fulfill({ json: one })
      return route.fulfill({ json: url.pathname === '/artifacts/api/pages' ? [] : { services: [] } })
    })
    const dialog = page.getByRole('dialog', { name: 'publish page', exact: true })
    const input = dialog.getByRole('combobox', { name: 'artifact file', exact: true })
    // An open list hides the rest of the dialog from the accessibility tree, so the other controls are found by markup.
    const status = dialog.locator('.publication-picker [role=status]')
    await page.goto(base + '/pages')
    await page.getByText(/no published pages yet/).waitFor()
    await page.getByRole('button', { name: 'publish page', exact: true }).click()
    await dialog.getByRole('radio', { name: 'artifact' }).click()
    await dialog.getByText('2 files.').waitFor()

    // N1: Enter while the typed query's results are still on the way picks nothing.
    await input.click()
    await input.fill('harness-5')
    await input.press('Enter')
    assert.equal(await input.inputValue(), 'harness-5', 'Enter before the results arrive must not pick a stale result')
    assert.equal(await dialog.locator('button[type=submit]').isEnabled(), false, 'no source is chosen yet')
    assert.equal(await status.textContent(), 'searching…')
    await dialog.getByText('1 file match.').waitFor()
    assert.equal(await page.locator('[role=option][data-highlighted]').textContent(), 'harness-5.html\u2066artifacts\u2069')
    await input.press('Enter')
    assert.equal(await input.inputValue(), 'harness-5.html')

    // N2: an edit left without a pick names the chosen file again; reopening lists the newest files with it checked.
    await input.fill('zz')
    await input.press('ArrowDown')
    assert.equal(await page.locator('[role=option][data-highlighted]').count(), 0, 'arrow keys highlight nothing while searching')
    await dialog.locator('h3').click()
    await page.waitForFunction(() => document.querySelector('[role=combobox]')?.value === 'harness-5.html')
    await input.click()
    await dialog.getByText('2 files.').waitFor()
    const labels = page.locator('[role=option] .choice-copy > span:first-child')
    assert.deepEqual(await labels.allTextContents(), ['emoji-launch.html', 'notes.html', 'harness-5.html'])
    assert.equal(await page.locator('[role=option][data-selected] .choice-copy > span:first-child').textContent(), 'harness-5.html')
    await input.press('Escape')
    await dialog.getByRole('button', { name: 'clear artifact file' }).click()
    assert.equal(await input.inputValue(), '')
    assert.equal(await dialog.locator('button[type=submit]').isEnabled(), false, 'clear removes the selection')

    // M-C: more same-name files than one page load with show more; each row names its folder.
    await input.fill('index.html')
    await dialog.getByText('first 50 of 120.', { exact: true }).waitFor()
    const options = page.locator('[role=option]')
    assert.equal(await options.count(), 51)
    assert.equal(await options.nth(7).locator('.choice-hint').textContent(), '\u2066artifacts › web-7\u2069')
    // Show more keeps the list's place: the first new row takes its row, and the keyboard goes on from it.
    await input.press('ArrowUp')
    assert.match(await page.locator('[role=option][data-highlighted]').textContent(), /^show more/)
    const scrolled = await page.locator('.publication-files .choice-list').evaluate(list => list.scrollTop)
    await input.press('Enter')
    await dialog.getByText('first 100 of 120.', { exact: true }).waitFor()
    assert.equal(await page.locator('[role=option][data-highlighted] .choice-hint').textContent(), '\u2066artifacts › web-50\u2069')
    assert.ok(await page.locator('.publication-files .choice-list').evaluate(list => list.scrollTop) >= scrolled, 'show more keeps the list where it was')
    await page.getByRole('option', { name: /^show more/ }).click()
    await dialog.getByText('120 files match.').waitFor()
    await page.getByRole('option', { name: /web-119/ }).click()
    assert.equal(await input.inputValue(), 'index.html')
    // M-A: typing the chosen file's exact name searches (its results are cached: they show at once) and Enter picks a match.
    await input.click()
    await input.press('ControlOrMeta+a')
    await input.press('Backspace')
    await input.pressSequentially('index.html')
    assert.equal(await status.textContent(), '120 files match.', 'a cached query shows its results at once')
    await input.press('Enter')
    assert.equal(await input.inputValue(), 'index.html')
    await page.locator('.choice-popup').waitFor({ state: 'detached' }) // Enter picks and closes the list
    // M-B: Escape with the list open closes it and names the choice; with the list closed it closes the dialog, keeping the draft.
    await input.click()
    await input.pressSequentially('x')
    await input.press('Escape')
    assert.equal(await input.inputValue(), 'index.html')
    await input.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    await page.getByRole('button', { name: 'resume draft', exact: true }).click()
    assert.equal(await input.inputValue(), 'index.html')
    assert.equal(await dialog.locator('button[type=submit]').isEnabled(), true, 'the kept draft keeps its file')
    // N-2: an edit drops the choice at once; Enter with nothing to pick does nothing; a dismissed list names the file again.
    // Focus without a click keeps the list closed, so the emptied field's Escape goes to the field, not to an open list.
    await input.focus()
    await input.press('ControlOrMeta+a')
    await input.press('Backspace')
    assert.equal(await dialog.locator('button[type=submit]').isEnabled(), false, 'an emptied field holds no choice')
    await page.locator('.choice-popup').waitFor({ state: 'detached' }) // the emptied field closes its list
    await input.press('Enter')
    assert.equal(await dialog.locator('input[name=title]').count(), 0, 'Enter does not continue with a choice the field does not show')
    // m-2: the footer follows the kept draft, not the edit.
    assert.deepEqual(await dialog.locator('.actions button').allTextContents(), ['close and keep draft', 'discard draft', 'continue'], 'the edit keeps the draft footer')
    // review minor 1: Escape in the emptied field names the file again and stays in the dialog.
    await input.press('Escape')
    await page.waitForTimeout(500) // the dialog's close would have finished
    assert.equal(await dialog.count(), 1, 'an Escape the field uses does not close the dialog')
    assert.equal(await input.inputValue(), 'index.html')
    await input.press('ControlOrMeta+a')
    await input.press('Backspace')
    await input.pressSequentially('zzqq')
    await dialog.getByText('no HTML or ZIP files match “zzqq”.').waitFor()
    await input.press('Enter')
    assert.equal(await dialog.locator('input[name=title]').count(), 0)
    await dialog.locator('.choice-input-trigger').click()
    assert.equal(await input.inputValue(), 'index.html', 'closing the list with its caret names the chosen file again')
    assert.equal(await dialog.locator('button[type=submit]').isEnabled(), true)
    // A failed search says so once, as the list's retry row (Enter retries); never endless searching.
    await input.press('ControlOrMeta+a')
    await input.pressSequentially('down')
    await page.getByRole('option', { name: /^retry files/ }).waitFor()
    assert.equal(await dialog.locator('.publication-picker [role=alert]').count(), 0, 'the open list does not cover a second copy')
    await input.press('Enter')
    assert.equal(await status.textContent(), 'searching…')
    await page.getByRole('option', { name: /^retry files/ }).waitFor()
    assert.equal(await input.inputValue(), 'down')
    // m-3: a reload during an edit keeps the pick. R-1: with the list closed on the pick, Enter continues.
    await input.press('Escape')
    assert.equal(await input.inputValue(), 'index.html')
    await input.pressSequentially('x')
    await page.reload()
    await page.getByRole('button', { name: 'resume draft', exact: true }).click()
    assert.equal(await input.inputValue(), 'index.html', 'a reload during an edit keeps the pick')
    await input.press('Enter')
    await dialog.locator('input[name=title]').waitFor()

    // r6: the draft owns what the field shows. From an artifact page (source A), discard after picking B shows A and
    // continues with A; discard during an edit is not undone by the next blur; a resumed draft shows its file.
    await page.goto(base + '/artifacts/a1')
    const openPublish = async () => {
      await page.getByRole('button', { name: 'file actions' }).click()
      await page.getByRole('menuitem', { name: 'publish page' }).click()
    }
    const discard = dialog.locator('.actions button', { hasText: 'discard draft' }) // by markup: an open list hides it
    const from = dialog.locator('.publication-file strong')
    await openPublish()
    assert.equal(await input.inputValue(), 'emoji-launch.html')
    await input.click()
    await page.getByRole('option', { name: /^notes\.html/ }).click()
    assert.equal(await input.inputValue(), 'notes.html')
    await discard.click()
    assert.equal(await input.inputValue(), 'emoji-launch.html', 'discard shows the draft source again')
    assert.equal(await discard.count(), 0)
    await dialog.getByRole('button', { name: 'continue', exact: true }).click()
    assert.equal(await from.textContent(), 'emoji-launch.html', 'continue goes on with the source the field shows')
    await dialog.getByRole('button', { name: 'back', exact: true }).click()
    await input.click()
    await page.getByRole('option', { name: /^notes\.html/ }).click()
    await input.pressSequentially('x')
    await discard.click()
    assert.equal(await input.inputValue(), 'emoji-launch.html', 'discard during an edit shows the draft source')
    await input.focus()
    await dialog.locator('h3').click()
    assert.equal(await input.inputValue(), 'emoji-launch.html', 'a blur after discard does not bring the discarded pick back')
    assert.equal(await discard.count(), 0, 'a blur after discard does not save a draft again')
    await dialog.getByRole('button', { name: 'continue', exact: true }).click()
    assert.equal(await from.textContent(), 'emoji-launch.html')
    await dialog.getByRole('button', { name: 'back', exact: true }).click()
    await input.click()
    await page.getByRole('option', { name: /^notes\.html/ }).click()
    await page.reload()
    await openPublish()
    assert.equal(await input.inputValue(), 'notes.html', 'a resumed draft shows its file')
    await dialog.getByRole('button', { name: 'continue', exact: true }).click()
    assert.equal(await from.textContent(), 'notes.html')
    assert.deepEqual(errors, [])
    console.log(`${engine}: no stale pick, blur and Escape name the selection, exact name searches, show more keeps its place, an edit drops the choice, failure as a retry row, Enter continues, a reload keeps the pick, discard and resume show the draft's file`)
    await page.close()
  } finally { await browser.close() }
}
