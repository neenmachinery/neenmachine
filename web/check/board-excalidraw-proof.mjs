// Manual external-seam proof against the isolated Vite fixture. Not imported by the product app.
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const base = process.argv[2]
const shots = process.argv[3]
if (!base || !shots) throw new Error('usage: node check/board-excalidraw-proof.mjs <vite-url> <screenshot-directory>')
await mkdir(shots, { recursive: true })

const expectedIds = ['bound-shape', 'arrow-target', 'bound-arrow', 'overlap-back', 'overlap-front', 'pressure-stroke', 'proof-frame', 'bound-text']
const reports = []

async function waitForStableRender(page) {
  await page.evaluate(async () => {
    await document.fonts.ready
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  })
}

async function captureScene(page) {
  const bounds = await page.locator('main > section').boundingBox()
  assert(bounds, 'canvas bounds are available')
  return page.screenshot({
    animations: 'disabled',
    caret: 'hide',
    clip: { x: bounds.x + 64, y: bounds.y + 72, width: bounds.width - 128, height: bounds.height - 112 },
  })
}

const sha256 = value => createHash('sha256').update(value).digest('hex')
for (const [engine, browserType] of Object.entries({ chromium, webkit })) {
  const browser = await browserType.launch()
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 820 }, serviceWorkers: 'block' })
    const pageErrors = []
    page.on('pageerror', error => pageErrors.push(error.message))
    await page.goto(`${base}/proof/board/`)
    await page.waitForFunction(() => window.boardProof?.actionState().ids.length === 8)
    await waitForStableRender(page)
    const beforePixels = await captureScene(page)
    await page.screenshot({ path: join(shots, `${engine}-before.png`), animations: 'disabled', caret: 'hide' })

    const beforeActions = await page.evaluate(() => window.boardProof.actionState())
    assert.deepEqual(beforeActions.ids, expectedIds, `${engine}: fixture order`)
    assert.equal(beforeActions.types.includes('image'), false, `${engine}: no image element`)
    assert.equal(await page.getByRole('button', { name: /image/i }).count(), 0, `${engine}: image action hidden`)
    assert.equal(await page.getByLabel('Library').isVisible(), false, `${engine}: library action hidden`)
    assert.equal(await page.getByRole('button', { name: /embed/i }).count(), 0, `${engine}: embed action hidden`)

    await page.keyboard.press('9')
    const imageShortcut = await page.evaluate(() => window.boardProof.actionState())
    assert.notEqual(imageShortcut.activeTool, 'image', `${engine}: image shortcut disabled`)
    assert.deepEqual(imageShortcut.ids, expectedIds, `${engine}: image shortcut did not mutate scene`)
    await page.keyboard.press('0')
    assert.equal(await page.getByLabel('Library').isVisible(), false, `${engine}: library shortcut disabled`)
    await page.keyboard.press(process.platform === 'darwin' ? 'Meta+K' : 'Control+K')
    await page.keyboard.press('Escape')
    const linkShortcut = await page.evaluate(() => window.boardProof.actionState())
    assert.deepEqual(linkShortcut.ids, expectedIds, `${engine}: link shortcut did not mutate scene`)

    const blocked = await page.evaluate(() => window.boardProof.blocked())
    assert.equal(blocked.length, 6, `${engine}: all blocked proof inputs exercised`)
    assert.equal(blocked.every(result => result.rejected), true, `${engine}: unsupported schema inputs rejected`)

    await page.evaluate(() => window.boardProof.saveReload())
    await page.waitForFunction(() => window.boardProof?.result().after !== null)
    const result = await page.evaluate(() => window.boardProof.result())
    assert.equal(result.error, '', `${engine}: reload error`)
    assert.deepEqual(result.saved, result.initial, `${engine}: save schema preserved canonical fixture`)
    assert.deepEqual(result.after, result.saved, `${engine}: fresh Excalidraw instance preserved canonical JSON`)
    assert.deepEqual(result.after.map(element => element.id), expectedIds, `${engine}: canonical z-order`)

    const byId = Object.fromEntries(result.after.map(element => [element.id, element]))
    assert.equal(byId['bound-text'].containerId, 'bound-shape', `${engine}: text container binding`)
    assert.equal(byId['bound-arrow'].startBinding.elementId, 'bound-shape', `${engine}: arrow start binding`)
    assert.equal(byId['bound-arrow'].endBinding.elementId, 'arrow-target', `${engine}: arrow end binding`)
    assert.equal(byId['bound-shape'].boundElements.some(item => item.id === 'bound-text'), true, `${engine}: reverse text binding`)
    assert.equal(byId['bound-shape'].boundElements.some(item => item.id === 'bound-arrow'), true, `${engine}: reverse arrow binding`)
    assert.equal(byId['arrow-target'].boundElements.some(item => item.id === 'bound-arrow'), true, `${engine}: reverse target binding`)
    assert.equal(result.after.filter(element => element.frameId === 'proof-frame').length, 7, `${engine}: frame membership`)
    assert.deepEqual(byId['overlap-back'].groupIds, ['proof-group'], `${engine}: group back member`)
    assert.deepEqual(byId['overlap-front'].groupIds, ['proof-group'], `${engine}: group front member`)
    assert.equal(result.after.indexOf(byId['overlap-front']) > result.after.indexOf(byId['overlap-back']), true, `${engine}: visible overlap z-order`)
    assert.equal(byId['bound-arrow'].seed, 303, `${engine}: arrow seed`)
    assert.equal(byId['pressure-stroke'].seed, 606, `${engine}: freehand seed`)
    assert.deepEqual(byId['pressure-stroke'].points, [[0, 0], [35, -25], [70, 25], [110, -5]], `${engine}: freehand points`)
    assert.deepEqual(byId['pressure-stroke'].pressures, [0.18, 0.55, 0.92, 0.35], `${engine}: freehand pressure`)
    assert.equal(byId['pressure-stroke'].simulatePressure, false, `${engine}: pressure mode`)

    await waitForStableRender(page)
    const afterPixels = await captureScene(page)
    assert.deepEqual(afterPixels, beforePixels, `${engine}: stable canvas pixels changed after fresh-instance reload`)
    await page.screenshot({ path: join(shots, `${engine}-after.png`), animations: 'disabled', caret: 'hide' })
    assert.deepEqual(pageErrors, [], `${engine}: browser errors`)
    reports.push({
      engine,
      ids: expectedIds,
      blocked,
      imageShortcut: imageShortcut.activeTool,
      sceneSha256: sha256(afterPixels),
      screenshots: [`${engine}-before.png`, `${engine}-after.png`],
    })
    console.log(`ok ${engine}: canonical JSON and stable canvas pixels survived save/reload; unsupported actions stayed closed`)
  } finally {
    await browser.close()
  }
}
console.log(JSON.stringify({ reports }, null, 2))
