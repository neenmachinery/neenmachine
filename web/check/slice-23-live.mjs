// Slice 23 live gate: delete moves a ticket, doc, arc, and the project to Trash, undo and the Trash view bring them back.
// It writes only inside the project with key LIVE (created on first run) and never purges; every item ends restored.
// Local (scratch service only): node check/slice-23-live.mjs local http://127.0.0.1:<preview> http://127.0.0.1:<scratch-tasks>
// Live (only when the lead asks): SLICE_23_ORIGIN=<origin> node check/slice-23-live.mjs live FULL_SHA
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'

const KEY = 'LIVE'
const [mode, ...args] = process.argv.slice(2)
const local = mode === 'local'
const [base, service] = local ? args : [URL.parse(process.env.SLICE_23_ORIGIN ?? '')?.origin, null]
const revision = local ? null : args[0]
assert.ok(local ? args.length === 2 && args.every(origin => /^http:\/\/127\.0\.0\.1:\d+$/.test(origin))
  : mode === 'live' && args.length === 1 && /^[a-f0-9]{40}$/.test(revision) && /^https:\/\/[^/]+$/.test(base ?? ''),
'usage: local <preview-origin> <scratch-tasks-origin>, or live FULL_SHA with SLICE_23_ORIGIN set to the https origin')
const api = `${service ?? base}/tasks/api`
const web = fileURLToPath(new URL('../', import.meta.url))
const git = (...a) => execFileSync('git', a, { cwd: web, encoding: 'utf8' }).trim()
assert.equal(git('status', '--porcelain', '--', 'check/slice-23-live.mjs'), '', 'run the committed gate')

// The write guard: a write must name the LIVE project, one of its items, or a Trash batch of one of them. Never a purge.
const owned = { tickets: new Set(), ids: new Set(), batches: new Set() }
function allowed(method, path) {
  if (method === 'GET') return true
  if (method === 'DELETE' && path.startsWith('/trash/')) return false
  const restore = /^\/trash\/([a-f0-9]{32})\/restore$/.exec(path)
  if (restore) return method === 'POST' && owned.batches.has(restore[1])
  const project = new RegExp(`^/projects/${KEY}(/(tickets|docs|arcs))?(\\?|$)`)
  if (project.test(path) || (method === 'POST' && path === '/projects')) return true
  const ticket = /^\/tickets\/([A-Z0-9]+-\d+)(\?|$)/.exec(path)
  if (ticket) return owned.tickets.has(ticket[1])
  const item = /^\/(arcs|docs)\/([a-f0-9]{32})(\?|$)/.exec(path)
  return !!item && owned.ids.has(item[2])
}
// Self-check of the guard before any request.
for (const [method, path, ok] of [['DELETE', `/projects/${KEY}?version=1`, true], ['POST', `/projects/${KEY}/tickets`, true],
  ['DELETE', `/trash/${'a'.repeat(32)}`, false], ['POST', `/trash/${'a'.repeat(32)}/restore`, false], ['DELETE', '/projects/NM?version=1', false],
  ['PATCH', `/projects/${KEY}X`, false], ['DELETE', '/tickets/NM-1?version=1', false], ['DELETE', `/docs/${'b'.repeat(32)}?updated_at=x`, false]]) {
  assert.equal(allowed(method, path), ok, `guard: ${method} ${path}`)
}
async function tasks(path, method = 'GET', body, status = 200) {
  assert.ok(allowed(method, path), `refused write outside ${KEY}: ${method} ${path}`)
  const response = await fetch(`${api}${path}`, {
    method, redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(5000),
    headers: { 'X-Neenmachine-Author': 'slice-23-live', ...(service && { Origin: service }), ...(body && { 'Content-Type': 'application/json' }) },
    body: body && JSON.stringify(body),
  })
  const json = response.status === 204 ? null : await response.json()
  assert.equal(response.status, status, `${method} ${path}: ${JSON.stringify(json)}`)
  return json
}
const all = async (path, key) => {
  const items = []
  for (let offset = 0; ; offset += 100) {
    const page = await tasks(`${path}${path.includes('?') ? '&' : '?'}limit=100&offset=${offset}`)
    items.push(...page.items)
    if (items.length >= page.total || !page.items.length) return items.filter(key ?? (() => true))
  }
}
// Every ticket of LIVE in a queue: '' is all tickets, else the active or history view. Ticket lists page by cursor.
async function queue(view) {
  const keys = []
  for (let cursor = null; ;) {
    const params = new URLSearchParams({ limit: '200', ...(view && { view }), ...(cursor && { cursor }) })
    const page = await tasks(`/tickets?${params}`)
    keys.push(...page.items.filter(ticket => ticket.project.key === KEY).map(ticket => ticket.key))
    if (!page.has_more) return keys.sort()
    cursor = page.next_cursor
  }
}
const liveBatches = () => all('/trash', row => row.project.key === KEY)

