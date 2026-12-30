// Focused browser regression for opening a search hit older than the snapshot and retaining its place after Markdown renders.
import assert from 'node:assert/strict'
import { dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium } from 'playwright'
import { createServer } from 'vite'

const web = dirname(fileURLToPath(new URL('../package.json', import.meta.url)))
const rows = Array.from({ length: 220 }, (_, index) => ({
  id: `search-${String(index).padStart(3, '0')}`,
  role: index % 2 ? 'user' : 'assistant',
  text: index === 10 ? `## olderneedle\n\n${'Matched answer with **formatted text** and enough detail to wrap. '.repeat(12)}`
    : `message ${index}: ${'surrounding context text '.repeat(14)}`,
  state: null, tool: null, delivery_id: null,
}))
const target = rows[10]
const contextRows = rows.slice(2, 19)
const snapshot = { conversation_id: 'main', last_event_id: 0, messages: rows.slice(-20), has_older: true,
  status: { state: 'ready' }, queue: [], active: null }
const contextBody = { target_id: target.id, messages: contextRows, has_before: true, has_after: true }

const vite = await createServer({ root: web, logLevel: 'error', server: { host: '127.0.0.1', port: 0 } })
await vite.listen()
const origin = vite.resolvedUrls.local[0].replace(/\/$/, '')
const browser = await chromium.launch()
const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: 'block' })
try {
  await context.route('**/agent/api/**', async (route) => {
    const url = new URL(route.request().url())
    const path = url.pathname.replace('/agent/api', '')
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/main') return json(snapshot)
    if (path === '/main/events') return route.fulfill({ status: 200, contentType: 'text/event-stream', body: ': ready\n\n' })
    if (path === '/main/search') return json({ results: [{ message_id: target.id, role: target.role,
      snippet: [{ text: 'olderneedle', hit: true }] }] })
    if (path === `/main/search/${target.id}/context`) return json(contextBody)
    if (path === '/accounts') return json({ resident_conversation_id: null, accounts: [], providers: [] })
    if (path === '/status') return json({ engine: 'ready', host_context: false })
    return json({ code: 'not_found', detail: 'No fixture.' }, 404)
  })
  const page = await context.newPage()
  const errors = []
  page.on('pageerror', (error) => errors.push(error.message))
  await page.goto(`${origin}/agent`)
  await page.getByRole('heading', { name: 'main agent', level: 1 }).waitFor()
  await page.getByRole('searchbox', { name: 'search the main thread' }).fill('olderneedle')
  const result = page.getByRole('button', { name: /assistant · show in context.*olderneedle/ })
  await result.waitFor()
  await result.click()
  const match = page.locator(`[data-row="${target.id}"]`)
  await match.waitFor({ state: 'attached' })
  await match.locator('h4').waitFor() // Markdown's worker has replaced the source text with rendered content.
  await page.waitForTimeout(250)
  const place = await page.evaluate((id) => {
    const row = document.querySelector(`[data-row="${id}"]`)
    const box = document.querySelector('.agent-history')
    const rowRect = row.getBoundingClientRect()
    const boxRect = box.getBoundingClientRect()
    return { focused: document.activeElement === row, visible: rowRect.top >= boxRect.top && rowRect.bottom <= boxRect.bottom,
      distanceFromBottom: box.scrollHeight - box.clientHeight - box.scrollTop }
  }, target.id)
  assert.equal(place.focused, true, 'the matched message receives focus')
  assert.equal(place.visible, true, 'the matched message stays in view after Markdown renders')
  assert.ok(place.distanceFromBottom > 48, 'Markdown rendering did not pin the context view to the bottom')
  await page.getByText('showing nearby messages · more before and after').waitFor()
  if (process.argv[2]) await page.screenshot({ path: process.argv[2], animations: 'disabled' })
  await page.getByRole('button', { name: 'back to results' }).click()
  assert.equal(await result.evaluate((node) => document.activeElement === node), true, 'back returns focus to the hit')
  assert.deepEqual(errors, [])
  console.log('PASS agent search context focus')
} finally {
  await context.close()
  await browser.close()
  await vite.close()
}
