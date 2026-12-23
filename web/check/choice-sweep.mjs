import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'

const base = process.argv[2]
assert.ok(base, 'usage: bun run test:choices http://127.0.0.1:<vite-dev-port>')
const browsers = [['chromium', chromium], ['webkit', webkit]].filter(([name]) => !process.env.SWEEP_BROWSER || name === process.env.SWEEP_BROWSER)
assert.ok(browsers.length, `SWEEP_BROWSER must be chromium or webkit, not ${process.env.SWEEP_BROWSER}`)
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

    await assertSharedBehaviors(browser, browserName)
  } finally {
    await browser.close()
  }
}
console.log(`choice primitives: ${browsers.length} browsers × ${matrices.length} matrices × ${states.length} states; keyboard, typeahead, focus return, touch labels, tooltip grouping/handoff, stationary-pointer menu navigation, fractional scroll-cue paint, virtualization, reduced motion, 200% zoom, and the dismissing press in every layer passed`)

async function assertSharedBehaviors(browser, browserName) {
  const failures = []
  const check = (condition, message) => { if (!condition) failures.push(`${browserName}: ${message}`) }
  const settledFrames = (page) => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))))

  // 1. Grouped tooltip timing (first hover delayed, adjacent handoff immediate with data-instant, reset after 400ms, keyboard & reduced motion).
  async function verifyTooltipFamily(page, label, first, second, park, firstText, secondText) {
    await first.hover()
    await page.waitForTimeout(150)
    check(await page.getByRole('tooltip').filter({ hasText: firstText }).isVisible().catch(() => false) === false, `${label}: first tooltip appeared before 150ms delay`)
    await page.getByRole('tooltip').filter({ hasText: firstText }).waitFor({ state: 'visible', timeout: 700 })

    const started = performance.now()
    await second.hover()
    const secondTip = page.getByRole('tooltip').filter({ hasText: secondText })
    const immediate = await secondTip.waitFor({ state: 'visible', timeout: 100 }).then(() => true, () => false)
    const handoffMs = Math.round(performance.now() - started)
    check(immediate, `${label}: adjacent tooltip handoff exceeded 100ms (${handoffMs}ms)`)
    if (immediate) {
      check(await secondTip.getAttribute('data-instant') !== null, `${label}: adjacent tooltip handoff missing data-instant`)
      check(await page.getByRole('tooltip').filter({ hasText: firstText }).count() === 0, `${label}: previous tooltip stayed open after handoff`)
    }

    await park()
    await page.waitForTimeout(500)
    await first.hover()
    await page.waitForTimeout(150)
    check(await page.getByRole('tooltip').filter({ hasText: firstText }).isVisible().catch(() => false) === false, `${label}: tooltip delay did not reset after leaving group for >400ms`)
    await page.getByRole('tooltip').filter({ hasText: firstText }).waitFor({ state: 'visible', timeout: 700 })
    await park()
    await page.getByRole('tooltip').waitFor({ state: 'hidden', timeout: 500 }).catch(() => {})

    await first.focus()
    await page.getByRole('tooltip').filter({ hasText: firstText }).waitFor({ state: 'visible', timeout: 500 })
    check(await first.evaluate((node) => node === document.activeElement), `${label}: keyboard focus did not stay on first trigger`)
    await second.focus()
    await page.getByRole('tooltip').filter({ hasText: secondText }).waitFor({ state: 'visible', timeout: 500 })
    check(await second.evaluate((node) => node === document.activeElement), `${label}: keyboard focus did not stay on second trigger`)
  }

  // 1a. Shared TooltipGroup in harness (desktop fine pointer + reduced motion + coarse pointer hiding).
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', reducedMotion: 'no-preference' })
    try {
      const page = await ctx.newPage()
      page.setDefaultTimeout(5000)
      await page.goto(`${base}/check/choices-harness.html?behaviors`)
      await page.locator('[data-loaded]').waitFor()
      await verifyTooltipFamily(
        page,
        'harness tooltip group',
        page.getByRole('button', { name: 'first tool' }),
        page.getByRole('button', { name: 'second tool' }),
        () => page.getByRole('button', { name: 'park pointer' }).hover(),
        'first tool',
        'second tool',
      )
    } finally {
      await ctx.close()
    }
  }

  // 1b. Real AppShell tooltip family (keyboard shortcuts -> agent dock -> search).
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', reducedMotion: 'no-preference' })
    try {
      const page = await ctx.newPage()
      page.setDefaultTimeout(5000)
      await page.route('**/api/services', (route) => route.fulfill({ json: {
        checked_at: new Date().toISOString(), error: null, revision: 'choices-sweep',
        storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true },
        services: [],
      } }))
      await page.goto(`${base}/`)
      const help = page.getByRole('button', { name: 'keyboard shortcuts' })
      const agent = page.getByRole('button', { name: 'agent dock' })
      await help.waitFor()
      await verifyTooltipFamily(page, 'AppShell tooltips', help, agent, () => page.mouse.move(700, 450), 'keyboard shortcuts', 'agent dock')
    } finally {
      await ctx.close()
    }
  }

  // 1c. Reduced motion tooltip check + coarse pointer tooltip suppression.
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' })
    try {
      const page = await ctx.newPage()
      await page.goto(`${base}/check/choices-harness.html?behaviors`)
      await page.locator('[data-loaded]').waitFor()
      await page.getByRole('button', { name: 'first tool' }).focus()
      const tip = page.getByRole('tooltip').filter({ hasText: 'first tool' })
      await tip.waitFor({ state: 'visible', timeout: 700 })
      const transition = await tip.evaluate((node) => getComputedStyle(node).transitionProperty)
      check(transition === 'opacity' || transition === 'none', `reduced-motion tooltip animated non-opacity property: ${transition}`)
    } finally {
      await ctx.close()
    }
  }
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true })
    try {
      const page = await ctx.newPage()
      await page.goto(`${base}/check/choices-harness.html?behaviors`)
      await page.locator('[data-loaded]').waitFor()
      const first = page.getByRole('button', { name: 'first tool' })
      await first.focus()
      await page.waitForTimeout(400)
      check(await page.getByRole('tooltip').filter({ hasText: 'first tool' }).isVisible().catch(() => false) === false, 'coarse pointer showed a visible tooltip')
    } finally {
      await ctx.close()
    }
  }

  // 2. Stationary pointer cannot steal End/Home keyboard highlight in a scrolling Menu; CSS hover + click remain intact.
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', reducedMotion: 'no-preference' })
    try {
      const page = await ctx.newPage()
      page.setDefaultTimeout(5000)
      await page.goto(`${base}/check/choices-harness.html?behaviors`)
      await page.locator('[data-loaded]').waitFor()
      const trigger = page.getByRole('button', { name: 'long menu' })
      await trigger.focus()
      await page.keyboard.press('ArrowDown')
      const menu = page.getByRole('menu', { name: 'long menu' })
      await menu.waitFor()
      const scrollable = await menu.evaluate((node) => node.scrollHeight > node.clientHeight)
      check(scrollable, 'long menu did not scroll')

      const item04 = menu.getByRole('menuitem', { name: 'item 04' })
      const box = await item04.boundingBox()
      const [mx, my] = [box.x + box.width / 2, box.y + box.height / 2]
      await page.mouse.move(mx, my, { steps: 2 })
      await settledFrames(page)
      const hoverState = await page.evaluate(() => {
        const hovered = [...document.querySelectorAll('[role=menuitem]')].find((node) => node.textContent === 'item 04')
        return {
          active: document.activeElement?.textContent,
          highlighted: [...document.querySelectorAll('[data-highlighted]')].map((node) => node.textContent),
          decoration: hovered ? getComputedStyle(hovered).textDecorationLine : '',
        }
      })
      check(hoverState.decoration.includes('underline'), `deliberate pointer hover lost CSS underline feedback (${hoverState.decoration})`)
      check(hoverState.active === 'item 01' && hoverState.highlighted.length === 1 && hoverState.highlighted[0] === 'item 01',
        `pointer hover stole keyboard highlight: active=${hoverState.active} highlighted=${JSON.stringify(hoverState.highlighted)}`)

      await page.keyboard.press('End')
      await settledFrames(page)
      // Simulate stationary pointer re-hit after scroll beneath the cursor.
      await page.mouse.move(mx, my)
      await settledFrames(page)
      const endState = await page.evaluate(() => ({
        active: document.activeElement?.textContent,
        highlighted: [...document.querySelectorAll('[data-highlighted]')].map((node) => node.textContent),
      }))
      check(endState.active === 'item 28' && endState.highlighted.length === 1 && endState.highlighted[0] === 'item 28',
        `stationary pointer stole End highlight: active=${endState.active} highlighted=${JSON.stringify(endState.highlighted)}`)

      await page.keyboard.press('Home')
      await settledFrames(page)
      await page.mouse.move(mx, my)
      await settledFrames(page)
      const homeState = await page.evaluate(() => ({
        active: document.activeElement?.textContent,
        highlighted: [...document.querySelectorAll('[data-highlighted]')].map((node) => node.textContent),
      }))
      check(homeState.active === 'item 01' && homeState.highlighted.length === 1 && homeState.highlighted[0] === 'item 01',
        `stationary pointer stole Home highlight: active=${homeState.active} highlighted=${JSON.stringify(homeState.highlighted)}`)

      const item05 = menu.getByRole('menuitem', { name: 'item 05' })
      const box5 = await item05.boundingBox()
      await page.mouse.move(box5.x + box5.width / 2, box5.y + box5.height / 2, { steps: 2 })
      await settledFrames(page)
      const beforeClick = await page.evaluate(() => document.activeElement?.textContent)
      check(beforeClick === 'item 01', `deliberate hover before click moved keyboard focus to ${beforeClick}`)
      await item05.click()
      await menu.waitFor({ state: 'hidden' })
      check(await page.locator('[data-picked]').textContent() === 'item 05', 'clicking a hovered menu item did not run its action')
    } finally {
      await ctx.close()
    }
  }

  // 3. Fractional-width non-scrolling phone menu must not show a 1-device-pixel right-edge scroll-cue shade line.
  const phoneCases = [
    { width: 390, colorScheme: 'light', dpr: 2 },
    { width: 390, colorScheme: 'dark', dpr: 2 },
    { width: 320, colorScheme: 'light', dpr: 3 },
    { width: 320, colorScheme: 'dark', dpr: 3 },
  ]
  for (const spec of phoneCases) {
    const ctx = await browser.newContext({
      viewport: { width: spec.width, height: 844 },
      deviceScaleFactor: spec.dpr,
      colorScheme: spec.colorScheme,
      hasTouch: true,
      isMobile: true,
    })
    try {
      const page = await ctx.newPage()
      page.setDefaultTimeout(5000)
      await page.goto(`${base}/check/choices-harness.html?behaviors&menuWidth=210.4px&menuOffset=0px`)
      await page.locator('[data-loaded]').waitFor()
      await page.getByRole('button', { name: 'compact menu' }).click()
      const menu = page.getByRole('menu', { name: 'compact menu' })
      await menu.waitFor()
      const rect = await menu.evaluate((node) => {
        const box = node.getBoundingClientRect()
        return { x: box.x, y: box.y, w: box.width, h: box.height, scrollHeight: node.scrollHeight, clientHeight: node.clientHeight }
      })
      check(rect.scrollHeight === rect.clientHeight, `compact menu (${spec.width} ${spec.colorScheme} @${spec.dpr}x) unexpectedly scrolled (${rect.scrollHeight} vs ${rect.clientHeight})`)
      const pad = 2
      const clipX = Math.floor(rect.x) - pad
      const clipY = Math.floor(rect.y) - pad
      const clipW = Math.ceil(rect.x + rect.w) - clipX + pad
      const clipH = Math.ceil(rect.y + rect.h) - clipY + pad
      const png = await page.screenshot({ animations: 'disabled', clip: { x: clipX, y: clipY, width: clipW, height: clipH } })
      const dataUrl = `data:image/png;base64,${png.toString('base64')}`
      const edge = await page.evaluate(async ({ dataUrl, dpr, rect, clipX, clipY }) => {
        const img = new Image()
        img.src = dataUrl
        await img.decode()
        const canvas = document.createElement('canvas')
        canvas.width = img.width
        canvas.height = img.height
        const ctx2d = canvas.getContext('2d')
        ctx2d.drawImage(img, 0, 0)
        const { data, width } = ctx2d.getImageData(0, 0, canvas.width, canvas.height)
        const px = (x, y) => { const i = (y * width + x) * 4; return [data[i], data[i + 1], data[i + 2]] }
        const rightEdge = Math.floor((rect.x + rect.w - clipX) * dpr)
        const bottomPx = Math.floor((rect.y + rect.h - clipY) * dpr) - 1
        const yAbove = bottomPx - Math.round(24 * dpr)
        const yCueStart = bottomPx - Math.round(14 * dpr)
        const yCueEnd = bottomPx - 1
        const ref = px(rightEdge - Math.round(12 * dpr), yAbove)
        let worstDiff = 0
        let worstDetail = null
        for (let x = rightEdge - 3; x <= rightEdge + 1; x++) {
          const above = px(x, yAbove)
          const isInterior = Math.max(Math.abs(above[0] - ref[0]), Math.abs(above[1] - ref[1]), Math.abs(above[2] - ref[2])) <= 1
          if (!isInterior) continue
          for (let y = yCueStart; y <= yCueEnd; y++) {
            const c = px(x, y)
            const diff = Math.max(Math.abs(c[0] - ref[0]), Math.abs(c[1] - ref[1]), Math.abs(c[2] - ref[2]))
            if (diff > worstDiff) {
              worstDiff = diff
              worstDetail = { x, y, rgb: c, ref }
            }
          }
        }
        return { worstDiff, worstDetail }
      }, { dataUrl, dpr: spec.dpr, rect, clipX, clipY })
      check(edge.worstDiff <= 2,
        `fractional menu right-edge shade line (${spec.width} ${spec.colorScheme} @${spec.dpr}x): max RGB diff ${edge.worstDiff} (${JSON.stringify(edge.worstDetail)})`)
    } finally {
      await ctx.close()
    }
  }

  // 4. Composable Menu: separator, closeOnClick=false, pointer & keyboard submenu open/action/close, onOpenChangeComplete, and ⌘K palette handoff.
  async function openComposedMenuHarness() {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light', reducedMotion: 'no-preference' })
    const page = await ctx.newPage()
    page.setDefaultTimeout(5000)
    await page.goto(`${base}/check/choices-harness.html?behaviors`)
    await page.locator('[data-loaded]').waitFor()
    const trigger = page.getByRole('button', { name: 'composed menu' })
    const rootMenu = page.getByRole('menu', { name: 'composed menu' })
    const subTrigger = rootMenu.getByRole('menuitem', { name: 'saved view' })
    const subMenu = page.getByRole('menu', { name: 'saved view' })
    const completions = () => page.locator('[data-menu-completions]').textContent()
    const stayCount = () => page.locator('[data-stay-count]').textContent()
    const action = () => page.locator('[data-composed-action]').textContent()
    return { ctx, page, trigger, rootMenu, subTrigger, subMenu, completions, stayCount, action }
  }

  // 4a. Pointer: separator renders, closeOnClick=false keeps menu open, hover does not open submenu, click opens submenu and closes all on action.
  {
    const { ctx, page, trigger, rootMenu, subTrigger, subMenu, completions, stayCount, action } = await openComposedMenuHarness()
    try {
      await trigger.click()
      await rootMenu.waitFor()
      check(await rootMenu.getByRole('separator').isVisible(), 'composed menu separator did not render')

      const retry = rootMenu.getByRole('menuitem', { name: 'retry loading' })
      await retry.click()
      await settledFrames(page)
      check(await stayCount() === '1', `closeOnClick=false click did not run action (count=${await stayCount()})`)
      check(await rootMenu.isVisible(), 'closeOnClick=false item closed the root menu on click')
      check(!(await completions()).includes('close'), `onOpenChangeComplete(false) fired while menu stayed open (${await completions()})`)

      await subTrigger.hover()
      await page.waitForTimeout(200)
      check(await subMenu.isVisible().catch(() => false) === false, 'submenu opened on hover despite openOnHover=false')

      await subTrigger.click()
      await subMenu.waitFor()
      check(await subMenu.getByText('saved view', { exact: true }).isVisible(), 'submenu passive content did not render')

      await subMenu.getByRole('menuitem', { name: 'stay in submenu' }).click()
      await settledFrames(page)
      check(await stayCount() === '2', `submenu closeOnClick=false did not run action (count=${await stayCount()})`)
      check(await subMenu.isVisible() && await rootMenu.isVisible(), 'submenu closeOnClick=false closed menu')

      await subMenu.getByRole('menuitem', { name: 'open saved view' }).click()
      await subMenu.waitFor({ state: 'hidden' })
      await rootMenu.waitFor({ state: 'hidden' })
      await page.waitForFunction(() => document.querySelector('[data-menu-completions]')?.textContent?.endsWith('close'))
      check(await action() === 'open saved view', `pointer submenu action failed (${await action()})`)
    } finally {
      await ctx.close()
    }
  }

  // 4b. Keyboard (fresh page): open root, navigate to submenu, ArrowRight/Escape/Enter/ArrowLeft/action, closeOnClick=false on Enter, and onOpenChangeComplete after close.
  {
    const { ctx, page, trigger, rootMenu, subTrigger, subMenu, completions, stayCount, action } = await openComposedMenuHarness()
    try {
      await trigger.focus()
      await page.keyboard.press('ArrowDown')
      await rootMenu.waitFor()
      await page.waitForFunction(() => document.activeElement?.textContent === 'primary action')
      await page.keyboard.press('ArrowDown')
      await page.waitForFunction(() => document.activeElement?.textContent?.includes('saved view'))
      await page.keyboard.press('ArrowRight')
      await subMenu.waitFor()
      await page.waitForFunction(() => document.activeElement?.textContent === 'open saved view')

      await page.keyboard.press('Escape')
      await subMenu.waitFor({ state: 'hidden' })
      check(await rootMenu.isVisible(), 'Escape from submenu closed the root menu')
      check(await subTrigger.evaluate((node) => node === document.activeElement), 'Escape from submenu did not return focus to submenu trigger')

      await page.keyboard.press('Enter')
      await subMenu.waitFor()
      await page.waitForFunction(() => document.activeElement?.textContent === 'open saved view')
      await page.keyboard.press('ArrowLeft')
      await subMenu.waitFor({ state: 'hidden' })
      check(await rootMenu.isVisible(), 'ArrowLeft from submenu closed the root menu')
      check(await subTrigger.evaluate((node) => node === document.activeElement), 'ArrowLeft from submenu did not return focus to submenu trigger')

      await page.keyboard.press('ArrowDown')
      await page.waitForFunction(() => document.activeElement?.textContent === 'retry loading')
      await page.keyboard.press('Enter')
      await settledFrames(page)
      check(await stayCount() === '1', `keyboard closeOnClick=false did not run action (count=${await stayCount()})`)
      check(await rootMenu.isVisible(), 'keyboard closeOnClick=false closed the root menu')
      check(!(await completions()).includes('close'), `keyboard closeOnClick=false fired onOpenChangeComplete(false) (${await completions()})`)

      await page.keyboard.press('ArrowUp')
      await page.waitForFunction(() => document.activeElement?.textContent?.includes('saved view'))
      await page.keyboard.press('ArrowRight')
      await subMenu.waitFor()
      await page.waitForFunction(() => document.activeElement?.textContent === 'open saved view')
      await page.keyboard.press('Enter')
      await subMenu.waitFor({ state: 'hidden' })
      await rootMenu.waitFor({ state: 'hidden' })
      await page.waitForFunction(() => document.querySelector('[data-menu-completions]')?.textContent?.endsWith('close'))
      check(await action() === 'open saved view', `keyboard submenu action failed (${await action()})`)
      check(await trigger.evaluate((node) => node === document.activeElement), 'keyboard submenu action did not return focus to root trigger')
    } finally {
      await ctx.close()
    }
  }

  // 4c. Shared Menu + Submenu obeys the palette rule: ⌘K closes both menus and opens palette; one Escape returns focus to menu opener.
  {
    const { ctx, page, trigger, rootMenu, subTrigger, subMenu } = await openComposedMenuHarness()
    try {
      await trigger.click()
      await rootMenu.waitFor()
      await subTrigger.click()
      await subMenu.waitFor()
      const paletteKey = await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k')
      await page.keyboard.press(paletteKey)
      const paletteInput = page.getByRole('combobox', { name: 'palette query' })
      await paletteInput.waitFor()
      await subMenu.waitFor({ state: 'hidden' })
      await rootMenu.waitFor({ state: 'hidden' })
      await page.keyboard.type('zq')
      check(await paletteInput.inputValue() === 'zq', `palette input did not receive typed text after submenu ⌘K (${await paletteInput.inputValue()})`)
      await page.keyboard.press('Escape')
      await page.locator('.dialog.palette').waitFor({ state: 'hidden' })
      await settledFrames(page)
      check(await rootMenu.isVisible().catch(() => false) === false && await subMenu.isVisible().catch(() => false) === false, 'menu reopened after palette Escape')
      check(await trigger.evaluate((node) => node === document.activeElement), 'palette Escape after submenu did not return focus to menu opener')
    } finally {
      await ctx.close()
    }
  }

  assert.deepEqual(failures, [], `${browserName}: shared choice behavior checks failed`)
}
