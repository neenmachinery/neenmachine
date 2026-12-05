// Local browser regression check against Vite preview (see header-width.mjs for Playwright setup).
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const project = '/tasks?view=projects&id=new'
const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of [1440, 390]) {
      const phone = width === 390
      const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 }, hasTouch: phone, isMobile: phone, serviceWorkers: 'block' })
      const writes = []
      await page.route('**/api/**', route => {
        const request = route.request()
        if (request.method() !== 'GET') {
          writes.push(request.method())
          return route.abort()
        }
        const path = new URL(request.url()).pathname
        if (path === '/tasks/api/tickets') return route.fulfill({ json: { items: [], next_cursor: null, has_more: false } })
        if (path === '/tasks/api/changes') return route.fulfill({ json: { items: [], next_cursor: 0, has_more: false, reset_required: false } })
        return route.fulfill({ json: { items: [], total: 0, limit: 50, offset: 0, services: [] } })
      })
      for (const [source, name] of [['/tasks', 'new project'], ['/tasks?id=new', 'create a project']]) {
        for (const key of [false, true]) {
          await page.goto(base + '/tasks')
          if (source !== '/tasks') await page.getByRole('button', { name: 'new ticket', exact: true }).click()
          await page.waitForURL(base + source)
          const opener = page.getByRole('link', { name, exact: true })
          const form = page.getByRole('heading', { name: 'new project', exact: true })
          assert.equal(await opener.getAttribute('href'), project)
          if (key) await opener.press('Enter')
          else if (phone) await opener.tap()
          else await opener.click()
          await page.waitForURL(base + project)
          await form.waitFor()
          for (const [action, url, target] of [
            ['Back', source, opener],
            ['Forward', project, phone ? page.getByRole('region', { name: 'new project' }) : page.getByRole('textbox', { name: 'key', exact: true })],
          ]) {
            if (action === 'Back') await page.goBack()
            else await page.goForward()
            await page.waitForURL(base + url)
            await target.waitFor()
            const focus = await target.evaluate(async node => {
              await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
              const active = document.activeElement
              return active === node ? 'expected' : `${active.tagName} ${active.getAttribute('aria-label') ?? active.id ?? ''}`.trim()
            })
            const label = `${engine}/${width} ${key ? 'Enter' : 'pointer'}: ${action} from ${name}`
            if (focus !== 'expected') failures.push(`${label} should focus ${action === 'Back' ? name : 'the project form'}; got ${focus}`)
          }
        }
      }
      assert.deepEqual(writes, [])
      await page.close()
    }
  } finally {
    await browser.close()
  }
}
assert.equal(failures.join('\n'), '', 'history must restore focus to the action or to the form it opened')
