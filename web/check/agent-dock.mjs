// Run after `bun run build`. All agent traffic stays inside the loopback fixture.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const writes = []
let streams = 0
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 }, plugins: [{
  name: 'dock-fixture', configurePreviewServer(server) {
    server.middlewares.use('/agent/api/main/events', (_req, res) => {
      streams++
      res.once('close', () => { streams-- })
      res.writeHead(200, { 'Content-Type': 'text/event-stream' }).write(': ready\n\n')
    })
  },
}] })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) for (const colorScheme of ['light', 'dark']) {
        writes.length = 0
        const touch = width < 700
        const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme, hasTouch: touch, isMobile: touch, serviceWorkers: 'block', reducedMotion: 'reduce' })
        try {
          await context.route('**/*', route => {
            const { origin, pathname } = new URL(route.request().url())
            if (origin !== base) return route.abort()
            if (!pathname.includes('/api/') || pathname.endsWith('/main/events')) return route.continue()
            if (pathname === '/agent/api/main/messages') {
              writes.push(route.request().postDataJSON())
              return route.fulfill({ status: 202, json: { event_id: 'delivery', state: 'accepted', position: 0, reason: null } })
            }
            if (pathname === '/agent/api/main') return route.fulfill({ json: { conversation_id: 'main', messages: [], queue: [], active: null, approvals: [], warnings: [], has_older: false, status: { state: 'ready' }, last_event_id: 0 } })
            if (pathname === '/agent/api/accounts') return route.fulfill({ json: { accounts: [], providers: [], resident_conversation_id: 'main' } })
            if (pathname.startsWith('/agent/api/') && pathname !== '/agent/api/status') throw new Error(`unexpected agent route ${pathname}`)
            return route.fulfill({ json: { engine: 'ready', items: [], events: [], sources: [], services: [], checked_at: '2026-12-17T00:00:00Z', next: null, storage: null, error: null } })
          })
          const page = await context.newPage()
          await page.goto(base)
          const opener = page.getByRole('button', { name: 'agent dock', exact: true })
          await opener.click()
          const dock = page.getByRole(touch ? 'dialog' : 'complementary', { name: touch ? 'agent' : 'agent dock', exact: true })
          const composer = dock.getByLabel('message to the main agent')
          await composer.fill('one resident draft')
          assert.equal(await dock.getByRole('button', { name: /new conversation|switch conversation/i }).count(), 0)
          if (!touch) await dock.getByRole('separator', { name: 'resize agent dock' }).waitFor()
          await composer.press('Escape')
          await dock.waitFor({ state: 'hidden' })
          await page.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'agent dock')
          await opener.click()
          assert.equal(await composer.inputValue(), 'one resident draft')
          await dock.getByRole('link', { name: 'open agent page' }).click()
          await page.waitForURL(`${base}/agent`)
          const field = page.getByLabel('message to the main agent')
          assert.equal(await field.inputValue(), 'one resident draft')
          await page.getByRole('button', { name: 'send message' }).click()
          await page.getByText('queued, position 1').waitFor()
          assert.equal(writes.length, 1)
          assert.deepEqual(Object.keys(writes[0]).sort(), ['delivery_id', 'text'])
          assert.equal(writes[0].text, 'one resident draft')
          assert.equal(streams, 1, 'only the current view keeps a stream open')
          console.log(`pass dock ${engine.name()} ${width} ${colorScheme}`)
        } finally { await context.close() }
      }
    } finally { await browser.close() }
  }
} finally { await server.close() }
