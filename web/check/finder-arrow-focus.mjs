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
        if (!id) return route.fulfill({ json: { path: [], folders: rows.filter((row) => !row.parent_id), folder_total: rows.filter((row) => !row.parent_id).length, items: top, total: top.length } })
        // A folder listing that is still loading when the URL already names it.
        inflight++
        await new Promise((resolve) => setTimeout(resolve, 1200))
        inflight--
        const path = []
        for (let at = rows.find((row) => row.id === id); at; at = rows.find((row) => row.id === at.parent_id)) path.unshift(at)
        if (!path.length) return route.fulfill({ status: 404, json: { detail: 'not found' } })
        return route.fulfill({ json: { path, folders: rows.filter((row) => row.parent_id === id), folder_total: rows.filter((row) => row.parent_id === id).length, items: [file(`in-${id}`, id)], total: 1 } })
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

    // NM-78: every case below starts from a deep link or Back, where the column's own scroll is the user's place.
    const gaps = []
    const expect = (ok, label) => { if (!ok) gaps.push(label) }
    const at = (listbox) => listbox.evaluate((node) => {
      const option = document.getElementById(node.getAttribute('aria-activedescendant'))
      const box = node.getBoundingClientRect(), row = option?.getBoundingClientRect()
      return { scroll: Math.round(node.scrollTop), selected: option?.textContent ?? null, visible: !!row && row.top >= box.top && row.bottom <= box.bottom }
    })
    const opened = (name) => page.getByRole('listbox', { name, exact: true }).getByRole('option').first().waitFor()

    // A deep link shows each ancestor selected in its column, so a press lands on the row under the pointer.
    await page.goto(`${base}/artifacts?folder=f39`)
    await opened('folder 39')
    const deep = await at(column)
    expect(deep.visible && deep.selected === 'folder 39', `${engine}: deep link shows folder 39 selected in column 1 (${JSON.stringify(deep)})`)
    // The user scrolls column 1 away from its selection; a press must not scroll it back first.
    await column.evaluate((node) => { node.scrollTop = 0; document.activeElement?.blur() })
    const box = await column.boundingBox()
    const target = await column.evaluate((node, y) => [...node.querySelectorAll('[role=option]')].find((option) => {
      const row = option.getBoundingClientRect()
      return row.top <= y && row.bottom >= y
    })?.textContent, box.y + box.height / 2)
    await page.mouse.click(box.x + 40, box.y + box.height / 2)
    await page.waitForURL((url) => url.search !== '?folder=f39', { timeout: 1000 }).catch(() => {})
    expect(new URL(page.url()).search === `?folder=f${Number(target?.slice(-2))}`, `${engine}: the first press into column 1 opens ${target}`)
    await settle()

    // The strip hides only whole columns: none is cut at its edge.
    await page.goto(`${base}/artifacts?folder=f0b`)
    await opened('folder 00b')
    const cut = await page.locator('.finder-strip').evaluate((strip) => {
      const view = strip.getBoundingClientRect()
      return [...strip.children].map((node) => node.getBoundingClientRect()).filter((col) => col.left < view.left - 1 && col.right > view.left + 1 || col.right > view.right + 1 && col.left < view.right - 1).length
    })
    expect(cut === 0, `${engine}: ${cut} Finder column cut at the strip edge`)
    // A narrow workspace keeps the current (trailing) folder and the side pane, not a clipped ancestor.
    await page.setViewportSize({ width: 1120, height: 900 })
    await page.waitForTimeout(200)
    const narrow = await page.locator('.finder-main').evaluate((main) => {
      const strip = main.querySelector('.finder-strip'), view = strip.getBoundingClientRect()
      const columns = [...strip.children].map((node) => node.getBoundingClientRect())
      return { whole: columns.filter((col) => col.left >= view.left - 1 && col.right <= view.right + 1).length,
        cut: columns.filter((col) => col.left < view.left - 1 && col.right > view.left + 1 || col.right > view.right + 1 && col.left < view.right - 1).length,
        pane: Math.round(main.lastElementChild.getBoundingClientRect().width),
        names: [...strip.querySelectorAll('.finder-rows')].map(list => list.getAttribute('aria-label')) }
    })
    // The outer shell and Finder borders can consume a couple of pixels at the column threshold.
    const trailing = narrow.names.join(',')
    expect(narrow.whole === narrow.names.length && narrow.cut === 0 && narrow.pane >= 318 &&
      ['folder 00b', 'folder 00,folder 00b'].includes(trailing),
    `${engine}: at 1120 px the Finder keeps its whole trailing columns and about 320 px for the pane (${JSON.stringify(narrow)})`)
    await page.setViewportSize({ width: 1440, height: 900 })

    // Space on a folder has no preview and does not scroll the column; ← from the open folder's column with nothing
    // selected keeps that folder selected in the parent column.
    await page.goto(`${base}/artifacts?folder=f39`)
    await opened('folder 39')
    await column.focus()
    const before = await at(column)
    await page.keyboard.press(' ')
    await page.waitForTimeout(200)
    const space = { ...await at(column), url: new URL(page.url()).search }
    expect(JSON.stringify(space) === JSON.stringify({ ...before, url: '?folder=f39' }), `${engine}: Space on a folder moves nothing (${JSON.stringify(space)})`)
    await page.keyboard.press('ArrowRight')
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'folder 39')
    await page.keyboard.press('ArrowLeft')
    await page.waitForTimeout(200)
    const back = { url: new URL(page.url()).search, focus: await focused(), selected: (await at(column)).selected }
    expect(JSON.stringify(back) === JSON.stringify({ url: '?folder=f39', focus: 'artifacts', selected: 'folder 39' }), `${engine}: → then ← returns to folder 39 in column 1 (${JSON.stringify(back)})`)

    // Back to the Finder returns each column to its scroll.
    await page.goto(`${base}/artifacts?id=top0`)
    await column.getByRole('option', { name: /top0\.txt/, selected: true }).waitFor()
    // The user's own scroll, away from the selected row.
    await column.evaluate((node) => { node.scrollTop = 400 })
    const left = (await at(column)).scroll
    await page.getByRole('link', { name: 'activity' }).first().click()
    await page.waitForURL((url) => url.pathname === '/activity')
    await page.goBack()
    await column.getByRole('option', { name: /top0\.txt/, selected: true }).waitFor()
    const restored = (await at(column)).scroll
    expect(restored === left, `${engine}: Back to the Finder keeps the column scroll (${left} → ${restored})`)
    // Space previews the file after the user scrolled away from it; Back keeps that scroll, not the selected row.
    await column.focus()
    await column.evaluate((node) => { node.scrollTop = 0 })
    await page.keyboard.press(' ')
    await page.waitForURL((url) => url.pathname === '/artifacts/top0')
    await page.goBack()
    await column.getByRole('option', { name: /top0\.txt/, selected: true }).waitFor()
    await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'artifacts')
    const spaced = (await at(column)).scroll
    expect(spaced === 0, `${engine}: Back from a Space preview keeps the column scroll (0 → ${spaced})`)

    // The move picker's folders take ↓ and ↑ like a menu.
    await page.getByRole('region', { name: 'preview' }).getByRole('button', { name: 'file actions' }).click()
    await page.getByRole('menuitem', { name: 'move to folder' }).click()
    const picker = page.getByRole('dialog', { name: 'move top0.txt' })
    await picker.getByRole('button', { name: 'folder 00' }).and(page.locator(':focus')).waitFor()
    await page.keyboard.press('ArrowDown')
    expect(await page.evaluate(() => document.activeElement?.textContent) === 'folder 01', `${engine}: ↓ in the move picker moves to the next folder`)
    await page.keyboard.press('Escape')
    await picker.waitFor({ state: 'hidden' })
    assert.deepEqual(gaps, [], `${engine}: Finder place after a deep link, Back, Space, ← and the move picker`)
    console.log(`ok ${engine}: deep link, cut columns, Space, → ←, Back scroll and the move picker keep the user's place`)
  } finally { await browser.close() }
}
