// Focused browser gate for NM-100: board desktop undo/redo viewport containment, target sizes,
// populated-board draw/undo/redo interaction, keyboard focus, overlay rules, and phone 44px parity.
// After `bun run --bun build`, run from `web/`: `node check/board-undo-redo.mjs [http://127.0.0.1:<port>]`
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const now = '2026-12-22T06:00:00Z'
const boardId = 'nm100-board-undo-redo'
const boardApi = `/board/api/boards/${boardId}`
const presence = {
  presence_id: 'pres-nm100-self',
  actor: { name: 'operator', login: null, kind: 'human' },
  connected: true,
  status: 'editing',
  focus: [],
  target: null,
}

// Realistic populated board scene: two labelled boxes linked by an arrow.
const populatedElements = [
  {
    element: {
      id: 'node_ingest', type: 'rectangle', x: 80, y: 120, width: 220, height: 96, angle: 0,
      strokeColor: '#1e1e1e', backgroundColor: '#a5d8ff', fillStyle: 'solid', strokeWidth: 2,
      strokeStyle: 'solid', roughness: 0, opacity: 100, groupIds: [], frameId: null,
      roundness: null, seed: 101, boundElements: [{ id: 'label_ingest', type: 'text' }, { id: 'edge_main', type: 'arrow' }], locked: false,
    },
    revision: 1,
  },
  {
    element: {
      id: 'label_ingest', type: 'text', x: 110, y: 155, width: 160, height: 25, angle: 0,
      strokeColor: '#1e1e1e', backgroundColor: 'transparent', fillStyle: 'solid', strokeWidth: 2,
      strokeStyle: 'solid', roughness: 0, opacity: 100, groupIds: [], frameId: null,
      roundness: null, seed: 102, boundElements: null, locked: false,
      text: 'Ingest pipeline', originalText: 'Ingest pipeline', fontSize: 20, fontFamily: 5,
      textAlign: 'center', verticalAlign: 'middle', containerId: 'node_ingest', autoResize: true, lineHeight: 1.25,
    },
    revision: 1,
  },
  {
    element: {
      id: 'node_archive', type: 'rectangle', x: 420, y: 120, width: 220, height: 96, angle: 0,
      strokeColor: '#1e1e1e', backgroundColor: '#b2f2bb', fillStyle: 'solid', strokeWidth: 2,
      strokeStyle: 'solid', roughness: 0, opacity: 100, groupIds: [], frameId: null,
      roundness: null, seed: 103, boundElements: [{ id: 'label_archive', type: 'text' }, { id: 'edge_main', type: 'arrow' }], locked: false,
    },
    revision: 1,
  },
  {
    element: {
      id: 'label_archive', type: 'text', x: 450, y: 155, width: 160, height: 25, angle: 0,
      strokeColor: '#1e1e1e', backgroundColor: 'transparent', fillStyle: 'solid', strokeWidth: 2,
      strokeStyle: 'solid', roughness: 0, opacity: 100, groupIds: [], frameId: null,
      roundness: null, seed: 104, boundElements: null, locked: false,
      text: 'SQLite archive', originalText: 'SQLite archive', fontSize: 20, fontFamily: 5,
      textAlign: 'center', verticalAlign: 'middle', containerId: 'node_archive', autoResize: true, lineHeight: 1.25,
    },
    revision: 1,
  },
  {
    element: {
      id: 'edge_main', type: 'arrow', x: 300, y: 168, width: 120, height: 0, angle: 0,
      strokeColor: '#1e1e1e', backgroundColor: 'transparent', fillStyle: 'solid', strokeWidth: 2,
      strokeStyle: 'solid', roughness: 0, opacity: 100, groupIds: [], frameId: null,
      roundness: { type: 2 }, seed: 105, boundElements: null, locked: false,
      points: [[0, 0], [120, 0]], startBinding: { elementId: 'node_ingest', focus: 0, gap: 4 },
      endBinding: { elementId: 'node_archive', focus: 0, gap: 4 }, startArrowhead: null, endArrowhead: 'arrow',
    },
    revision: 1,
  },
]

const scenePayload = {
  id: boardId,
  title: 'Architecture overview',
  revision: 3,
  updated_at: now,
  cursor: 3,
  elements: populatedElements,
  tombstones: [],
  presence: [],
}

const viewports = [
  { name: '1440x900', width: 1440, height: 900, mobile: false, minTarget: 40 },
  { name: '1920x1080', width: 1920, height: 1080, mobile: false, minTarget: 40 },
  { name: '390x844', width: 390, height: 844, mobile: true, minTarget: 44 },
]
const themes = ['light', 'dark']
const engines = [['chromium', chromium], ['webkit', webkit]]
  .filter(([name]) => !process.env.SWEEP_BROWSER || name === process.env.SWEEP_BROWSER)