if (!local) {
  const served = await (await fetch(`${base}/api/services`, { cache: 'no-store', signal: AbortSignal.timeout(5000) })).json()
  assert.ok(served.revision === revision || served.revision === revision.slice(0, 7), `expected ${revision}, served ${served.revision}`)
}
console.log(`${mode} ${base} checkout ${git('rev-parse', 'HEAD')}`)

// The fixture: LIVE with an arc holding one ticket, two loose tickets, and two docs. A batch a failed run left behind is
// restored first (project batch before its children).
async function fixture() {
  for (const batch of (await liveBatches()).sort((a, b) => (b.root_type === 'project') - (a.root_type === 'project'))) {
    owned.batches.add(batch.id)
    await tasks(`/trash/${batch.id}/restore`, 'POST')
  }
  const projects = await all('/projects?archived=all', project => project.key === KEY)
  const project = projects[0] ?? await tasks('/projects', 'POST', { key: KEY, name: KEY }, 201)
  assert.equal(project.archived, false, `${KEY} is archived; unarchive it before the gate`)
  const find = async (kind, title, body) => {
    const items = kind === 'tickets' ? (await tasks(`/tickets?project=${KEY}&limit=200`)).items.filter(item => item.title === title)
      : await all(`/projects/${KEY}/${kind}`, item => item.title === title)
    return items[0] ?? await tasks(`/projects/${KEY}/${kind}`, 'POST', { title, ...body }, 201)
  }
  const arc = await find('arcs', 'live gate arc')
  owned.ids.add(arc.id)
  const assigned = await find('tickets', 'live gate arc ticket', { arc_id: arc.id })
  const tickets = [assigned, await find('tickets', 'live gate ticket a'), await find('tickets', 'live gate ticket b')]
  for (const ticket of tickets) owned.tickets.add(ticket.key)
  const docs = [await find('docs', 'live gate doc a'), await find('docs', 'live gate doc b')]
  for (const doc of docs) owned.ids.add(doc.id)
  if ((await tasks(`/tickets/${assigned.key}`)).arc?.id !== arc.id) {
    const current = await tasks(`/tickets/${assigned.key}`)
    await tasks(`/tickets/${assigned.key}`, 'PATCH', { version: current.version, arc_id: arc.id })
  }
  return { arc, assigned, ticket: tickets[2], doc: docs[1] }
}

