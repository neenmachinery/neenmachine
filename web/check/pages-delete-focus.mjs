// Local browser regression check against Vite preview (see header-width.mjs for Playwright setup).
import assert from 'node:assert/strict'

const { chromium, webkit, devices } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const id = '0123456789abcdef0123456789abcdef'
const otherId = 'fedcba9876543210fedcba9876543210'
for (const engine of [webkit, chromium]) {
  const browser = await engine.launch()
  try {
    for (const coarse of [true, false]) for (const twoPages of [false, true]) {
      const profile = coarse ? devices['iPhone 13'] : {}
      const page = await browser.newPage({ ...profile, viewport: { width: 320, height: 844 }, colorScheme: 'light', reducedMotion: 'reduce', serviceWorkers: 'block' })
      const mode = `${engine.name()} ${coarse ? 'coarse' : 'fine'}`
      await page.addInitScript(({ id, otherId, twoPages }) => {
        let items = [{ id, title: 'focus fixture', url: 'about:blank', updated_at: '2026-12-02T00:00:00Z', size: 10, file_count: 1 }]
        if (twoPages) items.push({ ...items[0], id: otherId, title: 'other page' })
        let delayNextList = false
        const fetchLive = window.fetch.bind(window)
        window.fetch = async (url, init) => {
          if (url === `/artifacts/api/pages/${id}` && init?.method === 'DELETE') {
            items = items.filter(item => item.id !== id)
            delayNextList = twoPages
            return new Response(null, { status: 204 })
          }
          if (url === `/artifacts/api/pages/${otherId}` && init?.method === 'PUT') {
            items = [{ ...items[0], title: 'replaced page' }]
            return Response.json(items[0])
          }
          // Hold the first post-delete list read until B is selected.
          if (url === '/artifacts/api/pages' && delayNextList) {
            delayNextList = false
            await new Promise(resolve => { window.releaseDeleteList = resolve })
          }
          // An immediate list response can settle before the router commits its render.
          if (url === '/artifacts/api/pages') return { ok: true, json: async () => items }
          return fetchLive(url, init)
        }
      }, { id, otherId, twoPages })
      await page.goto(`${base}/pages?id=${id}`)
      assert.equal(await page.evaluate(() => matchMedia('(pointer: coarse)').matches), coarse)
      await page.getByRole('button', { name: 'delete…', exact: true }).click()
      await page.getByRole('dialog').getByRole('button', { name: 'delete page', exact: true }).click()
      if (twoPages) {
        await page.waitForFunction(() => !!window.releaseDeleteList, undefined, { timeout: 7500 })
        const otherRow = page.locator(`a[data-id="${otherId}"]`)
        await otherRow.click()
        await page.getByRole('heading', { name: 'other page', exact: true }).waitFor()
        await page.evaluate(() => window.releaseDeleteList())
        await page.getByRole('button', { name: 'replace…', exact: true }).click()
        const dialog = page.getByRole('dialog')
        await dialog.getByLabel('HTML or ZIP file').setInputFiles({ name: 'index.html', mimeType: 'text/html', buffer: Buffer.from('<p>replacement</p>') })
        await dialog.getByRole('button', { name: 'replace page', exact: true }).click()
        await page.getByRole('heading', { name: 'replaced page', exact: true }).waitFor()
        await page.getByRole('button', { name: 'back to pages', exact: true }).click()
        await page.getByRole('heading', { name: 'replaced page', exact: true }).waitFor({ state: 'hidden' })
        await otherRow.and(page.locator(':focus')).waitFor({ timeout: 7500 }).catch(async error => {
          const active = await page.evaluate(() => document.activeElement.textContent.trim())
          throw new Error(`${mode}: B’s row must be focused after closing B; focused: ${active}`, { cause: error })
        })
        console.log(`PASS ${mode}: closing B focuses B’s row after delayed deletion of A`)
      } else {
        await page.getByText(/no published pages yet/).waitFor()
        const publish = page.getByRole('button', { name: 'publish page', exact: true })
        await publish.and(page.locator(':focus')).waitFor({ timeout: 7500 }).catch(error => {
          throw new Error(`${mode}: publish page must be focused after the empty list commits`, { cause: error })
        })
        console.log(`PASS ${mode}: publish page is focused after the empty list commits`)
      }
      await page.close()
    }
  } finally { await browser.close() }
}
