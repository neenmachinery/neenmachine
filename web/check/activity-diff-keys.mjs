// Local browser check using an existing Playwright installation (see header-width.mjs).
// Run against a GET-only activity origin with a real or copied PR detail:
// node web/check/activity-diff-keys.mjs <origin> <event-id>
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const [origin, id] = process.argv.slice(2)
const failures = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    const writes = []
    await page.route('**/*', route => {
      if (route.request().method() === 'GET') return route.continue()
      writes.push(route.request().method())
      return route.abort()
    })
    const response = await page.request.get(`${origin}/activity/api/events/${id}/detail`)
    assert.ok(response.ok())
    const { detail: { files } } = await response.json()
    await page.goto(`${origin}/activity?id=${id}&tab=files`)
    const panel = page.getByRole('tabpanel', { name: /^files/ })
    const diffs = panel.locator('pre')
    await diffs.first().waitFor()
    const boxes = await diffs.evaluateAll(nodes => nodes.map(node => [node.clientWidth, node.scrollWidth]))
    const shown = files.filter(file => file.patch)
    assert.equal(boxes.length, shown.length)
    const expected = shown.flatMap((file, i) => file.patch.trim() && boxes[i][1] > boxes[i][0]
      ? [`${file.filename ?? 'unnamed file'} diff`] : [])
    assert.ok(expected.length, 'the fixture must include a rendered overflowing patch')
    const reached = []
    await panel.focus()
    for (let i = 0; i < files.length * 2 + 2 && reached.length < expected.length; i++) {
      await page.keyboard.press('Tab')
      const name = await diffs.evaluateAll(nodes => nodes.find(node => node === document.activeElement)?.getAttribute('aria-label'))
      if (name !== undefined) reached.push(name)
    }
    try {
      assert.deepEqual(reached, expected, `${engine}: Tab must reach each overflowing diff with its exact filename as its name`)
      for (const name of expected) {
        const region = panel.getByRole('region', { name, exact: true })
        await region.focus()
        const selected = page.url()
        const start = await region.evaluate(node => node.scrollLeft)
        await page.keyboard.press('ArrowRight')
        const right = await region.evaluate(node => node.scrollLeft)
        assert.ok(right > start, `${engine}: ArrowRight reveals hidden columns in ${name}`)
        await page.keyboard.press('ArrowLeft')
        assert.ok(await region.evaluate(node => node.scrollLeft) < right, `${engine}: ArrowLeft scrolls back in ${name}`)
        assert.equal(page.url(), selected)
      }
      console.log(`${engine}: ${expected.length} named overflowing diffs reached by Tab and scrolled`, boxes)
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
