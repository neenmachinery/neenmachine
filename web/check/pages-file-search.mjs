// Focused regression for the publish dialog's artifact file search, against worktree Vite and routed responses.
// Results belong to their query: Enter before the typed query's results arrive picks nothing (no stale pick), and the
// field is select-like (a blur or Escape names the chosen file again; the chosen file stays checked among the options).
// Any typed text searches, same-name files page with show more, and a failed search shows its failure.
// The field never holds a choice its text does not name: an edit drops the choice, Enter with nothing to pick does
// nothing, and closing the list (caret, outside) names the chosen file again; with the list closed on a choice, Enter
// continues. Discard and resume show the draft's file, and discard leaves focus in the source field. A single or double
// click or tap on a disabled continue does nothing; a quick double tap on continue does not also publish (the publish
// button takes its place); Enter and Space on continue and publish page act. Apply saved draft on a replace dialog
// leaves replace page enabled. Usage: node check/pages-file-search.mjs http://127.0.0.1:<vite port>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

// Mirrors doublePress in src/onePress.ts, which node cannot import.
const doublePress = 500
const settle = 1000

const [base] = process.argv.slice(2)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const file = (id, name) => ({
  id, name, kind: 'html', mime: 'text/html', size: 10, sha256: 'x', created_at: '2026-12-01T00:00:00Z', folder_id: null,
  folder_path: [], raw_url: `/raw/${id}`, download_url: `/raw/${id}`, preview_url: `/preview/${id}`,
})
const newest = [file('a1', 'emoji-launch.html'), file('a2', 'notes.html')]
// 120 files named index.html in their own folders, as agents save bundles.
const index = Array.from({ length: 120 }, (_, at) => ({ ...file(`i${at}`, 'index.html'), folder_path: [{ id: `f${at}`, name: `web-${at}` }] }))
// Look-alikes as on the live host: index.html in deep folders that differ only in their last folder.
const deep = ['scratch', 'mac-mini', 'neenmachine', 'ux-system', 'slice-11', 'matrix-runs', 'chromium-1440-light']
const lookalike = ['matrix-failure-z0t889', 'matrix-failure-k2p441', 'matrix-failure-q9w113', null].map((last, at) =>
  ({ ...file(`l${at}`, 'index.html'), folder_path: (last ? [...deep, last] : ['web-0']).map(name => ({ id: name, name })) }))
