// Run after `bun run build`. All agent traffic stays inside the loopback fixture.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const writes = []
// NM-254: one turn with steps, and the step detail the dock fetches when one opens.
const step = (call_id, status, args, result, duration_ms) => ({ id: call_id, role: 'tool', text: '', state: null, delivery_id: null,
  tool: { call_id, name: 'bash', status, args, result, exit_code: status === 'done' ? 0 : 1, started_at: null, duration_ms, detail: true } })
// NM-254 S4: a reasoning row with a cut preview; its full text comes from the steps endpoint.
const thought = `I should check the repo first. ${'v'.repeat(4000)} then report.`
const reasoning = { id: 'r-1', role: 'reasoning', text: `I should check the repo first. ${'v'.repeat(240)}…`, state: null, delivery_id: null, tool: null,
  reasoning: { provider_summary: true, clipped: true } }
const messages = [
  { id: 'u-1', role: 'user', text: 'check the repo', state: 'sent', delivery_id: 'd-1', tool: null },
  reasoning,
  step('step-ok', 'done', 'git status --short', 'M web/src/pages/AgentSteps.tsx', 1200),
  step('step-long', 'error', 'z'.repeat(5000), 'boom', 80),
  step('step-big', 'done', 'w'.repeat(5000), 'ok', 20),
  { id: 'a-1', role: 'assistant', text: 'one change.', state: null, delivery_id: null, tool: null },
]
const detail = { args: { text: 'z'.repeat(5000), truncated: false }, result: { text: '', truncated: false, exit_code: 1, stdout: '', stderr: Array.from({ length: 60 }, (_, n) => `line ${n} ${'q'.repeat(n % 7 ? 2 : 400)}`).join('\n'), cwd_after: null, images: 0 } }
// No element of the dock scrolls sideways; a visually hidden (1 px) element is not shown.
const overflow = (dock) => dock.evaluate((root) => [root, ...root.querySelectorAll('*')].filter((el) => el.getBoundingClientRect().width > 1 && !el.closest('.sr-only')
  && (/^(auto|scroll|hidden|clip)$/.test(getComputedStyle(el).overflowX) || el.matches('pre')) && el.scrollWidth > el.clientWidth)
  .map((el) => `${el.localName}.${[...el.classList].slice(0, 2).join('.')} ${el.clientWidth}<${el.scrollWidth}`))
