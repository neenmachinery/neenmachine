import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.ok(base, 'usage: bun run test:choices http://127.0.0.1:<vite-dev-port>')
const browsers = [['chromium', chromium], ['webkit', webkit]]
const matrices = [
  { name: 'desktop light', viewport: { width: 1440, height: 900 }, colorScheme: 'light', minimum: 40 },
  { name: 'desktop dark', viewport: { width: 1440, height: 900 }, colorScheme: 'dark', minimum: 40 },
  { name: 'phone light', viewport: { width: 390, height: 844 }, colorScheme: 'light', minimum: 44, touch: true },
  { name: 'phone dark 320', viewport: { width: 320, height: 844 }, colorScheme: 'dark', minimum: 44, touch: true },
]
const states = [
  { name: 'empty', query: 'count=0' },
  { name: 'disabled', query: 'count=12&disabled=1' },
  { name: 'long', query: 'count=12&long=1' },
  { name: 'virtual 1000', query: 'count=1000' },
]

for (const [browserName, engine] of browsers) {
  const browser = await engine.launch()
  try {
    for (const matrix of matrices) {
      for (const state of states) {
        const context = await browser.newContext({ viewport: matrix.viewport, colorScheme: matrix.colorScheme, hasTouch: matrix.touch, reducedMotion: 'no-preference' })
        const page = await context.newPage()
        page.setDefaultTimeout(5000)
        const errors = []
        page.on('console', (message) => message.type() === 'error' && errors.push(message.text()))
        page.on('pageerror', (error) => errors.push(error.message))
        const label = `${browserName} ${matrix.name} ${state.name}`
        await page.goto(`${base}/check/choices-harness.html?${state.query}`)
        await page.locator('[data-loaded]').waitFor()
        assert.equal(await page.getByRole('radiogroup', { name: 'display density', exact: true }).count(), 1, `${label}: radiogroup is named by its visible legend`)
        const metrics = await page.locator('[data-ui]').evaluateAll((nodes, minimum) => ({
          undersized: nodes.filter((node) => { const box = node.getBoundingClientRect(); return box.width + .01 < minimum || box.height + .01 < minimum }).map((node) => `${node.getAttribute('data-ui')}:${node.getAttribute('aria-label') || node.textContent}`),
          clipped: nodes.filter((node) => { const style = getComputedStyle(node); return style.overflow === 'hidden' || style.overflowX === 'hidden' || style.overflowY === 'hidden' }).map((node) => node.outerHTML),
          overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        }), matrix.minimum)
        assert.deepEqual(metrics.undersized, [], `${label}: undersized targets`)
        assert.deepEqual(metrics.clipped, [], `${label}: clipped primitive focus`)
        assert.ok(metrics.overflow <= 1, `${label}: document overflow ${metrics.overflow}px`)

        if (state.name === 'empty') {
          await page.getByRole('combobox', { name: 'select choice' }).click()
          await page.getByText('no options').waitFor()
          await page.keyboard.press('Escape')
        } else if (state.name === 'disabled') {
          assert.equal(await page.getByRole('combobox', { name: 'select choice' }).isDisabled(), true, `${label}: select is enabled`)
          assert.equal(await page.getByRole('checkbox', { name: 'include archived' }).isDisabled(), true, `${label}: checkbox is enabled`)
        } else {
          if (state.name === 'virtual 1000') {
            const input = page.getByRole('combobox', { name: 'find choice' })
            await input.click()
            await page.getByRole('listbox').waitFor()
            assert.ok(await page.getByRole('option').count() < 100, `${label}: options were not virtualized`)
            await input.fill('00999')
            await page.getByRole('option', { name: 'option 00999' }).waitFor()
            await page.keyboard.press('Enter')
            await page.getByRole('listbox').waitFor({ state: 'hidden' })
            assert.equal(await input.inputValue(), 'option 00999', `${label}: virtual keyboard selection failed`)
          } else {
            const trigger = page.getByRole('combobox', { name: 'select choice' })
            await trigger.focus()
            await page.keyboard.press('ArrowDown')
            await page.waitForFunction(() => document.activeElement?.getAttribute('role') === 'option')
            await page.keyboard.press('z')
            await page.keyboard.press('Enter')
            await page.waitForFunction((id) => document.activeElement?.id === id, await trigger.getAttribute('id'))
            assert.equal(await trigger.evaluate((node) => node === document.activeElement), true, `${label}: select did not return focus`)
            assert.match(await trigger.innerText(), /zebra option/, `${label}: select typeahead did not select zebra option`)

          }

          const menu = page.getByRole('button', { name: 'more choices' })
          await menu.focus()
          await page.keyboard.press('ArrowDown')
          await page.keyboard.type('second')
          await page.waitForFunction(() => document.activeElement?.textContent === 'second action')
          assert.equal(await page.getByRole('menuitem', { name: 'second action' }).evaluate((node) => node === document.activeElement), true, `${label}: menu typeahead failed`)
          await page.keyboard.press('Escape')
          await page.waitForFunction((id) => document.activeElement?.id === id, await menu.getAttribute('id'))
          assert.equal(await menu.evaluate((node) => node === document.activeElement), true, `${label}: menu did not return focus`)
        }

        if (!matrix.touch) {
          await page.getByRole('button', { name: 'details' }).hover()
          await page.getByRole('tooltip').filter({ hasText: 'extra context' }).waitFor({ timeout: 1000 })
        } else {
          assert.equal(await page.getByRole('button', { name: 'details' }).innerText(), 'details', `${label}: touch label is not visible`)
        }
        assert.deepEqual(errors, [], `${label}: console errors`)
        await context.close()
      }
    }

    // The press that dismisses an open select list or menu only closes it, in every app layer its trigger can live in: it
    // never also presses what is under it (a card, the sticky header, the phone top bar, a dialog's backdrop or its cancel button).
    const layers = [
      { place: 'page', target: 'card', locate: (page) => page.getByRole('button', { name: 'card' }) },
      { place: 'page', target: 'header', locate: (page) => page.getByRole('button', { name: 'publish page' }) },
      { place: 'page', target: 'top bar', phone: true, locate: (page) => page.getByRole('link', { name: 'neenmachine' }) },
      { place: 'dialog', target: 'backdrop', locate: (page) => page.locator('.dialog-backdrop'), at: () => ({ x: 6, y: 6 }) },
      { place: 'dialog', target: 'cancel', locate: (page) => page.getByRole('button', { name: 'cancel' }) },
    ]
    const failures = []
    const kinds = [
      { kind: 'select', role: 'listbox', open: (page, dialog) => page.getByRole('combobox', { name: dialog ? 'dialog select' : 'page choice' }) },
      { kind: 'menu', role: 'menu', open: (page, dialog) => page.getByRole('button', { name: dialog ? 'dialog menu' : 'page menu' }) },
    ]
    for (const [width, height] of [[1440, 900], [390, 844]]) {
      for (const touch of [false, true]) {
        for (const { kind, role, open } of kinds) {
          for (const row of layers.filter((layer) => !layer.phone || width < 700)) {
            const label = `${browserName} ${width} ${touch ? 'touch' : 'mouse'} ${row.place} ${kind}, press on ${row.target}`
            const context = await browser.newContext({ viewport: { width, height }, hasTouch: touch, reducedMotion: 'no-preference' })
            const page = await context.newPage()
            page.setDefaultTimeout(5000)
            await page.goto(`${base}/check/choices-harness.html?layers${row.place === 'dialog' ? '&dialog' : ''}`)
            await page.locator('[data-loaded]').waitFor()
            const dialog = page.getByRole('dialog')
            if (row.place === 'dialog') await dialog.waitFor()
            await open(page, row.place === 'dialog').click()
            await page.getByRole(role).waitFor()
            await page.waitForTimeout(250)
            const box = await row.locate(page).boundingBox()
            const { x, y } = row.at?.() ?? { x: box.x + box.width / 2, y: box.y + box.height / 2 }
            if (touch) await page.touchscreen.tap(x, y)
            else await page.mouse.click(x, y)
            await page.getByRole(role).waitFor({ state: 'hidden' })
            await page.waitForTimeout(300)
            const pressed = Object.keys(await page.evaluate(() => window.presses))
            if (pressed.length) failures.push(`${label}: the press that closed the ${kind} also pressed ${pressed.join(', ')}`)
            if (row.place === 'dialog' && !await dialog.isVisible()) failures.push(`${label}: the press that closed the ${kind} also closed the dialog`)
            await context.close()
          }
        }
      }
    }
    assert.deepEqual(failures, [], `${browserName}: dismissing presses reached the layer under the popup`)

    const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: 'reduce' })
    const page = await context.newPage()
    await page.goto(`${base}/check/choices-harness.html?count=1000`)
    await page.locator('[data-loaded]').waitFor()
    assert.equal(await page.evaluate(() => matchMedia('(prefers-reduced-motion: reduce)').matches), true, `${browserName}: reduced motion did not apply`)
    await page.evaluate(() => { document.documentElement.style.zoom = '2' })
    assert.ok(await page.getByRole('combobox', { name: 'select choice' }).isVisible(), `${browserName}: 200% zoom hid select`)
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth) <= 1, `${browserName}: 200% zoom overflow`)
    await context.close()
  } finally {
    await browser.close()
  }
}
console.log(`choice primitives: ${browsers.length} browsers × ${matrices.length} matrices × ${states.length} states; keyboard, typeahead, focus return, touch labels, tooltip delay, virtualization, reduced motion, 200% zoom, and the dismissing press in every layer passed`)
