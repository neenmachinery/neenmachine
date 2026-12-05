import { mkdir } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { execFileSync } from 'node:child_process'
import { chromium, webkit } from 'playwright'
import { createServer } from 'vite'
import { composeCluster } from '../src/boardCompositor'

const [target, engine = 'chromium'] = process.argv.slice(2)
if (!target || (engine !== 'chromium' && engine !== 'webkit')) throw new Error('usage: bun check/board-visual.ts OUTPUT_DIRECTORY [chromium|webkit]')
const output = resolve(target, engine)
const revision = process.env.BOARD_VISUAL_REVISION ?? execFileSync('git', ['rev-parse', 'HEAD'], { encoding: 'utf8' }).trim()
const names = ['flow-long-labels', 'stack-mixed-human', 'cluster-dense-neighbors', 'compare-unicode', 'lanes-connections']
const criteria = ['hierarchy within three seconds', 'fits local human style', 'readable labels and balanced proportions', 'clear grouping, alignment and whitespace', 'continues nearby work']
const entries = []
const server = await createServer({
  server: { host: '127.0.0.1', port: 0 },
  plugins: [{ name: 'board-visual-stream', configureServer(vite) {
    vite.middlewares.use('/board/api/stream', (_request, response) => {
      response.writeHead(200, { 'Content-Type': 'text/event-stream' })
      response.write(': fixture\n\n')
    })
  } }],
})
await server.listen()
const base = server.resolvedUrls!.local[0]
try {
  const browser = await (engine === 'chromium' ? chromium : webkit).launch()
  try {
    await mkdir(output, { recursive: true })
    for (const fixture of names) {
      const { request, human, intent } = await Bun.file(new URL(`../../services/board/tests/fixtures/visual/${fixture}.json`, import.meta.url)).json()
      const { elements } = await composeCluster(request, { neighbors: human })
      const turn = { state: 'human', turn_id: null, agent: null }
      const snapshot = {
        id: fixture, title: fixture.replaceAll('-', ' '), version: 1, turn, updated_at: '2026-12-05T00:00:00Z', change_cursor: 1,
        elements: human, structure: { format: 'board/v1', items: [] },
        layout: { items: [], bounds: null, elements: elements.map(e => ({ ...e, id: `__nm_board_agent__${e.id}`, locked: true, frameId: e.frameId && `__nm_board_agent__${e.frameId}`, containerId: e.containerId && `__nm_board_agent__${e.containerId}`, boundElements: e.boundElements.map(ref => ({ ...ref, id: `__nm_board_agent__${ref.id}` })), ...Object.fromEntries(['startBinding', 'endBinding'].filter(key => e[key]).map(key => [key, { ...e[key] as object, elementId: `__nm_board_agent__${(e[key] as { elementId: string }).elementId}` }])) })) },
        image: { media_type: 'image/png', url: '', warnings: [] },
      }
      for (const viewport of [{ width: 1440, height: 900 }, { width: 320, height: 568 }]) for (const theme of ['light', 'dark'] as const) {
        const context = await browser.newContext({ viewport, colorScheme: theme, deviceScaleFactor: 1, reducedMotion: 'reduce', serviceWorkers: 'block' })
        try {
          await context.route('**/*', async route => {
            const url = route.request().url()
            if (url.startsWith(base)) return route.continue()
            const font = new URL(url).pathname.match(/\/fonts\/([A-Za-z]+\/[A-Za-z0-9-]+\.woff2)$/)?.[1]
            if (font) {
              const asset = Bun.file(`node_modules/@excalidraw/excalidraw/dist/prod/fonts/${font}`)
              if (await asset.exists()) return route.fulfill({ body: Buffer.from(await asset.arrayBuffer()), contentType: 'font/woff2', headers: { 'access-control-allow-origin': '*' } })
            }
            return route.abort()
          })
          await context.route('**/board/api/**', route => {
            const path = new URL(route.request().url()).pathname
            if (path.endsWith('/document')) return route.fulfill({ json: snapshot })
            if (path.endsWith('/history')) return route.fulfill({ json: { turns: [], items: [], next_before: null } })
            if (path.endsWith('/stream')) return route.continue()
            return route.fulfill({ status: 404 })
          })
          const page = await context.newPage()
          page.on('pageerror', error => console.error(error.message))
          page.on('response', response => { if (response.status() >= 400) console.error(response.status(), response.url()) })
          await page.goto(`${base}board/${fixture}`)
          await page.locator('.board-canvas canvas').first().waitFor()
          await page.getByText('live', { exact: true }).waitFor()
          await page.waitForFunction(() => [...document.fonts].some(font => font.family.replaceAll('"', '') === 'Noto Sans' && font.status === 'loaded'))
          if (viewport.width === 320) await page.waitForFunction(() => document.querySelector('[aria-label="reset zoom"]')?.textContent !== '100%')
          await page.waitForFunction(() => {
            const canvas = document.querySelector<HTMLCanvasElement>('.board-canvas canvas.static')
            const pixels = canvas?.getContext('2d')?.getImageData(0, 0, canvas.width, canvas.height).data
            return pixels && pixels.some((value, i) => i % 4 === 0 && value > 0 && value < 100)
          })
          const image = `${fixture}-${viewport.width}x${viewport.height}-${theme}.png`
          await page.evaluate(() => document.fonts.ready.then(() => null))
          await page.screenshot({ path: join(output, image), animations: 'disabled' })
          entries.push({ fixture, intent, viewport, theme, revision, image, criteria: criteria.map(criterion => ({ criterion, score: null, evidence: '' })) })
        } finally { await context.close() }
      }
    }
  } finally { await browser.close() }
} finally { await server.close() }
if (entries.length !== 20) throw new Error('expected exactly 20 images')
await Bun.write(join(output, 'score-sheet.json'), JSON.stringify({ engine, revision, reviewer: '', passing: 'At least 9/10 and no 0 on every image. Record a 0, 1, or 2 and one evidence sentence per criterion.', entries }, null, 2) + '\n')