for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [width, touch] of [[1440, false], [390, true]]) {
      const label = `${engine}-${width}-${touch ? 'coarse' : 'fine'}`
      const f = await fixture()
      const page = await browser.newPage({ viewport: { width, height: 850 }, hasTouch: touch, isMobile: touch, serviceWorkers: 'block' })
      const errors = []
      try {
        page.setDefaultTimeout(8000)
        page.on('pageerror', error => errors.push(error.message))
        // Every write the page sends passes the same guard, or is aborted before it leaves the browser.
        await page.route('**/tasks/api/**', async route => {
          const url = new URL(route.request().url())
          const path = url.pathname.slice('/tasks/api'.length) + url.search
          const method = route.request().method()
          if (!allowed(method, path)) { errors.push(`refused write outside ${KEY}: ${method} ${path}`); return route.abort() }
          if (!service) {
            const response = await route.fetch()
            if (method === 'DELETE' && response.ok()) owned.batches.add((await response.json()).id)
            return route.fulfill({ response })
          }
          const payload = route.request().postData()
          const response = await fetch(`${service}${url.pathname}${url.search}`, {
            method, body: payload ?? undefined, redirect: 'error', signal: AbortSignal.timeout(5000),
            headers: { Origin: service, ...(payload && { 'Content-Type': 'application/json' }) },
          })
          const json = response.status === 204 ? null : await response.json()
          if (method === 'DELETE' && response.ok) owned.batches.add(json.id)
          await route.fulfill({ status: response.status, ...(json !== null && { json }) })
        })
        if (local) await page.route('**/api/services', route => route.fulfill({ json: { services: [] } }))
        const press = locator => touch ? locator.tap() : locator.click()
        const trash = page.getByRole('button', { name: 'move to trash', exact: true })
        const row = id => page.locator(`main .rows [data-id="${id}"]`)
        const focused = selector => page.waitForFunction(selector => document.activeElement?.matches(selector), selector)
        const undo = async text => {
          const notice = page.locator('[data-sonner-toast]').filter({ hasText: text })
          await press(notice.getByRole('button', { name: 'undo', exact: true }))
        }
        const fromTrash = async batch => {
          await page.goto(`${base}/tasks?view=trash&q=${encodeURIComponent(batch.title)}`)
          const entry = page.locator(`[data-batch="${batch.id}"]`)
          await press(entry.getByRole('button', { name: /^restore / }))
          await entry.getByRole('link', { name: /^open restored / }).waitFor()
        }
        const batchOf = async rootId => {
          const mine = (await liveBatches()).filter(batch => batch.root_id === rootId)
          assert.equal(mine.length, 1, `${label}: one batch for ${rootId}`)
          return mine[0]
        }

        // A ticket and a doc: move to trash, undo; again, then restore from the Trash view.
        for (const [list, id, rootId, text] of [
          [`/tasks?view=tickets&project=${KEY}`, f.ticket.key, f.ticket.id, `moved ${f.ticket.key} to trash.`],
          [`/tasks?view=docs&project=${KEY}`, f.doc.id, f.doc.id, `moved “${f.doc.title}” to trash.`],
        ]) {
          for (const back of ['undo', 'trash']) {
            await page.goto(`${base}${list}&id=${encodeURIComponent(id)}`)
            await row(id).waitFor()
            await press(trash)
            await row(id).waitFor({ state: 'detached' })
            const batch = await batchOf(rootId)
            if (back === 'undo') {
              await undo(text)
              await row(id).waitFor()
              await focused(`main .rows [data-id="${id}"]`)
            } else await fromTrash(batch)
            assert.equal((await liveBatches()).length, 0, `${label}: ${id} back from ${back}`)
          }
        }

        // The arc: its ticket shows unassigned while the arc is in Trash, and joins it again after undo.
        const project = `/tasks?view=projects&id=${KEY}`
        for (const back of ['undo', 'trash']) {
          await page.goto(`${base}${project}&arc=${f.arc.id}`)
          await press(trash)
          await page.waitForURL(url => !url.searchParams.has('arc'))
          assert.equal((await tasks(`/tickets/${f.assigned.key}`)).arc, null)
          const batch = await batchOf(f.arc.id)
          if (back === 'undo') {
            await undo('moved arc “live gate arc” to trash.')
            await page.locator(`main a[data-panel-opener="arc-${f.arc.id}"]`).waitFor()
          } else await fromTrash(batch)
          assert.equal((await tasks(`/tickets/${f.assigned.key}`)).arc?.id, f.arc.id, `${label}: arc ticket reconnected`)
        }

        // The project: confirm with counts, leave every queue, Activity reports it, undo brings it back.
        const queued = await queue('active')
        for (const back of ['undo', 'trash']) {
          await page.goto(`${base}${project}`)
          await row(KEY).waitFor()
          await press(trash)
          const dialog = page.getByRole('dialog', { name: `move project ${KEY} to trash?` })
          await press(dialog.getByRole('button', { name: `move ${KEY} to trash`, exact: true }))
          await row(KEY).waitFor({ state: 'detached' })
          for (const view of ['active', 'history', '']) assert.deepEqual(await queue(view), [], `${label}: ${KEY} left ${view || 'all'}`)
          const events = []
          for (let after = 0, more = true; more;) {
            const feed = await tasks(`/events?after=${after}&limit=200`)
            events.push(...feed.events.filter(event => event.project_key === KEY))
            ;({ next_after: after, has_more: more } = feed)
          }
          assert.equal(events.at(-1)?.title, `moved project ${KEY} to trash`)
          const batch = await batchOf((await liveBatches())[0].root_id)
          assert.equal(batch.root_type, 'project')
          if (back === 'undo') {
            await undo(`moved project ${KEY} to trash.`)
            await row(KEY).waitFor()
          } else await fromTrash(batch)
          assert.deepEqual(await queue('active'), queued, `${label}: queue restored`)
        }
        assert.deepEqual(errors, [], `${label}: page errors or refused writes`)
        assert.equal((await liveBatches()).length, 0, `${label}: nothing of ${KEY} left in Trash`)
        console.log(`${label}: ok`)
      } finally {
        await page.close()
      }
    }
  } finally {
    await browser.close()
  }
}
console.log(`${KEY}: every item restored, no purge`)
