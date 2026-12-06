// Run against local Vite and a fresh loopback tasks service; pass its scratch tasks.db.
// node check/tasks-trash.mjs <vite-origin> <tasks-origin> <scratch-tasks.db> [evidence-dir]
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { chromium, webkit } from 'playwright'

const [base, service, db, evidence] = process.argv.slice(2)
for (const origin of [base, service]) assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/)
assert.match(db, /\/23g-runtime\.[^/]+\/data\/tasks\/tasks\.db$/)
const actor = 'longactor'.repeat(11)
const title = 'child-needle-' + 'LongTitle'.repeat(20)
const route = '/tasks?view=trash'
const fetchTasks = (path, method = 'GET', body) => fetch(`${service}/tasks/api${path}`, {
  method, redirect: 'error', signal: AbortSignal.timeout(4000),
  headers: { Origin: service, 'X-Neenmachine-Author': actor, ...(body && { 'Content-Type': 'application/json' }) },
  body: body && JSON.stringify(body),
})
async function tasks(path, method, body, status = 200) {
  const response = await fetchTasks(path, method, body)
  const json = await response.json()
  assert.equal(response.status, status, `${path}: ${JSON.stringify(json)}`)
  return json
}
const create = (path, body) => tasks(path, 'POST', body, 201)
const trash = (path, version) => tasks(`${path}/trash?${version}`, 'POST')
const restore = id => `/trash/${id}/restore`
const fixture = async () => {
  const key = `UX${randomUUID().slice(0, 6).toUpperCase()}`
  const project = await create('/projects', { key, name: 'orchard parent' })
  const prefix = `/projects/${key}`
  const child = await create(`${prefix}/tickets`, { title })
  const old = await create(`${prefix}/tickets`, { title: 'old finished', status: 'done' })
  const stale = await create(`${prefix}/docs`, { title: 'legacy stale doc' })
  const doc = await create(`${prefix}/docs`, { title: 'separate doc' })
  const arc = await create(`${prefix}/arcs`, { title: 'separate arc' })
  await create(`${prefix}/arcs`, { title: 'owned arc' })
  await create(`${prefix}/docs`, { title: 'owned doc' })
  await create(`${prefix}/tickets`, { title: 'owned ticket' })
  const a = await trash(`/tickets/${child.key}`, `version=${child.version}`)
  const b = await trash(`/tickets/${old.key}`, `version=${old.version}`)
  const c = await trash(`/docs/${stale.id}`, `updated_at=${encodeURIComponent(stale.updated_at)}`)
  const d = await trash(`/docs/${doc.id}`, `updated_at=${encodeURIComponent(doc.updated_at)}`)
  const e = await trash(`/arcs/${arc.id}`, `version=${arc.version}`)
  const parent = await trash(prefix, `version=${project.version}`)
  execFileSync('sqlite3', [db, `UPDATE tickets SET updated_at='2020-01-01T00:00:00Z' WHERE id='${old.id}'; UPDATE task_trash_batches SET deleted_by=NULL, deleted_login=NULL WHERE id='${c.id}';`], { timeout: 4000 })
  return { key, child, old, doc, arc, a, b, c, d, e, parent }
}

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of [1440, 390, 320]) for (const colorScheme of ['light', 'dark']) for (const touch of [false, true]) {
      const mode = `${engine}-${width}-${colorScheme}-${touch ? 'touch' : 'keyboard'}`
      const page = await browser.newPage({ viewport: { width, height: 850 }, colorScheme, hasTouch: touch, isMobile: touch && width < 700, serviceWorkers: 'block' })
      let held
      let concurrency
      const writes = []
      const errors = []
      try {
        page.setDefaultTimeout(6000)
        page.on('pageerror', error => errors.push(error.message))
        await page.route('**/api/services', req => req.fulfill({ json: { services: [] } }))
        await page.route('**/tasks/api/**', async req => {
          const { pathname, search } = new URL(req.request().url())
          const path = pathname.slice('/tasks/api'.length) + search
          const method = req.request().method()
          if (method !== 'GET') {
            assert.match(`${method} ${path}`, /^POST \/trash\/[a-f0-9]{32}\/restore$/)
            writes.push(path)
            if (held?.path === path && !await held.promise) return req.abort()
          }
          const response = await fetchTasks(path, method)
          await req.fulfill({ status: response.status, json: await response.json() })
        })
        const origin = '/tasks?view=history&status=done'
        const view = page.locator('[data-task-view-trigger]')
        const item = page.getByRole('menuitem', { name: 'trash', exact: true })
        const press = async button => touch ? button.tap() : (await button.focus(), button.press('Enter'))
        const focus = node => node.and(page.locator(':focus')).waitFor()
        const sizes = []
        const target = async locator => {
          await locator.scrollIntoViewIfNeeded()
          const rect = await locator.evaluate(node => {
            const { x, y, width: w, height: h } = node.getBoundingClientRect()
            return { w, h, hit: [y + 2, y + h - 2].every(py => node.contains(document.elementFromPoint(x + w / 2, py))) }
          })
          const min = touch || width <= 700 ? 44 : 40
          assert.ok(rect.w >= min && rect.h >= min && rect.hit, `${mode} ${await locator.textContent()}: ${JSON.stringify(rect)}`)
          sizes.push([rect.w, rect.h])
        }
        const enter = async () => {
          await press(view)
          await page.getByRole('menu', { name: 'ticket views' }).waitFor()
          assert.equal(await item.count(), 1, 'the existing switcher exposes exactly one built-in Trash entry')
          await target(item)
          await press(item)
          await page.waitForURL(`${base}${route}`)
          await focus(view)
        }
        await page.goto(`${base}${origin}`)
        await enter()
        await page.getByText('Trash is empty.', { exact: true }).waitFor()
        const close = page.getByRole('button', { name: 'close Trash', exact: true })
        await press(close)
        await page.waitForURL(`${base}${origin}`)
        await focus(view)
        const f = await fixture()
        await enter()
        const row = batch => page.locator(`[data-batch="${batch.id}"]`)
        const button = batch => row(batch).getByRole('button', { name: /^restore / })
        const link = batch => row(batch).getByRole('link', { name: /^open restored / })
        const search = page.getByRole('searchbox', { name: 'search Trash' })
        await row(f.parent).waitFor()
        const serverOrder = (await tasks('/trash')).items.map(row => row.id)
        assert.deepEqual(await page.locator('[data-batch]').evaluateAll(rows => rows.map(row => row.dataset.batch)), serverOrder)
        assert.match(await row(f.parent).innerText(), /1 arc · 1 ticket · 1 doc/)
        assert.match(await row(f.a).innerText(), new RegExp(actor))
        assert.ok((await row(f.a).innerText()).includes(title))
        assert.doesNotMatch(await row(f.c).innerText(), / by |unknown/i)
        assert.equal(await page.getByRole('button', { name: /delete/ }).count(), 0)
        await target(view)
        await target(close)
        await target(search)
        for (const value of [f.child.key.toLowerCase(), 'CHILD-NEEDLE', 'orchard parent', 'no-result']) {
          await search.fill(value)
          await page.waitForURL(`${base}${route}&${new URLSearchParams({ q: value })}`)
          if (value === 'no-result') await page.getByText('no matches in Trash.', { exact: true }).waitFor()
          else await row(f.a).waitFor()
          assert.equal(await row(f.parent).count(), value === 'orchard parent' ? 1 : 0)
        }
        const clear = page.getByRole('button', { name: 'clear search' })
        await target(clear)
        await press(clear)
        await focus(search)
        assert.equal(await search.inputValue(), '', 'clear resets the input before its URL settles')
        await page.waitForURL(`${base}${route}`)
        await search.fill('child-needle')
        await page.waitForURL(`${base}${route}&q=child-needle`)
        await target(button(f.a))
        await press(button(f.a))
        const exact = `project ${f.key} is in trash; restore it first.`
        await row(f.a).getByText(exact, { exact: true }).waitFor()
        const open = row(f.a).getByRole('button', { name: 'open project batch' })
        await target(open)
        await press(open)
        await focus(row(f.parent).getByRole('heading'))
        await page.waitForURL(`${base}${route}`)
        await press(button(f.parent))
        await link(f.parent).waitFor()
        await focus(link(f.parent))
        assert.equal(await link(f.parent).getAttribute('href'), `/tasks?view=projects&id=${f.key}&archived=all`)
        await tasks(`/tickets/${f.child.key}`, 'GET', undefined, 404)
        assert.ok((await tasks('/trash')).items.some(row => row.id === f.a.id))
        held = { path: restore(f.a.id), ...Promise.withResolvers() }
        const { promise, reject } = Promise.withResolvers()
        const deadline = setTimeout(() => reject(new Error(`${mode}: held restore exceeded 10s`)), 10_000)
        concurrency = (async () => {
          await press(button(f.a))
          const busy = row(f.a).getByRole('button', { name: /^restoring / })
          await busy.waitFor()
          await focus(busy)
          await busy.press('Enter')
          assert.equal(await button(f.b).getAttribute('aria-disabled'), null)
          await press(button(f.b))
          await link(f.b).waitFor()
          await focus(link(f.b))
          assert.equal(await busy.getAttribute('aria-disabled'), 'true')
          held.resolve(true)
          await link(f.a).waitFor()
        })()
        try {
          await Promise.race([concurrency, promise])
        } finally {
          clearTimeout(deadline)
        }
        await focus(link(f.b))
        assert.equal(await link(f.a).getAttribute('href'), `/tasks?view=active&project=${f.key}&id=${f.child.key}`)
        assert.equal(await link(f.b).getAttribute('href'), `/tasks?view=history&project=${f.key}&id=${f.old.key}`)
        assert.equal(writes.filter(path => path === restore(f.a.id)).length, 2, 'one blocked write and exactly one retry')
        assert.equal((await tasks(restore(f.c.id), 'POST')).id, f.c.root_id)
        await press(button(f.c))
        await focus(row(f.c).getByText('this batch is no longer in Trash.', { exact: true }))
        for (const [batch, href] of [[f.d, `/tasks?view=docs&project=${f.key}&id=${f.doc.id}`], [f.e, `/tasks?view=projects&id=${f.key}&arc=${f.arc.id}&archived=all`]]) {
          await press(button(batch))
          await link(batch).waitFor()
          assert.equal(await link(batch).getAttribute('href'), href)
        }
        await target(link(f.a))
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width)
        assert.equal(await page.locator('.tasks-trash-body').evaluate(node => node.scrollWidth - node.clientWidth), 0)
        if (evidence) await page.screenshot({ path: `${evidence}/${mode}.png` })
        await press(link(f.b))
        await page.waitForURL(`${base}/tasks?view=history&project=${f.key}&id=${f.old.key}`)
        await page.getByRole('heading', { name: 'old finished', exact: true }).waitFor()
        await page.goBack()
        await page.getByText('Trash is empty.', { exact: true }).waitFor()
        await page.goBack()
        await page.waitForURL(`${base}${origin}`)
        await focus(view)
        assert.deepEqual(errors, [])
        console.log(`${mode}: targets min ${Math.min(...sizes.map(([w]) => w))}×${Math.min(...sizes.map(([, h]) => h))}; overflow 0; restore, routes and focus passed`)
      } finally {
        held?.resolve(false)
        try {
          await page.unrouteAll({ behavior: 'wait' })
        } finally {
          await page.close()
          await Promise.allSettled([concurrency])
        }
      }
    }
  } finally {
    await browser.close()
  }
}
