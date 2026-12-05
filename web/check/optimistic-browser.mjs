// Run against Vite preview with the local service worker blocked.
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
const audit = { created_at: '2026-12-02T00:00:00Z', updated_at: '2026-12-02T00:00:00Z', created_by: { name: 'test', login: null }, updated_by: { name: 'test', login: null } }
const project = { id: '0'.repeat(32), key: 'NM', name: 'test project' }
const sample = { ...audit, id: '1'.repeat(32), key: 'NM-1', title: 'sample ticket', number: 1, project,
  status: 'todo', version: 1, priority: 'none', arc: null, labels: [], links: [], body: '', comment_count: 0 }
const folder = { id: 'target', name: 'target folder', created_at: audit.created_at, parent_id: null }
const file = { id: 'file', folder_id: null, name: 'sample.txt', kind: 'text', size: 7, mime: 'text/plain', sha256: 'a'.repeat(64),
  created_at: audit.created_at, raw_url: '/artifacts/api/files/file/raw', download_url: '/artifacts/api/files/file/raw?download=1' }
const list = (items = []) => ({ items, total: items.length, limit: 50, offset: 0 })
const target = `${base}/tasks?id=NM-1`
const status = (page) => page.locator('.tasks-panel .tasks-controls').getByRole('button').first()
const engines = { chromium, webkit }