assert.ok(engines.length, `SWEEP_BROWSER must be chromium or webkit, not ${process.env.SWEEP_BROWSER}`)

const server = process.argv[2] ? null : await preview({
  root: fileURLToPath(new URL('..', import.meta.url)),
  preview: { host: '127.0.0.1', port: 0, strictPort: true },
})
const base = process.argv[2] ?? `http://127.0.0.1:${server.httpServer.address().port}`
const baseOrigin = new URL(base).origin

async function setupBoardPage(context) {
  const page = await context.newPage()
  page.setDefaultTimeout(5000)
  await page.addInitScript(({ path, snapshot }) => {
    const origFetch = window.fetch.bind(window)
    window.fetch = (input, options) => {
      if (typeof input !== 'string' || new URL(input, location.origin).pathname !== path) return origFetch(input, options)
      const body = new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(`event: snapshot\ndata: ${JSON.stringify(snapshot)}\n\n`))
          options?.signal?.addEventListener('abort', () => { try { controller.close() } catch {} }, { once: true })
        },
      })
      return Promise.resolve(new Response(body, { headers: { 'content-type': 'text/event-stream' } }))
    }
  }, { path: `${boardApi}/watch`, snapshot: { cursor: 3, title: scenePayload.title, presence: [] } })

  let rev = scenePayload.revision
  let cursor = scenePayload.cursor
  await context.route('**/*', async route => {
    const req = route.request()
    const url = new URL(req.url())
    if (url.origin !== baseOrigin) return route.abort()
    if (url.pathname === `${boardApi}/scene`) return route.fulfill({ json: scenePayload })
    if (url.pathname === `${boardApi}/presence` && req.method() === 'POST') {
      return route.fulfill({ json: { presence_id: presence.presence_id, cursor, presence } })
    }
    if (url.pathname === `${boardApi}/presence/${presence.presence_id}`) {
      if (req.method() === 'PATCH') return route.fulfill({ json: presence })
      if (req.method() === 'DELETE') return route.fulfill({ status: 204 })
    }
    if (url.pathname === `${boardApi}/apply` && req.method() === 'POST') {
      const body = req.postDataJSON()
      rev += 1
      cursor += 1
      const applied = (body?.operations ?? []).map(op => op.op === 'add' ? { id: op.element.id, revision: 1 } : { id: op.id, revision: (op.if_revision ?? 0) + 1 })
      return route.fulfill({ json: { board_revision: rev, cursor, operation_id: `op-${rev}`, applied } })
    }
    if (url.pathname === '/api/services') {
      return route.fulfill({ json: { checked_at: now, error: null, revision: 'fixture', storage: null, services: [] } })
    }
    return route.continue()
  })
  return page
}

