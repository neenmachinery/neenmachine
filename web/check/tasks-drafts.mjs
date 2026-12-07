// Run against the local worktree Vite server. Every API response is isolated in Playwright.
import assert from 'node:assert/strict'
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

for (const [engine, type] of Object.entries(only ? { chromium } : { chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of only ? [390] : [1440, 390, 320]) for (const colorScheme of only ? ['light'] : ['light', 'dark']) {
      const phone = width < 500
      const mode = `${engine}/${width}/${colorScheme}`
      const page = await browser.newPage({ viewport: { width, height: 850 }, isMobile: phone, hasTouch: phone, colorScheme, serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      const errors = []
      page.on('pageerror', error => errors.push(error.message))
      page.on('dialog', dialog => dialog.accept())
      let first = { ...tickets[0] }, response = 'failed'
      const comments = [], held = []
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
            if (await new Promise(settle => held.push(settle)) === 'ok') return route.fulfill({ json: early || save() })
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
          if (path === '/tickets/NM-1' && response === 'saved') {
            assert.equal(req.postDataJSON().version, 2)
            first = { ...first, ...req.postDataJSON(), version: 3 }
            return route.fulfill({ json: first })
          }
          return route.fulfill({ status: 422, json: { detail: 'fixture refused the save' } })
        }
        const json = ({ '/changes': { items: [], has_more: false, next_cursor: 0, reset_required: false }, '/tickets': queue,
          '/projects': collection([project]), '/projects/NM': project, '/projects/NM/arcs': collection([arc]), '/projects/NM/docs': collection([doc]),
          [`/arcs/${arc.id}`]: arc, [`/docs/${doc.id}`]: doc, '/tickets/NM-1': first, '/tickets/NM-2': tickets[1], '/tickets/NM-1/comments': collection(comments), '/api/services': { services: [] } })[path] ?? collection([])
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
        await button(choice, dialog).click()
        await dialog.waitFor({ state: 'hidden' })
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
        if (!only) await target(button('close preview'))
        await button('close preview').click()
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
      // Text typed while a comment sends stays an editable draft when the post bumps the ticket version.
      const sendWhileTyping = async () => {
        response = 'held'
        await visit(ticket)
        const field = page.getByRole('textbox', { name: 'comment', exact: true })
        // Settle the oldest held post, then wait for the ticket reload a success causes and for React to render.
        const settle = async (outcome, until) => {
          const reloaded = outcome === 'ok' && page.waitForResponse(r => new URL(r.url()).pathname === '/tasks/api/tickets/NM-1' && r.request().method() === 'GET')
          held.shift()(outcome)
          await until()
          if (reloaded) await reloaded
          await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
        }
        const listed = body => () => page.locator('.comment:not(.sending)').getByText(body, { exact: true }).waitFor()
        const refused = () => page.getByText('fixture refused the save', { exact: true }).waitFor()
        const send = async body => {
          const count = held.length
          await field.fill(body)
          await field.press('ControlOrMeta+Enter')
          for (let tries = 0; held.length === count; tries++) {
            assert.ok(tries < 500, `${mode}: ${body} was not posted`)
            await page.waitForTimeout(10)
          }
        }
        const editable = async (expected, message) => {
          assert.deepEqual(await field.evaluate(node => ({ value: node.value, disabled: node.disabled, focused: node === document.activeElement })),
            { value: expected, disabled: false, focused: true }, `${mode}: ${message}`)
          assert.equal(await page.getByText(/its server version differs/).count(), 0, `${mode}: ${message}: no stale draft review`)
        }
        await send('held one')
        await page.keyboard.type('typed during send')
        await settle('ok', listed('held one'))
        await editable('typed during send', 'text typed during a send stays in the comment field')
        await send('comment A')
        await send('comment B')
        await settle('ok', listed('comment A'))
        await settle('fail', refused)
        await editable('comment B', 'a failed later comment returns to the comment field')
        await send('fail A')
        await send('fail B')
        await page.keyboard.type('typed after')
        await settle('fail', refused)
        await settle('fail', async () => {})
        await editable('fail A\n\nfail B\n\ntyped after', 'failed comments return in send order, before text typed since')
        // The reload after the first reply lists the second comment while its own reply is still held: it shows once.
        response = 'early'
        await send('early one')
        await send('early two')
        await page.evaluate(() => {
          window.mostShown = 0
          const sample = () => {
            window.mostShown = Math.max(window.mostShown, [...document.querySelectorAll('.comment')].filter(node => node.textContent.includes('early two')).length)
            window.sampling = requestAnimationFrame(sample)
          }
          sample()
        })
        await settle('ok', listed('early one'))
        await settle('ok', listed('early two'))
        assert.equal(await page.evaluate(() => { cancelAnimationFrame(window.sampling); return window.mostShown }), 1, `${mode}: a comment listed before its reply shows once`)
        response = 'held'
        await field.fill('')
      }
      if (only === 'nm25') { await nm25(); continue }
      if (only === 'nm26') { await nm26(); continue }
      if (only === 'comments') { await sendWhileTyping(); continue }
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
      await sendWhileTyping()
      assert.deepEqual(errors, [])
      console.log(`${mode}: minimum action height ${Math.min(...sizes)}px; document width ${width}px; NM-25/NM-26 and draft flows passed`)
      await page.close()
    }
  } finally { await browser.close() }
}
