// node check/page-notes-row-height.mjs http://127.0.0.1:<preview-port> [screenshot-prefix]
import assert from 'node:assert/strict'
import { setTimeout as wait } from 'node:timers/promises'
import { chromium, webkit } from 'playwright'

const [base, screenshotPrefix] = process.argv.slice(2)
assert.match(base ?? '', /^http:\/\/127\.0\.0\.1:\d+$/)
const id = 'row-height-fixture'
const now = new Date().toISOString()
const pagesPath = '/artifacts/api/pages'
const notesPath = '/artifacts/api/page-notes'
const published = { id, title: 'reader notes fixture', url: `${base}/reader-fixture.html`, updated_at: now,
  version: 1, size: 100, file_count: 1, subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null,
  author: null, source_ticket: null, cover_url: null, last_opened_at: now, done_at: null, progress: null, series: null }
const order = [4, 3, 2, 1]
const initialNotes = [...order].reverse().map(idNum => ({ id: idNum, page_id: id, version: 1, section: null, media: null, at: null,
  body: `reader note ${idNum}`, author: idNum === 3 ? 'fixture-reader-with-a-longer-display-name' : 'reader',
  created_at: now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null }))
const geometry = rows => rows.evaluateAll(items => items.map(row => ({
  height: row.getBoundingClientRect().height,
  buttons: Array.from(row.querySelectorAll('.actions button'), button => {
    const { x, y, width, height } = button.getBoundingClientRect()
    return { x, y, width, height }
  }),
})))

async function round(browser, width, colorScheme, gap, label) {
  const touch = width === 390
  const page = await browser.newPage({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch,
    isMobile: touch, colorScheme, serviceWorkers: 'block' })
  page.setDefaultTimeout(5000)
  const notes = initialNotes.map(note => ({ ...note }))
  const writes = []
  const press = (x, y) => touch ? page.touchscreen.tap(x, y) : page.mouse.click(x, y)
  const snapshot = phase => screenshotPrefix && page.screenshot({ path: `${screenshotPrefix}-${label}-${phase}.png` })
  try {
    await page.route('**/api/**', route => {
      const req = route.request()
      const path = new URL(req.url()).pathname
      if (path === notesPath || path.startsWith(`${notesPath}/`)) {
        if (req.method() === 'GET') return route.fulfill({ json: { notes, next_after: 4, has_more: false } })
        const noteId = Number(path.split('/').at(-1))
        const data = req.postDataJSON()
        writes.push({ method: req.method(), id: noteId, data })
        const note = notes.find(note => note.id === noteId)
        if (!note || req.method() !== 'PATCH') return route.fulfill({ status: 400 })
        Object.assign(note, { status: data.resolved ? 'resolved' : 'open', resolved_at: data.resolved ? now : null,
          resolved_by: data.resolved ? 'fixture-agent' : null, resolved_version: null })
        return route.fulfill({ json: note })
      }
      const json = path === pagesPath ? [published] : path === `${pagesPath}/${id}` ? published : {}
      return route.fulfill({ json })
    })
    await page.route('**/reader-fixture.html', route => route.fulfill({ contentType: 'text/html', body: '<h1>Reader notes fixture</h1><p>Four notes for a fixed-position resolve pass.</p>' }))
    await page.goto(`${base}/pages/${id}`)
    const opener = page.locator('button.page-reader-notes')
    await (touch ? opener.tap() : opener.click())
    const surface = touch ? page.getByRole('dialog', { name: 'notes' }) : page.getByRole('region', { name: 'notes' })
    const rows = surface.locator('.page-note')
    const toggles = surface.getByRole('button', { name: 'resolve', exact: true })
    await toggles.last().waitFor()
    assert.equal(await toggles.count(), order.length)
    await page.evaluate(() => document.fonts.ready)
    // Expose all four targets together in the sheet's scroller before recording any coordinates.
    await surface.evaluate(element => Promise.all(element.getAnimations().map(animation => animation.finished)))
    await surface.locator('.page-notes-body').evaluate(body => {
      // Leave the first button clear of the clipping edge so focusing it does not scroll the sheet.
      body.scrollTop = body.scrollHeight - body.clientHeight - 6
    })
    const before = await geometry(rows)
    const points = before.map(({ buttons: [box] }) => [Math.round(box.x + box.width / 2), Math.round(box.y + box.height / 2)])
    assert.deepEqual(await toggles.evaluateAll((buttons, points) => buttons.map((button, i) =>
      button.contains(document.elementFromPoint(...points[i]))), points), order.map(() => true), 'all four fixed targets must start hittable')
    await page.evaluate(() => {
      window.pressTimes = []
      document.addEventListener('pointerdown', event => window.pressTimes.push(event.timeStamp), { capture: true })
    })
    await snapshot('open')
    const run = async () => {
      const start = performance.now()
      for (const [i, point] of points.entries()) {
        if (i) await wait(Math.max(0, start + i * gap - performance.now()))
        await press(...point)
      }
      await page.waitForFunction(() => !document.querySelector('.page-note[aria-busy="true"]'))
    }
    const expectedWrites = resolved => order.map(noteId => ({ method: 'PATCH', id: noteId, data: { resolved, page: id } }))
    await run()
    const after = await geometry(rows)
    const resolved = await surface.getByRole('button', { name: 'reopen', exact: true }).count()
    const times = await page.evaluate(() => window.pressTimes)
    const gaps = times.slice(1).map((at, i) => Math.round(at - times[i]))
    console.log(`${label}: resolved ${resolved}/4; writes ${JSON.stringify(writes)}; pointer gaps ${gaps} ms; row heights ${before.map(row => row.height)} -> ${after.map(row => row.height)}`)
    await snapshot('resolved')
    assert.equal(gaps.length, order.length - 1, 'all four presses must reach the document')
    assert.ok(gaps.every(actual => Math.abs(actual - gap) < 50), 'presses must stay within 50 ms of the requested cadence')
    assert.deepEqual(after.map(row => row.height), before.map(row => row.height), 'resolving must keep every row height')
    assert.deepEqual(after, before, 'resolving must keep both action buttons in place')
    assert.deepEqual(writes, expectedWrites(true), 'fixed positions must send one resolve write per note, top-down')
    assert.equal(resolved, order.length, 'every row must show as resolved')
    assert.equal(await surface.getByText('· resolved', { exact: true }).filter({ visible: true }).count(), order.length,
      'every row must display the resolved marker')
    assert.ok(notes.every(note => note.status === 'resolved'))

    // Re-arm the same controls, then reopen at the original coordinates too.
    await wait(550)
    await run()
    assert.deepEqual(await geometry(rows), before, 'reopening must keep every row and both action buttons in place')
    assert.deepEqual(writes, [...expectedWrites(true), ...expectedWrites(false)], 'one reopen write per note')
    await page.waitForFunction(count => document.querySelectorAll('.page-note:not(.resolved)').length === count, order.length)
    assert.equal(await toggles.count(), order.length)
    assert.ok(notes.every(note => note.status === 'open'))
    console.log(`${label}: PASS (resolve and reopen)`)
  } finally {
    await page.close()
  }
}

for (const [name, engine] of Object.entries({ chromium, webkit })) {
  const browser = await engine.launch()
  try {
    for (const width of [1440, 390]) for (const theme of ['light', 'dark']) for (const gap of [250, 400]) {
      const label = `${name}-${width}-${theme}-${gap}`
      try {
        await round(browser, width, theme, gap, label)
      } catch (error) {
        console.error(`${label}: FAIL`, error)
        process.exitCode = 1
      }
    }
  } finally {
    await browser.close()
  }
}
