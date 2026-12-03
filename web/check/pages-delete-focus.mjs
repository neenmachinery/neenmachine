// Local browser regression check against Vite preview (see header-width.mjs for Playwright setup).
import assert from 'node:assert/strict'

const { chromium, webkit, devices } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const id = '0123456789abcdef0123456789abcdef'
for (const engine of [webkit, chromium]) {
  const browser = await engine.launch()
  try {
    for (const coarse of [true, false]) {
      const profile = coarse ? devices['iPhone 13'] : {}
      const page = await browser.newPage({ ...profile, viewport: { width: 320, height: 844 }, colorScheme: 'light', reducedMotion: 'reduce', serviceWorkers: 'block' })
      const mode = `${engine.name()} ${coarse ? 'coarse' : 'fine'}`
      await page.addInitScript((id) => {
        let items = [{ id, title: 'focus fixture', url: 'about:blank', updated_at: '2026-12-02T00:00:00Z', size: 10, file_count: 1 }]
        const fetchLive = window.fetch.bind(window)
        window.fetch = async (url, init) => {
          if (url === `/artifacts/api/pages/${id}` && init?.method === 'DELETE') {
            items = []
            return new Response(null, { status: 204 })
          }
          // An immediate list response can settle before the router commits its render.
          if (url === '/artifacts/api/pages') return { ok: true, json: async () => items }
          return fetchLive(url, init)
        }
      }, id)
      await page.goto(`${base}/pages?id=${id}`)
      assert.equal(await page.evaluate(() => matchMedia('(pointer: coarse)').matches), coarse)
      await page.getByRole('button', { name: 'delete…', exact: true }).click()
      await page.getByRole('dialog').getByRole('button', { name: 'delete page', exact: true }).click()
      await page.getByText(/no published pages yet/).waitFor()
      const publish = page.getByRole('button', { name: 'publish page', exact: true })
      await publish.and(page.locator(':focus')).waitFor({ timeout: 7500 }).catch(error => {
        throw new Error(`${mode}: publish page must be focused after the empty list commits`, { cause: error })
      })
      console.log(`PASS ${mode}: publish page is focused after the empty list commits`)
      await page.close()
    }
  } finally { await browser.close() }
}
