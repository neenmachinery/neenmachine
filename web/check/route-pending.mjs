// Local browser check against Vite preview (starts its own preview on 127.0.0.1 if no URL arg is given):
// node web/check/route-pending.mjs [http://localhost:4173]
// Optional filters: ENGINES=<regex> CASES=<regex>
// Covers:
// 1. Existing pending-skeleton timing: fast hops keep the old page until ready; slow cold hops show the skeleton
//    only after the 150 ms delay, hold it at least 200 ms (main.tsx `pendingMin`, less sampling slack), and never
//    flash the starting page back once the skeleton shows.
// 2. NM-156 POP cache gates at one fast (<150 ms) and one slow (>150 ms) delay:
//    - Cold vs warm /board and /tasks POP: warm POP commits cached body before network completes with 0 skeleton
//      frames and triggers exactly one post-commit revalidation (no loop); cold slow POP preserves 150/200 timing.
//    - Revalidation error on /board: warm POP commits cached body without skeleton, transitions to route ErrorBoundary
//      with retry link on revalidation failure without skeleton, and leaves the POP cache unmodified.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { preview } from 'vite'

const { chromium, webkit } = (await import(process.env.PLAYWRIGHT ?? 'playwright')).default
const [argBase] = process.argv.slice(2)
const engineFilter = process.env.ENGINES ? new RegExp(process.env.ENGINES) : null
const caseFilter = process.env.CASES ? new RegExp(process.env.CASES) : null

const at = '2026-12-07T06:00:00Z'
const hex = (n) => n.toString(16).padStart(32, '0')
const author = { name: 'pending', login: null }
const makeProject = (name) => ({
  id: hex(1), key: 'ZETA', name, description: '', archived: false, version: 1,
  ticket_count: 1, open_ticket_count: 1, doc_count: 0, arc_count: 0, created_at: at, updated_at: at,
  created_by: author, updated_by: author,
})
const makeTickets = (project) => [{
  id: hex(17), key: 'ZETA-1', number: 1, title: 'pending ticket 1', status: 'todo', priority: 'none',
  labels: [], comment_count: 0, version: 1, created_at: at, updated_at: at,
  project: { id: project.id, key: project.key, name: project.name }, arc: null,
}]
const makeBoard = (title) => ({ id: hex(90), title, revision: 1, updated_at: at })