// NM-254: the scroller grows only by its rows; nothing (a visually hidden status word) reaches past the last one.
const phantom = (dock) => dock.locator('.agent-history').evaluate((el) => {
  const list = el.querySelector(':scope > ol')
  return el.scrollHeight - Math.max(el.clientHeight, Math.ceil(list.offsetTop + list.offsetHeight))
})
let streams = 0
let cursor = 0
const feeds = new Set()
const emitQueue = (active, queue = []) => {
  const frame = `id: ${++cursor}\nevent: queue\ndata: ${JSON.stringify({ queue, active, ended: null })}\n\n`
  for (const feed of feeds) feed.write(frame)
}
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 }, plugins: [{
  name: 'dock-fixture', configurePreviewServer(server) {
    server.middlewares.use('/agent/api/main/events', (_req, res) => {
      streams++
      feeds.add(res)
      res.once('close', () => { streams--; feeds.delete(res) })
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
        // Set once the dock opens a panel: the panel's reads get the engine-unavailable answer.
        let leaving = false
        const touch = width < 700
        const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme, hasTouch: touch, isMobile: touch, serviceWorkers: 'block', reducedMotion: 'reduce' })
        try {
          await context.route('**/*', route => {
            const { origin, pathname } = new URL(route.request().url())
            if (origin !== base) return route.abort()
            if (!pathname.includes('/api/') || pathname.endsWith('/main/events')) return route.continue()
            if (pathname === '/agent/api/main/messages') {
              writes.push(route.request().postDataJSON())
              return route.fulfill({ status: 202, json: { event_id: 'delivery', state: 'accepted', position: 0 } })
            }
            if (pathname === '/agent/api/main/steps/r-1') return route.fulfill({ json: { text: thought, provider_summary: true } })
            if (pathname.startsWith('/agent/api/main/steps/')) return route.fulfill({ json: detail })
            if (pathname === '/agent/api/main') return route.fulfill({ json: { conversation_id: 'main', messages, queue: [], active: null, warnings: [], has_older: false, status: { state: 'ready' }, last_event_id: 0 } })
            if (pathname === '/agent/api/accounts') return route.fulfill({ json: { accounts: [], providers: [], resident_conversation_id: 'main' } })
            if (leaving && pathname.startsWith('/agent/api/')) return route.fulfill({ status: 503, json: { code: 'engine_unavailable', detail: 'fixture' } })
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
          // Phone dock sheet gets the same close (x) IconButton at 44 px, and Tab focus shows a visible ring.
          if (touch) {
            const closeBtn = dock.getByRole('button', { name: 'close agent dock' })
            await closeBtn.waitFor()
            const box = await closeBtn.boundingBox()
            assert.ok(box && box.width >= 44 && box.height >= 44, `phone dock close button is 44px (${box?.width}x${box?.height})`)
          }
          // The queue sits above the composer, so starting a turn does not shift it; a ready thread shows no status and an
          // idle queue no text. The running row itself is shown.
          await dock.getByText('one change.').waitFor()
          assert.equal(await dock.locator('.agent-thread-state').textContent(), '')
          assert.equal((await dock.locator('aside[aria-label="queue"]').innerText()).trim(), '')
          const composerTop = () => dock.locator('form').evaluate((el) => el.getBoundingClientRect().top)
          const idleTop = await composerTop()
          emitQueue({ event_id: 'e-dock-run', channel: 'web', state: 'running', position: null, preview: 'run in dock', sent_at: '2026-12-17T12:00:00Z', abort_requested: false })
          await dock.getByRole('button', { name: 'stop running turn' }).waitFor()
          assert.equal(await composerTop(), idleTop, `dock composer top: idle vs running at ${width}`)
          await dock.locator('[data-event="e-dock-run"]').waitFor()
          emitQueue(null)
          await dock.getByRole('button', { name: 'stop running turn' }).waitFor({ state: 'detached' })
          assert.equal(await composerTop(), idleTop, `dock composer top: idle vs ended at ${width}`)
          // Focus path: no <body> stop after desktop dock; visible ring on first Tab in sheet (WebKit included).
          await composer.fill('')
          await composer.focus()
          await page.keyboard.press('Tab')
          if (touch) {
            const state = await page.evaluate(() => ({
              label: document.activeElement?.getAttribute('aria-label'),
              visible: document.activeElement?.matches(':focus-visible') ?? false,
              outline: document.activeElement ? getComputedStyle(document.activeElement).outlineStyle : 'none',
            }))
            assert.equal(state.label, 'agent settings', `sheet Tab wrapped to agent settings (got ${state.label})`)
            assert.equal(state.visible, true, `first focused control in sheet matches :focus-visible (${engine.name()})`)
            assert.notEqual(state.outline, 'none', `first focused control in sheet draws an outline (${engine.name()})`)
          } else {
            const tag = await page.evaluate(() => document.activeElement?.localName)
            assert.notEqual(tag, 'body', `desktop dock Tab must not stop on <body> (${engine.name()})`)
          }
          await composer.fill('one resident draft')
          // Steps in the dock: closed by default; opened, a long argument and its full output wrap.
          const group = dock.locator('.agent-tool-group')
          assert.equal(await group.locator('details[open]').count(), 0)
          // Closed, a finished turn names only what failed; its time and counts are the first line inside.
          assert.equal((await group.locator('summary').first().innerText()).trim(), '1 failed')
          await group.locator('summary').first().click()
          assert.equal(await group.locator('.agent-group-summary').innerText(), 'worked 1.3s · 3 tools · 1 reasoning · 1 failed')
          await group.locator('.agent-step').nth(3).waitFor()
          // Reasoning: closed; opened, shows full text directly whose long unbroken text wraps.
          const thinking = group.locator('.agent-step').first()
          assert.equal(await thinking.locator('details[open]').count(), 0, 'reasoning starts closed')
          assert.match(await thinking.locator('summary > .line-clamp-2').first().textContent(), /^reasoning summary I should check/)
          await thinking.locator('summary').first().click()
          await thinking.getByRole('region', { name: 'reasoning' }).getByText(/then report\.$/).waitFor()
          assert.equal(await thinking.locator('details details').count(), 0, 'no nested full reasoning disclosure')
          assert.deepEqual(await overflow(dock), [], 'no sideways scroll with reasoning open')
          assert.ok(await phantom(dock) <= 1, `no blank scroll space past the rows (${await phantom(dock)} px)`)
          const long = group.locator('.agent-step').nth(2)
          await long.locator('summary').first().click()
          await long.locator('pre[tabindex="0"]').nth(1).waitFor()
          assert.equal(await long.locator('details details').count(), 0, 'no nested full output disclosure')
          assert.deepEqual(await overflow(dock), [], 'no sideways scroll in the dock')
          assert.ok(await phantom(dock) <= 1, `no blank scroll space with a step open (${await phantom(dock)} px)`)
          await composer.focus()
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
          // The dock has the page's settings entry: a panel opens on the agent page and the dock closes behind it.
          await page.goBack()
          await opener.click()
          leaving = true
          await dock.getByRole('button', { name: 'agent settings', exact: true }).click()
          await page.getByRole('menuitem', { name: 'requests', exact: true }).click()
          await page.waitForURL(`${base}/agent?requests`)
          await dock.waitFor({ state: 'hidden' })
          console.log(`pass dock ${engine.name()} ${width} ${colorScheme}`)
        } finally { await context.close() }
      }
    } finally { await browser.close() }
  }
} finally { await server.close() }
