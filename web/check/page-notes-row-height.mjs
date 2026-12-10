// node check/page-notes-row-height.mjs http://127.0.0.1:<preview-port> [screenshot-prefix]
import assert from 'node:assert/strict'
import { setTimeout as wait } from 'node:timers/promises'
import { chromium, webkit } from 'playwright'

const [base, screenshotPrefix] = process.argv.slice(2)
assert.match(base ?? '', /^http:\/\/127\.0\.0\.1:\d+$/)
const id = 'row-height-fixture'
const resolvedVersion = 2
const resolver = 'fixture agent with a resolver name long enough to overflow the actions row'
const resolutionText = `in v${resolvedVersion} by ${resolver}`
const startTime = Date.parse('2026-12-10T12:00:00Z')
const now = new Date(startTime).toISOString()
const earlier = new Date(startTime - 58 * 60_000).toISOString()
const pagesPath = '/artifacts/api/pages'
const notesPath = '/artifacts/api/page-notes'
const published = { id, title: 'reader notes fixture', url: `${base}/reader-fixture.html`, updated_at: now,
  version: resolvedVersion, size: 100, file_count: 1, subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null,
  author: null, source_ticket: null, cover_url: null, last_opened_at: now, done_at: null, progress: null, series: null }
const order = [4, 3, 2, 1]
const initialNotes = [...order].reverse().map(idNum => ({ id: idNum, page_id: id, version: 1, section: idNum === 2 || idNum === 3 ? 'relative-time-boundary-and-row-height-and-note-metadata' : null, media: null, at: null,
  body: `reader note ${idNum}`, author: 'reader',
  created_at: idNum === 2 ? earlier : now, status: 'open', resolved_at: null, resolved_by: null, resolved_version: null }))
const geometry = rows => rows.evaluateAll(items => items.map(row => ({
  height: row.getBoundingClientRect().height,
  actionsHeight: row.querySelector('.actions').getBoundingClientRect().height,
  buttons: Array.from(row.querySelectorAll('.actions button'), button => {
    const { x, y, width, height } = button.getBoundingClientRect()
    return { x, y, width, height }
  }),
})))

