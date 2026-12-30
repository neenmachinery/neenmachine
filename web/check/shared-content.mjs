// Start `bun run dev --host 127.0.0.1` in web/ first. Optional: SHOTS=<dir> BEFORE=<base vite URL>.
import assert from 'node:assert/strict'
import { mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium, webkit } from 'playwright'

const origin = process.argv[2]
assert.ok(origin, 'usage: node check/shared-content.mjs <vite URL>')
const { SHOTS: shots, BEFORE: before } = process.env
if (shots) mkdirSync(shots, { recursive: true })
const long = 'snapshot-0123456789abcdef'.repeat(8)
const columns = Array.from({ length: 100 }, (_, i) => i + 1)
const rows = {
  '/fixture/export.csv': `Name,Digest,State\nexport-a,${long},stable\nexport-b,checked,ready`,
  '/fixture/wide.csv': `${columns.map(i => `Field ${i}`).join(',')}\n${columns.map(i => `Value ${i}`).join(',')}`,
  '/fixture/snapshot.ts': `const snapshot = "${long}";`,
  '/fixture/readme.md': `## Preview source\n\nStored digest: ${long}`,
}
const failures = []
const report = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [version, base] of [['before', before], ['after', origin]]) {
      if (!base) continue
      for (const width of [1440, 390, 1920]) for (const colorScheme of ['light', 'dark']) {
        const cell = `${version}-${engine}-${width}-${colorScheme}`
        const page = await browser.newPage({ viewport: { width, height: width === 390 ? 844 : 900 }, colorScheme, reducedMotion: 'reduce', serviceWorkers: 'block', hasTouch: width === 390 })
        page.setDefaultTimeout(5000)
        const errors = []
        try {
          await page.route('**/*', route => {
            const request = route.request()
            const url = new URL(request.url())
            if (request.method() !== 'GET' || url.origin !== new URL(base).origin) return route.abort()
            if (url.pathname in rows) return route.fulfill({ contentType: 'text/plain', body: rows[url.pathname] })
            return route.continue()
          })
          page.on('pageerror', error => errors.push(error.message))
          await page.addInitScript(() => {
            const NativeWorker = Worker
            // Only the labelled fallback sample gets a null reply; all other inputs use the real worker.
            window.Worker = class extends NativeWorker {
              postMessage(message, ...rest) {
                if (message.text?.startsWith('> '.repeat(65))) {
                  setTimeout(() => this.dispatchEvent(new MessageEvent('message', { data: { id: message.id, value: null } })), 0)
                } else super.postMessage(message, ...rest)
              }
            }
            Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.copiedFixture = text } } })
          })
          await page.goto(new URL('/check/shared-content.html', base).href)
          await page.locator('#agent .agent-code').waitFor({ timeout: 9000 })
          await page.getByText('Value 100', { exact: true }).waitFor({ timeout: 9000 })
          await page.locator('#fallback .markdown-plain').waitFor({ timeout: 9000 })
          await page.locator('#preview .hljs').first().waitFor({ timeout: 9000 })
          await page.evaluate(async () => {
            await document.fonts.ready
            await Promise.allSettled(document.getAnimations().filter(a => Number.isFinite(a.effect?.getComputedTiming().endTime)).map(a => a.finished))
          })
          if (shots && width !== 1920) await page.screenshot({ path: join(shots, `${cell}.png`), fullPage: true, animations: 'disabled' })
          const geometry = await page.evaluate(() => {
            const suspects = [...document.querySelectorAll('*')].filter(el => el.clientWidth && getComputedStyle(el).overflowX !== 'visible')
            const overflow = suspects.filter(el => el.scrollWidth > el.clientWidth + 1).map(el => [el.tagName, el.className, el.scrollWidth, el.clientWidth])
            const beyond = [...document.querySelectorAll('main *')].filter(el => el.getBoundingClientRect().right > innerWidth + 1).slice(0, 10).map(el => [el.tagName, el.className, el.textContent.slice(0, 60), el.getBoundingClientRect().right])
            return { beyond, viewport: document.documentElement.clientWidth, document: document.documentElement.scrollWidth, body: document.body.scrollWidth, inspected: suspects.length, overflow }
          })
          report.push({ cell, ...geometry, errors })
          assert.deepEqual(errors, [])
          if (version === 'before') continue
          assert.equal(geometry.document, geometry.viewport, `document overflow: ${JSON.stringify(geometry.beyond)}`)
          assert.equal(geometry.body, geometry.viewport, 'body overflow')
          assert.deepEqual(geometry.overflow, [], 'inner overflow')
          if (width === 390 || width === 1440) {
            const facts = await page.locator('main > .facts').evaluate(list => {
              const { width } = list.getBoundingClientRect()
              const rows = [...list.children].map(row => row.getBoundingClientRect())
              const fullWidthRows = rows.filter((row, i) => width - row.width <= 2 && (!i || row.top >= rows[i - 1].bottom)).length
              return { fullWidthRows, columns: new Set(rows.map(row => row.left)).size }
            })
            if (width === 390) assert.equal(facts.fullWidthRows, 3, '390px long facts: one full-width row per fact')
            else assert.equal(facts.columns, 3, '1440px long facts: three columns')
          }
          const ratios = await page.evaluate(() => {
            const canvas = document.createElement('canvas').getContext('2d')
            function luminance(color) {
              canvas.clearRect(0, 0, 1, 1)
              canvas.fillStyle = color
              canvas.fillRect(0, 0, 1, 1)
              const rgb = [...canvas.getImageData(0, 0, 1, 1).data].slice(0, 3).map(v => v / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
              return rgb[0] * .2126 + rgb[1] * .7152 + rgb[2] * .0722
            }
            const ratio = (a, b) => (Math.max(a, b) + .05) / (Math.min(a, b) + .05)
            const badges = [...document.querySelectorAll('#badges > span')].map(el => ratio(luminance(getComputedStyle(el).color), luminance(getComputedStyle(document.documentElement).backgroundColor)))
            const notes = [...document.querySelectorAll('#notes > div')].map(el => ratio(luminance(getComputedStyle(el.firstElementChild).color), luminance(getComputedStyle(el).backgroundColor)))
            return { badges, notes }
          })
          report.at(-1).contrast = ratios
          assert.ok(ratios.badges.length === 6 && ratios.notes.length === 4 && [...ratios.badges, ...ratios.notes].every(r => r >= 4.5), 'badge and note label contrast')
          for (const section of ['reading', 'agent']) {
            const markdown = page.locator(`#${section} .markdown`)
            const paragraph = markdown.locator('p').first()
            assert.deepEqual(await paragraph.evaluate(el => {
              const css = getComputedStyle(el)
              const measure = document.createElement('span')
              measure.style.cssText = 'position:absolute;visibility:hidden;width:75ch'
              measure.style.font = css.font
              document.body.append(measure)
              const bounded = Math.abs(parseFloat(css.maxWidth) - measure.getBoundingClientRect().width) < 1
              measure.remove()
              return [css.fontSize, css.lineHeight, bounded, css.fontFamily.startsWith('system-ui')]
            }), ['16px', '25.6px', true, true])
            assert.equal(await markdown.getByRole('heading', { name: 'Retained snapshots' }).textContent(), '## Retained snapshots')
            const link = markdown.getByRole('link', { name: 'format reference' })
            assert.equal(await link.getAttribute('target'), '_blank')
            if (section === 'reading') {
              await markdown.locator('summary').click()
              assert.equal(await markdown.locator('details').evaluate(el => el.open), true)
            } else assert.equal(await markdown.locator('details').count(), 0)
          }
          assert.equal(await page.locator('h1').textContent(), 'Snapshot review')
          const table = page.locator('#reading table')
          assert.equal(await table.evaluate(el => getComputedStyle(el).tableLayout), 'fixed')
          assert.match(await page.getByRole('region', { name: 'wide.csv preview' }).ariaSnapshot(), /cell "Value 100"/)
          const code = page.locator('#reading pre').first()
          await code.focus()
          assert.ok(await code.evaluate(el => document.activeElement === el && el.tabIndex === 0))
          await page.getByRole('button', { name: 'Copy code', exact: true }).click()
          assert.equal(await page.locator('#agent [role=status]').textContent(), 'Copied')
          assert.match(await page.evaluate(() => window.copiedFixture), /^const snapshot/)
          await page.getByRole('button', { name: 'show source' }).click()
          assert.match(await page.locator('pre[aria-label="readme.md source"]').textContent(), /^## Preview source/)
          assert.equal(await page.locator('#fallback .agent-markdown-plain').count(), 1)
          assert.equal(await page.getByText('empty file.').count(), 1)
          assert.equal(await page.locator('#empty [role=meter], #empty .facts').count(), 0)
        } catch (error) {
          const finding = `${cell}: ${error.message}; page errors: ${errors.join('; ')}`
          console.error(finding)
          failures.push(finding)
        } finally {
          await page.close()
        }
      }
    }
  } finally {
    await browser.close()
  }
}
if (shots) writeFileSync(join(shots, '../geometry.json'), JSON.stringify(report, null, 2))
console.log(`${report.length} cells inspected; ${failures.length} failed`)
assert.deepEqual(failures, [])
