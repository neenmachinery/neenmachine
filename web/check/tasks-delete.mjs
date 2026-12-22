// Delete moves a ticket, doc, arc, or project to Trash with a six-second undo. Run against built Vite preview and a
// fresh loopback tasks service with a scratch NM_DATA_DIR:
// node check/tasks-delete.mjs http://127.0.0.1:<preview> http://127.0.0.1:<scratch-tasks> [evidence-dir]
import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { chromium, webkit } from 'playwright'
import { taskRowMinimum } from './task-row-contract.mjs'

const [base, service, evidence] = process.argv.slice(2)
for (const origin of [base, service]) assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/)
const actor = 'delete-check'
async function tasks(path, method = 'GET', body, status = 200) {
  const response = await fetch(`${service}/tasks/api${path}`, {
    method, redirect: 'error', signal: AbortSignal.timeout(4000),
    headers: { Origin: service, 'X-Neenmachine-Author': actor, ...(body && { 'Content-Type': 'application/json' }) },
    body: body && JSON.stringify(body),
  })
  const json = response.status === 204 ? null : await response.json()
  assert.equal(response.status, status, `${method} ${path}: ${JSON.stringify(json)}`)
  return json
}
const create = (path, body) => tasks(path, 'POST', body, 201)
const active = async key => (await tasks('/tickets?view=active&limit=200')).items.filter(t => t.project.key === key).map(t => t.key).sort()

async function fixture() {
  const key = `D${randomUUID().slice(0, 6).toUpperCase()}`
  await create('/projects', { key, name: 'delete journey' })
  const arc = await create(`/projects/${key}/arcs`, { title: 'orchard arc' })
  const assigned = await create(`/projects/${key}/tickets`, { title: 'assigned ticket', arc_id: arc.id })
  for (const title of ['second ticket', 'third ticket']) await create(`/projects/${key}/tickets`, { title })
  for (const title of ['first doc', 'second doc']) await create(`/projects/${key}/docs`, { title })
  const docs = (await tasks(`/projects/${key}/docs`)).items
  return { key, arc, assigned, docs }
}

