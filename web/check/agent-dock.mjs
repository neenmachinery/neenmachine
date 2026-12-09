// Run after `bun run build`: node check/agent-dock.mjs <screenshot-directory>
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const shots = process.argv[2]
if (!shots) throw new Error('pass the screenshot output directory')
await mkdir(shots, { recursive: true })
const now = '2026-12-07T12:00:00Z'
const activity = { id: 1, source: 'neenmachine', kind: 'service_up', title: 'agent service restarted', url: null, scope: null, actor: null, occurred_at: now }
const row = { id: 'example', title: 'service overview', updated_at: now, archived_at: null, running: false, preview: 'agent is ready', pending_approvals: 0 }
const message = (id, role, text, extra) => ({ id, role, text, state: null, tool: null, delivery_id: null, ...extra })
const toolNames = ['activity_events', 'tasks_tickets', 'artifacts_get', 'pages_list', 'board_get']
const history = [message('question', 'user', 'what needs attention this morning?'),
  ...Array.from({ length: 10 }, (_, i) => message(`tool-${i}`, 'tool', '', { tool: {
    call_id: `call-${i}`, name: toolNames[i % toolNames.length], status: i === 2 ? 'error' : 'done', summary: i === 2 ? 'artifact not found' : 'read complete',
  } })), message('answer', 'assistant', 'the agent service is back online. one artifact was not available.')]