const listing = (items, total = items.length) => ({ items, total, folders: [], folder_total: 0, path: [] })
const slow = () => new Promise(resolve => setTimeout(resolve, 1200))

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const errors = []
    const open = async options => {
      const page = await browser.newPage({ viewport: { width: 1440, height: 850 }, colorScheme: 'light', serviceWorkers: 'block', ...options })
      page.setDefaultTimeout(5000)
      page.on('pageerror', error => errors.push(error.message))
      await page.route('**/api/**', route => respond(route))
      return page
    }
    let published = []
    const record = id => ({ id, title: id, url: `http://127.0.0.1:9/${id}/`, updated_at: '2026-12-01T00:00:00Z', size: 10, file_count: 1, version: 1,
      subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null })
    const publishes = []
    const respond = async route => {
      const url = new URL(route.request().url())
      if (route.request().method() === 'POST' && url.pathname === '/artifacts/api/pages/from-artifact') {
        publishes.push(route.request().postDataJSON().artifact_id)
        return route.fulfill({ json: record(`p${publishes.length + 1}`) })
      }
      if (url.pathname === '/artifacts/api/files' && url.searchParams.get('publishable')) {
        const q = url.searchParams.get('q')
        if (!q) return route.fulfill({ json: listing(newest) })
        // A slow search, as on the tailnet: the typed query's results arrive 1.2 s later.
        await slow()
        if (q === 'down') return route.fulfill({ status: 500, json: { detail: 'down' } }).catch(() => {})
        const offset = Number(url.searchParams.get('offset')), limit = Number(url.searchParams.get('limit'))
        if (q === 'index') return route.fulfill({ json: listing(lookalike) }).catch(() => {})
        if (q === 'index.html') return route.fulfill({ json: listing(index.slice(offset, offset + limit), index.length) }).catch(() => {})
        const named = newest.filter(item => item.name === q)
        return route.fulfill({ json: listing(q === 'harness-5' ? [file('h5', 'harness-5.html')] : named) }).catch(() => {})
      }
      const one = newest.find(item => url.pathname === `/artifacts/api/files/${item.id}`)
      if (one) return route.fulfill({ json: one })
      return route.fulfill({ json: url.pathname === '/artifacts/api/pages' ? published : { services: [] } })
    }
    let page = await open()
    let dialog = page.getByRole('dialog', { name: 'publish page', exact: true })
    let input = dialog.getByRole('combobox', { name: 'artifact file', exact: true })
    // An open list hides the rest of the dialog from the accessibility tree, so the other controls are found by markup.
    const status = dialog.locator('.publication-picker [role=status]')
    // M1: same-name files are told apart: each hint shows the end of its folder path (cut at its start), and its title
    // has the whole path. The visible text is the hint's characters inside its row and the list.
    const lookalikesDiffer = async width => {
      await input.fill('index')
      await dialog.getByText('4 files match.').waitFor()
      const hints = await page.locator('.publication-files [role=option] .choice-hint').evaluateAll(hints => hints.map(hint => {
        const boxes = [hint, hint.closest('[role=option]'), hint.closest('.choice-list')].map(box => box.getBoundingClientRect())
        const left = Math.max(...boxes.map(box => box.left)), right = Math.min(...boxes.map(box => box.right))
        const walker = document.createTreeWalker(hint, NodeFilter.SHOW_TEXT)
        let text = ''
        for (let node; (node = walker.nextNode());) for (let at = 0; at < node.length; at++) {
          const range = document.createRange()
          range.setStart(node, at)
          range.setEnd(node, at + 1)
          const box = range.getBoundingClientRect()
          if (box.width && box.left + box.width / 2 > left && box.left + box.width / 2 < right) text += node.data[at]
        }
        return text
      }))
      assert.equal(new Set(hints).size, 4, `${width}: same-name files show different visible folder hints: ${JSON.stringify(hints)}`)
      assert.ok(hints.slice(0, 3).every(hint => hint.includes('matrix-failure-')), `${width}: a deep hint shows its last folder`)
      assert.equal(await page.locator('.publication-files [role=option] .choice-hint [title]').first().getAttribute('title'),
        `artifacts › ${deep.join(' › ')} › matrix-failure-z0t889`, `${width}: the hint's title is the whole path`)
      await input.press('Escape')
    }
    await page.goto(base + '/pages')
    await page.getByText(/no published pages yet/).waitFor()
    await page.getByRole('button', { name: 'publish page', exact: true }).click()
    await dialog.getByRole('radio', { name: 'artifact' }).click()
    await dialog.getByText('2 files.').waitFor()
    await input.click()
    await lookalikesDiffer(1440)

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
    assert.ok(await input.evaluate(field => field === document.activeElement), 'discard leaves focus in the source field')
    assert.equal(await discard.count(), 0)
    await dialog.getByRole('button', { name: 'continue', exact: true }).click()
    assert.equal(await from.textContent(), 'emoji-launch.html', 'continue goes on with the source the field shows')
    await dialog.getByRole('button', { name: 'back', exact: true }).click()
    await input.click()
    await page.getByRole('option', { name: /^notes\.html/ }).click()
    await input.pressSequentially('x')
    await discard.click()
    assert.equal(await input.inputValue(), 'emoji-launch.html', 'discard during an edit shows the draft source')
    assert.ok(await input.evaluate(field => field === document.activeElement), 'discard during an edit leaves focus in the source field')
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

    // M-1: a press on continue acts only if continue was enabled when the press began. During an edit continue is
    // disabled; the press blurs the field, the blur names the pick again and enables continue, and the click lands on it.
    const pressDuringEdit = async (target, label, press, pressTarget = press) => {
      await dialog.getByRole('button', { name: 'back', exact: true }).click()
      assert.equal(await input.inputValue(), 'notes.html')
      await press(input)
      await input.press('ControlOrMeta+a')
      await input.pressSequentially('emoji-launch.html')
      await dialog.getByText('1 file match.').waitFor()
      assert.equal(await target.isEnabled(), false, `${label}: continue is disabled during the edit`)
      await pressTarget(target, { force: true })
      await page.waitForTimeout(400)
      assert.equal(await dialog.locator('input[name=title]').count(), 0, `${label}: a press on a disabled continue does not continue`)
      assert.equal(await input.inputValue(), 'emoji-launch.html', `${label}: a press on a disabled continue keeps the edit`)
      assert.ok(await input.evaluate(field => field === document.activeElement), `${label}: a press on a disabled continue keeps focus in the field`)
      assert.equal(await target.isEnabled(), false, `${label}: continue stays disabled`)
      await input.press('Escape') // the list names the pick again
      await target.click()
      assert.equal(await dialog.locator('.publication-file strong').textContent(), 'notes.html', `${label}: a later press continues with the pick the field names`)
    }
    const twice = (press, gap) => async (target, options) => {
      await press(target, options)
      await page.waitForTimeout(gap)
      await press(target, options)
    }
    const click = (target, options) => target.click(options)
    await pressDuringEdit(dialog.locator('button[type=submit]'), 'click', click)
    await pressDuringEdit(dialog.locator('button[type=submit]'), 'double click', click, (target, options) => target.dblclick(options))
    for (const gap of [250, 600]) await pressDuringEdit(dialog.locator('button[type=submit]'), `two clicks ${gap} ms apart`, click, twice(click, gap))
    // The keyboard acts on continue and publish page (no press to wait for), once past the double-press window of the
    // write button that acted last.
    const submit = dialog.locator('button[type=submit]')
    for (const key of ['Space', 'Enter']) {
      await dialog.getByRole('button', { name: 'back', exact: true }).click()
      await submit.focus()
      await page.waitForTimeout(doublePress + 100)
      await page.keyboard.press(key)
      await dialog.locator('input[name=title]').waitFor()
    }
    await submit.focus()
    await page.waitForTimeout(doublePress + 100)
    await page.keyboard.press('Space')
    await page.waitForURL('**/pages/p2')
    assert.deepEqual(publishes, ['a2'], 'Space on publish page publishes once')
    await page.close()
    page = await open({ viewport: { width: 390, height: 800 }, hasTouch: true })
    dialog = page.getByRole('dialog', { name: 'publish page', exact: true })
    input = dialog.getByRole('combobox', { name: 'artifact file', exact: true })
    await page.goto(base + '/artifacts/a1')
    await openPublish()
    await input.tap()
    await lookalikesDiffer(390)
    assert.equal(await input.inputValue(), 'emoji-launch.html')
    await input.tap()
    await page.getByRole('option', { name: /^notes\.html/ }).tap()
    await dialog.locator('.choice-popup').waitFor({ state: 'detached' }).catch(() => {})
    await dialog.getByRole('button', { name: 'continue', exact: true }).tap()
    const tap = (target, options) => target.tap(options)
    await pressDuringEdit(dialog.locator('button[type=submit]'), 'tap', tap)
    for (const gap of [0, 150, 600]) await pressDuringEdit(dialog.locator('button[type=submit]'), `double tap ${gap} ms apart`, tap, twice(tap, gap))
    // m-5: on a phone publish page takes continue's place; the second tap of a quick double tap does not publish.
    // Playwright adds ~50 ms per tap, so these gaps stay well inside the 500 ms double-press window (src/onePress.ts).
    for (const gap of [0, 100, 200]) {
      await dialog.getByRole('button', { name: 'back', exact: true }).tap()
      await twice(tap, gap)(dialog.locator('button[type=submit]'))
      await page.waitForTimeout(400)
      assert.deepEqual(publishes, ['a2'], `double tap ${gap} ms apart on continue does not publish`)
      assert.equal(await dialog.locator('.publication-file strong').textContent(), 'notes.html', `double tap ${gap} ms apart on continue reaches the title step`)
    }
    // At the advancing button's spot, the second press must wait for the title step to settle.
    await dialog.getByRole('button', { name: 'back', exact: true }).tap()
    await twice(tap, 600)(dialog.locator('button[type=submit]'))
    assert.deepEqual(publishes, ['a2'], 'a second tap at 600 ms does not publish')
    await page.waitForTimeout(settle - 600)
    await dialog.locator('button[type=submit]').tap()
    await page.waitForURL('**/pages/p3')
    assert.deepEqual(publishes, ['a2', 'a2'], 'a tap after the title step settles publishes once')
    // A fresh page: navigating /pages/p3 away mid-fetch makes WebKit log the aborted fetch as a pageerror.
    await page.close()
    page = await open({ viewport: { width: 390, height: 800 }, hasTouch: true })
    dialog = page.getByRole('dialog', { name: 'publish page', exact: true })
    input = dialog.getByRole('combobox', { name: 'artifact file', exact: true })
    await page.goto(base + '/artifacts/a1')
    await openPublish()
    await input.tap()
    await page.getByRole('option', { name: /^notes\.html/ }).tap()
    await dialog.locator('.choice-popup').waitFor({ state: 'detached' }).catch(() => {})
    await dialog.getByRole('button', { name: 'continue', exact: true }).tap()
    await dialog.locator('button[type=submit]').focus()
    await page.waitForTimeout(doublePress + 100)
    await page.keyboard.press('Enter')
    await page.waitForURL('**/pages/p4')
    assert.deepEqual(publishes, ['a2', 'a2', 'a2'], 'Enter on publish page publishes once')

    // review minor 1: apply saved draft after a server change during an edit leaves replace page enabled.
    published = [{ ...record('p1'), title: 'lesson' }]
    await page.close()
    page = await open()
    const replacing = page.getByRole('dialog', { name: 'replace page', exact: true })
    const field = replacing.getByRole('combobox', { name: 'artifact file', exact: true })
    await page.goto(base + '/pages/p1')
    await page.getByRole('button', { name: 'page actions' }).click()
    await page.getByRole('menuitem', { name: 'replace…' }).click()
    await replacing.getByRole('radio', { name: 'artifact' }).click()
    await field.click()
    await page.getByRole('option', { name: /^notes\.html/ }).click()
    await field.click()
    await field.pressSequentially('x')
    const replaceButton = replacing.locator('button[type=submit]')
    assert.equal(await replaceButton.isEnabled(), false, 'replace page is disabled during the edit')
    published = [{ ...published[0], updated_at: '2026-12-02T00:00:00Z' }]
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    await replacing.getByRole('button', { name: 'apply saved draft' }).click()
    assert.equal(await field.inputValue(), 'notes.html')
    assert.ok(await field.evaluate(input => input === document.activeElement), 'apply saved draft leaves focus in the source field')
    assert.equal(await replaceButton.isEnabled(), true, 'apply saved draft names the draft source: replace page is enabled')
    assert.deepEqual(errors, [])
    console.log(`${engine}: no stale pick, blur and Escape name the selection, exact name searches, show more keeps its place, an edit drops the choice, failure as a retry row, Enter continues, a reload keeps the pick, discard and resume show the draft's file, a single or double press on a disabled continue does nothing, a double tap on continue does not publish, Enter and Space act, apply saved draft names its source`)
    await page.close()
  } finally { await browser.close() }
}