const modes = [[1440, false, 'light'], [1440, false, 'dark'], [390, true, 'light'], [390, true, 'dark'], [320, true, 'light'], [320, true, 'dark']]
for (const [engine, type] of Object.entries({ chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const [width, touch, colorScheme] of modes) {
      const mode = `${engine}-${width}-${touch ? 'coarse' : 'fine'}-${colorScheme}`
      const page = await browser.newPage({ viewport: { width, height: 850 }, hasTouch: touch, isMobile: touch && width < 700, colorScheme, serviceWorkers: 'block' })
      const errors = []
      let step = 'start'
      const writes = []
      try {
        page.setDefaultTimeout(6000)
        page.on('pageerror', error => errors.push(error.message))
        page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
        // A request the old document issued and the check's own page.goto then cancelled is not the app's; any other failed request is.
        // WebKit can report the old document's cancelled reads before the new document commits, so a go step counts until it loads.
        let documents = 0, loaded = true
        const issued = new WeakMap()
        page.on('framenavigated', frame => { if (frame === page.mainFrame()) documents++ })
        page.on('request', request => issued.set(request, documents))
        page.on('requestfailed', request => {
          const cancelledByGo = step.startsWith('go ') && (issued.get(request) !== documents || !loaded) && /cancelled|ERR_ABORTED/.test(request.failure()?.errorText ?? '')
          if (!cancelledByGo) errors.push(`failed request at ${step}: ${request.url()} ${request.failure()?.errorText}`)
        })
        await page.route('**/api/services', route => route.fulfill({ json: { services: [] } }))
        let inflight = 0
        // Every read the page started settles before the check navigates, so none is aborted.
        const idle = async step => {
          for (const deadline = Date.now() + 5000; inflight; await new Promise(resolve => setTimeout(resolve, 20))) {
            assert.ok(Date.now() < deadline, `${mode}: reads did not settle before ${step}`)
          }
        }
        const go = async url => { await idle(url); step = `go ${url}`; loaded = false; await page.goto(url); loaded = true }
        await page.route('**/tasks/api/**', async route => {
          inflight++
          try { await forward(route) } finally { inflight-- }
        })
        const forward = async route => {
          const url = new URL(route.request().url())
          const method = route.request().method()
          const payload = route.request().postData()
          const response = await fetch(`${service}${url.pathname}${url.search}`, {
            method, body: payload ?? undefined, redirect: 'error', signal: AbortSignal.timeout(4000),
            headers: { Origin: service, 'X-Neenmachine-Author': actor, ...(payload && { 'Content-Type': 'application/json' }) },
          })
          if (method !== 'GET') writes.push(`${method} ${url.pathname}`)
          const json = response.status === 204 ? null : await response.json()
          await route.fulfill({ status: response.status, ...(json !== null && { json }) })
        }
        const f = await fixture()
        const coarseTarget = touch || width <= 700
        const minimum = taskRowMinimum(coarseTarget)
        const measured = []
        // A reader acts on a settled page: the reads it started finish first.
        const press = async locator => { await idle('a press'); step = `press ${await locator.textContent()} at ${page.url()}`; return touch ? locator.tap() : (await locator.focus(), locator.press('Enter')) }
        const shot = async label => { if (evidence) await page.screenshot({ path: `${evidence}/${mode}-${label}.png` }) }
        const overflow = async () => assert.equal(await page.evaluate(() => Math.max(document.body.scrollWidth, document.documentElement.scrollWidth)), width, `${mode}: horizontal overflow`)
        const target = async (locator, { confirmation = false } = {}) => {
          await locator.scrollIntoViewIfNeeded()
          // Measure the hit box, including pseudo-elements that extend beyond the visible control.
          const rect = await locator.evaluate(node => {
            const { x, y, width, height } = node.getBoundingClientRect()
            const hits = (px, py) => node.contains(document.elementFromPoint(px, py))
            const reach = (step, axis) => { let d = 0; while (d < 40 && (axis === 'y' ? hits(x + width / 2, y + height / 2 + step * (d + 1)) : hits(x + width / 2 + step * (d + 1), y + height / 2))) d++; return d }
            return { visible: height, command: !!node.closest('.tasks-commands'), w: reach(-1, 'x') + reach(1, 'x') + 1, h: reach(-1, 'y') + reach(1, 'y') + 1 }
          })
          assert.ok(rect.w >= minimum && rect.h >= minimum, `${mode} ${await locator.textContent()}: ${JSON.stringify(rect)}`)
          // Panel commands and dialog confirmations use the default shared Button target height.
          if (rect.command || confirmation) assert.equal(rect.visible, coarseTarget ? 44 : 40, `${mode} ${await locator.textContent()}: visible height`)
          measured.push(rect.h)
        }
        const focusedAt = async (selector, label) => {
          await page.waitForFunction(selector => document.activeElement?.matches(selector), selector, { timeout: 4000 }).catch(async () => {
            assert.fail(`${mode} ${label}: focus on ${await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 200))}, want ${selector}`)
          })
        }
        const rowIds = () => page.locator('main .list-column .rows [data-id]').evaluateAll(rows => rows.map(row => row.dataset.id))
        // At full width with no panel, direction A ticket rows keep their 47 px desktop rhythm.
        const rows = async () => {
          if (width !== 1440 || !await page.locator('main .tasks-tickets').count()) return
          const heights = await page.locator('main .tasks-tickets .rows li.row').evaluateAll(rows => rows.map(row => row.getBoundingClientRect().height))
          assert.ok(heights.length && heights.every(h => h === 47), `${mode}: desktop rows ${heights}`)
        }
        const trashButton = page.getByRole('button', { name: 'move to trash', exact: true })
        // The notice is announced (inside the live region) and its undo is reachable from the keyboard (alt+N, then Tab;
        // Safari's default Tab skips buttons, so WebKit uses Option+Tab as a Safari user would).
        const undo = async (text, label) => {
          const notice = page.locator('[data-sonner-toast]').filter({ hasText: text })
          await notice.getByText(text, { exact: true }).waitFor()
          assert.equal(await notice.evaluate(node => !!node.closest('[aria-live]')), true, `${mode} ${label}: notice outside a live region`)
          const button = notice.getByRole('button', { name: 'undo', exact: true })
          await target(button)
          await idle('undo')
          step = `undo ${label}`
          if (touch) return button.tap()
          await page.keyboard.press('Alt+KeyN')
          for (let tab = 0; tab < 6 && !await button.evaluate(node => node === document.activeElement); tab++) await page.keyboard.press(engine === 'webkit' ? 'Alt+Tab' : 'Tab')
          assert.equal(await button.evaluate(node => node === document.activeElement), true, `${mode} ${label}: undo not reachable by keyboard; focus on ${await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 160))}`)
          await page.keyboard.press('Enter')
        }
        const restoreFromTrash = async (entry, label) => {
          await go(`${base}/tasks?view=trash&q=${encodeURIComponent(entry.title)}`)
          const restore = page.locator(`[data-batch="${entry.id}"]`).getByRole('button', { name: /^restore / })
          await target(restore)
          await press(restore)
          await page.locator(`[data-batch="${entry.id}"]`).getByRole('link', { name: /^open restored / }).waitFor()
          assert.equal((await tasks('/trash')).items.some(row => row.id === entry.id), false, `${mode} ${label}: still in Trash`)
        }
        const lastBatch = async (root_type, root_id) => {
          const mine = (await tasks('/trash')).items.filter(row => row.root_id === root_id)
          assert.equal(mine.length, 1, `${mode}: one batch for ${root_type}`)
          assert.equal(mine[0].root_type, root_type)
          assert.equal(mine[0].deleted_by?.name, actor)
          return mine[0]
        }

        // A ticket and a doc: the row leaves, focus goes to the row that takes its place, undo brings both back.
        const ticketList = `/tasks?view=tickets&project=${f.key}`
        const docList = `/tasks?view=docs&project=${f.key}`
        const docs = Object.fromEntries(f.docs.map(doc => [doc.title, doc]))
        for (const [label, list, id, text] of [
          ['ticket', ticketList, `${f.key}-2`, `moved ${f.key}-2 to trash.`],
          ['doc', docList, docs['second doc'].id, 'moved “second doc” to trash.'],
        ]) {
          await go(`${base}${list}&id=${encodeURIComponent(id)}`)
          await trashButton.waitFor()
          await page.locator(`main .rows [data-id="${id}"]`).waitFor()
          const before = await rowIds()
          const at = before.indexOf(id)
          const next = before[at + 1] ?? before[at - 1]
          await target(trashButton)
          await press(trashButton)
          await page.locator(`main .rows [data-id="${id}"]`).waitFor({ state: 'detached' })
          assert.ok(!new URL(page.url()).searchParams.has('id'), `${mode} ${label}: panel stays open`)
          await focusedAt(`main .list-column .rows [data-id="${next}"]`, `${label} delete`)
          await rows()
          const entry = await lastBatch(label, label === 'ticket' ? (await tasks(`/trash?q=${id}`)).items[0].root_id : id)
          if (label === 'ticket') assert.ok(!(await active(f.key)).includes(id))
          await overflow()
          await shot(`${label}-trashed`)
          await undo(text, label)
          await page.locator(`main .rows [data-id="${id}"]`).waitFor()
          await focusedAt(`main .list-column .rows [data-id="${id}"]`, `${label} undo`)
          assert.deepEqual(await rowIds(), before, `${mode} ${label}: restored order`)
          await rows()
          // Again, then back from the Trash view.
          await go(`${base}${list}&id=${encodeURIComponent(id)}`)
          await press(trashButton)
          await page.locator(`main .rows [data-id="${id}"]`).waitFor({ state: 'detached' })
          await restoreFromTrash(await lastBatch(label, entry.root_id), label)
          await go(`${base}${list}`)
          await page.locator(`main .rows [data-id="${id}"]`).waitFor()
        }

        // A ticket trashed elsewhere while its panel shows was on screen, so the panel says where it went; a link that
        // never loaded (a typo or a purge) says not found and does not claim Trash.
        const elsewhere = `${f.key}-3`
        const before404 = errors.length
        await go(`${base}${ticketList}&id=${elsewhere}`)
        await trashButton.waitFor()
        await tasks(`/tickets/${elsewhere}?version=${(await tasks(`/tickets/${elsewhere}`)).version}`, 'DELETE')
        const panel = page.locator('main .detail-panel')
        await panel.getByText(`${elsewhere} was moved to trash. restore it from trash.`, { exact: true }).waitFor({ timeout: 8000 })
        assert.equal(await panel.locator('.event-kind').textContent(), 'in trash', `${mode}: heading for a ticket trashed elsewhere`)
        await shot('ticket-trashed-elsewhere')
        await tasks(`/trash/${(await lastBatch('ticket', (await tasks(`/trash?q=${elsewhere}`)).items[0].root_id)).id}/restore`, 'POST')
        await go(`${base}${ticketList}&id=${f.key}-999`)
        await panel.getByText(`${f.key}-999 does not exist. it may be in trash, or the key or link is wrong. restore it from trash.`, { exact: true }).waitFor()
        assert.equal(await panel.locator('.event-kind').textContent(), 'not found', `${mode}: heading for a wrong link`)
        await shot('ticket-wrong-link')
        // The browser logs the expected 404 reads of the missing tickets; nothing else here may fail.
        errors.splice(before404, Infinity, ...errors.slice(before404).filter(error => !/status of 404/.test(error)))

        // A doc and an arc trashed elsewhere while their panels show also transition honestly to "in trash",
        // and recover cleanly when restored externally.
        const elsewhereDoc = docs['first doc']
        await go(`${base}${docList}&id=${elsewhereDoc.id}`)
        await trashButton.waitFor()
        await tasks(`/docs/${elsewhereDoc.id}?updated_at=${encodeURIComponent(elsewhereDoc.updated_at)}`, 'DELETE')
        await panel.getByText('this doc was moved to trash. restore it from trash.', { exact: true }).waitFor({ timeout: 8000 })
        assert.equal(await panel.locator('.event-kind').textContent(), 'in trash', `${mode}: heading for a doc trashed elsewhere`)
        await page.locator(`main .rows [data-id="${elsewhereDoc.id}"]`).waitFor({ state: 'detached', timeout: 8000 })
        await tasks(`/trash/${(await lastBatch('doc', elsewhereDoc.id)).id}/restore`, 'POST')
        await panel.getByRole('heading', { name: elsewhereDoc.title, exact: true }).waitFor({ timeout: 8000 })

        const project = `/tasks?view=projects&id=${f.key}`
        await go(`${base}${project}&arc=${f.arc.id}`)
        await trashButton.waitFor()
        await tasks(`/arcs/${f.arc.id}?version=${(await tasks(`/arcs/${f.arc.id}`)).version}`, 'DELETE')
        await panel.getByText('this arc was moved to trash. restore it from trash.', { exact: true }).waitFor({ timeout: 8000 })
        assert.equal(await panel.locator('.event-kind').textContent(), 'in trash', `${mode}: heading for an arc trashed elsewhere`)
        await tasks(`/trash/${(await lastBatch('arc', f.arc.id)).id}/restore`, 'POST')
        await panel.getByRole('heading', { name: f.arc.title, exact: true }).waitFor({ timeout: 8000 })

        // An arc: its ticket shows unassigned, project header count agrees with empty section, focus goes to the arcs list, undo reconnects it and focuses its row.
        await go(`${base}${project}&arc=${f.arc.id}`)
        await target(trashButton)
        await press(trashButton)
        await page.waitForURL(url => !url.searchParams.has('arc'))
        await page.getByText('no arcs yet.', { exact: true }).waitFor()
        await panel.getByText('0 arcs', { exact: true }).waitFor()
        assert.equal(await panel.getByText('1 arc', { exact: true }).count(), 0, `${mode}: stale 1 arc count beside no arcs yet`)
        await focusedAt('main .tasks-section-heading h3', 'arc delete')
        const arcEntry = await lastBatch('arc', f.arc.id)
        assert.equal((await tasks(`/tickets/${f.assigned.key}`)).arc, null)
        await page.locator('.tasks-nested-list').getByText(f.assigned.title, { exact: true }).waitFor()
        await overflow()
        await shot('arc-trashed')
        await undo('moved arc “orchard arc” to trash.', 'arc')
        const arcRow = `main a[data-panel-opener="arc-${f.arc.id}"]`
        await page.locator(arcRow).waitFor()
        await panel.getByText('1 arc', { exact: true }).waitFor()
        await focusedAt(arcRow, 'arc undo')
        assert.equal((await tasks(`/tickets/${f.assigned.key}`)).arc.id, f.arc.id)
        await go(`${base}${project}&arc=${f.arc.id}`)
        await press(trashButton)
        await page.getByText('no arcs yet.', { exact: true }).waitFor()
        await restoreFromTrash(await lastBatch('arc', arcEntry.root_id), 'arc')
        assert.equal((await tasks(`/tickets/${f.assigned.key}`)).arc.id, f.arc.id)

        // A project: a count-based confirmation, then its rows leave every queue; undo returns them.
        const queued = await active(f.key)
        await go(`${base}${project}`)
        await page.locator(`main .rows [data-id="${f.key}"]`).waitFor()
        const projects = await rowIds()
        const next = projects[projects.indexOf(f.key) + 1] ?? projects[projects.indexOf(f.key) - 1]
        await target(trashButton)
        await press(trashButton)
        const dialog = page.getByRole('dialog', { name: `move project ${f.key} to trash?`, exact: true })
        await dialog.getByText('3 tickets, 1 arc, and 2 docs', { exact: true }).waitFor()
        const confirm = dialog.getByRole('button', { name: `move ${f.key} to trash`, exact: true })
        await page.waitForFunction(() => document.querySelector('[role="dialog"]')?.getAnimations({ subtree: true }).every(animation => animation.playState !== 'running'))
        await target(confirm, { confirmation: true })
        await overflow()
        await shot('project-confirm')
        await press(confirm)
        await page.locator(`main .rows [data-id="${f.key}"]`).waitFor({ state: 'detached' })
        await focusedAt(next ? `main .list-column .rows [data-id="${next}"]` : 'main .list-column', 'project delete')
        const projectEntry = await lastBatch('project', (await tasks(`/trash?q=${f.key}`)).items.find(row => row.root_type === 'project').root_id)
        assert.deepEqual(projectEntry.counts, { arcs: 1, tickets: 3, docs: 2 })
        assert.deepEqual(await active(f.key), [])
        const events = []
        for (let after = 0, more = true; more;) {
          const page = await tasks(`/events?after=${after}&limit=100`)
          events.push(...page.events.filter(event => event.project_key === f.key))
          ;({ next_after: after, has_more: more } = page)
        }
        assert.equal(events.at(-1).title, `moved project ${f.key} to trash`)
        await undo(`moved project ${f.key} to trash.`, 'project')
        await page.locator(`main .rows [data-id="${f.key}"]`).waitFor()
        await focusedAt(`main .list-column .rows [data-id="${f.key}"]`, 'project undo')
        assert.deepEqual(await active(f.key), queued)
        await go(`${base}${project}`)
        await press(trashButton)
        await press(page.getByRole('dialog').getByRole('button', { name: `move ${f.key} to trash`, exact: true }))
        await page.locator(`main .rows [data-id="${f.key}"]`).waitFor({ state: 'detached' })
        await restoreFromTrash(await lastBatch('project', projectEntry.root_id), 'project')
        assert.deepEqual(await active(f.key), queued)

        assert.ok(writes.every(write => /^(DELETE \/tasks\/api\/(tickets|docs|arcs|projects)\/[^/]+|POST \/tasks\/api\/trash\/[a-f0-9]{32}\/restore)$/.test(write)), `${mode}: writes ${writes}`)
        assert.ok(!writes.some(write => write.startsWith('DELETE /tasks/api/trash')), `${mode}: purged`)
        assert.deepEqual(errors, [], `${mode}: page, console, or request errors`)
        console.log(`${mode}: ok; ${measured.length} targets, smallest ${Math.min(...measured)}px (minimum ${minimum}px)`)
      } finally {
        await page.close()
      }
    }
  } finally {
    await browser.close()
  }
}