let mock
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: 0 },
  plugins: [{ name: 'agent-proof', configurePreviewServer(server) {
    server.middlewares.use((req, res, next) => {
      const path = new URL(req.url, 'http://local').pathname
      if (!path.includes('/api/')) return next()
      const reply = (body, code = 200) => res.writeHead(code, { 'Content-Type': 'application/json' }).end(JSON.stringify(body))
      switch (path) {
        case '/activity/api/events': return reply({ events: [activity], next: null })
        case '/activity/api/events/1/detail': return reply({ event: activity, detail: null, error: null })
        case '/activity/api/sources': return reply({ sources: ['github', 'linear', 'neenmachine'].map(name => ({ name, status: 'ok', last_polled_at: now })), kinds: { github: [], linear: [], neenmachine: ['service_up'] } })
        case '/api/services': return reply({ services: [], checked_at: now, revision: 'fixture', error: null, storage: null })
        case '/agent/api/status': return reply({ engine: 'ready', host_context: mock.capable })
        case '/agent/api/approvals': return reply({ approvals: [] })
        case '/agent/api/conversations': return reply({ conversations: [row] })
        case '/agent/api/conversations/example': return reply({ ...row, messages: mock.messages, approvals: [], last_event_id: mock.cursor })
        case '/agent/api/conversations/example/audit': return reply({ events: [] })
        case '/agent/api/conversations/example/events': {
          mock.opens++
          const feeds = mock.feeds
          res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' }).write(': ready\n\n')
          feeds.add(res)
          res.once('close', () => feeds.delete(res))
          return
        }
        case '/agent/api/messages': {
          let raw = ''
          req.on('data', (chunk) => { raw += chunk })
          req.on('end', () => {
            const data = JSON.parse(raw)
            mock.sends.push(data)
            const user = message(data.delivery_id, 'user', data.text, { state: 'sent', delivery_id: data.delivery_id,
              context: data.context ? { ...data.context, label: 'Service restart · canonical' } : null })
            mock.messages.push(user)
            for (const feed of mock.feeds) feed.write(`id: ${++mock.cursor}\nevent: message\ndata: ${JSON.stringify(user)}\n\n`)
            reply({ conversation_id: row.id, message: user }, 202)
          })
          return
        }
        default: return reply({ items: [], conversations: [], next: null })
      }
    })
  } }] })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1440, 390]) for (const scheme of ['light', 'dark']) {
        const touch = width === 390
        mock = { capable: true, feeds: new Set(), messages: [...history], sends: [], cursor: 10, opens: 0 }
        const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch,
          colorScheme: scheme, serviceWorkers: 'block' })
        try {
          const page = await context.newPage()
          page.setDefaultTimeout(6000)
          await page.goto(`${base}/activity?id=1`)
          const trigger = page.locator(touch ? '.agent-preview-trigger' : '.agent-shell-trigger')
          await trigger.waitFor()
          page.on('pageerror', error => console.error(error))
          if (!touch) await page.keyboard.press(']')
          else await trigger.tap()
          const dock = touch ? page.getByRole('dialog', { name: 'agent', exact: true }) : page.getByRole('complementary', { name: 'agent dock' })
          const composer = dock.getByRole('textbox', { name: 'message', exact: true })
          const chip = dock.locator('.agent-context-chip')
          await chip.filter({ hasText: activity.title }).waitFor().catch(async error => { console.error(await page.locator('body').innerText()); throw error })
          assert.equal(await dock.locator('.agent-compose-hint').isVisible(), !touch)
          const group = dock.locator('.agent-tool-group summary')
          assert.equal(await group.count(), 1)
          assert.match(await group.textContent(), /used 10 tools.*1 failed.*activity_events/s)
          await group.click()
          await dock.getByText('artifact not found', { exact: true }).waitFor()
          await group.click()
          await composer.fill('tell me more about the restart')
          await composer.dispatchEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true })
          assert.equal(mock.sends.length, 0)
          await composer.press('Shift+Enter')
          assert.ok((await composer.inputValue()).endsWith('\n'))
          if (touch) {
            await composer.press('Enter')
            assert.equal(mock.sends.length, 0)
            await dock.getByRole('button', { name: 'send', exact: true }).tap()
          } else await composer.press('Enter')
          await dock.getByText('Service restart · canonical', { exact: true }).waitFor()
          assert.deepEqual(mock.sends[0].context, { kind: 'activity', id: '1' })
          await composer.fill('draft to keep')
          const filename = `${engine.name()}-${width}-${scheme}.png`
          await page.screenshot({ path: resolve(shots, filename) })
          await dock.getByRole('button', { name: 'remove page context' }).click()
          assert.equal(await chip.count(), 0)
          await dock.getByRole('button', { name: 'send', exact: true }).click()
          await dock.getByText('draft to keep', { exact: true }).waitFor()
          assert.equal('context' in mock.sends[1], false)
          if (!touch) {
            await page.getByRole('link', { name: 'home', exact: true }).click()
            await page.waitForURL(`${base}/`)
            assert.equal(await chip.count(), 0)
            await dock.getByText('Service restart · canonical', { exact: true }).waitFor()
          }
          await composer.fill('unsent draft to share')
          const historyLength = await page.evaluate(() => history.length)
          if (touch) await dock.getByRole('link', { name: 'open agent page' }).click()
          else {
            const nav = page.getByRole('navigation', { name: 'main' }).getByRole('link', { name: 'agent', exact: true })
            assert.equal(await nav.getAttribute('href'), '/agent')
            await nav.click()
          }
          await page.locator('main.agent').getByText('Service restart · canonical', { exact: true }).waitFor()
            .catch(error => assert.fail(`${touch ? 'dock link' : 'plain /agent from sidebar'} keeps the dock conversation visible: ${error.message}`))
          await page.waitForURL(`${base}/agent?id=example`)
          assert.equal(await page.getByRole('textbox', { name: 'message', exact: true }).inputValue(), 'unsent draft to share')
          assert.equal(await page.evaluate(() => history.length), historyLength + 1, 'restoring the id replaces the nav entry')
          assert.equal(mock.opens, 1, 'route and surface switches reuse the original event stream')
          assert.equal(mock.feeds.size, 1, 'the original event stream is still open')
          if (touch) {
            await page.getByRole('button', { name: 'conversations', exact: true }).click()
            await page.waitForURL(`${base}/agent`)
            await page.getByRole('link', { name: /service overview/ }).waitFor()
          }
          mock.capable = false
          await page.goto(`${base}/activity?id=1`)
          if (touch) await trigger.tap()
          else await trigger.click()
          await composer.waitFor()
          assert.equal(await chip.count(), 0)
          await composer.fill('send without capability')
          await dock.getByRole('button', { name: 'send', exact: true }).click()
          await dock.getByText('send without capability', { exact: true }).waitFor()
          assert.equal('context' in mock.sends[2], false)
          console.log(`pass ${engine.name()} ${width} ${scheme}`)
        } finally { await context.close() }
      }
    } finally { await browser.close() }
  }
} finally {
  for (const feed of mock?.feeds ?? []) feed.end()
  await new Promise((done) => server.httpServer.close(done))
}