const failures = []
try {
  for (const [engineName, engine] of engines) {
    const browser = await engine.launch()
    try {
      for (const vp of viewports) {
        for (const colorScheme of themes) {
          const cell = `${engineName} ${vp.name} ${colorScheme}`
          const context = await browser.newContext({
            viewport: { width: vp.width, height: vp.height },
            colorScheme,
            hasTouch: vp.mobile,
            isMobile: vp.mobile,
            serviceWorkers: 'block',
            reducedMotion: 'reduce',
          })
          try {
            const page = await setupBoardPage(context)
            const errors = []
            page.on('pageerror', e => errors.push(e.message))
            await page.goto(`${base}/board/${boardId}`)
            await page.locator('.board-connection.live').waitFor()
            await page.locator('.board-canvas canvas.interactive').first().waitFor()
            await page.getByRole('img', { name: `canvas minimap with ${populatedElements.length} items` }).waitFor()
            await page.evaluate(() => document.fonts.ready)
            await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))))

            const metrics = await page.evaluate(({ vp }) => {
              const rectOf = el => {
                if (!el) return null
                const r = el.getBoundingClientRect()
                return { left: +r.left.toFixed(2), top: +r.top.toFixed(2), right: +r.right.toFixed(2), bottom: +r.bottom.toFixed(2), width: +r.width.toFixed(2), height: +r.height.toFixed(2) }
              }
              const overlaps = (a, b) => a && b && a.width > 0 && b.width > 0 && a.left < b.right - 0.5 && a.right > b.left + 0.5 && a.top < b.bottom - 0.5 && a.bottom > b.top + 0.5
              const inspectControl = label => {
                const el = document.querySelector(`.board-canvas .excalidraw button[aria-label="${label}"]`)
                if (!el) return { found: false }
                const rect = rectOf(el)
                const cs = getComputedStyle(el)
                const container = el.closest('.undo-redo-buttons')
                const containerDisplay = container ? getComputedStyle(container).display : null
                const visible = cs.display !== 'none' && cs.visibility === 'visible' && containerDisplay !== 'none' && rect.width > 0 && rect.height > 0
                const cx = rect.left + rect.width / 2
                const cy = rect.top + rect.height / 2
                const hitNode = visible ? document.elementFromPoint(cx, cy) : null
                const hittable = Boolean(hitNode && (el.contains(hitNode) || hitNode === el))
                return { found: true, visible, rect, hittable, containerDisplay, disabled: el.disabled }
              }
              const undo = inspectControl('Undo')
              const redo = inspectControl('Redo')
              const zoom = rectOf(document.querySelector('.board-zoom'))
              const shapes = rectOf(document.querySelector(vp.mobile ? '.App-toolbar--mobile' : '.shapes-section'))
              const canvas = rectOf(document.querySelector('.board-canvas'))
              const excalidraw = document.querySelector('.excalidraw.excalidraw-container')
              const overflowX = document.documentElement.scrollWidth - document.documentElement.clientWidth
              const excalidrawOverflowY = excalidraw ? excalidraw.scrollHeight - excalidraw.clientHeight : 0

              const smallTargets = []
              if (vp.mobile) {
                for (const el of document.querySelectorAll('button, a, summary, label.ToolIcon, [role="button"]')) {
                  const cs = getComputedStyle(el)
                  if (cs.display === 'none' || cs.visibility === 'hidden') continue
                  if (el.closest('[hidden], [aria-hidden="true"], .visually-hidden, .sr-only')) continue
                  const r = el.getBoundingClientRect()
                  if (r.width === 0 && r.height === 0) continue
                  if (r.width < 43.99 || r.height < 43.99) {
                    smallTargets.push({ label: el.getAttribute('aria-label') || el.getAttribute('title') || el.textContent?.trim().slice(0, 40), width: +r.width.toFixed(2), height: +r.height.toFixed(2) })
                  }
                }
              }

              return {
                undo, redo, zoom, shapes, canvas, overflowX, excalidrawOverflowY, smallTargets,
                overlaps: {
                  undoRedo: overlaps(undo.rect, redo.rect),
                  undoZoom: overlaps(undo.rect, zoom),
                  redoZoom: overlaps(redo.rect, zoom),
                  undoShapes: overlaps(undo.rect, shapes),
                  redoShapes: overlaps(redo.rect, shapes),
                },
              }
            }, { vp })

            for (const [name, ctrl] of [['Undo', metrics.undo], ['Redo', metrics.redo]]) {
              if (!ctrl.found || !ctrl.visible) {
                failures.push(`${cell}: ${name} is not visible (container display=${ctrl.containerDisplay}, rect=${JSON.stringify(ctrl.rect)})`)
                continue
              }
              if (ctrl.rect.width + 0.01 < vp.minTarget || ctrl.rect.height + 0.01 < vp.minTarget) {
                failures.push(`${cell}: ${name} target ${ctrl.rect.width}x${ctrl.rect.height} below ${vp.minTarget}x${vp.minTarget}`)
              }
              if (ctrl.rect.left < -0.5 || ctrl.rect.top < -0.5 || ctrl.rect.right > vp.width + 0.5 || ctrl.rect.bottom > vp.height + 0.5) {
                failures.push(`${cell}: ${name} outside viewport ${vp.width}x${vp.height}: ${JSON.stringify(ctrl.rect)}`)
              }
              if (metrics.canvas && (ctrl.rect.left < metrics.canvas.left - 0.5 || ctrl.rect.top < metrics.canvas.top - 0.5 || ctrl.rect.right > metrics.canvas.right + 0.5 || ctrl.rect.bottom > metrics.canvas.bottom + 0.5)) {
                failures.push(`${cell}: ${name} outside .board-canvas ${JSON.stringify(metrics.canvas)}: ${JSON.stringify(ctrl.rect)}`)
              }
              if (!ctrl.hittable) {
                failures.push(`${cell}: ${name} center is not hittable via elementFromPoint (${JSON.stringify(ctrl.rect)})`)
              }
            }
            for (const [pair, hit] of Object.entries(metrics.overlaps)) {
              if (hit) failures.push(`${cell}: control overlap detected on ${pair}`)
            }
            if (metrics.overflowX > 0) failures.push(`${cell}: horizontal document overflow ${metrics.overflowX}px`)
            if (metrics.excalidrawOverflowY > 0) failures.push(`${cell}: .excalidraw-container vertical overflow ${metrics.excalidrawOverflowY}px`)
            if (metrics.smallTargets.length) failures.push(`${cell}: phone targets below 44px: ${JSON.stringify(metrics.smallTargets)}`)
            if (errors.length) failures.push(`${cell}: page errors: ${errors.join('; ')}`)

            console.log(`${cell}: Undo=${JSON.stringify(metrics.undo.rect)} Redo=${JSON.stringify(metrics.redo.rect)} zoom=${JSON.stringify(metrics.zoom)} overflowX=${metrics.overflowX} excalidrawOverflowY=${metrics.excalidrawOverflowY}`)

            // On desktop 1440x900 light, verify real draw -> click Undo -> click Redo, focus ring, and Cmd+K palette restore.
            if (vp.name === '1440x900' && colorScheme === 'light' && metrics.undo.visible && metrics.redo.visible) {
              const undoBtn = page.locator('.board-canvas .excalidraw button[aria-label="Undo"]')
              const redoBtn = page.locator('.board-canvas .excalidraw button[aria-label="Redo"]')
              const canvasEl = page.locator('.board-canvas canvas.interactive').first()
              const box = await canvasEl.boundingBox()
              await page.mouse.click(box.x + box.width * 0.75, box.y + box.height * 0.5)
              await page.keyboard.press('2')
              await page.mouse.move(box.x + box.width * 0.72, box.y + box.height * 0.42)
              await page.mouse.down()
              await page.mouse.move(box.x + box.width * 0.84, box.y + box.height * 0.56, { steps: 8 })
              await page.mouse.up()
              await page.getByRole('img', { name: `canvas minimap with ${populatedElements.length + 1} items` }).waitFor()
              await page.waitForFunction(() => !document.querySelector('.board-canvas .excalidraw button[aria-label="Undo"]')?.disabled)

              await undoBtn.click()
              await page.getByRole('img', { name: `canvas minimap with ${populatedElements.length} items` }).waitFor()
              await page.waitForFunction(() => !document.querySelector('.board-canvas .excalidraw button[aria-label="Redo"]')?.disabled)

              // Keyboard focus ring and Cmd+K overlay restore on the now-enabled Redo button.
              await redoBtn.focus()
              const focusRing = await redoBtn.evaluate(el => {
                const cs = getComputedStyle(el)
                return { focused: document.activeElement === el, outlineStyle: cs.outlineStyle, outlineWidth: parseFloat(cs.outlineWidth) }
              })
              if (!focusRing.focused) failures.push(`${cell}: Redo button could not receive focus`)
              if (engineName === 'chromium') {
                // Trigger keyboard focus-visible via Shift+Tab then Tab on Chromium.
                await page.keyboard.press('Shift+Tab')
                await page.keyboard.press('Tab')
                const ring = await redoBtn.evaluate(el => {
                  const cs = getComputedStyle(el)
                  return { focused: document.activeElement === el, visible: el.matches(':focus-visible'), outlineStyle: cs.outlineStyle, outlineWidth: parseFloat(cs.outlineWidth) }
                })
                if (!ring.focused || !ring.visible || ring.outlineStyle === 'none' || ring.outlineWidth < 2) {
                  failures.push(`${cell}: Redo button missing visible 2px keyboard focus ring: ${JSON.stringify(ring)}`)
                }
              }

              await redoBtn.focus()
              await page.keyboard.press(await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
              const palette = page.getByRole('dialog', { name: 'go to a page or search' })
              await palette.waitFor()
              await page.keyboard.press('Escape')
              await palette.waitFor({ state: 'hidden' })
              const restored = await redoBtn.evaluate(el => document.activeElement === el)
              if (!restored) failures.push(`${cell}: Escape from Cmd+K palette did not return focus to Redo button`)

              await redoBtn.click()
              await page.getByRole('img', { name: `canvas minimap with ${populatedElements.length + 1} items` }).waitFor()
              console.log(`  ${cell}: draw -> click Undo -> focus ring + Cmd+K/Escape -> click Redo passed`)
            }
          } finally {
            await context.close()
          }
        }
      }
    } finally {
      await browser.close()
    }
  }
} finally {
  await server?.close()
}

assert.deepEqual(failures, [], `board undo/redo gate failed:\n${failures.join('\n')}`)
console.log('PASS board undo/redo gate across engines, viewports, and themes')
