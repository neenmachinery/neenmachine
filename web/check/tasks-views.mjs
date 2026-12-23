// Run against worktree Vite and an isolated loopback tasks service with fresh NM_DATA_DIR.
// node check/tasks-views.mjs http://127.0.0.1:<vite> http://127.0.0.1:<scratch-tasks> [screenshot-dir]
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'

const [base, service, evidence] = process.argv.slice(2)
for (const origin of [base, service]) assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/)
const tk = (...args) => JSON.parse(execFileSync('python3', [fileURLToPath(new URL('../public/tasks/cli', import.meta.url)),
  '--server', service, '--as', 'saved-view-browser-check', '--json', ...args], { encoding: 'utf8', timeout: 5000 }))
const run = randomUUID().slice(0, 8)

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [width, touch, colorScheme] of [[1440, false, 'light'], [1440, true, 'dark'], [390, true, 'light'], [320, true, 'dark']]) {
      const mode = `${engine}-${width}-${touch ? 'touch' : 'keyboard'}-${colorScheme}`
      const page = await browser.newPage({ viewport: { width, height: 850 }, hasTouch: touch, colorScheme, serviceWorkers: 'block' })
      const minimum = touch ? 44 : 40
      const press = locator => touch ? locator.tap() : locator.click()
      const name = `web ${run} ${mode}`
      const long = `tk ${run} ${engine} ${width} ${'long'.repeat(16)}`
      const traffic = []
      const errors = []
      page.on('pageerror', error => errors.push(error.message))
      page.setDefaultTimeout(6000)
      await page.route('**/api/services', route => route.fulfill({ json: { services: [] } }))
      await page.route('**/tasks/api/**', async route => {
        const partial = new URL(route.request().url())
        assert.equal(partial.origin, base)
        const method = route.request().method()
        const payload = route.request().postData()
        // Forward to the scratch service; give its request guard the loopback proxy's origin.
        const response = await fetch(`${service}${partial.pathname}${partial.search}`, {
          method, body: payload ?? undefined, redirect: 'error', signal: AbortSignal.timeout(4000),
          headers: { Origin: service, ...(payload && { 'Content-Type': 'application/json' }) },
        })
        const json = response.status === 204 ? null : await response.json()
        traffic.push({ method, path: partial.pathname, params: partial.searchParams, status: response.status, json })
        await route.fulfill({ status: response.status, ...(json !== null && { json }) })
      })
      const trigger = page.getByRole('button', { name: /^view:/ })
      const menu = page.getByRole('menu', { name: 'ticket views', exact: true })
      const item = name => page.getByRole('menuitem', { name, exact: true })
      const dialog = name => page.getByRole('dialog', { name, exact: true })
      const focused = locator => locator.and(page.locator(':focus')).waitFor().catch(async error => { console.error(mode, await page.evaluate(() => document.activeElement.outerHTML.slice(0, 350)), page.url()); throw error })
      const overflow = async () => assert.equal(await page.evaluate(() => Math.max(document.body.scrollWidth, document.documentElement.scrollWidth)), width)
      const target = async locator => {
        await locator.scrollIntoViewIfNeeded()
        const { w, h, hit } = await locator.evaluate(node => {
          const { x, y, width: w, height: h } = node.getBoundingClientRect()
          return { w, h, hit: [y + 2, y + h - 2].every(py => node.contains(document.elementFromPoint(x + w / 2, py))) }
        })
        assert.ok(w >= minimum && h >= minimum && hit, `${mode} ${await locator.textContent()}: ${w}×${h}, hit: ${hit}`)
        return h
      }
      const open = async () => { await press(trigger); await menu.waitFor() }
      const choose = async (view, action) => { await press(item(view)); await press(item(action)) }
      const shot = async label => { if (evidence) await page.screenshot({ path: `${evidence}/${mode}-${label}.png` }) }
      const matches = (url, path) => url.pathname + url.search === path

      const initialPoll = page.waitForResponse(response => new URL(response.url()).pathname.endsWith('/changes') && new URL(response.url()).searchParams.has('after'))
      const initialQueue = page.waitForResponse(`${base}/tasks/api/tickets?view=active&limit=50`)
      await page.goto(`${base}/tasks`)
      await Promise.all([initialPoll, initialQueue])
      const heights = [await target(trigger)]
      await overflow()
      if (!touch) {
        await trigger.focus()
        await page.keyboard.press('ArrowDown')
        await focused(item('active'))
        await page.keyboard.press('ArrowDown')
        await focused(item('history'))
        await page.keyboard.press('Escape')
        await focused(trigger)
      }
      await open()
      await shot('menu')
      for (const [label, url, request] of [
        ['history', '/tasks?view=history', 'view=history'], ['all', '/tasks?view=tickets', 'limit=50'],
        ['unassigned arc', '/tasks?view=tickets&arc=none', 'arc=none'],
        ['recently done', '/tasks?view=active&status=done%2Ccanceled', 'status=done%2Ccanceled&view=active'],
        ['active', '/tasks?view=active', 'view=active'],
      ]) {
        const expected = new URLSearchParams(request)
        if (!expected.has('limit')) expected.set('limit', '50')
        // Active was already read when the page opened.
        const read = label !== 'active' && page.waitForResponse(response => {
          const u = new URL(response.url())
          u.searchParams.sort(); expected.sort()
          return u.pathname === '/tasks/api/tickets' && u.searchParams.toString() === expected.toString()
        })
        heights.push(await target(item(label)))
        await press(item(label))
        await page.waitForURL(urlNow => matches(urlNow, url))
        await read
        await focused(trigger)
        if (label !== 'active') await open()
      }

      await open()
      const createdByTk = tk('view', 'create', long, '--view', 'history', '--label', 'repair')
      await item(long).waitFor()
      const polls = traffic.filter(entry => entry.path.endsWith('/changes'))
      assert.ok(polls.at(-1).json.items.some(change => change.entity_type === 'view' && change.entity_id === createdByTk.id),
        `${mode}: visible after the poll that carried the external write`)
      assert.equal(await item(long).locator('.choice-value').evaluate(node => node.scrollWidth > node.clientWidth), true)
      heights.push(await target(item(long)))
      await shot('truncated')
      if (!touch) {
        // Reach the long name through Base UI's typeahead, then use nested-menu arrows.
        await page.keyboard.type(long.slice(0, 11))
        await focused(item(long))
        await page.keyboard.press('ArrowRight')
        await focused(item('open view'))
      } else await press(item(long))
      const submenu = page.getByRole('menu', { name: long, exact: true })
      await submenu.getByText(long, { exact: true }).waitFor()
      assert.equal(await submenu.locator('.tasks-view-full-name').evaluate(node => node.scrollWidth <= node.clientWidth), true)
      heights.push(await target(item('open view')), await target(item('rename view')), await target(item('delete view')))
      await overflow()
      await shot('full-name')
      if (!touch) {
        await page.keyboard.press('Escape')
        await focused(item(long))
        await page.keyboard.press('ArrowRight')
        await focused(item('open view'))
        await page.keyboard.press('Enter')
      } else await press(item('open view'))
      await page.waitForURL(url => matches(url, createdByTk.url))
      await focused(trigger)

      const viewReads = () => traffic.filter(entry => entry.method === 'GET' && entry.path === '/tasks/api/views').length
      const beforeReturn = viewReads()
      const documentStart = await page.evaluate(() => performance.timeOrigin)
      await press(page.locator('a.brand'))
      await page.waitForURL(`${base}/`)
      await trigger.waitFor({ state: 'detached' })
      const whileAway = tk('view', 'edit', createdByTk.id, '--name', `${name} while away`)
      await page.goBack()
      await page.waitForURL(url => matches(url, createdByTk.url))
      assert.equal(await page.evaluate(() => performance.timeOrigin), documentStart, `${mode}: same document and cache`)
      await open()
      await item(whileAway.name).waitFor()
      assert.equal(await item(long).count(), 0)
      assert.equal(viewReads(), beforeReturn + 1, `${mode}: one saved-view read on return`)
      // A press on the trigger of the open menu lands on the menu's dismiss layer, which closes it.
      const box = await trigger.boundingBox()
      await (touch ? page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2) : page.mouse.click(box.x + box.width / 2, box.y + box.height / 2))
      await menu.waitFor({ state: 'hidden' })
      tk('view', 'edit', createdByTk.id, '--name', long)

      const duplicates = page.waitForResponse(response => {
        const url = new URL(response.url())
        return url.pathname === '/tasks/api/tickets' && url.searchParams.getAll('label').join(',') === 'alpha,alpha'
      })
      // Open the shared disclosure before editing the labels.
      await press(page.getByRole('button', { name: /^filters/ }))
      const labels = page.getByRole('searchbox', { name: 'label', exact: true })
      await labels.fill('alpha, alpha')
      await labels.press('Enter')
      await duplicates
      await page.waitForURL(url => url.searchParams.getAll('label').join(',') === 'alpha,alpha')
      assert.deepEqual(new URL(page.url()).searchParams.getAll('label'), ['alpha', 'alpha'])
      await page.goto(`${base}/tasks?view=active&arc=none&status=todo%2Cdone&priority=high&label=bug&label=ux&q=a+b`)
      await open()
      heights.push(await target(item('save current filters')))
      await press(item('save current filters'))
      const save = dialog('save view')
      const field = save.getByRole('textbox', { name: 'name', exact: true })
      await focused(field)
      heights.push(await target(field), await target(save.getByRole('button', { name: 'cancel' })))
      await field.fill(long)
      await press(save.getByRole('button', { name: 'save view', exact: true }))
      await save.getByRole('alert').getByText(`a view named ${long} already exists; choose another name.`).waitFor()
      assert.equal(await field.inputValue(), long)
      await field.fill(name)
      await press(save.getByRole('button', { name: 'save view', exact: true }))
      await save.waitFor({ state: 'hidden' })
      await focused(trigger)
      const createdByWeb = tk('view', 'show', name)
      assert.equal(createdByWeb.version, 1)
      assert.equal(createdByWeb.url, '/tasks?view=active&status=todo%2Cdone&priority=high&label=bug&label=ux&arc=none&q=a+b')
      assert.deepEqual(createdByWeb.filter.label, ['bug', 'ux'])
      assert.ok(traffic.some(({ path, params }) => path.endsWith('/tickets') && params.getAll('label').join(',') === 'bug,ux'))

      await open()
      await choose(name, 'rename view')
      const rename = dialog('rename view')
      const renameField = rename.getByRole('textbox', { name: 'name' })
      await focused(renameField)
      await renameField.fill(`${name} renamed`)
      await press(rename.getByRole('button', { name: 'rename view', exact: true }))
      await rename.waitFor({ state: 'hidden' })
      await focused(trigger)
      const renamed = tk('view', 'show', createdByWeb.id)
      assert.equal(renamed.name, `${name} renamed`)
      assert.equal(renamed.version, 2)
      assert.equal(renamed.url, createdByWeb.url)
      await open()
      await choose(renamed.name, 'rename view')
      await renameField.fill(`${name} draft`)
      const current = tk('view', 'edit', renamed.id, '--name', `${name} from tk`)
      await press(rename.getByRole('button', { name: 'rename view', exact: true }))
      const refusal = rename.getByRole('alert')
      await refusal.waitFor()
      assert.match(await refusal.textContent(), /changed since you read it; fetch the current resource before retrying\./)
      assert.ok((await refusal.textContent()).includes(`current name: “${current.name}” (version 3).`))
      assert.equal(await renameField.inputValue(), `${name} draft`)
      assert.ok(await rename.getByRole('button', { name: 'rename view', exact: true }).isDisabled())
      await shot('stale')
      if (touch) await press(rename.getByRole('button', { name: 'cancel' }))
      else await page.keyboard.press('Escape')
      await rename.waitFor({ state: 'hidden' })
      await focused(trigger)

      await open()
      await choose(current.name, 'delete view')
      const remove = dialog('delete saved view')
      const confirm = remove.getByRole('button', { name: 'delete saved view', exact: true })
      await focused(remove.getByRole('button', { name: 'cancel' }))
      await remove.getByText(`permanently delete “${current.name}”? this removes only the saved view. tickets are unchanged.`, { exact: true }).waitFor()
      heights.push(await target(confirm))
      await overflow()
      await shot('delete')
      await press(confirm)
      await remove.waitFor({ state: 'hidden' })
      await focused(trigger)
      assert.ok(traffic.some(entry => entry.method === 'DELETE' && entry.path.endsWith(`/views/${renamed.id}`) && entry.params.get('version') === '3' && entry.status === 204))
      assert.equal((await fetch(`${service}/tasks/api/views/${renamed.id}`)).status, 404)
      await open()
      assert.equal(await item(current.name).count(), 0)
      assert.deepEqual(errors, [])
      tk('view', 'delete', createdByTk.id)
      await page.close()
      console.log(`${mode}: built-ins, feed→view, away→tk rename→return (one read), canonical URL, web→tk, name collisions, stale draft, versioned deletion, escape/focus; min ${Math.min(...heights)}px, no overflow`)
    }
  } finally {
    await browser.close()
  }
}
