// Local browser check against Vite preview (see header-width.mjs for Playwright setup):
// node web/check/route-pending.mjs http://localhost:4173 [out.json]
// Back/Forward and sidebar hops across tasks, activity and relay, sampled every ~10 ms for 400 ms.
// A fast hop must keep the old page until the new one is ready; a slow (220 ms) hop may show the skeleton only after a beat.
import assert from 'node:assert/strict'
import { writeFile } from 'node:fs/promises'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const [base, out] = process.argv.slice(2)
const at = '2026-12-07T06:00:00Z'
const events = Array.from({ length: 80 }, (_, i) => ({
  id: i + 1, source: 'neenmachine', kind: 'artifact_uploaded', title: `uploaded report-${i + 1}.txt`, url: null, occurred_at: at,
}))
const fixtures = {
  '/activity/api/sources': {
    sources: ['github', 'linear', 'neenmachine'].map(name => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: [], linear: [], neenmachine: ['artifact_uploaded'] },
  },
  '/activity/api/events': { events, next: null },
}
const empty = { items: [], next_cursor: null, has_more: false, total: 0, limit: 50, offset: 0, services: [] }
const hops = [
  ['click', 'activity', '/activity'], ['click', 'relay', '/relay'],
  ['back', null, '/activity'], ['back', null, '/tasks'], ['forward', null, '/activity'], ['forward', null, '/relay'],
]
const results = []
const failures = []
const traces = []
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const latency of [0, 220]) {
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
      await page.route('**/api/**', async route => {
        const { pathname } = new URL(route.request().url())
        if (route.request().method() !== 'GET') return route.abort()
        if (latency) await new Promise(resolve => setTimeout(resolve, latency))
        return route.fulfill({ json: pathname === '/tasks/api/changes' ? { items: [], next_cursor: 0, has_more: false } : fixtures[pathname] ?? empty })
      })
      await page.goto(base + '/tasks')
      await page.getByRole('heading', { name: 'tasks', level: 1 }).waitFor()
      for (const [action, name, path] of hops) {
        await page.evaluate(path => {
          const t0 = performance.now()
          const samples = window.__samples = []
          const read = () => {
            const content = document.querySelector('.content')
            samples.push({
              t: Math.round(performance.now() - t0),
              path: location.pathname,
              skeleton: !!document.querySelector('.skeleton-page.route-pending'),
              text: content?.innerText.trim().length ?? 0,
              heading: document.querySelector('.content main h1')?.textContent ?? null,
            })
            const ready = location.pathname === path && !samples.at(-1).skeleton && samples.at(-1).heading === path.slice(1)
            if (performance.now() - t0 < 400 || (!ready && performance.now() - t0 < 3000)) setTimeout(read, 10)
            else window.__sampled = true
          }
          window.__sampled = false
          read()
        }, path)
        if (action === 'click') await page.locator('nav').getByRole('link', { name, exact: true }).click()
        else if (action === 'back') await page.goBack({ waitUntil: 'commit' })
        else await page.goForward({ waitUntil: 'commit' })
        await page.waitForFunction(() => window.__sampled)
        const samples = await page.evaluate(() => window.__samples)
        const done = samples.find(sample => sample.path === path && sample.heading === path.slice(1) && !sample.skeleton)
        const shown = samples.filter(sample => sample.skeleton)
        const row = {
          engine, latency, hop: `${action} → ${path}`,
          readyMs: done?.t ?? null, skeletonFromMs: shown[0]?.t ?? null, skeletonFrames: shown.length,
          minText: Math.min(...samples.map(sample => sample.text)),
          focus: await page.evaluate(() => { const a = document.activeElement; return `${a.tagName.toLowerCase()} ${a.getAttribute('aria-label') ?? a.textContent?.trim().slice(0, 20) ?? ''}` }),
        }
        // Each state change, for the before/after record.
        const trace = samples.filter((sample, i) => !i || ['path', 'skeleton', 'text', 'heading'].some(key => sample[key] !== samples[i - 1][key]))
        results.push(row)
        traces.push({ ...row, trace })
        const label = `${engine} ${latency}ms ${row.hop}`
        if (row.readyMs === null) failures.push(`${label}: never showed ${path}`)
        else if (!latency && shown.length) failures.push(`${label}: blank skeleton at ${row.skeletonFromMs} ms on a fast hop`)
        else if (shown.length && row.skeletonFromMs < 100) failures.push(`${label}: skeleton at ${row.skeletonFromMs} ms, before the delay`)
      }
      await page.close()
    }
  } finally {
    await browser.close()
  }
}
console.table(results)
if (out) await writeFile(out, JSON.stringify(traces, null, 2))
assert.equal(failures.join('\n'), '', 'a fast hop keeps the old page; a slow hop shows its skeleton only after the delay')
