// Local browser regression check against Vite preview (see header-width.mjs for Playwright setup):
// PLAYWRIGHT=/path/to/playwright/index.js node web/check/finder-arrow-focus.mjs http://localhost:4173
// Finder columns: ArrowUp onto a folder whose listing is still loading keeps focus and scroll in its column; every
// column action gives the same URL and focused column while the opened folder loads as after; the loading folder
// shows its placeholder column; a folder made with `new folder` gets focus on its row.
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const created_at = '2026-12-02T06:00:00Z'
const folder = (id, name, parent_id = null) => ({ id, name, parent_id, created_at })
const file = (id, folder_id) => ({
  id, name: `${id}.txt`, kind: 'text', mime: 'text/plain', size: 7, sha256: '0'.repeat(64), created_at, folder_id,
  raw_url: `/artifacts/api/files/${id}/raw`, download_url: `/artifacts/api/files/${id}/raw?download=1`,
})
const tree = [
  ...Array.from({ length: 40 }, (_, i) => folder(`f${i}`, `folder ${String(i).padStart(2, '0')}`)),
  ...['a', 'b', 'c'].map((x) => folder(`f0${x}`, `folder 00${x}`, 'f0')),
]
const top = [file('top0', null), file('top1', null)]

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    let made = []
    let trashed = new Set()
    let inflight = 0
    await page.route('**/api/**', async (route) => {
      const url = new URL(route.request().url())
      const method = route.request().method()
      if (method === 'POST' && url.pathname === '/artifacts/api/folders') {
        const body = route.request().postDataJSON()
        const row = folder('made', body.name, body.parent_id)
        made.push(row)
        return route.fulfill({ status: 201, json: row })
      }
      if (method === 'DELETE' && url.pathname.startsWith('/artifacts/api/folders/')) {
        const id = url.pathname.split('/').pop()
        trashed.add(id)
        return route.fulfill({ json: { id: 'trash-1', root_type: 'folder', root_id: id, name: id, path: [], deleted_at: created_at, folders: 0, files: 1, size: 7 } })
      }
      if (url.pathname.endsWith('/raw')) return route.fulfill({ body: 'sample\n', contentType: 'text/plain' })
      if (url.pathname === '/artifacts/api/files') {
        const id = url.searchParams.get('folder') ?? ''
        const rows = [...tree, ...made].filter((row) => !trashed.has(row.id))
        if (!id) return route.fulfill({ json: { path: [], folders: rows.filter((row) => !row.parent_id), items: top, total: top.length } })
        // A folder listing that is still loading when the URL already names it.
        inflight++
        await new Promise((resolve) => setTimeout(resolve, 1200))
        inflight--
        const path = []
        for (let at = rows.find((row) => row.id === id); at; at = rows.find((row) => row.id === at.parent_id)) path.unshift(at)
        if (!path.length) return route.fulfill({ status: 404, json: { detail: 'not found' } })
        return route.fulfill({ json: { path, folders: rows.filter((row) => row.parent_id === id), items: [file(`in-${id}`, id)], total: 1 } })
      }
      return route.fulfill({ json: { services: [], max_bytes: 1048576 } })
    })
    const focused = () => page.evaluate(() => document.activeElement?.getAttribute('aria-label') ?? document.activeElement?.tagName)
    // Waits until no folder listing is in flight, so a late load cannot change the result afterwards.
    const settle = async () => {
      for (let quiet = 0; quiet < 3;) {
        await page.waitForTimeout(100)
        quiet = inflight ? 0 : quiet + 1
      }
    }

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
      }
    }
    await settle()
    console.log(`ok ${engine}: ArrowUp x3 keeps focus and scroll in column 1`)

    // Each action from column `folder 00` with `folder 00b` opened: the same result while 00b loads and after.
    const parent = page.getByRole('listbox', { name: 'folder 00', exact: true })
    const child = page.getByRole('listbox', { name: 'folder 00b', exact: true })
    const actions = {
      ArrowUp: { keys: 'ArrowUp', url: '?folder=f0a', focus: 'folder 00' },
      ArrowDown: { keys: 'ArrowDown', url: '?folder=f0c', focus: 'folder 00' },
      ArrowLeft: { keys: 'ArrowLeft', url: '?folder=f0', focus: 'artifacts' },
      ArrowRight: { keys: 'ArrowRight', url: '?folder=f0b', focus: 'folder 00b' },
      'Cmd+ArrowUp': { keys: 'Meta+ArrowUp', url: '?folder=f0', focus: 'folder 00' },
      'Meta+Backspace trash': { keys: 'Meta+Backspace', url: '?folder=f0', focus: 'folder 00' },
      'new folder': { url: '?folder=f0b&id=folder-made', focus: 'folder 00b' },
    }
    const failures = []
    for (const [action, { keys, url, focus }] of Object.entries(actions)) {
      for (const moment of ['loading', 'loaded']) {
        made = []
        trashed = new Set()
        await page.goto(`${base}/artifacts?folder=f0`)
        await parent.getByRole('option', { name: /folder 00b/ }).click()
        await page.waitForURL((url) => url.search === '?folder=f0b')
        if (moment === 'loaded') await child.getByRole('option', { name: /in-f0b/ }).waitFor()
        else {
          for (let wait = 0; !inflight && wait < 10; wait++) await page.waitForTimeout(20)
          assert.ok(inflight > 0, `${engine}: folder 00b is loading before ${action}`)
        }
        if (keys) await page.keyboard.press(keys)
        else {
          await page.getByRole('button', { name: 'new folder', exact: true }).click()
          await page.getByRole('textbox', { name: 'folder name' }).fill('ux-test-made')
          if (moment === 'loading' && !inflight) failures.push(`${engine}: new folder (loading): folder 00b loaded before create`)
          // A disabled button would wait for the load; the action must happen while it runs.
          await page.getByRole('button', { name: 'create folder', exact: true }).click({ timeout: 300 }).catch(() => {})
        }
        await settle()
        const got = { url: new URL(page.url()).search, focus: await focused() }
        if (got.url !== url || got.focus !== focus) failures.push(`${engine}: ${action} (${moment}): url ${got.url}, focus ${got.focus}; want url ${url}, focus ${focus}`)
      }
    }
    assert.deepEqual(failures, [], `${engine}: actions differ from their after-load result`)
    console.log(`ok ${engine}: ${Object.keys(actions).length} column actions give the same URL and focus while loading and after`)

    // While 00b loads, its column shows the placeholder where its rows will appear; column `folder 00` has no loading note.
    await page.goto(`${base}/artifacts?folder=f0`)
    await parent.getByRole('option', { name: /folder 00b/ }).click()
    await child.locator('xpath=..').getByRole('status').filter({ hasText: 'loading…' }).waitFor({ timeout: 800 })
    assert.equal(await parent.getByRole('status').count(), 0, `${engine}: column folder 00 shows no loading note`)
    await settle()
    console.log(`ok ${engine}: a loading folder shows its placeholder column`)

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
