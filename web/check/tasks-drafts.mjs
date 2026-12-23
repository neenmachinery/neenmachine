// Run against the local worktree Vite server. Every API response is isolated in Playwright.
import assert from 'node:assert/strict'
import { settledExit } from './settled-overlay.mjs'
import { chromium, webkit } from 'playwright'

const [base, only, evidence] = process.argv.slice(2)
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const when = '2026-01-01T00:00:00Z'
const author = { name: 'fixture', login: null }
const audit = { created_at: when, updated_at: when, created_by: author, updated_by: author }
const project = { ...audit, id: 'a'.repeat(32), key: 'NM', name: 'test project', version: 1, description: 'server project', archived: false,
  ticket_count: 2, open_ticket_count: 2, doc_count: 1, arc_count: 1 }
const arc = { ...audit, id: 'b'.repeat(32), project, title: 'test arc', description: 'server arc', version: 1, status: 'planned', progress: { done: 0, total: 2 } }
const doc = { ...audit, id: 'c'.repeat(32), project, title: 'test doc', body: 'server doc' }
const tickets = [1, 2].map(number => ({ ...audit, id: String(number).repeat(32), number, key: `NM-${number}`, project, arc,
  title: `ticket ${number}`, body: `server ticket ${number}`, status: 'todo', priority: 'none', labels: [], links: [], comment_count: 0, version: 1 }))
const collection = items => ({ items, total: items.length, limit: 50, offset: 0 })
const queue = { items: tickets, has_more: false, next_cursor: null }

