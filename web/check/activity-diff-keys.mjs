// Local browser check using an existing Playwright installation (see header-width.mjs).
// Run against a GET-only activity origin with a real or copied PR detail:
// node web/check/activity-diff-keys.mjs <origin> <event-id>
// Set ACTIVITY_DIFF_FIXTURE=1 for a local Vite preview with the width gate’s PR fixture.
import assert from 'node:assert/strict'
import { activity, home } from './route-width-fixtures.mjs'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const [origin, id = '247'] = process.argv.slice(2)
const fixture = process.env.ACTIVITY_DIFF_FIXTURE === '1' ? { ...activity, ...home } : null
const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    const writes = []
    await page.route('**/*', route => {
      if (route.request().method() === 'GET') {
        const url = new URL(route.request().url())
        const reply = fixture?.[url.pathname]
        return reply ? route.fulfill({ json: reply }) : route.continue()
      }
      writes.push(route.request().method())
      return route.abort()
    })
    const detailPath = `/activity/api/events/${id}/detail`
    let reply = fixture?.[detailPath]
    if (!reply) {
      const response = await page.request.get(`${origin}${detailPath}`)
      assert.ok(response.ok())
      reply = await response.json()
    }
    const { detail: { files } } = reply
    await page.goto(`${origin}/activity?id=${id}&tab=files`)
    const panel = page.getByRole('tabpanel', { name: /^files/ })
    const diffs = panel.locator('pre')
    await diffs.first().waitFor()
    const boxes = await diffs.evaluateAll(nodes => nodes.map(node => [node.clientWidth, node.scrollWidth]))
    const shown = files.filter(file => file.patch)
    assert.equal(boxes.length, shown.length)
    assert.ok(shown.some(file => file.patch.split('\n').some(line => line.length > 120)), 'the fixture must include a long diff line')
    const expected = shown.map(file => `${file.filename ?? 'unnamed file'} diff`)
    const reached = []
    await panel.focus()
    for (let i = 0; i < files.length * 2 + 2 && reached.length < expected.length; i++) {
      await page.keyboard.press('Tab')
      const name = await diffs.evaluateAll(nodes => nodes.find(node => node === document.activeElement)?.getAttribute('aria-label'))
      if (name !== undefined) reached.push(name)
    }
    try {
      assert.deepEqual(reached, expected, `${engine}: Tab must reach each diff with its exact filename as its name`)
      for (const [index, name] of expected.entries()) {
        const region = panel.getByRole('region', { name, exact: true })
        await region.focus()
        assert.equal(boxes[index][0], boxes[index][1], `${engine}: ${name} wraps without clipping`)
        const selected = page.url()
        for (const key of ['ArrowRight', 'ArrowLeft']) {
          await page.keyboard.press(key)
          assert.equal(await region.evaluate(node => node.scrollLeft), 0, `${engine}: ${key} cannot move ${name} horizontally`)
          assert.equal(page.url(), selected)
          assert.ok(await region.evaluate(node => node === document.activeElement))
        }
      }
      const selected = page.getByRole('tab', { name: /^files/ })
      await selected.press('ArrowLeft')
      const description = page.getByRole('tab', { name: 'description', exact: true })
      await page.getByRole('tabpanel', { name: 'description', exact: true }).waitFor()
      assert.equal(await description.getAttribute('aria-selected'), 'true')
      assert.ok(await description.evaluate(node => node === document.activeElement))
      await description.press('ArrowRight')
      await panel.waitFor()
      assert.equal(new URL(page.url()).searchParams.get('tab'), 'files')
      assert.ok(await selected.evaluate(node => node === document.activeElement))
      if (files.length > 3) {
        const anchor = panel.getByRole('list', { name: 'changed files' }).getByRole('link').first()
        await anchor.press('Enter')
        assert.ok(await anchor.evaluate(link => {
          const section = document.getElementById(link.hash.slice(1))
          const tabs = document.querySelector('.detail-panel [role=tablist]')
          const { top } = section.getBoundingClientRect()
          return section === document.activeElement && top >= tabs.getBoundingClientRect().bottom - 1 && top < window.innerHeight
        }), `${engine}: file anchor focuses a visible file below the sticky tabs`)
      }
      if (fixture) {
        await panel.locator('pre .add').first().waitFor()
        assert.match(await panel.locator('pre .add').first().textContent(), /^\+/)
        assert.match(await panel.locator('pre .del').first().textContent(), /^-/)
      }
      console.log(`${engine}: ${expected.length} named wrapped diffs reached by Tab; tab and file navigation passed`, boxes)
    } catch (error) {
      failures.push(error)
      console.error(`${error}\nrendered client/scroll widths: ${JSON.stringify(boxes)}`)
    }
    assert.deepEqual(writes, [])
  } finally {
    await browser.close()
  }
}
assert.equal(failures.length, 0)
