// Local browser regression check against Vite preview (see header-width.mjs for Playwright setup).
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { preview } from 'vite'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const server = process.argv[2] ? null : await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0, strictPort: true } })
const base = process.argv[2] ?? `http://127.0.0.1:${server.httpServer.address().port}`
const created_at = '2026-12-02T06:00:00Z'
const folders = [
  { id: 'parent', name: 'parent', parent_id: null, created_at },
  { id: 'nested', name: 'nested', parent_id: 'parent', created_at },
]
const file = {
  id: 'sample', name: 'sample.txt', kind: 'text', mime: 'text/plain', size: 7, sha256: '0'.repeat(64),
  created_at, folder_id: 'nested', raw_url: '/artifacts/api/files/sample/raw', download_url: '/artifacts/api/files/sample/raw?download=1',
}

const focusFailures = []
// Files a fulfilled DELETE moved to Trash: the listing leaves them out, as the server would.
const gone = new Set()
try {
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    const writes = []
    await page.route('**/api/**', async (route) => {
      if (!['GET', 'HEAD'].includes(route.request().method())) {
        writes.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`)
        return route.abort()
      }
      const url = new URL(route.request().url())
      if (url.pathname === file.raw_url) return route.fulfill({ body: 'sample\n', contentType: 'text/plain' })
      if (url.pathname === '/artifacts/api/files') {
        const folder = url.searchParams.get('folder') || null
        const depth = folders.findIndex(({ id }) => id === folder) + 1
        const items = folder === file.folder_id ? [file, ...['other', 'third'].map(id => ({ ...file, id, name: `${id}.txt` }))].filter(({ id }) => !gone.has(id)) : []
        return route.fulfill({ json: { path: folders.slice(0, depth), folders: folders.filter(({ parent_id }) => parent_id === folder), folder_total: folders.filter(({ parent_id }) => parent_id === folder).length, items, total: items.length } })
      }
      return route.fulfill({ json: { services: [], max_bytes: 1048576 } })
    })

    await page.addInitScript(() => Object.defineProperty(navigator, 'platform', { value: 'MacIntel' }))
    await page.goto(`${base}/artifacts`)
    const helpButton = page.getByRole('button', { name: 'keyboard shortcuts' })
    const help = page.getByRole('dialog', { name: 'keyboard shortcuts' })
    for (const [name, role, control] of [
      ['keyboard shortcuts'],
      ['upload with curl', 'button', 'copy'],
      ['new folder', 'textbox', 'folder name'],
    ]) {
      const trigger = page.getByRole('button', { name, exact: true })
      const dialog = page.getByRole('dialog', { name, exact: true })
      const target = role ? dialog.getByRole(role, { name: control, exact: true }) : dialog
      await trigger.press('Enter')
      await target.waitFor()
      // Base UI moves focus into the popup a frame after it shows.
      await target.and(page.locator(':focus')).waitFor({ timeout: 1000 }).catch(() => {})
      const focus = await target.evaluate(node => {
        const active = document.activeElement
        return { matches: active === node, actual: active.tagName, label: active.getAttribute('aria-label') }
      })
      const label = `${engine}: ${name} focuses ${control ?? 'the dialog'} (active: ${focus.actual}${focus.label ? ` ${focus.label}` : ''})`
      if (focus.matches) console.log(`ok ${label}`)
      else focusFailures.push(label)
      await page.keyboard.press('Escape')
      await dialog.waitFor({ state: 'hidden' })
      assert.equal(await trigger.evaluate(node => document.activeElement === node), true, `${engine}: Escape returns focus to ${name}`)
    }

    // NM-130: `/` and `?` inside an open popover are its keys, not the page's: no jump to search, no shortcuts list.
    const curl = page.getByRole('dialog', { name: 'upload with curl', exact: true })
    const copy = curl.getByRole('button', { name: 'copy', exact: true })
    await page.getByRole('button', { name: 'upload with curl', exact: true }).press('Enter')
    await copy.and(page.locator(':focus')).waitFor({ timeout: 2000 })
    for (const key of ['/', '?']) {
      await page.keyboard.press(key)
      await page.waitForTimeout(100)
      const state = await page.evaluate(() => ({ focus: document.activeElement?.textContent?.trim(), dialogs: [...document.querySelectorAll('[role="dialog"]')].map(node => node.getAttribute('aria-label')) }))
      assert.deepEqual(state, { focus: 'copy', dialogs: ['upload with curl'] }, `${engine}: ${key} inside the open curl popover acts on the page`)
    }
    await page.keyboard.press('Escape')
    await curl.waitFor({ state: 'hidden' })
    console.log(`ok ${engine}: / and ? inside the curl popover leave the page alone`)

    const filters = page.getByRole('button', { name: /^filters/ })
    const clickHelp = () => helpButton.click()
    // A press while the popover is open lands on its dismiss layer: it only closes the popover.
    const pressAt = async (target) => {
      const box = await target.boundingBox()
      await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2)
    }
    const hotkey = () => page.keyboard.press('?')
    const folderActions = page.getByRole('button', { name: 'nested folder actions', exact: true })
    const folderMenu = page.getByRole('menu', { name: 'nested folder actions', exact: true })
    const rename = folderMenu.getByRole('menuitem', { name: 'rename', exact: true })
    for (const [name, open, close, target, dialog = help, initial = dialog] of [
      ['click → trigger toggle', clickHelp, () => pressAt(helpButton), helpButton],
      ['hotkey → Escape', hotkey, () => page.keyboard.press('Escape'), helpButton],
      ['click → hotkey', clickHelp, hotkey, helpButton],
      ['hotkey → outside', hotkey, () => pressAt(filters), helpButton],
    ]) {
      await open()
      await dialog.waitFor()
      await initial.and(page.locator(':focus')).waitFor({ timeout: 2000 }).catch(() => assert.fail(`${engine}: ${name} opens with expected focus`))
      await close()
      await dialog.waitFor({ state: 'hidden' })
      const active = await target.evaluate(node => document.activeElement === node ? 'expected target' : document.activeElement.tagName)
      assert.equal(active, 'expected target', `${engine}: ${name} close focus (active: ${active})`)
      console.log(`ok ${engine} ${name}: dialog and close focus`)
    }

    await page.goto(`${base}/artifacts?folder=nested`)
    await folderActions.click()
    await rename.click()
    const renameDialog = page.getByRole('dialog', { name: 'rename nested', exact: true })
    const nameInput = renameDialog.getByRole('textbox', { name: 'folder name' })
    await nameInput.and(page.locator(':focus')).waitFor()
    assert.equal(await nameInput.inputValue(), 'nested')
    await renameDialog.getByRole('button', { name: 'save', exact: true }).click()
    await renameDialog.waitFor({ state: 'detached' })
    await folderActions.and(page.locator(':focus')).waitFor()

    await helpButton.press('Enter')
    const rows = await help.locator('dl > div').evaluateAll(nodes => nodes.map(node => [
      [...node.querySelectorAll('kbd')].map(key => key.textContent).join(' '), node.querySelector('dd').textContent,
    ].join(' — ')))
    assert.deepEqual([
      '↓ ↑ — next or previous item',
      '← — move toward the parent column',
      '→ — open selected folder',
      'space — open full preview',
      'enter — rename selected folder',
      '⌘ ↑ — go to parent folder',
      '⌘ backspace — move selected item to trash',
    ].filter(row => !rows.includes(row)), [], `${engine}: desktop artifacts help is missing Finder shortcuts`)

    await page.keyboard.press('Escape')
    await help.waitFor({ state: 'hidden' })
    assert.equal(await helpButton.evaluate(node => document.activeElement === node), true, `${engine}: Escape returns focus to the help trigger`)

    const opener = page.getByRole('listbox', { name: 'parent', exact: true })
    for (const [key, name, control, dismiss] of [
      ['Enter', 'rename nested', 'textbox', 'click'],
      ['Enter', 'rename nested', 'textbox', 'Escape'],
    ]) {
      await page.goto(`${base}/artifacts?folder=nested`)
      await opener.getByRole('option', { name: 'nested', selected: true }).waitFor()
      await opener.focus()
      await page.keyboard.press(key)
      const dialog = page.getByRole('dialog', { name })
      const cancel = dialog.getByRole('button', { name: 'cancel' })
      const initial = control === 'textbox' ? dialog.getByRole('textbox', { name: 'folder name' }) : cancel
      await initial.and(page.locator(':focus')).waitFor()
      if (dismiss === 'click') await cancel.click()
      else await page.keyboard.press(dismiss)
      await dialog.waitFor({ state: 'detached' })
      const active = await opener.evaluate(el => el === document.activeElement ? 'opener' : document.activeElement.tagName)
      assert.equal(active, 'opener', `${engine}: ${name} ${dismiss} should restore the Finder opener`)
      await page.keyboard.press('ArrowLeft')
      await page.waitForURL(url => url.search === '?folder=parent')
      console.log(`ok ${engine} ${name} ${dismiss}: restored opener and ArrowLeft works`)
    }
    assert.deepEqual(writes, [], `${engine}: same-name rename and Finder cancel must not attempt a write`)
    console.log(`ok ${engine}: zero API writes (including POST/PATCH/DELETE)`)

    // ⌘⌫ moves the selected item to Trash at once, with undo in the notice: no dialog asks first.
    await page.goto(`${base}/artifacts?folder=nested`)
    await opener.getByRole('option', { name: 'nested', selected: true }).waitFor()
    await opener.focus()
    await Promise.all([page.waitForRequest(request => request.method() === 'DELETE'), page.keyboard.press('Meta+Backspace')])
    assert.deepEqual(writes, ['DELETE /artifacts/api/folders/nested'], `${engine}: ⌘⌫ sends one move to Trash`)
    assert.equal(await page.getByRole('dialog').count(), 0, `${engine}: ⌘⌫ opens no dialog`)
    writes.length = 0
    console.log(`ok ${engine}: ⌘⌫ moves the selected folder to Trash without asking`)

    const column = page.getByRole('listbox', { name: 'nested', exact: true })
    const preview = page.getByRole('region', { name: 'preview' }).getByRole('link', { name: 'full page' })
    const searchField = page.getByRole('searchbox').first()
    for (const [key, focus, expected, lands, replaces] of [
      ['Meta+ArrowUp', column, '?folder=parent'],
      ['Meta+ArrowUp', preview, '?folder=parent'],
      ['ArrowLeft', column, '?folder=nested'],
      // NM-212: Escape closes the preview as it closes a list's panel, and focus goes back to the file's column.
      ['Escape', preview, '?folder=nested', column],
      // Search is disclosed: Escape restores the trigger without also closing the preview.
      ['Escape', searchField, '?folder=nested&id=sample', filters],
      // NM-216: after a typed query (which clears the selection) and Escape, ↓ in the field gives the keys to the
      // Finder's column, and the next ↓ selects its first row.
      ['type Escape ArrowDown ArrowDown', searchField, '?folder=nested&id=sample', column],
      // NM-216: ↓ in a column replaces the history entry, as in a list, instead of adding one per file.
      ['ArrowDown', column, '?folder=nested&id=other', column, true],
    ]) {
      await page.goto(`${base}/artifacts?folder=nested&id=sample`)
      await column.getByRole('option', { name: /sample.txt/, selected: true }).waitFor()
      const entries = await page.evaluate(() => history.length)
      if (focus === searchField && key.startsWith('type')) {
        await page.keyboard.press('/')
        await searchField.and(page.locator(':focus')).waitFor()
        await page.keyboard.type('sample')
        await page.waitForURL(url => url.searchParams.get('q') === 'sample')
        await page.keyboard.press('Escape')
        await page.waitForURL(url => !url.searchParams.has('q'))
        await page.keyboard.press('ArrowDown')
        await column.and(page.locator(':focus')).waitFor({ timeout: 2000 }).catch(() => {})
        assert.equal(await column.evaluate(node => node === document.activeElement || document.activeElement.tagName), true, `${engine} ArrowDown after Escape in the search field: focus on the file's column`)
        await page.keyboard.press('ArrowDown')
      } else if (focus === searchField) {
        await page.keyboard.press('/')
        await searchField.and(page.locator(':focus')).waitFor()
        await page.keyboard.press('Escape')
        await searchField.waitFor({ state: 'hidden' })
      } else await focus.press(key)
      await page.waitForURL(url => url.search === expected, { timeout: 3000 }).catch(error => {
        if (error.name !== 'TimeoutError') throw error
      })
      const label = `${engine} ${key} from ${focus === column ? 'active column' : focus === searchField ? 'empty search field' : 'preview'}`
      assert.equal(new URL(page.url()).search, expected, label)
      // The URL changes a frame before the router redraws the page, so focus may land just after it.
      if (lands) await lands.and(page.locator(':focus')).waitFor({ timeout: 2000 }).catch(() => assert.fail(`${label}: focus did not return to the expected target`))
      if (replaces) assert.equal(await page.evaluate(() => history.length), entries, `${label}: history length`)
      console.log(`ok ${label}: ${expected}`)
    }

    // NM-216: after Escape closes the preview, ⌘⌫ moves the ringed (focused, not selected) file to Trash, with undo.
    const trashed = (route) => {
      if (route.request().method() !== 'DELETE') return route.fallback()
      writes.push(`DELETE ${new URL(route.request().url()).pathname}`)
      return route.fulfill({ json: { id: 'entry', root_type: 'file', root_id: 'sample', name: 'sample.txt', deleted_at: created_at, path: [], folders: 0, files: 1, size: 7 } })
    }
    await page.route('**/artifacts/api/files/sample', trashed)
    await page.goto(`${base}/artifacts?folder=nested&id=sample`)
    await column.getByRole('option', { name: /sample.txt/, selected: true }).waitFor()
    await preview.press('Escape')
    await page.waitForURL(url => url.search === '?folder=nested')
    await column.and(page.locator(':focus')).waitFor({ timeout: 2000 })
    await page.keyboard.press('Meta+Backspace')
    await page.getByRole('button', { name: 'undo', exact: true }).waitFor({ timeout: 3000 }).catch(() => {})
    assert.deepEqual(writes, ['DELETE /artifacts/api/files/sample'], `${engine}: ⌘⌫ on the ringed row sends one move to Trash`)
    assert.equal(await page.getByRole('button', { name: 'undo', exact: true }).isVisible(), true, `${engine}: ⌘⌫ on the ringed row offers undo`)
    writes.length = 0
    await page.unroute('**/artifacts/api/files/sample', trashed)
    console.log(`ok ${engine}: ⌘⌫ on the ringed row moves the ringed file to Trash with undo`)

    // NM-216: a held ⌘⌫ (repeated keydowns) moves one file, not the next row that each move makes current.
    const held = (route) => {
      if (route.request().method() !== 'DELETE') return route.fallback()
      const id = new URL(route.request().url()).pathname.split('/').pop()
      writes.push(`DELETE ${new URL(route.request().url()).pathname}`)
      gone.add(id)
      return route.fulfill({ json: { id: `entry-${id}`, root_type: 'file', root_id: id, name: `${id}.txt`, deleted_at: created_at, path: [], folders: 0, files: 1, size: 7 } })
    }
    await page.route('**/artifacts/api/files/*', held)
    for (const row of ['ringed', 'selected']) {
      gone.clear()
      await page.goto(`${base}/artifacts?folder=nested&id=sample`)
      await column.getByRole('option', { name: /sample.txt/, selected: true }).waitFor()
      if (row === 'ringed') {
        await preview.press('Escape')
        await page.waitForURL(url => url.search === '?folder=nested')
      } else await column.focus()
      await column.and(page.locator(':focus')).waitFor({ timeout: 2000 })
      await page.keyboard.down('Meta')
      await page.keyboard.down('Backspace')
      await page.getByRole('button', { name: 'undo', exact: true }).waitFor({ timeout: 3000 }).catch(() => {})
      // After the first move the next row is current: each later keydown of the held key is a repeat.
      for (let n = 0; n < 6; n += 1) {
        await page.waitForTimeout(60)
        await page.keyboard.down('Backspace')
      }
      await page.waitForTimeout(500)
      await page.keyboard.up('Backspace')
      await page.keyboard.up('Meta')
      assert.deepEqual(writes, ['DELETE /artifacts/api/files/sample'], `${engine}: a held ⌘⌫ on the ${row} row sends one move to Trash`)
      writes.length = 0
      console.log(`ok ${engine}: a held ⌘⌫ on the ${row} row moves one file`)
    }
    await page.unroute('**/artifacts/api/files/*', held)
    gone.clear()

    // NM-130: a folder made from the new folder popover takes focus in its Finder column, by keyboard and by mouse.
    await page.route('**/artifacts/api/folders', async (route) => {
      const { name, parent_id } = route.request().postDataJSON()
      const made = { id: `made-${folders.length}`, name, parent_id, created_at }
      folders.push(made)
      await route.fulfill({ json: made })
    })
    for (const mode of ['keyboard', 'mouse']) {
      await page.goto(`${base}/artifacts?folder=parent`)
      const column = page.getByRole('listbox', { name: 'parent', exact: true })
      await column.getByRole('option', { name: 'nested' }).waitFor()
      const trigger = page.getByRole('button', { name: 'new folder', exact: true })
      const form = page.getByRole('dialog', { name: 'new folder', exact: true })
      const name = `ux-test-${mode}`
      if (mode === 'keyboard') await trigger.press('Enter')
      else await trigger.click()
      await form.getByRole('textbox', { name: 'folder name' }).and(page.locator(':focus')).waitFor({ timeout: 2000 })
      await page.keyboard.type(name)
      if (mode === 'keyboard') await page.keyboard.press('Enter')
      else await form.getByRole('button', { name: 'create folder', exact: true }).click()
      await form.waitFor({ state: 'hidden' })
      await column.getByRole('option', { name, selected: true }).waitFor()
      const inColumn = await page.waitForFunction((node) => node.contains(document.activeElement), await column.elementHandle(), { timeout: 2000 })
        .then(() => 'column', () => page.evaluate(() => document.activeElement?.tagName))
      assert.equal(inColumn, 'column', `${engine} ${mode}: focus after creating a folder (active: ${inColumn})`)
      console.log(`ok ${engine} ${mode}: a new folder takes focus in its column`)
    }

    // NM-130: in the list view, a new folder sorted below the visible rows takes focus and is scrolled into view.
    for (let i = 0; i < 60; i++) folders.push({ id: `bulk-${i}`, name: `bulk-${String(i).padStart(2, '0')}`, parent_id: 'parent', created_at })
    await page.setViewportSize({ width: 1000, height: 800 })
    for (const mode of ['keyboard', 'mouse']) {
      await page.goto(`${base}/artifacts?folder=parent`)
      const list = page.locator('.list-column')
      await list.locator('a[data-id="folder-bulk-0"]').waitFor()
      const trigger = page.getByRole('button', { name: 'new folder', exact: true })
      const form = page.getByRole('dialog', { name: 'new folder', exact: true })
      if (mode === 'keyboard') await trigger.press('Enter')
      else await trigger.click()
      await form.getByRole('textbox', { name: 'folder name' }).and(page.locator(':focus')).waitFor({ timeout: 2000 })
      await page.keyboard.type(`zzz-${mode}`)
      if (mode === 'keyboard') await page.keyboard.press('Enter')
      else await form.getByRole('button', { name: 'create folder', exact: true }).click()
      await form.waitFor({ state: 'hidden' })
      const row = list.getByRole('link', { name: new RegExp(`zzz-${mode}`) })
      await row.and(page.locator(':focus')).waitFor({ timeout: 2000 })
      // The row scrolls into view after it takes focus: wait for it, then report where it is.
      await page.waitForFunction((node) => {
        const box = node.getBoundingClientRect(), view = node.closest('.list-column').getBoundingClientRect()
        return box.top >= view.top && box.bottom <= view.bottom
      }, await row.elementHandle(), { timeout: 2000 }).catch(() => {})
      const seen = await row.evaluate((node) => {
        const box = node.getBoundingClientRect(), view = node.closest('.list-column').getBoundingClientRect()
        return box.top >= view.top && box.bottom <= view.bottom ? 'in view' : `row ${Math.round(box.top)}-${Math.round(box.bottom)}, list ${Math.round(view.top)}-${Math.round(view.bottom)}`
      })
      assert.equal(seen, 'in view', `${engine} ${mode}: the new folder row in the list view is not scrolled into view`)
      console.log(`ok ${engine} ${mode}: a new folder in the list view is focused and in view`)
    }
    await page.setViewportSize({ width: 1440, height: 900 })
    folders.splice(2)

    // NM-157 item 3: folder rename closes promptly after optimistic acceptance, rolls back once with
    // draft recovery on delayed refusal, reconciles once, and blocks duplicate submits.
    {
      let storedNested = { ...folders[1] }
      let renameGate = null
      let patchCount = 0
      const reconcileReads = { parent: 0, nested: 0 }
      let countReconciles = false
      const renameRoute = async (route) => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.pathname === '/artifacts/api/folders/nested' && request.method() === 'PATCH') {
          patchCount++
          const reply = await renameGate.promise
          return route.fulfill(reply)
        }
        if (url.pathname === '/artifacts/api/files' && request.method() === 'GET') {
          const folder = url.searchParams.get('folder') || null
          if (countReconciles && (folder === 'parent' || folder === 'nested')) reconcileReads[folder]++
          const currentFolders = [folders[0], storedNested]
          const depth = currentFolders.findIndex(({ id }) => id === folder) + 1
          const items = folder === file.folder_id ? [file] : []
          return route.fulfill({ json: { path: currentFolders.slice(0, depth), folders: currentFolders.filter(({ parent_id }) => parent_id === folder), folder_total: currentFolders.filter(({ parent_id }) => parent_id === folder).length, items, total: items.length } })
        }
        return route.fallback()
      }
      await page.route('**/artifacts/api/**', renameRoute)
      try {
        // 1. Delayed refusal: closes promptly before PATCH resolves, rolls back once, reconciles once,
        //    and shows one actionable notice that reopens the same preserved draft.
        await page.goto(`${base}/artifacts?folder=nested`)
        const crumb = page.locator('.crumbs [aria-current=page]')
        await crumb.getByText('nested', { exact: true }).waitFor()
        await folderActions.click()
        await rename.click()
        const dialog = page.getByRole('dialog', { name: 'rename nested', exact: true })
        const input = dialog.getByRole('textbox', { name: 'folder name' })
        await input.fill('draft nested')
        patchCount = 0
        reconcileReads.parent = 0
        reconcileReads.nested = 0
        countReconciles = false
        renameGate = Promise.withResolvers()
        await dialog.getByRole('button', { name: 'save', exact: true }).click()
        await crumb.getByText('draft nested', { exact: true }).waitFor({ timeout: 1000 })
        await dialog.waitFor({ state: 'detached', timeout: 800 })
        assert.equal(patchCount, 1, `${engine}: delayed refusal sends one PATCH`)
        countReconciles = true
        const refusedParent = page.waitForResponse(res => res.request().method() === 'GET' && res.url().includes('/artifacts/api/files?folder=parent'))
        const refusedNested = page.waitForResponse(res => res.request().method() === 'GET' && res.url().includes('/artifacts/api/files?folder=nested'))
        renameGate.resolve({ status: 400, json: { detail: 'rename refused' } })
        await Promise.all([refusedParent, refusedNested])
        await crumb.getByText('nested', { exact: true }).waitFor()
        const refusalNotice = page.locator('[data-sonner-toast]:visible').filter({ hasText: 'rename refused' })
        await refusalNotice.waitFor()
        assert.equal(await refusalNotice.count(), 1, `${engine}: delayed refusal shows one actionable notice`)
        await page.waitForTimeout(100)
        assert.deepEqual(reconcileReads, { parent: 1, nested: 1 }, `${engine}: delayed refusal reconciles each affected listing once`)
        await refusalNotice.getByRole('button', { name: 'retry', exact: true }).click()
        await dialog.waitFor()
        await input.and(page.locator(':focus')).waitFor({ timeout: 2000 })
        await dialog.getByText('rename refused').waitFor()
        assert.equal(await input.inputValue(), 'draft nested', `${engine}: retry notice reopens the preserved draft`)
        console.log(`ok ${engine}: delayed folder rename refusal closes promptly, rolls back once, reconciles once, and recovers draft`)

        // 2. Delayed success + duplicate submit blocked + one reconciliation + draft cleared.
        await input.fill('renamed nested')
        patchCount = 0
        reconcileReads.parent = 0
        reconcileReads.nested = 0
        countReconciles = false
        renameGate = Promise.withResolvers()
        await dialog.getByRole('button', { name: 'save', exact: true }).evaluate((button) => {
          for (const detail of [1, 2]) {
            button.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, composed: true, isPrimary: true }))
            button.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, composed: true, isPrimary: true }))
            button.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, composed: true, detail }))
          }
        })
        await crumb.getByText('renamed nested', { exact: true }).waitFor({ timeout: 1000 })
        await dialog.waitFor({ state: 'detached', timeout: 800 })
        assert.equal(patchCount, 1, `${engine}: duplicate submit remains blocked (one PATCH)`)
        const renamedActions = page.getByRole('button', { name: 'renamed nested folder actions', exact: true })
        await renamedActions.click()
        await page.getByRole('menu', { name: 'renamed nested folder actions', exact: true }).getByRole('menuitem', { name: 'rename', exact: true }).click()
        const inFlightDialog = page.getByRole('dialog', { name: 'rename renamed nested', exact: true })
        await inFlightDialog.waitFor()
        assert.equal(await inFlightDialog.getByRole('button', { name: 'save', exact: true }).isDisabled(), true, `${engine}: save stays disabled while folder rename is in flight`)
        await page.keyboard.press('Escape')
        await inFlightDialog.waitFor({ state: 'detached' })
        assert.equal(patchCount, 1, `${engine}: in-flight reopen sends no duplicate PATCH`)

        countReconciles = true
        const savedParent = page.waitForResponse(res => res.request().method() === 'GET' && res.url().includes('/artifacts/api/files?folder=parent'))
        const savedNested = page.waitForResponse(res => res.request().method() === 'GET' && res.url().includes('/artifacts/api/files?folder=nested'))
        storedNested = { ...storedNested, name: 'renamed nested' }
        renameGate.resolve({ status: 200, json: storedNested })
        await Promise.all([savedParent, savedNested])
        await page.waitForTimeout(100)
        assert.equal(patchCount, 1, `${engine}: delayed success sends one PATCH`)
        assert.deepEqual(reconcileReads, { parent: 1, nested: 1 }, `${engine}: delayed success reconciles each affected listing once`)
        await crumb.getByText('renamed nested', { exact: true }).waitFor()
        await renamedActions.click()
        await page.getByRole('menu', { name: 'renamed nested folder actions', exact: true }).getByRole('menuitem', { name: 'rename', exact: true }).click()
        await inFlightDialog.waitFor()
        assert.equal(await inFlightDialog.getByRole('textbox', { name: 'folder name' }).inputValue(), 'renamed nested', `${engine}: draft cleared on success`)
        await page.keyboard.press('Escape')
        await inFlightDialog.waitFor({ state: 'detached' })
        console.log(`ok ${engine}: delayed folder rename success closes promptly, blocks duplicate submit, reconciles once, and clears draft`)
      } finally {
        renameGate?.resolve({ status: 500, json: {} })
        await page.unroute('**/artifacts/api/**', renameRoute)
      }
    }
  } finally { await browser.close() }
}
} finally { await server?.close() }

assert.deepEqual(focusFailures, [], 'Menu focus entry must move document.activeElement to the expected target')