const proceedOnly = only === 'proceed'
const saveGuardOnly = only === 'save-guard'
const dual = proceedOnly || saveGuardOnly
for (const [engine, type] of Object.entries(only && !dual ? { chromium } : { chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of dual ? [1440, 390] : only ? [390] : [1440, 390, 320]) for (const colorScheme of only ? ['light'] : ['light', 'dark']) {
      const phone = width < 500
      const mode = `${engine}/${width}/${colorScheme}`
      const page = await browser.newPage({ viewport: { width, height: 850 }, isMobile: phone, hasTouch: phone, colorScheme, serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      const errors = []
      page.on('pageerror', error => errors.push(error.message))
      page.on('dialog', dialog => dialog.accept())
      let first = { ...tickets[0] }, currentDoc = { ...doc }, response = 'failed'
      const comments = [], held = [], heldLists = [], heldSaves = [], heldDocSaves = []
      let holdLists = false, watchGets = null
      await page.route('**/api/**', async route => {
        const req = route.request(), { pathname } = new URL(req.url())
        const path = pathname.replace('/tasks/api', '')
        if (req.method() !== 'GET') {
          // A held comment's reply waits until the check settles it as 'ok' or 'fail'. An early one is saved (and listed) at once.
          if (path === '/tickets/NM-1/comments' && (response === 'held' || response === 'early')) {
            const save = () => {
              first = { ...first, version: first.version + 1 }
              const comment = { id: `held-${first.version}`, body: req.postDataJSON().body, author, created_at: when }
              comments.push(comment)
              return { comment, ticket_version: first.version }
            }
            const early = response === 'early' && save()
            // A post cut off by a reload has no page left to answer.
            const outcome = await new Promise(settle => held.push(settle))
            if (outcome === 'ok') return route.fulfill({ json: early || save() }).catch(() => {})
            // Saved, but the reply is lost on the way back.
            if (outcome === 'lost') { if (!early) save(); return route.abort('failed').catch(() => {}) }
            return route.fulfill({ status: 422, json: { detail: 'fixture refused the save' } }).catch(() => {})
          }
          if (path === '/tickets/NM-1/comments' && response === 'commented') {
            first = { ...first, version: first.version + 1 }
            const comment = { id: 'fixture-comment', body: req.postDataJSON().body, author, created_at: when }
            comments.push(comment)
            return route.fulfill({ json: { comment, ticket_version: first.version } })
          }
          if (path === '/tickets/NM-1' && response === 'conflict') {
            first = { ...first, version: 2, body: 'new server text' }
            return route.fulfill({ status: 409, json: { code: 'stale_update', detail: 'ticket changed', current: first } })
          }
          if (path === '/tickets/NM-1' && response === 'wrong') return route.fulfill({ json: tickets[1] })
          if (path === '/tickets/NM-1' && response === 'held-save') {
            const outcome = await new Promise(settle => heldSaves.push(settle))
            if (outcome === 'ok') {
              first = { ...first, ...req.postDataJSON(), version: first.version + 1 }
              return route.fulfill({ json: first }).catch(() => {})
            }
            return route.fulfill({ status: 422, json: { detail: 'fixture refused the save' } }).catch(() => {})
          }
          if (path === `/docs/${doc.id}` && response === 'held-save') {
            const outcome = await new Promise(settle => heldDocSaves.push(settle))
            if (outcome === 'ok') {
              currentDoc = { ...currentDoc, ...req.postDataJSON(), updated_at: '2026-01-02T00:00:00Z' }
              return route.fulfill({ json: currentDoc }).catch(() => {})
            }
            return route.fulfill({ status: 422, json: { detail: 'fixture refused the save' } }).catch(() => {})
          }
          if (path === '/tickets/NM-1' && response === 'saved') {
            assert.equal(req.postDataJSON().version, 2)
            first = { ...first, ...req.postDataJSON(), version: 3 }
            return route.fulfill({ json: first })
          }
          return route.fulfill({ status: 422, json: { detail: 'fixture refused the save' } })
        }
        if (watchGets) watchGets.push(path)
        // A held list read answers with the comments saved by the time it is released.
        if (path === '/tickets/NM-1/comments' && holdLists) await new Promise(release => heldLists.push(release))
        const json = ({ '/changes': { items: [], has_more: false, next_cursor: 0, reset_required: false }, '/tickets': queue,
          '/projects': collection([project]), '/projects/NM': project, '/projects/NM/arcs': collection([arc]), '/projects/NM/docs': collection([currentDoc]),
          [`/arcs/${arc.id}`]: arc, [`/docs/${doc.id}`]: currentDoc, '/tickets/NM-1': first, '/tickets/NM-2': tickets[1], '/tickets/NM-1/comments': collection(comments), '/api/services': { services: [] } })[path] ?? collection([])
        return route.fulfill({ json })
      })
      const button = (name, root = page) => root.getByRole('button', { name, exact: true })
      const text = id => page.locator(`#${id}`)
      const panel = suffix => `/tasks?${suffix}`
      const ticket = panel('id=NM-1')
      const projects = panel('view=projects')
      const visit = path => page.goto(base + path)
      const wait = path => page.waitForURL(base + path)
      const equals = async (field, expected, message) => {
        await field.waitFor({ state: 'attached' }).catch(() => {})
        assert.equal(await field.count() ? await field.inputValue() : '(not editing)', expected, `${mode}: ${message}`)
      }
      const dialog = page.getByRole('dialog', { name: 'leave this draft?' })
      const sizes = []
      const target = async locator => {
        await locator.scrollIntoViewIfNeeded()
        const { width: w, height: h } = await locator.boundingBox()
        assert.ok(w >= (phone ? 44 : 40) && h >= (phone ? 44 : 40), `${mode}: ${await locator.textContent()} is ${w}×${h}`)
        sizes.push(h)
      }
      const overflow = async () => assert.equal(await page.evaluate(() => Math.max(document.body.scrollWidth, document.documentElement.scrollWidth)), width, `${mode}: horizontal overflow`)
      const choose = async (choice, measure = true) => {
        await dialog.waitFor()
        assert.deepEqual(await dialog.getByRole('button').allTextContents(), ['keep editing', 'discard', 'leave and keep draft'])
        if (measure) for (const control of await dialog.getByRole('button').all()) await target(control)
        await overflow()
        const popup = await dialog.elementHandle()
        await button(choice, dialog).click()
        await settledExit(page, popup)
      }
      const back = () => page.evaluate(() => history.back())
      const forward = () => page.evaluate(() => history.forward())
      const nm25 = async () => {
        await visit(projects)
        const opener = button('new project')
        await opener.click()
        if (!only) {
          await page.clock.install()
          const key = 'nm:task:["/tasks","project:new"]'
          const stored = () => page.evaluate(key => JSON.parse(sessionStorage.getItem(key)), key)
          await text('project-key').fill('xy')
          assert.equal(await text('project-key').inputValue(), 'XY')
          await text('project-description').fill('first keystroke')
          await page.clock.runFor(150)
          await text('project-description').fill('phone project description')
          await page.clock.runFor(90)
          assert.equal(await stored(), null, 'editing restarts the trailing debounce')
          await page.clock.runFor(170)
          assert.equal((await stored()).values.description, 'phone project description', 'debounced write stores the latest input')
        } else await text('project-description').fill('phone project description')
        if (!only) await target(button('back to projects'))
        await button('back to projects').click()
        if (!only) await choose('leave and keep draft')
        await wait(projects)
        assert.equal(await opener.evaluate(node => node === document.activeElement), true, `${mode}: NM-25 close must return focus to new project`)
        await opener.click()
        await equals(text('project-description'), 'phone project description', 'NM-25 close must retain the typed description')
        await back()
        await choose('discard')
        await wait(projects)
        assert.equal(await opener.evaluate(node => node === document.activeElement), true, `${mode}: NM-25 back must return focus to new project`)
        await forward()
        await equals(text('project-description'), '', 'explicit discard must remove the description')
      }
      const openTicket = async () => {
        await visit('/tasks')
        await page.getByRole('link', { name: /NM-1.*ticket 1/ }).click()
        await wait(ticket)
        await button('edit').click()
      }
      const nm26 = async () => {
        await openTicket()
        await text('ticket-body').fill('ticket draft one')
        await back()
        if (!only) await choose('leave and keep draft')
        await wait('/tasks')
        await forward()
        await wait(ticket)
        await equals(text('ticket-body'), 'ticket draft one', 'NM-26 back / forward must keep edit mode and text')
        await page.reload()
        await equals(text('ticket-body'), 'ticket draft one', 'NM-26 restored edit mode and text must survive reload')
      }
      // Every sent comment ends listed once or back in the field, also across a reload or a visit to another ticket.
      const commentRows = async () => {
        response = 'held'
        await visit('/tasks')
        const field = page.getByRole('textbox', { name: 'comment', exact: true })
        const openFirst = async () => {
          await page.getByRole('link', { name: /NM-1.*ticket 1/ }).click()
          await wait(ticket)
          await field.waitFor()
        }
        await openFirst()
        const frames = () => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
        // Settle the oldest held post; a success waits for the ticket reload it causes.
        const settle = async outcome => {
          const reloaded = outcome === 'ok' && page.waitForResponse(r => new URL(r.url()).pathname === '/tasks/api/tickets/NM-1' && r.request().method() === 'GET')
          held.shift()(outcome)
          if (reloaded) await reloaded
          await page.waitForTimeout(50)
          await frames()
        }
        const send = async body => {
          const count = held.length
          await field.fill(body)
          await field.press('ControlOrMeta+Enter')
          for (let tries = 0; held.length === count; tries++) {
            assert.ok(tries < 500, `${mode}: ${body} was not posted`)
            await page.waitForTimeout(10)
          }
        }
        const reload = async () => {
          await page.reload()
          await page.locator('.comment:not(.sending)').first().waitFor()
          await frames()
        }
        // The confirmed list, the pending list, the field and its focus, compared to one row of the table.
        const expect = async (row, { listed, sending = [], value, focused, error }) => {
          await page.locator('.markdown[aria-busy=true]').first().waitFor({ state: 'detached' })
          const shown = selector => page.locator(selector).evaluateAll(nodes => nodes.map(node => node.querySelector('.markdown').textContent.trim()))
          const state = {
            listed: (await shown('.comment:not(.sending)')).filter(body => listed.includes(body) || mine.includes(body)),
            sending: await shown('.comment.sending'),
            ...await field.evaluate(node => ({ value: node.value, disabled: node.disabled, focused: node === document.activeElement })),
            error: error === undefined ? undefined : await page.getByText(error, { exact: true }).count() > 0,
          }
          assert.deepEqual(state, { listed, sending, value, disabled: false, focused, error: error === undefined ? undefined : true }, `${mode}: comments, ${row}`)
        }
        const refused = 'fixture refused the save'
        const lost = 'a comment was not saved. its text is back in the box.'
        const mine = ['ok one', 'fail one', 'reload fail', 'reload ok', 'away fail', 'A fails', 'B sends', 'A ok', 'B fails', 'same', 'held one', 'lost reply', 'lands first']
        const clear = async () => { await field.fill(''); await field.focus() }

        await send('ok one')
        await settle('ok')
        await expect('success', { listed: ['ok one'], value: '', focused: true })

        await send('fail one')
        await settle('fail')
        await expect('failure', { listed: ['ok one'], value: 'fail one', focused: true, error: refused })
        await clear()

        await send('reload fail')
        assert.equal(await page.evaluate(() => !window.dispatchEvent(new Event('beforeunload', { cancelable: true }))), true, `${mode}: comments, an unconfirmed comment guards reload`)
        await reload()
        await expect('failure after reload mid-send', { listed: ['ok one'], value: 'reload fail', focused: false, error: lost })
        held.shift()('fail')
        await clear()

        response = 'early'
        await send('reload ok')
        await reload()
        await expect('success after reload mid-send', { listed: ['ok one', 'reload ok'], value: '', focused: false })
        held.shift()('ok')
        response = 'held'

        await field.focus()
        await send('away fail')
        await back()
        await choose('leave and keep draft', false)
        await wait('/tasks')
        await page.getByRole('link', { name: /NM-2.*ticket 2/ }).click()
        await wait(panel('id=NM-2'))
        await settle('fail')
        await back()
        await wait('/tasks')
        await openFirst()
        await expect('failure after opening another ticket and returning', { listed: ['ok one', 'reload ok'], value: 'away fail', focused: false, error: refused })
        await clear()

        await send('A fails')
        await send('B sends')
        await settle('fail')
        await expect('A fails while B sends', { listed: ['ok one', 'reload ok'], sending: ['B sends'], value: 'A fails', focused: true, error: refused })
        await settle('ok')
        await expect('B lands after A failed', { listed: ['ok one', 'reload ok', 'B sends'], value: 'A fails', focused: true, error: refused })
        await clear()

        await send('A ok')
        await send('B fails')
        await settle('ok')
        await settle('fail')
        await expect('A ok + B fails', { listed: ['ok one', 'reload ok', 'B sends', 'A ok'], value: 'B fails', focused: true, error: refused })
        await clear()

        // The reload after the first reply lists the first one while the second still sends; every frame shows both.
        const before = await page.locator('.comment').count()
        await send('same')
        await send('same')
        await page.evaluate(() => {
          window.fewest = Infinity
          const sample = () => {
            window.fewest = Math.min(window.fewest, document.querySelectorAll('.comment').length)
            window.sampling = requestAnimationFrame(sample)
          }
          sample()
        })
        await settle('ok')
        await settle('ok')
        assert.equal(await page.evaluate(() => { cancelAnimationFrame(window.sampling); return window.fewest }), before + 2, `${mode}: comments, same text twice never hides one`)
        await expect('same text twice', { listed: ['ok one', 'reload ok', 'B sends', 'A ok', 'same', 'same'], value: '', focused: true })

        await send('held one')
        await page.keyboard.type('typed during send')
        await settle('ok')
        await expect('typing during send', { listed: ['ok one', 'reload ok', 'B sends', 'A ok', 'same', 'same', 'held one'], value: 'typed during send', focused: true })
        await field.fill('')

        // A lost reply, then another send that lands before the list read: only the server list settles the lost one.
        holdLists = true
        await send('lost reply')
        await send('lands first')
        await settle('lost')
        await settle('ok')
        const saved = ['ok one', 'reload ok', 'B sends', 'A ok', 'same', 'same', 'held one']
        await expect('lost reply while the list loads', { listed: [...saved, 'lands first'], sending: ['lost reply'], value: '', focused: true })
        holdLists = false
        heldLists.splice(0).forEach(release => release())
        await page.waitForTimeout(50)
        await frames()
        await expect('lost reply saved', { listed: [...saved, 'lost reply', 'lands first'], value: '', focused: true })
      }
      // NM-153: Escape, Back, and route navigation while a ticket edit save is in flight.
      const inFlightSave = async () => {
        const previousResponse = response
        const frames = () => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
        const waitForHeldSave = async (beforeCount, label) => {
          const deadline = Date.now() + 5000
          while (heldSaves.length === beforeCount) {
            assert.ok(Date.now() < deadline, `${mode}: timed out waiting for deferred save (${label})`)
            await page.waitForTimeout(10)
          }
        }
        const settleSave = async (outcome) => {
          const settle = heldSaves.shift()
          assert.ok(settle, `${mode}: expected a deferred ticket save`)
          settle(outcome)
          await page.waitForTimeout(50)
          await frames()
        }
        const openEdit = async () => {
          await visit('/tasks')
          await page.getByRole('link', { name: /NM-1.*ticket 1/ }).click()
          await wait(ticket)
          await button('edit').click()
          await text('ticket-body').waitFor()
        }
        const submitSave = async (body, label, viaKeyboard = false) => {
          const count = heldSaves.length
          await text('ticket-body').fill(body)
          if (viaKeyboard) await text('ticket-body').press('ControlOrMeta+Enter')
          else await button('save').click()
          await waitForHeldSave(count, label)
          await frames()
        }
        const savedCommentsLength = comments.length
        response = 'held-save'
        try {
          // 1. Repeated Escape during an in-flight ticket edit save -> save succeeds:
          // must not open "leave this draft?", must apply Escape once saved, and restore focus to the NM-1 row.
          await openEdit()
          await submitSave('saved during escape', 'escape-ok')
          await page.keyboard.press('Escape')
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: Escape during in-flight save must not open leave-draft dialog`)
          await page.keyboard.press('Escape')
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: repeated Escape during in-flight save must not open leave-draft dialog`)
          await settleSave('ok')
          assert.equal(await dialog.count(), 0, `${mode}: leave-draft dialog must not remain after save succeeds`)
          await wait('/tasks')
          assert.equal(await page.getByRole('link', { name: /NM-1.*ticket 1/ }).evaluate(node => node === document.activeElement), true,
            `${mode}: Escape during save must return focus to NM-1 row after save settles`)
          await page.getByRole('link', { name: /NM-1.*ticket 1/ }).click()
          await wait(ticket)
          await button('edit').waitFor()
          await page.getByText('saved during escape', { exact: true }).waitFor()
          assert.equal(await page.evaluate(() => window.dispatchEvent(new Event('beforeunload', { cancelable: true }))), true,
            `${mode}: clean beforeunload after in-flight save succeeds`)

          // 2. Route navigation during an in-flight ticket edit save -> save succeeds:
          // must not open "leave this draft?", and must complete the requested route navigation once saved.
          await openEdit()
          await submitSave('saved during route nav', 'route-ok')
          await page.getByRole('link', { name: 'test project', exact: true }).click()
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: route link during in-flight save must not open leave-draft dialog`)
          await settleSave('ok')
          assert.equal(await dialog.count(), 0, `${mode}: leave-draft dialog must not open after route-nav save succeeds`)
          await wait('/tasks?view=tickets&project=NM')
          await back()
          await wait(ticket)
          await button('edit').waitFor()
          await page.getByText('saved during route nav', { exact: true }).waitFor()

          // 3. Escape during an in-flight ticket edit save -> save fails (422):
          // must preserve draft, show error without popping leave-draft over it, keep focus, and keep guard working after failure.
          await openEdit()
          await submitSave('unsaved after escape fail', 'escape-fail', true)
          await page.keyboard.press('Escape')
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: Escape during failing save must not open leave-draft dialog while pending`)
          await settleSave('fail')
          assert.equal(await dialog.count(), 0, `${mode}: save failure must not open leave-draft dialog over the error`)
          assert.equal(new URL(page.url()).pathname + new URL(page.url()).search, ticket, `${mode}: save failure must stay on ticket`)
          await page.getByText('could not save NM-1: fixture refused the save.', { exact: true }).waitFor()
          await equals(text('ticket-body'), 'unsaved after escape fail', 'save failure after Escape must preserve draft')
          assert.equal(await button('save').evaluate(node => node === document.activeElement), true,
            `${mode}: save failure after Escape must preserve focus on save button`)
          await page.keyboard.press('Escape')
          await choose('keep editing', false)
          assert.equal(await button('save').evaluate(node => node === document.activeElement), true,
            `${mode}: keep editing after failed save must return focus to save button`)
          await equals(text('ticket-body'), 'unsaved after escape fail', 'keep editing after failed save must preserve draft')
          await button('discard draft').click()
          await button('edit').waitFor()

          // 4. Browser Back during an in-flight ticket edit save -> save fails (422):
          // must preserve draft and allow subsequent Back to prompt normally.
          await openEdit()
          await submitSave('unsaved after back fail', 'back-fail')
          await back()
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: Back during failing save must not open leave-draft dialog while pending`)
          await settleSave('fail')
          assert.equal(await dialog.count(), 0, `${mode}: Back during failing save must not leave dialog open on error`)
          await page.getByText('could not save NM-1: fixture refused the save.', { exact: true }).waitFor()
          await equals(text('ticket-body'), 'unsaved after back fail', 'save failure after Back must preserve draft')
          await back()
          await choose('discard', false)
          await wait('/tasks')

          // 5. Coexisting idle comment draft + in-flight ticket save:
          // leave-draft must still open for the idle comment draft, stay open when ticket save succeeds, and clean up on unmount completion.
          await openEdit()
          const commentBox = page.getByRole('textbox', { name: 'comment', exact: true })
          await commentBox.fill('kept comment during save')
          await submitSave('saved with idle comment', 'coexisting-ok')
          await page.keyboard.press('Escape')
          await dialog.waitFor()
          await settleSave('ok')
          assert.equal(await dialog.count(), 1, `${mode}: leave-draft dialog must stay open while an unrelated comment draft is still dirty`)
          await choose('keep editing', false)
          await button('edit').waitFor()
          await page.getByText('saved with idle comment', { exact: true }).waitFor()
          await equals(commentBox, 'kept comment during save', 'idle comment draft must survive ticket save')

          // 6. Unmount while ticket save is in flight (via leaving with the coexisting comment draft):
          // late completion must clear the matching ticket draft without losing the comment draft.
          await button('edit').click()
          await submitSave('saved after unmount', 'unmount-ok')
          await page.getByRole('link', { name: 'test project', exact: true }).click()
          await choose('leave and keep draft', false)
          await wait('/tasks?view=tickets&project=NM')
          await settleSave('ok')
          await back()
          await wait(ticket)
          await button('edit').waitFor()
          await page.getByText('saved after unmount', { exact: true }).waitFor()
          await equals(commentBox, 'kept comment during save', 'unmount save completion must keep unrelated comment draft')
          await page.getByRole('region', { name: 'comments' }).getByRole('button', { name: 'discard draft' }).click()
          await equals(commentBox, '', 'comment draft discarded cleanly')

          // 6b. Comment draft becomes dirty AFTER navigation is silently held for an in-flight ticket save -> save succeeds:
          // must NOT silently discard requested navigation; must open "leave this draft?" and apply requested navigation when chosen.
          await openEdit()
          await submitSave('saved before comment dialog', 'held-then-comment-ok')
          await page.keyboard.press('Escape')
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: Escape during save must hold silently before comment becomes dirty`)
          await commentBox.fill('comment typed after hold')
          await frames()
          await settleSave('ok')
          await dialog.waitFor()
          await choose('leave and keep draft', false)
          await wait('/tasks')
          assert.equal(await page.getByRole('link', { name: /NM-1.*ticket 1/ }).evaluate(node => node === document.activeElement), true,
            `${mode}: completing held navigation through leave-draft dialog must return focus to NM-1 row`)
          await page.getByRole('link', { name: /NM-1.*ticket 1/ }).click()
          await wait(ticket)
          await button('edit').waitFor()
          await page.getByText('saved before comment dialog', { exact: true }).waitFor()
          await equals(commentBox, 'comment typed after hold', 'comment draft typed after hold must survive ticket save and leave')
          await page.getByRole('region', { name: 'comments' }).getByRole('button', { name: 'discard draft' }).click()
          await equals(commentBox, '', 'comment draft discarded after held-then-comment-ok')

          // 6c. Comment draft becomes dirty AFTER navigation is silently held for an in-flight ticket save -> save fails:
          // save-owned ticket draft remains dirty, so held navigation cancels without popping dialog over the error and preserves both drafts.
          await openEdit()
          await submitSave('unsaved after held comment fail', 'held-then-comment-fail')
          await page.keyboard.press('Escape')
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: Escape during failing save must hold silently before comment becomes dirty`)
          await commentBox.fill('comment kept on save failure')
          await frames()
          await settleSave('fail')
          assert.equal(await dialog.count(), 0, `${mode}: failed save owner must cancel held navigation without popping dialog over error`)
          assert.equal(new URL(page.url()).pathname + new URL(page.url()).search, ticket, `${mode}: failed save with comment must stay on ticket`)
          await page.getByText('could not save NM-1: fixture refused the save.', { exact: true }).waitFor()
          await equals(text('ticket-body'), 'unsaved after held comment fail', 'ticket draft must survive save failure with comment')
          await equals(commentBox, 'comment kept on save failure', 'comment draft must survive ticket save failure')
          await page.getByRole('region', { name: 'comments' }).getByRole('button', { name: 'discard draft' }).click()
          await equals(commentBox, '', 'comment draft discarded after held-then-comment-fail')
          await button('discard draft').click()
          await button('edit').waitFor()

          // 7. Already-open leave-draft dialog when the last in-flight save (a sending comment) succeeds:
          // must close/settle the dialog and apply the already-requested navigation cleanly.
          response = 'held'
          const heldBefore = held.length
          await commentBox.fill('comment settles open guard')
          await commentBox.press('ControlOrMeta+Enter')
          const commentDeadline = Date.now() + 5000
          while (held.length === heldBefore) {
            assert.ok(Date.now() < commentDeadline, `${mode}: timed out waiting for deferred comment save`)
            await page.waitForTimeout(10)
          }
          await page.keyboard.press('Escape')
          await dialog.waitFor()
          held.shift()('ok')
          await wait('/tasks')
          await frames()
          assert.equal(await dialog.count(), 0, `${mode}: open leave-draft dialog must close once the last draft save succeeds`)
          assert.equal(await page.getByRole('link', { name: /NM-1.*ticket 1/ }).evaluate(node => node === document.activeElement), true,
            `${mode}: settling an open leave-draft dialog on save success must return focus to NM-1 row`)

          // 8. DocPanel unmount during an in-flight doc save:
          // late save settlement must not invoke post-response UI callbacks / revalidate the route after unmount.
          response = 'held-save'
          await visit(panel(`view=docs&project=NM&id=${doc.id}`))
          await button('edit').click()
          await text('doc-body').waitFor()
          const docSavesBefore = heldDocSaves.length
          await button('save').click()
          const docDeadline = Date.now() + 5000
          while (heldDocSaves.length === docSavesBefore) {
            assert.ok(Date.now() < docDeadline, `${mode}: timed out waiting for deferred doc save`)
            await page.waitForTimeout(10)
          }
          await page.getByRole('link', { name: 'test project', exact: true }).click()
          await wait(panel('view=docs&project=NM'))
          await frames()
          watchGets = []
          heldDocSaves.shift()('ok')
          await page.waitForTimeout(50)
          await frames()
          assert.deepEqual(watchGets, [], `${mode}: unmounted DocPanel save must not revalidate route after unmount`)
          watchGets = null
        } finally {
          response = previousResponse
          watchGets = null
          currentDoc = { ...doc }
          while (heldSaves.length) heldSaves.shift()('fail')
          while (heldDocSaves.length) heldDocSaves.shift()('fail')
          while (held.length) held.shift()('fail')
          comments.length = savedCommentsLength
        }
      }
      if (saveGuardOnly) {
        await inFlightSave()
        assert.deepEqual(errors, [])
        console.log(`${mode}: in-flight save draft guard checks passed`)
        await page.close()
        continue
      }
      if (!only || proceedOnly) {
        for (const [choice, expected] of [['discard', ''], ['leave and keep draft', 'scratch proceed']]) {
          await visit('/tasks')
          const opener = button('new ticket')
          await opener.click()
          await text('ticket-title').fill('scratch proceed')
          const source = page.url()
          assert.equal(new URL(source).searchParams.get('id'), 'new')
          await back()
          await choose(choice, false)
          await wait('/tasks')
          await opener.and(page.locator(':focus')).waitFor()
          await forward()
          await page.waitForURL(source)
          await equals(text('ticket-title'), expected, `${choice} preserves Forward and the expected draft`)
        }
        if (proceedOnly) {
          assert.deepEqual(errors, [])
          console.log(`${mode}: discard/keep proceed, destination focus and Back/Forward passed`)
          await page.close()
          continue
        }
      }
      if (only === 'nm25') { await nm25(); continue }
      if (only === 'nm26') { await nm26(); continue }
      if (only === 'comments') { await commentRows(); continue }
      await nm25()
      await nm26()
      await page.getByRole('link', { name: 'test project', exact: true }).click()
      await choose('keep editing')
      await equals(text('ticket-body'), 'ticket draft one', 'keep editing leaves input untouched')
      await page.getByRole('link', { name: 'test project', exact: true }).click()
      await choose('leave and keep draft')
      await wait('/tasks?view=tickets&project=NM')
      await back()
      await equals(text('ticket-body'), 'ticket draft one', 'route leave keeps the draft')
      await forward()
      await choose('keep editing')
      await equals(text('ticket-body'), 'ticket draft one', 'dirty forward can be canceled')
      const comment = page.getByRole('textbox', { name: 'comment', exact: true })
      await comment.fill('unsent comment')
      assert.equal(await page.evaluate(() => !window.dispatchEvent(new Event('beforeunload', { cancelable: true }))), true, 'dirty beforeunload')
      await button('comment').click()
      await page.getByText('fixture refused the save', { exact: true }).waitFor()
      await equals(comment, 'unsent comment', 'failed comment keeps input')
      await page.reload()
      await equals(comment, 'unsent comment', 'comment survives reload')
      await page.getByRole('region', { name: 'comments' }).getByRole('button', { name: 'discard draft' }).click()
      await button('save').click()
      await page.getByText('fixture refused the save', { exact: true }).waitFor()
      await equals(text('ticket-body'), 'ticket draft one', 'failed ticket save keeps draft')
      response = 'wrong'
      await button('save').click()
      await button('save').waitFor()
      await equals(text('ticket-body'), 'ticket draft one', 'a different returned entity must not clear draft')
      response = 'conflict'
      await button('save').click()
      await page.getByText(/its server version differs/).waitFor()
      assert.ok(await page.getByText(/its server version differs/).locator('time').getAttribute('datetime'))
      await equals(text('ticket-body'), 'new server text', 'stale form shows current server content before apply')
      await target(button('apply saved draft'))
      if (evidence) await page.screenshot({ path: `${evidence}/${mode.replaceAll('/', '-')}-stale.png` })
      await button('apply saved draft').click()
      await equals(text('ticket-body'), 'ticket draft one', 'apply restores the stale draft')
      await visit(panel('id=NM-2'))
      await button('edit').click()
      await text('ticket-body').fill('ticket draft two')
      await visit(ticket)
      await equals(text('ticket-body'), 'ticket draft one', 'two ticket drafts are isolated')
      response = 'saved'
      await button('save').click()
      await page.getByText('ticket draft one', { exact: true }).waitFor()
      await button('edit').waitFor()
      await page.reload()
      await button('edit').waitFor()
      assert.equal(await page.evaluate(() => window.dispatchEvent(new Event('beforeunload', { cancelable: true }))), true, 'clean beforeunload')
      await comment.fill('confirmed comment')
      response = 'commented'
      await button('comment').click()
      await page.locator('.comment').getByText('confirmed comment', { exact: true }).waitFor()
      await equals(comment, '', 'authoritative comment success clears its draft')
      await page.reload()
      await equals(comment, '', 'confirmed comment input does not return')
      await visit(panel('id=NM-2'))
      await equals(text('ticket-body'), 'ticket draft two', 'success only clears its matching draft')
      await button('discard draft').click()
      await page.reload()
      await button('edit').waitFor()
      for (const [url, field, create] of [
        [projects + '&id=NM', 'project-description'], [projects + `&id=NM&arc=${arc.id}`, 'arc-description'],
        [projects + '&id=NM&arc=new', 'arc-description', 'create arc'],
        [panel(`view=docs&project=NM&id=${doc.id}`), 'doc-body'], [panel('view=docs&project=NM&id=new'), 'doc-body', 'create doc'],
        [panel(`project=NM&arc=${arc.id}&id=new`), 'ticket-body', 'create ticket'],
      ]) {
        await visit(url)
        if (!create) await button('edit').click()
        await text(field).fill(`kept ${field}`)
        await target(button(create ?? 'save'))
        await overflow()
        await page.reload()
        await equals(text(field), `kept ${field}`, `${field} restored`)
        if (create === 'create ticket') {
          assert.equal(await text('ticket-arc').inputValue(), arc.id)
          await visit(panel('project=NM&arc=none&id=new'))
          await equals(text(field), '', 'new ticket drafts include arc context')
        }
      }
      await inFlightSave()
      await commentRows()
      assert.deepEqual(errors, [])
      console.log(`${mode}: minimum action height ${Math.min(...sizes)}px; document width ${width}px; NM-25/NM-26 and draft flows passed`)
      await page.close()
    }
  } finally { await browser.close() }
}
