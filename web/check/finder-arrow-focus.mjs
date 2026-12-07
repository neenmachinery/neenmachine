// Local browser regression check against Vite preview (see header-width.mjs for Playwright setup):
// PLAYWRIGHT=/path/to/playwright/index.js node web/check/finder-arrow-focus.mjs http://localhost:4173
// Finder columns: ArrowUp onto a folder whose listing is still loading keeps focus and scroll in its column,
// and a folder made with `new folder` gets focus on its row.
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const created_at = '2026-12-02T06:00:00Z'
const folders = Array.from({ length: 40 }, (_, i) => ({ id: `f${i}`, name: `folder ${String(i).padStart(2, '0')}`, parent_id: null, created_at }))
const file = (id, folder_id) => ({
  id, name: `${id}.txt`, kind: 'text', mime: 'text/plain', size: 7, sha256: '0'.repeat(64), created_at, folder_id,
  raw_url: `/artifacts/api/files/${id}/raw`, download_url: `/artifacts/api/files/${id}/raw?download=1`,
})
const top = [file('top0', null), file('top1', null)]

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    const made = []
    await page.route('**/api/**', async (route) => {
      const url = new URL(route.request().url())
      if (route.request().method() === 'POST' && url.pathname === '/artifacts/api/folders') {
        const folder = { id: 'made', parent_id: null, created_at, ...route.request().postDataJSON() }
        made.push(folder)
        return route.fulfill({ status: 201, json: folder })
      }
      if (url.pathname.endsWith('/raw')) return route.fulfill({ body: 'sample\n', contentType: 'text/plain' })
      if (url.pathname === '/artifacts/api/files') {
        const id = url.searchParams.get('folder')
        if (!id) return route.fulfill({ json: { path: [], folders: [...folders, ...made], items: top, total: top.length } })
        // A child listing that is still loading when the URL already names it.
        await new Promise((resolve) => setTimeout(resolve, 1000))
        const folder = folders.find((row) => row.id === id)
        return route.fulfill({ json: { path: [folder], folders: [], items: [file(`in-${id}`, id)], total: 1 } })
      }
      return route.fulfill({ json: { services: [], max_bytes: 1048576 } })
    })

    await page.goto(`${base}/artifacts?id=top0`)
    const column = page.getByRole('listbox', { name: 'artifacts', exact: true })
    await column.getByRole('option', { name: /top0\.txt/, selected: true }).waitFor()
    await column.focus()
    const state = () => column.evaluate((node) => {
      const option = document.getElementById(node.getAttribute('aria-activedescendant'))
      const box = node.getBoundingClientRect()
      const row = option?.getBoundingClientRect()
      return { focused: document.activeElement === node ? 'column 1' : document.activeElement?.getAttribute('aria-label') ?? document.activeElement?.tagName,
        scroll: node.scrollTop, selected: option?.textContent, visible: !!row && row.top >= box.top && row.bottom <= box.bottom }
    })
    const start = await state()
    assert.ok(start.scroll > 0, `${engine}: column 1 starts scrolled to the top-level file (${start.scroll})`)
    for (const index of [39, 38, 37]) {
      await page.keyboard.press('ArrowUp')
      await page.waitForURL((url) => url.search === `?folder=f${index}`)
      const name = `folder ${index}`
      // Mid-load and after the child column arrives.
      for (const moment of ['loading', 'loaded']) {
        if (moment === 'loading') await page.waitForFunction((name) => document.querySelector('[role="listbox"][aria-label="artifacts"] [aria-selected="true"]')?.textContent === name, name, { timeout: 800, polling: 20 }).catch(() => {})
        else await page.getByRole('listbox', { name, exact: true }).getByRole('option', { name: new RegExp(`in-f${index}`) }).waitFor()
        const now = await state()
        assert.equal(now.focused, 'column 1', `${engine}: ArrowUp to ${name} keeps focus in column 1 (${moment})`)
        assert.ok(now.scroll > 0 && now.visible && now.selected?.includes(name), `${engine}: ${name} stays selected and visible, scroll ${now.scroll} (${moment})`)
        assert.equal(await page.getByRole('listbox', { name, exact: true }).count(), moment === 'loading' ? 0 : 1, `${engine}: ${name} column is ${moment}`)
      }
    }
    console.log(`ok ${engine}: ArrowUp x3 keeps focus and scroll in column 1`)

    await page.goto(`${base}/artifacts`)
    await column.getByRole('option', { name: /top0\.txt/ }).waitFor()
    await page.getByRole('button', { name: 'new folder', exact: true }).click()
    await page.getByRole('textbox', { name: 'folder name' }).fill('ux-test-made')
    await page.getByRole('button', { name: 'create folder', exact: true }).click()
    await column.getByRole('option', { name: /ux-test-made/, selected: true }).waitFor()
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'artifacts')
    console.log(`ok ${engine}: new folder row is selected in its focused column`)
  } finally { await browser.close() }
}
