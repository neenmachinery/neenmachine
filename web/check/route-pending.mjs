// Local browser check against Vite preview (see header-width.mjs for Playwright setup):
// node web/check/route-pending.mjs http://localhost:4173
// Back/Forward and sidebar hops across tasks, activity and relay, sampled every ~10 ms, at 0, 100, 220 and 600 ms of API latency.
// A fast hop must keep the old page until the new one is ready; a slow hop may show the skeleton only after a beat, and
// then keeps it at least 200 ms (main.tsx `pendingMin`, less sampling slack) so it does not read as a flicker.
// Changing target mid-hop (a second click, or Back every 300 ms) must not bring the starting page back once the skeleton shows.
import assert from 'node:assert/strict'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const [base] = process.argv.slice(2)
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
// Hops that change target mid-way, 300 ms apart. `setup` builds history at 0 ms latency first.
const switches = [
  { name: 'click activity, then board', setup: [], steps: [['click', 'activity'], ['click', 'board']], path: '/board' },
  { name: 'back every 300 ms from pages', setup: ['activity', 'board', 'pages'], steps: [['back'], ['back'], ['back']], path: '/tasks' },
]
const results = []
const failures = []

// Samples the page every ~10 ms until `path` is ready (at least 400 ms, at most 3 s).
const sample = path => {
  const t0 = performance.now()
  const samples = window.__samples = []
  const read = () => {
    samples.push({
      t: Math.round(performance.now() - t0),
      path: location.pathname,
      skeleton: !!document.querySelector('.skeleton-page.route-pending'),
      heading: document.querySelector('.content main h1')?.textContent ?? null,
    })
    const ready = location.pathname === path && !samples.at(-1).skeleton && samples.at(-1).heading === path.slice(1)
    if (performance.now() - t0 < 400 || (!ready && performance.now() - t0 < 3000)) setTimeout(read, 10)
    else window.__sampled = true
  }
  window.__sampled = false
  read()
}
const act = async (page, action, name) => {
  if (action === 'click') await page.locator('nav').getByRole('link', { name, exact: true }).click()
  else if (action === 'back') await page.goBack({ waitUntil: 'commit' })
  else await page.goForward({ waitUntil: 'commit' })
}
const collect = async (page, row, path, start) => {
  await page.waitForFunction(() => window.__sampled)
  const samples = await page.evaluate(() => window.__samples)
  const done = samples.findIndex(sample => sample.path === path && sample.heading === path.slice(1) && !sample.skeleton)
  const first = samples.findIndex(sample => sample.skeleton)
  const gone = first < 0 ? -1 : samples.findIndex((sample, i) => i > first && !sample.skeleton)
  // The starting page shown again after the skeleton appeared, before the target is ready.
  const flash = first < 0 ? undefined : samples.slice(first, done < 0 ? undefined : done).find(sample => !sample.skeleton && sample.heading === start)
  Object.assign(row, {
    readyMs: samples[done]?.t ?? null, skeletonFromMs: samples[first]?.t ?? null,
    skeletonFrames: samples.filter(sample => sample.skeleton).length, skeletonMs: gone < 0 ? null : samples[gone].t - samples[first].t,
    flashMs: flash?.t ?? null,
  })
  results.push(row)
  const label = `${row.engine} ${row.latency}ms ${row.hop}`
  if (row.readyMs === null) failures.push(`${label}: never showed ${path}`)
  else if (!row.latency && row.skeletonFrames) failures.push(`${label}: blank skeleton at ${row.skeletonFromMs} ms on a fast hop`)
  else if (row.skeletonFrames && row.skeletonFromMs < 100) failures.push(`${label}: skeleton at ${row.skeletonFromMs} ms, before the delay`)
  else if (row.skeletonMs !== null && row.skeletonMs < 180) failures.push(`${label}: skeleton shown only ${row.skeletonMs} ms, a flicker`)
  else if (flash) failures.push(`${label}: ${start} page back at ${flash.t} ms after the skeleton showed`)
}

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const latency of [0, 100, 220, 600]) {
      const open = async () => {
        const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
        page.latency = 0
        await page.route('**/api/**', async route => {
          const { pathname } = new URL(route.request().url())
          if (route.request().method() !== 'GET') return route.abort()
          if (page.latency) await new Promise(resolve => setTimeout(resolve, page.latency))
          return route.fulfill({ json: pathname === '/tasks/api/changes' ? { items: [], next_cursor: 0, has_more: false } : fixtures[pathname] ?? empty })
        })
        await page.goto(base + '/tasks')
        await page.getByRole('heading', { name: 'tasks', level: 1 }).waitFor()
        return page
      }
      let page = await open()
      page.latency = latency
      for (const [action, name, path] of hops) {
        const start = await page.evaluate(() => location.pathname.slice(1))
        await page.evaluate(sample, path)
        await act(page, action, name)
        await collect(page, { engine, latency, hop: `${action} → ${path}` }, path, start)
      }
      await page.close()
      for (const { name, setup, steps, path } of switches) {
        page = await open()
        for (const link of setup) {
          await act(page, 'click', link)
          await page.getByRole('heading', { name: link, level: 1 }).waitFor()
        }
        page.latency = latency
        const start = await page.evaluate(() => location.pathname.slice(1))
        await page.evaluate(sample, path)
        for (const [i, [action, link]] of steps.entries()) {
          if (i) await page.waitForTimeout(300)
          await act(page, action, link)
        }
        await collect(page, { engine, latency, hop: name }, path, start)
        await page.close()
      }
    }
  } finally {
    await browser.close()
  }
}
console.table(results)
assert.equal(failures.join('\n'), '', 'a fast hop keeps the old page; a slow hop shows its skeleton only after the delay, for at least the minimum, and keeps it until idle')