for (const [engine, browserType] of Object.entries(engines)) {
  const browser = await browserType.launch()
  try {
    for (const [width, height, colorScheme] of [[1440, 900, 'light'], [1440, 900, 'dark'], [390, 844, 'light'], [390, 844, 'dark']]) {
      const context = await browser.newContext({ viewport: { width, height }, colorScheme, serviceWorkers: 'block' })
      let stored = { ...sample }
      let storedFile = { ...file }
      let storedFolder = { ...folder }
      let response = null
      let commentResponse = null
      let moveResponse = null
      let renameResponse = null
      const pageErrors = []
      const gate = () => Promise.withResolvers()
      await context.route('**/api/**', async (route) => {
        const url = new URL(route.request().url())
        const path = url.pathname
        if (path === '/artifacts/api/files/file/raw') return route.fulfill({ body: 'sample\n', contentType: 'text/plain' })
        if (path === '/artifacts/api/files/file') {
          if (route.request().method() !== 'PATCH') return route.fulfill({ json: storedFile })
          await moveResponse?.promise
          storedFile = { ...storedFile, folder_id: route.request().postDataJSON().folder_id }
          return route.fulfill({ json: storedFile })
        }
        if (path === '/artifacts/api/folders/target') {
          const json = await renameResponse.promise
          return route.fulfill(json)
        }
        if (path === '/artifacts/api/files') {
          const here = url.searchParams.get('folder') || null
          const items = storedFile.folder_id === here ? [storedFile] : []
          return route.fulfill({ json: { items, total: items.length, folders: here ? [] : [storedFolder], path: here ? [storedFolder] : [] } })
        }
        if (path === '/artifacts/api/limits') return route.fulfill({ json: { max_bytes: 1024 } })
        if (path === '/tasks/api/tickets') return route.fulfill({ json: { items: [stored], next_cursor: null, has_more: false } })
        if (path === '/tasks/api/changes') return route.fulfill({ json: { items: [], next_cursor: 0, has_more: false, reset_required: false } })
        if (path === '/tasks/api/tickets/NM-1/comments') {
          if (route.request().method() === 'POST') {
            await commentResponse.promise
            return route.fulfill({ status: 400, json: { detail: 'test comment refusal' } })
          }
          return route.fulfill({ json: list() })
        }
        if (path === '/tasks/api/tickets/NM-1') {
          if (route.request().method() !== 'PATCH') return route.fulfill({ json: stored })
          const body = route.request().postDataJSON()
          const result = await response.promise
          assert.equal(body.version, result.expectedVersion)
          if (result.status === 409) return route.fulfill({ status: 409, json: { code: 'stale_update', current: stored } })
          if (result.status >= 400) return route.fulfill({ status: result.status, json: { detail: 'test refusal' } })
          stored = { ...stored, ...body, version: stored.version + 1 }
          return route.fulfill({ json: stored })
        }
        if (path === '/api/services') return route.fulfill({ json: { services: [], checked_at: audit.created_at } })
        return route.fulfill({ json: list() })
      })
      try {
        const stale = await context.newPage()
        context.setDefaultTimeout(5000)
        const page = await context.newPage()
        for (const tab of [stale, page]) tab.on('pageerror', (error) => pageErrors.push(error.message))
        await stale.goto(target)
        await status(stale).getByText('todo', { exact: true }).waitFor()
        await page.goto(target)
        await status(page).getByText('todo', { exact: true }).waitFor()
        response = gate()
        await status(page).click()
        const choice = page.getByRole('option', { name: 'in progress', exact: true })
        await choice.evaluate((node) => {
          const start = performance.now()
          const control = document.querySelector('.tasks-panel .tasks-controls button')
          const record = () => {
            if (!control?.textContent?.includes('in progress')) return false
            window.optimisticMs = performance.now() - start
            return true
          }
          const observer = new MutationObserver(() => { if (record()) observer.disconnect() })
          observer.observe(control, { subtree: true, childList: true, characterData: true })
          node.click()
        })
        const elapsed = await page.waitForFunction(() => window.optimisticMs, null, { timeout: 1000 })
          .then((elapsed) => elapsed.jsonValue(), () => Infinity)
        assert.ok(elapsed < 100, `status is visible in <100 ms before the PATCH response; measured ${elapsed} ms`)
        assert.equal(await status(page).evaluate((node) => document.activeElement === node), true)
        response.resolve({ status: 200, expectedVersion: 1 })
        await page.waitForResponse((res) => res.request().method() === 'GET' && res.url().endsWith('/tickets/NM-1'))
        // Real tabs, separate Query stores. Drive each event independently of window-manager behavior in headless mode.
        await stale.evaluate(() => { Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' }); window.dispatchEvent(new Event('focus')) })
        assert.match(await status(stale).innerText(), /todo/)
        await stale.evaluate(() => { Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' }); document.dispatchEvent(new Event('visibilitychange')) })
        await status(stale).getByText('in progress', { exact: true }).waitFor()
        stored = { ...stored, status: 'backlog', version: 3 }
        await stale.evaluate(() => window.dispatchEvent(new Event('focus')))
        await status(stale).getByText('backlog', { exact: true }).waitFor()

        await page.evaluate(() => window.dispatchEvent(new Event('focus')))
        await status(page).getByText('backlog', { exact: true }).waitFor()
        // Priority used to wait for the server. A rejected edit restores it without losing its control.
        response = gate()
        const priority = page.locator('.tasks-panel .tasks-controls').getByRole('button').nth(1)
        await priority.click()
        await page.getByRole('option', { name: 'urgent', exact: true }).click()
        await priority.getByText('urgent', { exact: true }).waitFor({ timeout: 1000 })
        response.resolve({ status: 400, expectedVersion: 3 })
        await priority.getByText('no priority', { exact: true }).waitFor()
        assert.equal(await priority.evaluate((node) => document.activeElement === node), true)
        assert.match(page.url(), /id=NM-1/)

        commentResponse = gate()
        const comments = page.getByRole('region', { name: 'comments', exact: true })
        const draft = comments.getByRole('textbox', { name: 'comment', exact: true })
        const post = comments.getByRole('button', { name: 'comment', exact: true })
        await draft.fill('unsent comment')
        await post.click()
        await draft.focus()
        const pendingComment = comments.getByRole('article').filter({ hasText: 'unsent comment' })
        await pendingComment.waitFor({ timeout: 1000 })
        commentResponse.resolve()
        await comments.getByText('test comment refusal').waitFor()
        await pendingComment.waitFor({ state: 'detached' })
        assert.equal(await draft.inputValue(), 'unsent comment')
        assert.equal(await draft.evaluate((node) => document.activeElement === node), true)
        assert.equal(await post.isEnabled(), true)
        await page.getByRole('button', { name: 'edit', exact: true }).click()
        await page.getByLabel('title', { exact: true }).fill('unsaved draft')
        await page.locator('select[name=status]').selectOption('done')
        // Edit from version 3 while another tab has already changed it to version 4.
        stored = { ...stored, version: 4, title: 'server title' }
        response = gate()
        await page.getByRole('button', { name: 'save', exact: true }).click()
        await page.getByLabel('title', { exact: true }).focus()
        response.resolve({ status: 409, expectedVersion: 3 })
        await page.getByText('your draft is kept.', { exact: false }).waitFor()
        assert.equal(await page.getByLabel('title', { exact: true }).inputValue(), 'unsaved draft')
        assert.equal(await page.getByLabel('title', { exact: true }).evaluate((node) => document.activeElement === node), true)
        assert.match(page.url(), /id=NM-1/)
        await page.getByRole('button', { name: 'reload current' }).click()
        await page.getByText('show the current ticket').click()
        await page.getByText('server title', { exact: true }).last().waitFor()
        response = gate()
        await page.getByRole('button', { name: 'save', exact: true }).click()
        await page.locator('a.brand').evaluate((link) => link.click())
        await page.waitForURL(`${base}/`)
        response.resolve({ status: 500, expectedVersion: 4 })
        await page.goBack()
        await page.getByLabel('title', { exact: true }).waitFor()
        assert.equal(await page.getByLabel('title', { exact: true }).inputValue(), 'unsaved draft')
        assert.equal(await page.locator('select[name=status]').inputValue(), 'done')
        await page.goForward()
        await page.waitForURL(`${base}/`)
        assert.deepEqual(pageErrors, [])

        if (width === 1440) {
          await page.goto(`${base}/artifacts?folder=target`)
          const source = page.getByRole('listbox', { name: 'artifacts', exact: true })
          const destination = page.getByRole('listbox', { name: 'target folder', exact: true })
          const row = source.getByRole('option', { name: /sample.txt/ })
          await row.waitFor()
          assert.equal(await row.getAttribute('aria-selected'), 'false')
          moveResponse = gate()
          const transfer = await page.evaluateHandle(() => new DataTransfer())
          await row.dispatchEvent('dragstart', { dataTransfer: transfer })
          await source.getByRole('option', { name: 'target folder', exact: true }).dispatchEvent('drop', { dataTransfer: transfer })
          await row.waitFor({ state: 'detached', timeout: 1000 })
          await destination.getByRole('option', { name: /sample.txt/ }).waitFor({ timeout: 1000 })
          const settled = page.waitForResponse((res) => res.request().method() === 'GET' && res.url().endsWith('/artifacts/api/files/file'))
          moveResponse.resolve()
          await settled
          assert.equal(new URL(page.url()).searchParams.has('id'), false)
          console.log(`${engine} ${colorScheme}: unselected drag changed both columns before the PATCH response`)
          storedFile = { ...file }
        }

        await page.goto(`${base}/artifacts/file`)
        const move = async () => {
          await page.getByRole('button', { name: 'file actions' }).click()
          await page.getByRole('button', { name: 'move to folder', exact: true }).click()
        }
        await move()
        await page.getByRole('button', { name: 'target folder' }).click()
        moveResponse = gate()
        await page.getByRole('button', { name: 'move to target folder' }).click()
        await page.locator('.crumbs').getByText('target folder', { exact: true }).waitFor({ timeout: 1000 })
        moveResponse.resolve()
        const undo = page.getByRole('button', { name: 'undo' })
        await undo.waitFor()
        assert.equal(await undo.evaluate((node) => document.activeElement === node), false)
        // Copy completion uses the same shell stack as an actionable undo.
        await page.evaluate(() => { Object.defineProperty(navigator.clipboard, 'writeText', { value: async () => {} }) })
        await page.getByText('use curl', { exact: true }).click()
        const copy = page.getByRole('button', { name: 'copy', exact: true })
        await copy.click()
        await copy.click()
        await page.waitForFunction(() => document.querySelectorAll('[data-sonner-toast]').length === 3)
        assert.equal(await page.locator('[data-sonner-toast]:visible').count(), 2)
        // A second move of this file uses the same domain id, not another undo row.
        await move()
        await page.getByRole('button', { name: 'up one folder' }).click()
        await page.getByRole('button', { name: 'move to artifacts' }).click()
        await page.getByText('moved sample.txt to artifacts.').waitFor({ state: 'attached' })
        await page.getByText('moved sample.txt to target folder.').waitFor({ state: 'detached' })
        await page.mouse.move(width - 1, 1)
        await undo.waitFor()
        assert.equal(await page.getByRole('button', { name: 'undo', includeHidden: true }).count(), 1)
        await undo.hover()
        await page.clock.install()
        await page.clock.fastForward(6100)
        assert.equal(await undo.isVisible(), true, 'hover pauses undo')
        await undo.focus()
        await page.mouse.move(width - 1, 1)
        await page.clock.fastForward(6100)
        assert.equal(await undo.isVisible(), true, 'keyboard focus pauses undo after pointer exit')
        await undo.click()
        await page.locator('.crumbs').getByText('target folder', { exact: true }).waitFor()

        await page.goto(`${base}/artifacts?folder=target`)
        await page.getByRole('button', { name: 'target folder folder actions' }).click()
        await page.getByRole('button', { name: 'rename', exact: true }).click()
        const rename = page.getByRole('dialog', { name: 'rename target folder' })
        const name = rename.getByRole('textbox', { name: 'folder name' })
        await name.fill('draft name')
        renameResponse = gate()
        await rename.getByRole('button', { name: 'save' }).click()
        await page.locator('.crumbs [aria-current=page]').getByText('draft name').waitFor({ timeout: 1000 })
        renameResponse.resolve({ status: 400, json: { detail: 'rename refused' } })
        await rename.getByText('rename refused').waitFor()
        assert.equal(await name.inputValue(), 'draft name')
        await page.locator('.crumbs [aria-current=page]').getByText('target folder').waitFor()
        await page.keyboard.press('Escape')
        assert.deepEqual(pageErrors, [])
        console.log(`${engine} ${width} ${colorScheme}: ${elapsed.toFixed(1)} ms optimistic; focus/visibility, 409, draft history, rename rollback, move/undo pass`)
      } finally {
        response?.resolve({ status: 500, expectedVersion: stored.version })
        moveResponse?.resolve()
        renameResponse?.resolve({ status: 500, json: {} })
        await context.close()
      }
    }
  } finally { await browser.close() }
}