async function round(browser, width, colorScheme, gap, label) {
  const touch = width === 390
  // Leave room for all four fixed targets even when the old layout wraps at 125%.
  const page = await browser.newPage({ viewport: { width, height: touch ? 1500 : 900 }, hasTouch: touch,
    isMobile: touch, colorScheme, reducedMotion: 'reduce', serviceWorkers: 'block' })
  page.setDefaultTimeout(5000)
  const author = touch ? 'fixture reader with long names' : 'fixture reader with name'
  const notes = initialNotes.map(note => ({ ...note, author: note.id === 3 ? author : note.author }))
  const writes = []
  const press = (x, y) => touch ? page.touchscreen.tap(x, y) : page.mouse.click(x, y)
  const snapshot = phase => screenshotPrefix && page.screenshot({ path: `${screenshotPrefix}-${label}-${phase}.png` })
  try {
    await page.clock.setFixedTime(startTime)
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
          resolved_by: data.resolved ? resolver : null, resolved_version: data.resolved ? resolvedVersion : null })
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
    // Wait out the sheet's opening transform before measuring viewport coordinates.
    await page.waitForFunction(() => {
      const sheet = document.querySelector('.page-notes-sheet')
      return !sheet || !sheet.hasAttribute('data-starting-style') && sheet.getAnimations().length === 0
    })
    const metaFontSize = await rows.locator('.page-note-meta').evaluateAll(items => [...new Set(items.map(item => getComputedStyle(item).fontSize))])
    await page.addStyleTag({ content: '.page-note .page-note-meta { font-size: 15px; }' }) // 125% of the default 12px.
    const timeLabels = () => rows.locator('.page-note-meta time').allTextContents()
    assert.deepEqual(await timeLabels(), ['just now', 'just now', '58 min ago', 'just now'])
    const before = await geometry(rows)
    const points = before.map(({ buttons: [box] }) => [Math.round(box.x + box.width / 2), Math.round(box.y + box.height / 2)])
    assert.deepEqual(await toggles.evaluateAll((buttons, points) => buttons.map((button, i) =>
      button.contains(document.elementFromPoint(...points[i]))), points), order.map(() => true), 'all four fixed targets must start hittable')
    await page.evaluate(() => {
      window.pressTimes = []
      document.addEventListener('pointerdown', event => window.pressTimes.push(event.timeStamp), { capture: true })
    })
    await snapshot('open')
    const run = async minutes => {
      const start = performance.now()
      for (const [i, point] of points.entries()) {
        if (i === 1) await page.clock.setFixedTime(startTime + minutes * 60_000)
        if (i) await wait(Math.max(0, start + i * gap - performance.now()))
        await press(...point)
      }
      await page.waitForFunction(() => !document.querySelector('.page-note[aria-busy="true"]'))
    }
    const expectedWrites = resolved => order.map(noteId => ({ method: 'PATCH', id: noteId, data: { resolved, page: id } }))
    await run(1)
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
    assert.deepEqual((await timeLabels()).slice(1), ['1 min ago', '59 min ago', '1 min ago'])
    assert.deepEqual(writes, expectedWrites(true), 'fixed positions must send one resolve write per note, top-down')
    assert.equal(resolved, order.length, 'every row must show as resolved')
    assert.equal(await surface.getByText('· resolved', { exact: true }).filter({ visible: true }).count(), order.length,
      'every row must display the resolved marker')
    assert.ok(notes.every(note => note.status === 'resolved'))
    const details = rows.locator('.actions').getByText(resolutionText, { exact: true })
    assert.equal(await details.filter({ visible: true }).count(), order.length,
      'every resolved note must visibly show the version and resolver on its actions row')
    for (const detail of await details.all()) {
      assert.equal(await detail.getAttribute('title'), resolutionText)
      const layout = await detail.evaluate(element => {
        const box = element.getBoundingClientRect()
        const actions = element.parentElement
        const row = actions.getBoundingClientRect()
        const button = actions.querySelector('button:last-of-type').getBoundingClientRect()
        const [version, by] = element.children
        const style = getComputedStyle(by)
        return {
          inside: box.width > 0 && box.height > 0 && box.left >= button.right && Math.abs(box.right - row.right) < 1
            && box.top >= row.top && box.bottom <= row.bottom,
          oneLine: version.getBoundingClientRect().top === by.getBoundingClientRect().top
            && box.height <= parseFloat(style.lineHeight) + 1 && style.whiteSpace === 'nowrap',
          ellipsized: version.scrollWidth <= version.clientWidth + 1 && by.clientWidth > 0
            && by.scrollWidth > by.clientWidth && style.textOverflow === 'ellipsis',
        }
      })
      assert.deepEqual(layout, { inside: true, oneLine: true, ellipsized: true },
        'resolution details stay right of the buttons, on one line, with only the resolver truncated')
    }
    const resolutionFontSize = await details.evaluateAll(items => [...new Set(items.map(item => getComputedStyle(item).fontSize))])
    const ax = await rows.first().ariaSnapshot()
    assert.ok(ax.includes(`by ${resolver}`) && ax.includes(`in v${resolvedVersion}`), 'the full version and resolver must be accessible')
    assert.equal(ax.match(/\bresolved\b/g)?.length, 1, 'announce resolved only in the meta line')
    const nearWrap = rows.nth(1).locator('.page-note-meta')
    assert.equal(await nearWrap.locator('.page-note-author').getAttribute('title'), author)
    const visibility = await nearWrap.evaluate(meta => {
      const [author, anchor] = meta.querySelectorAll('.page-note-author, .page-note-anchor')
      const protectedParts = meta.querySelectorAll('.page-note-location > :first-child, time, .page-note-status')
      const bounds = meta.getBoundingClientRect()
      return {
        ellipses: [author, anchor].map(part => part.scrollWidth > part.clientWidth && getComputedStyle(part).textOverflow === 'ellipsis'),
        fullyVisible: [...protectedParts].map(part => {
          const box = part.getBoundingClientRect()
          return box.width > 0 && box.left >= bounds.left && box.right <= bounds.right && box.top >= bounds.top && box.bottom <= bounds.bottom
        }),
      }
    })
    assert.deepEqual(visibility, { ellipses: [true, true], fullyVisible: [true, true, true] },
      'truncate author and anchor without clipping id, time or status')

    const authorWidths = await rows.locator('.page-note-author:has(+ .page-note-location .page-note-anchor[title*="section "])').evaluateAll(authors => authors.map(author => {
      const probe = document.createElement('span')
      probe.style.cssText = 'position:absolute; inline-size:8ch'
      author.append(probe)
      const floor = probe.getBoundingClientRect().width
      probe.remove()
      return { width: author.getBoundingClientRect().width, min: Math.min(floor, author.scrollWidth) }
    }))
    assert.equal(authorWidths.length, 2, 'measure the long and short authors next to long anchors')

    // Re-arm the same controls, then reopen at the original coordinates too.
    await wait(550)
    await run(2)
    const reopened = await geometry(rows)
    console.log(`${label}: reopened row heights ${after.map(row => row.height)} -> ${reopened.map(row => row.height)}`)
    assert.deepEqual(reopened.map(row => row.height), before.map(row => row.height), 'reopening must keep every row height')
    assert.deepEqual(reopened, before, 'reopening must keep both action buttons in place')
    assert.deepEqual((await timeLabels()).slice(1), ['2 min ago', '1 h ago', '2 min ago'])
    assert.deepEqual(writes, [...expectedWrites(true), ...expectedWrites(false)], 'one reopen write per note')
    await page.waitForFunction(count => document.querySelectorAll('.page-note:not(.resolved)').length === count, order.length)
    assert.equal(await toggles.count(), order.length)
    assert.ok(notes.every(note => note.status === 'open'))
    assert.equal(await details.count(), 0, 'reopening removes the resolution details')
    let scrollBefore = null, scrollAfter = null
    if (!touch) {
      // Clip the first resolve button at the scroller edge without Playwright scrolling it into view.
      const scroller = surface.locator('.page-notes-body')
      const button = toggles.first()
      const [x, y, beforePress] = await button.evaluate(button => {
        const list = button.closest('.page-notes-body')
        const clipHeight = button.getBoundingClientRect().bottom - list.getBoundingClientRect().top - 8
        list.style.boxSizing = 'border-box'
        list.style.maxBlockSize = `${clipHeight}px`
        list.scrollTop = 0
        const box = button.getBoundingClientRect()
        return [box.x + box.width / 2, box.y + box.height / 2, list.scrollTop]
      })
      assert.ok(await button.evaluate((button, [x, y]) => {
        const list = button.closest('.page-notes-body')
        const edge = list.getBoundingClientRect().top + list.clientTop + list.clientHeight
        return y < edge && edge < button.getBoundingClientRect().bottom && button.contains(document.elementFromPoint(x, y))
      }, [x, y]), 'press must hit a partly visible button')
      await page.mouse.click(x, y)
      await rows.first().getByRole('button', { name: 'reopen', exact: true }).waitFor()
      scrollBefore = beforePress
      scrollAfter = await scroller.evaluate(list => list.scrollTop)
    }
    console.log(`${label}: meta ${metaFontSize}, resolution ${resolutionFontSize}, author widths ${JSON.stringify(authorWidths)}, clipped resolve scrollTop ${touch ? 'desktop only' : `${scrollBefore} -> ${scrollAfter}`}`)
    assert.deepEqual({ metaFontSize, resolutionFontSize, authorFloor: authorWidths.every(({ width, min }) => width >= min - 0.5), scrollAfter },
      { metaFontSize: ['12px'], resolutionFontSize: ['12px'], authorFloor: true, scrollAfter: scrollBefore },
      'match main’s 12px type, keep at least 8ch (or the full short author), and do not scroll on a clipped resolve')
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
