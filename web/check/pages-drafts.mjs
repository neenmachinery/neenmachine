// Focused Pages regression, against worktree Vite and isolated browser responses.
import assert from 'node:assert/strict'
import { settledExit } from './settled-overlay.mjs'
import { chromium, webkit } from 'playwright'

const [base, evidence] = process.argv.slice(2)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of [1440, 390]) {
      const phone = width < 500
      const page = await browser.newPage({ viewport: { width, height: 850 }, isMobile: phone, hasTouch: phone, colorScheme: 'light', serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      const errors = []
      const writes = []
      page.on('pageerror', error => errors.push(error.message))
      page.on('dialog', dialog => dialog.accept())
      await page.route('**/api/**', route => {
        const method = route.request().method()
        if (method !== 'GET') writes.push(method)
        return route.fulfill({ json: new URL(route.request().url()).pathname === '/artifacts/api/pages' ? [] : { services: [] } })
      })
      const dialog = page.getByRole('dialog', { name: 'publish page', exact: true })
      const button = name => dialog.getByRole('button', { name, exact: true })
      const open = () => page.getByRole('button', { name: 'publish page', exact: true }).click()
      const reselection = 'reselect fixture.html. the draft saved its name, not the file.'
      const title = dialog.getByRole('textbox', { name: 'title (optional)', exact: true })
      const setFile = () => dialog.locator('input[type=file]').setInputFiles({ name: 'fixture.html', mimeType: 'text/html', buffer: Buffer.from('<p>bytes are not metadata</p>') })
      // An in-app entry before /pages, so browser back is a navigation the draft blocker sees.
      await page.goto(base + '/')
      await page.evaluate(() => document.querySelector('a[href="/pages"]').click())
      await page.getByText(/no published pages yet/).waitFor()
      await open()
      await setFile()
      await button('continue').click()
      await title.fill('restored page title')
      const firstPublication = await dialog.elementHandle()
      await button('close and keep draft').click()
      await settledExit(page, firstPublication)
      // A kept draft shows on the page: the publish button resumes it.
      await page.getByRole('button', { name: 'resume draft', exact: true }).waitFor()
      await page.reload()
      await page.getByRole('button', { name: 'resume draft', exact: true }).click()
      await dialog.getByText(reselection, { exact: true }).waitFor()
      assert.equal(await button('continue').isEnabled(), false)
      const record = await page.evaluate(() => JSON.parse(sessionStorage.getItem('nm:publication:["/pages","new"]')))
      assert.deepEqual(Object.keys(record).sort(), ['kind', 'name', 'savedAt', 'source', 'step', 'title', 'version'])
      assert.equal(record.step, 2)
      assert.equal(record.title, 'restored page title')
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width)
      if (evidence) await page.screenshot({ path: `${evidence}/${engine}-${width}-pages-reselect.png` })
      await setFile()
      await button('continue').click()
      assert.equal(await title.inputValue(), 'restored page title')
      await page.goBack()
      const leave = page.getByRole('dialog', { name: 'leave this draft?' })
      const guard = await leave.elementHandle()
      await leave.getByRole('button', { name: 'keep editing', exact: true }).click()
      await settledExit(page, guard)
      assert.equal(await title.inputValue(), 'restored page title')
      // Proceed through the same blocked POP. The source dialog must not steal
      // focus from the destination, and Forward must still reach the kept draft.
      const publication = await dialog.elementHandle()
      await page.goBack()
      const proceeding = await leave.elementHandle()
      await leave.getByRole('button', { name: 'leave and keep draft', exact: true }).click()
      await settledExit(page, proceeding)
      await settledExit(page, publication)
      await page.waitForURL(base + '/')
      await page.getByRole('heading', { name: 'home', exact: true }).and(page.locator(':focus')).waitFor()
      await page.goForward()
      await page.waitForURL(base + '/pages')
      await page.getByRole('button', { name: 'resume draft', exact: true }).click()
      await setFile()
      await button('continue').click()
      assert.equal(await title.inputValue(), 'restored page title')
      await button('back').click()
      await button('discard draft').click()
      await dialog.getByRole('heading', { name: 'choose the source' }).waitFor()
      assert.deepEqual(await page.evaluate(() => Object.keys(sessionStorage).filter(key => key.startsWith('nm:'))), [])
      assert.deepEqual(errors, [])
      assert.deepEqual(writes, [])
      console.log(`${engine}/${width}/light: metadata, file reselection, keep editing, proceed through Back/Forward, discard and no overflow passed`)
      await page.close()
    }
  } finally { await browser.close() }
}