const events = Array.from({ length: 80 }, (_, i) => ({
  id: i + 1, source: 'neenmachine', kind: 'artifact_uploaded', title: `uploaded report-${i + 1}.txt`, url: null, occurred_at: at,
}))
const baseProject = makeProject('Alpha Project')
const fixtures = {
  '/api/services': { checked_at: at, revision: 'fixture', error: null, storage: null, services: [] },
  '/activity/api/sources': {
    sources: ['github', 'linear', 'neenmachine', 'slack', 'email', 'calendar'].map(name => ({ name, status: 'ok', last_polled_at: null })),
    kinds: { github: [], linear: [], neenmachine: ['artifact_uploaded'], slack: [], email: [], calendar: [] },
  },
  '/activity/api/events': { events, next: null },
  '/artifacts/api/pages': [],
  '/artifacts/api/page-notes': { notes: [], next_after: 0, has_more: false, reset_required: false },
  '/board/api/boards': { items: [makeBoard('Board v1')], total: 1, limit: 50, offset: 0 },
  '/tasks/api/projects': { items: [baseProject], total: 1, limit: 50, offset: 0 },
  '/tasks/api/tickets': { items: makeTickets(baseProject), next_cursor: null, has_more: false },
  '/tasks/api/views': { items: [], total: 0, limit: 100, offset: 0 },
  '/tasks/api/changes': { items: [], next_cursor: 0, has_more: false, reset_required: false },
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

const shouldRun = (name) => !caseFilter || caseFilter.test(name)

// Samples the page every ~10 ms until `path` is ready (at least 400 ms, at most 3 s).
const sample = path => {
  const t0 = performance.now()
  const samples = window.__samples = []
  const read = () => {
    const heading = document.querySelector('.content main h1')?.textContent?.trim() ?? null
    samples.push({
      t: Math.round(performance.now() - t0),
      path: location.pathname,
      skeleton: !!document.querySelector('.skeleton-page.route-pending'),
      heading,
    })
    const ready = location.pathname === path && !samples.at(-1).skeleton && heading?.toLowerCase() === path.slice(1)
    if (performance.now() - t0 < 400 || (!ready && performance.now() - t0 < 3000)) setTimeout(read, 10)
    else window.__sampled = true
  }
  window.__sampled = false
  read()
}
const act = async (page, action, name) => {
  if (action === 'click') await page.locator('nav').getByRole('link', { name: new RegExp(`^${name}$`, 'i') }).click()
  else if (action === 'back') await page.goBack({ waitUntil: 'commit' })
  else await page.goForward({ waitUntil: 'commit' })
}
const collect = async (page, row, path, start) => {
  await page.waitForFunction(() => window.__sampled)
  const samples = await page.evaluate(() => window.__samples)
  const target = path.slice(1)
  const done = samples.findIndex(s => s.path === path && s.heading?.toLowerCase() === target && !s.skeleton)
  const first = samples.findIndex(s => s.skeleton)
  const gone = first < 0 ? -1 : samples.findIndex((s, i) => i > first && !s.skeleton)
  // The starting page shown again after the skeleton appeared, before the target is ready.
  const flash = first < 0 ? undefined : samples.slice(first, done < 0 ? undefined : done).find(s => !s.skeleton && s.heading?.toLowerCase() === start)
  Object.assign(row, {
    readyMs: samples[done]?.t ?? null, skeletonFromMs: samples[first]?.t ?? null,
    skeletonFrames: samples.filter(s => s.skeleton).length, skeletonMs: gone < 0 ? null : samples[gone].t - samples[first].t,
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

// Continuous sampler for POP-cache assertions; stopped explicitly after revalidation and quiet window.
const startPopProbe = () => {
  const t0 = performance.now()
  const samples = window.__popSamples = []
  window.__popStop = false
  const tick = () => {
    const main = document.querySelector('.content main:not(.route-pending)')
    samples.push({
      t: Math.round(performance.now() - t0),
      path: location.pathname,
      skeleton: !!document.querySelector('.skeleton-page.route-pending'),
      heading: main?.querySelector('h1')?.textContent?.trim()?.toLowerCase() ?? null,
      text: main?.textContent ?? '',
      alert: !!main?.querySelector('[role="alert"]'),
    })
    if (!window.__popStop) setTimeout(tick, 10)
  }
  tick()
}

const stopPopProbe = async (page) => {
  await page.evaluate(() => { window.__popStop = true })
  return page.evaluate(() => window.__popSamples)
}

const summarizePopSamples = (samples, targetPath, expectedText) => {
  const target = targetPath.slice(1)
  const firstSkeleton = samples.findIndex((s) => s.skeleton)
  const skeletonGone = firstSkeleton < 0 ? -1 : samples.findIndex((s, i) => i > firstSkeleton && !s.skeleton)
  const ready = samples.findIndex((s) =>
    s.path === targetPath && !s.skeleton && s.heading === target && (!expectedText || s.text.includes(expectedText)),
  )
  return {
    readyMs: ready < 0 ? null : samples[ready].t,
    skeletonFrames: samples.filter((s) => s.skeleton).length,
    skeletonFromMs: firstSkeleton < 0 ? null : samples[firstSkeleton].t,
    skeletonMs: skeletonGone < 0 ? null : samples[skeletonGone].t - samples[firstSkeleton].t,
  }
}

const makeWaiter = () => {
  let resolve = () => {}
  const promise = new Promise((r) => { resolve = r })
  return { promise, resolve }
}

const withTimeout = (promise, ms, label) => Promise.race([
  promise,
  new Promise((_, reject) => setTimeout(() => reject(new Error(`timeout after ${ms}ms waiting for ${label}`)), ms)),
])

async function runPopCacheChecks(browser, engine, base) {
  const delays = [60, 260] // one fast (<150ms), one slow (>150ms)

  const openCachePage = async () => {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
    const state = {
      latency: 0,
      boardTitle: 'Board v1',
      boardStatus: 200,
      projectName: 'Alpha Project',
      counts: { board: 0, tasksProjects: 0 },
      waiters: { board: null, tasksProjects: null },
      gate: { board: null, tasksProjects: null },
    }
    await page.route('**/api/**', async (route) => {
      const { pathname } = new URL(route.request().url())
      if (route.request().method() !== 'GET') return route.abort()
      const delay = state.latency
      if (pathname === '/board/api/boards') {
        state.counts.board += 1
        if (state.gate.board) await state.gate.board.promise
        if (delay) await new Promise((r) => setTimeout(r, delay))
        const status = state.boardStatus
        const body = status >= 400
          ? { detail: 'board unavailable' }
          : { items: [makeBoard(state.boardTitle)], total: 1, limit: 50, offset: 0 }
        await route.fulfill({ status, json: body })
        state.waiters.board?.resolve()
        return
      }
      if (pathname === '/tasks/api/projects') {
        state.counts.tasksProjects += 1
        if (state.gate.tasksProjects) await state.gate.tasksProjects.promise
        if (delay) await new Promise((r) => setTimeout(r, delay))
        const proj = makeProject(state.projectName)
        await route.fulfill({ json: { items: [proj], total: 1, limit: 50, offset: 0 } })
        state.waiters.tasksProjects?.resolve()
        return
      }
      if (delay) await new Promise((r) => setTimeout(r, delay))
      if (pathname === '/tasks/api/tickets') {
        const proj = makeProject(state.projectName)
        return route.fulfill({ json: { items: makeTickets(proj), next_cursor: null, has_more: false } })
      }
      return route.fulfill({ json: fixtures[pathname] ?? empty })
    })
    return { page, state }
  }

  for (const delay of delays) {
    // 1. Cold POP on /board (initialization does not populate POP cache)
    const coldBoardName = `pop-cache board cold ${delay}ms`
    if (shouldRun(coldBoardName)) {
      const { page, state } = await openCachePage()
      try {
        await page.goto(`${base}/board`)
        await page.getByText('Board v1').waitFor()
        await act(page, 'click', 'activity')
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()

        state.latency = delay
        state.boardTitle = 'Board v2'
        state.counts.board = 0
        state.waiters.board = makeWaiter()
        await page.evaluate(startPopProbe)
        await page.goBack({ waitUntil: 'commit' })
        await page.getByText('Board v2').waitFor()
        await withTimeout(state.waiters.board.promise, 3000, 'cold board api')
        await page.waitForTimeout(200)
        const samples = await stopPopProbe(page)
        const stats = summarizePopSamples(samples, '/board', 'Board v2')
        results.push({ engine, latency: delay, hop: coldBoardName, ...stats, requests: state.counts.board })
        const label = `${engine} ${coldBoardName}`
        if (stats.readyMs === null) failures.push(`${label}: never rendered Board v2`)
        if (state.counts.board !== 1) failures.push(`${label}: expected 1 board request, got ${state.counts.board}`)
        if (delay < 150 && stats.skeletonFrames > 0) failures.push(`${label}: unexpected skeleton (${stats.skeletonFrames} frames) at fast delay`)
        if (delay > 150) {
          if (stats.skeletonFrames === 0) failures.push(`${label}: cold slow POP must preserve pending skeleton`)
          else if (stats.skeletonFromMs < 100) failures.push(`${label}: skeleton at ${stats.skeletonFromMs}ms, before 150ms delay`)
          else if (stats.skeletonMs !== null && stats.skeletonMs < 180) failures.push(`${label}: skeleton held only ${stats.skeletonMs}ms`)
        }
      } finally {
        await page.close()
      }
    }

    // 2. Warm POP on /board (PUSH populated cache -> POP commits cached body with 0 skeleton + 1 revalidation)
    const warmBoardName = `pop-cache board warm ${delay}ms`
    if (shouldRun(warmBoardName)) {
      const { page, state } = await openCachePage()
      try {
        await page.goto(`${base}/activity`)
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()
        await act(page, 'click', 'board')
        await page.getByText('Board v1').waitFor()
        await act(page, 'click', 'activity')
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()

        state.latency = delay
        state.boardTitle = 'Board v2'
        state.counts.board = 0
        state.waiters.board = makeWaiter()
        // For slow delay, hold the revalidation response briefly to prove cached content commits BEFORE network returns.
        const gate = delay > 150 ? makeWaiter() : null
        state.gate.board = gate
        await page.evaluate(startPopProbe)
        await page.goBack({ waitUntil: 'commit' })
        let committedWhileNetworkHeld = false
        if (gate) {
          try {
            await page.getByText('Board v1').waitFor({ timeout: 500 })
            committedWhileNetworkHeld = true
          } catch {
            committedWhileNetworkHeld = false
          } finally {
            gate.resolve()
          }
        }
        await withTimeout(state.waiters.board.promise, 3000, 'warm board revalidation')
        await page.waitForTimeout(250)
        const samples = await stopPopProbe(page)
        const stats = summarizePopSamples(samples, '/board', 'Board v1')
        results.push({ engine, latency: delay, hop: warmBoardName, ...stats, requests: state.counts.board, beforeApi: committedWhileNetworkHeld })
        const label = `${engine} ${warmBoardName}`
        if (stats.skeletonFrames !== 0) failures.push(`${label}: warm POP showed pending skeleton (${stats.skeletonFrames} frames)`)
        if (delay > 150 && !committedWhileNetworkHeld) failures.push(`${label}: warm POP did not commit cached Board v1 before network response`)
        if (stats.readyMs === null) failures.push(`${label}: warm POP never rendered cached Board v1`)
        if (state.counts.board !== 1) failures.push(`${label}: expected exactly 1 post-commit revalidation, got ${state.counts.board}`)
      } finally {
        await page.close()
      }
    }

    // 3. Cold POP on /tasks (initialization does not populate POP cache)
    const coldTasksName = `pop-cache tasks cold ${delay}ms`
    if (shouldRun(coldTasksName)) {
      const { page, state } = await openCachePage()
      try {
        await page.goto(`${base}/tasks`)
        await page.getByRole('heading', { name: 'Tasks', level: 1 }).waitFor()
        await act(page, 'click', 'activity')
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()

        state.latency = delay
        state.counts.tasksProjects = 0
        state.waiters.tasksProjects = makeWaiter()
        await page.evaluate(startPopProbe)
        await page.goBack({ waitUntil: 'commit' })
        await page.getByRole('heading', { name: 'Tasks', level: 1 }).waitFor()
        await withTimeout(state.waiters.tasksProjects.promise, 3000, 'cold tasks api')
        await page.waitForTimeout(200)
        const samples = await stopPopProbe(page)
        const stats = summarizePopSamples(samples, '/tasks', null)
        results.push({ engine, latency: delay, hop: coldTasksName, ...stats, requests: state.counts.tasksProjects })
        const label = `${engine} ${coldTasksName}`
        if (stats.readyMs === null) failures.push(`${label}: never rendered Tasks`)
        if (state.counts.tasksProjects !== 1) failures.push(`${label}: expected 1 tasks projects request, got ${state.counts.tasksProjects}`)
        if (delay < 150 && stats.skeletonFrames > 0) failures.push(`${label}: unexpected skeleton (${stats.skeletonFrames} frames) at fast delay`)
        if (delay > 150) {
          if (stats.skeletonFrames === 0) failures.push(`${label}: cold slow POP must preserve pending skeleton`)
          else if (stats.skeletonFromMs < 100) failures.push(`${label}: skeleton at ${stats.skeletonFromMs}ms, before 150ms delay`)
          else if (stats.skeletonMs !== null && stats.skeletonMs < 180) failures.push(`${label}: skeleton held only ${stats.skeletonMs}ms`)
        }
      } finally {
        await page.close()
      }
    }

    // 4. Warm POP on /tasks (PUSH populated cache -> POP commits cached body with 0 skeleton + 1 revalidation)
    const warmTasksName = `pop-cache tasks warm ${delay}ms`
    if (shouldRun(warmTasksName)) {
      const { page, state } = await openCachePage()
      try {
        await page.goto(`${base}/activity`)
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()
        await act(page, 'click', 'tasks')
        await page.getByRole('heading', { name: 'Tasks', level: 1 }).waitFor()
        await act(page, 'click', 'activity')
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()

        state.latency = delay
        state.projectName = 'Beta Project'
        state.counts.tasksProjects = 0
        state.waiters.tasksProjects = makeWaiter()
        const gate = delay > 150 ? makeWaiter() : null
        state.gate.tasksProjects = gate
        await page.evaluate(startPopProbe)
        await page.goBack({ waitUntil: 'commit' })
        let committedWhileNetworkHeld = false
        if (gate) {
          try {
            await page.locator('.content main:not(.route-pending) h1', { hasText: /^Tasks$/i }).waitFor({ timeout: 500 })
            committedWhileNetworkHeld = true
          } catch {
            committedWhileNetworkHeld = false
          } finally {
            gate.resolve()
          }
        }
        await withTimeout(state.waiters.tasksProjects.promise, 3000, 'warm tasks revalidation')
        await page.waitForTimeout(250)
        const samples = await stopPopProbe(page)
        const stats = summarizePopSamples(samples, '/tasks', null)
        results.push({ engine, latency: delay, hop: warmTasksName, ...stats, requests: state.counts.tasksProjects, beforeApi: committedWhileNetworkHeld })
        const label = `${engine} ${warmTasksName}`
        if (stats.skeletonFrames !== 0) failures.push(`${label}: warm POP showed pending skeleton (${stats.skeletonFrames} frames)`)
        if (delay > 150 && !committedWhileNetworkHeld) failures.push(`${label}: warm POP did not commit cached Tasks before network response`)
        if (stats.readyMs === null) failures.push(`${label}: warm POP never rendered Tasks`)
        if (state.counts.tasksProjects !== 1) failures.push(`${label}: expected exactly 1 post-commit revalidation, got ${state.counts.tasksProjects}`)
      } finally {
        await page.close()
      }
    }

    // 5. Revalidation error gate on /board: transitions to route ErrorBoundary with retry, 0 skeleton, cache unmodified
    const errBoardName = `pop-cache board revalidation-error ${delay}ms`
    if (shouldRun(errBoardName)) {
      const { page, state } = await openCachePage()
      try {
        await page.goto(`${base}/activity`)
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()
        await act(page, 'click', 'board')
        await page.getByText('Board v1').waitFor()
        await act(page, 'click', 'activity')
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()

        state.latency = delay
        state.boardStatus = 500
        state.counts.board = 0
        state.waiters.board = makeWaiter()
        const gate = delay > 150 ? makeWaiter() : null
        state.gate.board = gate
        await page.evaluate(startPopProbe)
        await page.goBack({ waitUntil: 'commit' })
        let sawCachedBeforeError = false
        if (gate) {
          try {
            await page.getByText('Board v1').waitFor({ timeout: 500 })
            sawCachedBeforeError = true
          } catch {
            sawCachedBeforeError = false
          } finally {
            gate.resolve()
          }
        }
        await withTimeout(state.waiters.board.promise, 3000, 'board revalidation error')
        await page.locator('[role="alert"]').waitFor({ timeout: 2000 })
        const retryVisible = await page.getByRole('link', { name: 'retry' }).isVisible()
        await page.waitForTimeout(200)
        const errRequests = state.counts.board
        const errSamples = await stopPopProbe(page)
        const errStats = summarizePopSamples(errSamples, '/board', null)

        // Confirm cache entry stayed unmodified on error: Forward -> Back hits original Board v1 with 0 skeleton.
        state.boardStatus = 200
        state.boardTitle = 'Board v3'
        await page.goForward({ waitUntil: 'commit' })
        await page.getByRole('heading', { name: 'Activity', level: 1 }).waitFor()
        state.counts.board = 0
        state.waiters.board = makeWaiter()
        const secondGate = delay > 150 ? makeWaiter() : null
        state.gate.board = secondGate
        await page.evaluate(startPopProbe)
        await page.goBack({ waitUntil: 'commit' })
        let cachePreservedAfterError = false
        if (secondGate) {
          try {
            await page.getByText('Board v1').waitFor({ timeout: 500 })
            cachePreservedAfterError = true
          } catch {
            cachePreservedAfterError = false
          } finally {
            secondGate.resolve()
          }
        }
        await withTimeout(state.waiters.board.promise, 3000, 'board second revalidation')
        await page.waitForTimeout(200)
        const secondSamples = await stopPopProbe(page)
        const secondStats = summarizePopSamples(secondSamples, '/board', 'Board v1')

        results.push({
          engine, latency: delay, hop: errBoardName,
          skeletonFrames: errStats.skeletonFrames, retryVisible,
          sawCachedBeforeError, cachePreservedAfterError, secondSkeletonFrames: secondStats.skeletonFrames,
        })
        const label = `${engine} ${errBoardName}`
        if (errRequests !== 1) failures.push(`${label}: expected exactly 1 revalidation request on error, got ${errRequests}`)
        if (errStats.skeletonFrames !== 0) failures.push(`${label}: showed pending skeleton (${errStats.skeletonFrames} frames) during cached POP or revalidation error`)
        if (delay > 150 && !sawCachedBeforeError) failures.push(`${label}: did not show cached Board v1 before revalidation error`)
        if (!retryVisible) failures.push(`${label}: ErrorBoundary retry link not visible after revalidation error`)
        if (secondStats.skeletonFrames !== 0) failures.push(`${label}: subsequent POP showed skeleton (${secondStats.skeletonFrames} frames), cache was lost on error`)
        if (delay > 150 && !cachePreservedAfterError) failures.push(`${label}: subsequent POP did not serve unmodified cached Board v1`)
        if (state.counts.board !== 1) failures.push(`${label}: expected 1 revalidation on subsequent POP, got ${state.counts.board}`)
      } finally {
        await page.close()
      }
    }
  }
}

const server = argBase ? null : await preview({
  root: fileURLToPath(new URL('..', import.meta.url)),
  preview: { host: '127.0.0.1', port: 0, strictPort: false },
})
const base = argBase ?? server.resolvedUrls.local[0].replace(/\/$/, '')

try {
  for (const [engine, type] of Object.entries({ chromium, webkit })) {
    if (engineFilter && !engineFilter.test(engine)) continue
    const browser = await type.launch()
    try {
      if (shouldRun('pending')) {
        for (const latency of [0, 100, 220, 600]) {
          const open = async () => {
            const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: 'block' })
            page.latency = 0
            await page.route('**/api/**', async route => {
              const { pathname } = new URL(route.request().url())
              if (route.request().method() !== 'GET') return route.abort()
              if (page.latency) await new Promise(resolve => setTimeout(resolve, page.latency))
              return route.fulfill({ json: fixtures[pathname] ?? empty })
            })
            await page.goto(base + '/tasks')
            await page.getByRole('heading', { name: 'Tasks', level: 1 }).waitFor()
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
              await page.getByRole('heading', { name: new RegExp(`^${link}$`, 'i'), level: 1 }).waitFor()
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
      }
      await runPopCacheChecks(browser, engine, base)
    } finally {
      await browser.close()
    }
  }
} finally {
  await server?.httpServer?.close()
}
console.table(results)
assert.equal(failures.join('\n'), '', 'route pending and POP cache invariants failed')
