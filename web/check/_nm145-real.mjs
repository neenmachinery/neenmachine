// NM-145 real-browser run against a scratch stack (no routed responses). Usage: node _nm145-real.mjs http://127.0.0.1:<gateway> <shots dir>
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'
const [base, shots] = process.argv.slice(2)
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  for (const [width, scheme] of [[1440, 'light'], [390, 'dark']]) {
    const phone = width < 500
    const page = await browser.newPage({ viewport: { width, height: phone ? 800 : 900 }, hasTouch: phone, isMobile: phone && engine === 'chromium', colorScheme: scheme, serviceWorkers: 'block' })
    page.setDefaultTimeout(8000)
    const errors = [], posts = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error' && !/pages\.test/.test(message.text())) errors.push(message.text()) })
    page.on('request', request => { if (request.method() === 'POST' && /\/artifacts\/api\/pages/.test(request.url())) posts.push(request.url()) })
    const cell = `${engine}-${width}-${scheme}`
    const press = (target, options) => phone ? target.tap(options) : target.click(options)
    const log = (...parts) => console.log(cell, ...parts)
    const dialog = page.getByRole('dialog', { name: 'publish page', exact: true })
    const input = dialog.getByRole('combobox', { name: 'artifact file', exact: true })
    const submit = dialog.locator('button[type=submit]')
    const title = dialog.locator('input[name=title]')
    const focused = () => input.evaluate(field => field === document.activeElement)
    await page.goto(base + '/pages')
    await page.getByRole('button', { name: /publish page|resume draft/ }).first().click()
    await press(dialog.getByRole('radio', { name: 'artifact' }))
    await press(input)
    await input.fill('lesson-alpha')
    await press(page.getByRole('option', { name: /^lesson-alpha\.html/ }))
    // greyed continue during an edit: single, double, and spaced double presses
    const presses = phone ? [['tap', 0], ['double tap', 0], ['double tap', 150], ['double tap', 600]] : [['click', 0], ['dblclick', 0], ['two clicks', 250], ['two clicks', 600]]
    for (const [kind, gap] of presses) {
      await press(input)
      await input.press('ControlOrMeta+a')
      await input.pressSequentially('notes-gamma.html')
      await dialog.getByText('1 file match.').waitFor()
      assert.equal(await submit.isEnabled(), false)
      if (kind === 'dblclick') await submit.dblclick({ force: true })
      else {
        await press(submit, { force: true })
        if (kind !== 'click' && kind !== 'tap') { await page.waitForTimeout(gap); await press(submit, { force: true }) }
      }
      await page.waitForTimeout(500)
      const result = { step2: await title.count(), field: await input.inputValue(), focusInField: await focused(), enabled: await submit.isEnabled() }
      log(`greyed ${kind} ${gap}ms`, JSON.stringify(result))
      assert.deepEqual(result, { step2: 0, field: 'notes-gamma.html', focusInField: true, enabled: false })
      if (kind === presses[1][0]) await page.screenshot({ path: `${shots}/greyed-${kind.replace(' ', '')}-${cell}.png` })
      await input.press('Escape')
      if (await page.locator('.choice-popup').count()) await input.press('Escape')
      assert.equal(await input.inputValue(), 'lesson-alpha.html')
    }
    // a quick double press on enabled continue reaches the title step and publishes nothing
    await page.waitForTimeout(400)
    if (phone) { await submit.tap(); await page.waitForTimeout(150); await submit.tap() } else await submit.dblclick()
    await page.waitForTimeout(600)
    log('enabled double press', JSON.stringify({ step2: await title.count(), posts: posts.length, dialogOpen: await dialog.count() }))
    assert.equal(posts.length, 0)
    if (phone) assert.equal(await title.count(), 1)
    else if (!await dialog.count()) { // at 1440 the second click lands outside the smaller title step and closes the dialog, keeping the draft
      await page.getByRole('button', { name: 'resume draft', exact: true }).click()
    }
    await title.waitFor()
    await page.screenshot({ path: `${shots}/after-double-${cell}.png` })
    // keyboard: back, Space on continue, back, Enter on continue
    for (const key of ['Space', 'Enter']) {
      await press(dialog.getByRole('button', { name: 'back', exact: true }))
      await submit.focus()
      await page.keyboard.press(key)
      await title.waitFor()
    }
    log('keyboard continue ok')
    // discard focus: back, pick another file, discard
    await press(dialog.getByRole('button', { name: 'back', exact: true }))
    await page.waitForTimeout(300)
    await press(input)
    await input.fill('lesson-beta')
    await press(page.getByRole('option', { name: /^lesson-beta\.html/ }))
    const discard = dialog.locator('.actions button', { hasText: 'discard draft' })
    await press(discard)
    const active = await page.evaluate(() => `${document.activeElement?.tagName}[${document.activeElement?.getAttribute('role') ?? ''}] ${document.activeElement?.getAttribute('aria-label') ?? ''}`)
    log('focus after discard', active)
    assert.match(active, /^INPUT\[combobox\]/)
    // publish with a single press: pick, continue, Space on publish page
    await press(dialog.getByRole('radio', { name: 'artifact' })).catch(() => {})
    await press(input)
    await input.fill('lesson-alpha')
    await press(page.getByRole('option', { name: /^lesson-alpha\.html/ }))
    await page.waitForTimeout(400)
    await press(submit)
    await title.waitFor()
    await page.waitForTimeout(400)
    if (phone) await press(submit); else { await submit.focus(); await page.keyboard.press('Space') }
    await page.waitForURL(/\/pages\/[^/]+$/)
    log('published', posts.length, new URL(page.url()).pathname)
    assert.equal(posts.length, 1)
    await page.screenshot({ path: `${shots}/published-${cell}.png` })
    const id = new URL(page.url()).pathname.split('/').at(-1)
    await page.request.delete(`${base}/artifacts/api/pages/${id}`)
    assert.deepEqual(errors, [])
    log('ok, 0 console errors')
    await page.close()
  }
  await browser.close()
}
