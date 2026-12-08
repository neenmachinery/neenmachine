// Focused regression for the publish dialog's artifact file search, against worktree Vite and routed responses.
// Results belong to their query: Enter before the typed query's results arrive picks nothing (no stale pick), and the
// field is select-like (a blur names the chosen file again; the chosen file stays checked among the options).
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const [base] = process.argv.slice(2)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const file = (id, name) => ({
  id, name, kind: 'html', mime: 'text/html', size: 10, sha256: 'x', created_at: '2026-12-01T00:00:00Z', folder_id: null,
  folder_path: [], raw_url: `/raw/${id}`, download_url: `/raw/${id}`, preview_url: `/preview/${id}`,
})
const newest = [file('a1', 'emoji-launch.html'), file('a2', 'notes.html')]
const listing = items => ({ items, total: items.length, folders: [], path: [] })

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
        await new Promise(resolve => setTimeout(resolve, 1200))
        return route.fulfill({ json: listing(q === 'harness-5' ? [file('h5', 'harness-5.html')] : []) }).catch(() => {})
      }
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
    assert.deepEqual(errors, [])
    console.log(`${engine}: no stale pick before results, blur names the selection, selection listed and clearable`)
    await page.close()
  } finally { await browser.close() }
}
