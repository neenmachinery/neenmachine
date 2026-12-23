// Run against the local worktree Vite server. Every API response is isolated in Playwright.
import assert from 'node:assert/strict'
import { settledExit } from './settled-overlay.mjs'
import { chromium, webkit } from 'playwright'

const isAssertionError = error => error?.name === 'AssertionError' || error?.code === 'ERR_ASSERTION'
const isNavigationContextError = error =>
  typeof error?.message === 'string' &&
  error.message.includes('Execution context was destroyed, most likely because of a navigation')

const eventuallyOn = async (page, check, timeout = 8000, sleep = ms => new Promise(done => setTimeout(done, ms))) => {
  const deadline = Date.now() + timeout
  let lastError
  for (;;) {
    try {
      return await check()
    } catch (error) {
      const retryable = isAssertionError(error) || (!page.isClosed?.() && isNavigationContextError(error))
      if (!retryable) throw error
      lastError = error
      if (Date.now() >= deadline) throw lastError
    }
    try {
      await page.evaluate(() => new Promise(done => requestAnimationFrame(done)))
    } catch (error) {
      if (page.isClosed?.() || !isNavigationContextError(error)) throw error
      lastError = error
      if (Date.now() >= deadline) throw lastError
      await sleep(16)
    }
  }
}

const runEventuallySelfTest = async () => {
  const navError = () => new Error('page.evaluate: Execution context was destroyed, most likely because of a navigation')
  const shortSleep = () => new Promise(done => setTimeout(done, 5))

  // 1. Observed race: check throws AssertionError, then rAF wait hits navigation context destruction; retries and passes.
  {
    let attempts = 0
    let waits = 0
    const fakePage = {
      isClosed: () => false,
      evaluate: async () => {
        waits++
        if (waits === 1) throw navError()
      },
    }
    const result = await eventuallyOn(fakePage, async () => {
      attempts++
      if (attempts < 2) assert.equal(attempts, 2, 'not ready yet')
      return 'ok'
    }, 500, shortSleep)
    assert.equal(result, 'ok')
    assert.equal(attempts, 2)
    assert.equal(waits, 1)
  }

  // 2. Transient navigation context destruction inside check() itself retries and succeeds.
  {
    let attempts = 0
    const fakePage = { isClosed: () => false, evaluate: shortSleep }
    const result = await eventuallyOn(fakePage, async () => {
      attempts++
      if (attempts === 1) throw new Error('locator.evaluate: Execution context was destroyed, most likely because of a navigation.')
      return 'recovered'
    }, 500, shortSleep)
    assert.equal(result, 'recovered')
    assert.equal(attempts, 2)
  }

  // 3. Real AssertionError is preserved and surfaced at deadline.
  {
    const fakePage = { isClosed: () => false, evaluate: shortSleep }
    await assert.rejects(
      eventuallyOn(fakePage, async () => { assert.equal(1, 2, 'real assertion failure') }, 25, shortSleep),
      error => error?.code === 'ERR_ASSERTION' && /real assertion failure/.test(error.message),
    )
  }

  // 4. Persistent navigation context destruction surfaces the last error at deadline.
  {
    const fakePage = { isClosed: () => false, evaluate: async () => { throw navError() } }
    await assert.rejects(
      eventuallyOn(fakePage, async () => { throw navError() }, 25, shortSleep),
      error => isNavigationContextError(error),
    )
  }

  // 5. Non-retryable errors (page closed, crash, timeout, unexpected) are never swallowed in check() or wait.
  for (const fatal of [
    new Error('Target page, context or browser has been closed'),
    new Error('Page crashed'),
    new Error('Timeout 5000ms exceeded.'),
    new TypeError('unexpected bug'),
  ]) {
    let checkCalls = 0
    const fakePage = { isClosed: () => false, evaluate: shortSleep }
    await assert.rejects(
      eventuallyOn(fakePage, async () => { checkCalls++; throw fatal }, 500, shortSleep),
      error => error === fatal,
    )
    assert.equal(checkCalls, 1)

    let waitCheckCalls = 0
    const waitFailPage = { isClosed: () => false, evaluate: async () => { throw fatal } }
    await assert.rejects(
      eventuallyOn(waitFailPage, async () => { waitCheckCalls++; assert.fail('retry me') }, 500, shortSleep),
      error => error === fatal,
    )
    assert.equal(waitCheckCalls, 1)
  }

  // 6. Closed page does not retry even if error text mentions navigation.
  {
    let attempts = 0
    const closedPage = { isClosed: () => true, evaluate: async () => { throw navError() } }
    await assert.rejects(
      eventuallyOn(closedPage, async () => { attempts++; throw navError() }, 500, shortSleep),
      error => isNavigationContextError(error),
    )
    assert.equal(attempts, 1)
  }

  console.log('eventually: navigation-retry self-test passed')
}

const [base, only, evidence] = process.argv.slice(2)
if (base === '--test-eventually') {
  await runEventuallySelfTest()
  process.exit(0)
}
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
const commentsOnly = only === 'comments'
const dual = proceedOnly || saveGuardOnly || commentsOnly
for (const [engine, type] of Object.entries(only && !dual ? { chromium } : { chromium, webkit })) {
  const browser = await type.launch()
  try {
    for (const width of dual ? [1440, 390] : only ? [390] : [1440, 390, 320]) for (const colorScheme of only ? ['light'] : ['light', 'dark']) {
      const phone = width < 500
      const mode = `${engine}/${width}/${colorScheme}`
      const page = await browser.newPage({ viewport: { width, height: 850 }, isMobile: phone, hasTouch: phone, colorScheme, serviceWorkers: 'block' })
      page.setDefaultTimeout(5000)
      const errors = []
      page.on('pageerror', error => {
        // WebKit emits a native resource error when page.reload() cancels an in-flight POST with a custom header.
        if (engine === 'webkit' && error.message.endsWith('/tasks/api/tickets/NM-1/comments due to access control checks.')) return
        errors.push(error.message)
      })
      page.on('dialog', dialog => dialog.accept())
      let first = { ...tickets[0] }, currentDoc = { ...doc }, response = 'failed'
      const comments = [], held = [], heldLists = [], heldSaves = [], heldDocSaves = []
      const idempotencyReceipts = new Map(), postedKeys = []
      let postWaiters = []
      const notifyPost = () => {
        const pending = postWaiters
        postWaiters = []
        pending.forEach(wake => wake())
      }
      let holdLists = false, watchGets = null
      await page.route('**/api/**', async route => {
        const req = route.request(), url = new URL(req.url()), { pathname } = url
        const path = pathname.replace('/tasks/api', '')
        if (req.method() !== 'GET') {
          // A held comment's reply waits until the check settles it as 'ok', 'lost', 'lost-before-save', or 'fail'.
          // An early one is saved (and listed) at once. Idempotency-Key deduplicates replays like the real server.
          if (path === '/tickets/NM-1/comments' && (response === 'held' || response === 'early')) {
            const payload = req.postDataJSON()
            const idemKey = req.headers()['idempotency-key']
            assert.match(idemKey ?? '', /^[A-Za-z0-9_-]{1,128}$/, `${mode}: comment POST must carry valid Idempotency-Key`)
            postedKeys.push({ body: payload.body, key: idemKey })
            const save = () => {
              const existing = idempotencyReceipts.get(idemKey)
              if (existing) {
                assert.equal(existing.comment.body, payload.body, `${mode}: duplicate Idempotency-Key body must match`)
                return existing
              }
              first = { ...first, version: first.version + 1 }
              const comment = { id: `held-${first.version}`, body: payload.body, author, created_at: when }
              comments.push(comment)
              const created = { comment, ticket_version: first.version }
              idempotencyReceipts.set(idemKey, created)
              return created
            }
            const early = response === 'early' && save()
            // A post cut off by a reload has no page left to answer.
            const outcome = await new Promise(settle => { held.push(settle); notifyPost() })
            if (outcome === 'ok') return route.fulfill({ status: 201, json: early || save() }).catch(() => {})
            // Saved, but the reply is lost on the way back.
            if (outcome === 'lost') { if (!early) save(); return route.abort('failed').catch(() => {}) }
            // Network drop without saving on the server.
            if (outcome === 'lost-before-save') return route.abort('failed').catch(() => {})
            return route.fulfill({ status: 422, json: { detail: 'fixture refused the save' } }).catch(() => {})
          }
          if (path === '/tickets/NM-1/comments' && response === 'commented') {
            const payload = req.postDataJSON()
            const idemKey = req.headers()['idempotency-key']
            assert.match(idemKey ?? '', /^[A-Za-z0-9_-]{1,128}$/, `${mode}: comment POST must carry valid Idempotency-Key`)
            const existing = idempotencyReceipts.get(idemKey)
            if (existing) return route.fulfill({ status: 201, json: existing })
            first = { ...first, version: first.version + 1 }
            const comment = { id: 'fixture-comment', body: payload.body, author, created_at: when }
            comments.push(comment)
            const created = { comment, ticket_version: first.version }
            idempotencyReceipts.set(idemKey, created)
            return route.fulfill({ status: 201, json: created })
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
        const commentsPage = () => {
          const limit = Number(url.searchParams.get('limit') || 50)
          const offset = Number(url.searchParams.get('offset') || 0)
          return { items: comments.slice(offset, offset + limit), total: comments.length, limit, offset }
        }
        const json = ({ '/changes': { items: [], has_more: false, next_cursor: 0, reset_required: false }, '/tickets': queue,
          '/projects': collection([project]), '/projects/NM': project, '/projects/NM/arcs': collection([arc]), '/projects/NM/docs': collection([currentDoc]),
          [`/arcs/${arc.id}`]: arc, [`/docs/${doc.id}`]: currentDoc, '/tickets/NM-1': first, '/tickets/NM-2': tickets[1], '/tickets/NM-1/comments': commentsPage(), '/api/services': { services: [] } })[path] ?? collection([])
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
      const eventually = (check, timeout = 8000) => eventuallyOn(page, check, timeout)
      const dialog = page.getByRole('dialog', { name: 'leave this draft?' })
      const sendingDialog = page.getByRole('dialog', { name: 'leave while sending?' })
      const sizes = []
      const target = async locator => {
        await locator.scrollIntoViewIfNeeded()
        const { width: w, height: h } = await locator.boundingBox()
        assert.ok(w >= (phone ? 44 : 40) && h >= (phone ? 44 : 40), `${mode}: ${await locator.textContent()} is ${w}×${h}`)
        sizes.push(h)
      }
      const overflow = async () => assert.equal(await page.evaluate(() => Math.max(document.body.scrollWidth, document.documentElement.scrollWidth)), width, `${mode}: horizontal overflow`)
      const choose = async (choice, measure = true, expectedButtons = ['keep editing', 'discard', 'leave and keep draft'], activeDialog = dialog) => {
        await activeDialog.waitFor()
        assert.deepEqual(await activeDialog.getByRole('button').allTextContents(), expectedButtons)
        if (measure) for (const control of await activeDialog.getByRole('button').all()) await target(control)
        await overflow()
        const popup = await activeDialog.elementHandle()
        await button(choice, activeDialog).click()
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
          // Wait for lazy markdown deps (and any cold Vite dep-optimization reload) to settle before asserting focus.
          await eventually(async () => {
            assert.equal(await page.locator('.markdown[aria-busy=true]').count(), 0, `${mode}: ticket markdown still busy`)
          })
          await field.waitFor()
        }
        await openFirst()
        const commentStorageKey = 'nm:task:["/tasks","comment:NM-1"]'
        const readCommentStorage = () => page.evaluate(storageKey => {
          const raw = sessionStorage.getItem(storageKey)
          return raw ? JSON.parse(raw) : null
        }, commentStorageKey)
        const settle = outcome => {
          const next = held.shift()
          assert.ok(next, `${mode}: expected a held comment post`)
          next(outcome)
        }
        const waitForPosts = async (targetCount, label, timeout = 5000) => {
          const deadline = Date.now() + timeout
          while (held.length < targetCount) {
            const remaining = deadline - Date.now()
            assert.ok(remaining > 0, `${mode}: timed out waiting for ${label} (have ${held.length}, want ${targetCount})`)
            await new Promise(resolve => {
              const timer = setTimeout(resolve, remaining)
              postWaiters.push(() => { clearTimeout(timer); resolve() })
            })
          }
        }
        const send = async body => {
          const count = held.length
          await field.fill(body)
          await field.press('ControlOrMeta+Enter')
          await waitForPosts(count + 1, `${body} post`)
        }
        const reload = async () => {
          await page.reload()
          await page.locator('.comment:not(.sending)').first().waitFor()
          await field.waitFor()
        }
        // The confirmed list, the pending list, the field and its focus, compared to one row of the table.
        const expect = async (row, { listed, sending = [], value, focused, error }) => {
          const shown = selector => page.locator(selector).evaluateAll(nodes => nodes.map(node => (node.querySelector('.markdown')?.textContent ?? '').trim()))
          await eventually(async () => {
            assert.equal(await page.locator('.markdown[aria-busy=true]').count(), 0, `${mode}: comments, ${row} (markdown still busy)`)
            const formError = (await page.locator('.tasks-comments .form-error').textContent() ?? '').trim()
            const state = {
              listed: (await shown('.comment:not(.sending)')).filter(body => listed.includes(body) || mine.includes(body)),
              sending: await shown('.comment.sending'),
              ...await field.evaluate(node => ({ value: node.value, disabled: node.disabled, focused: node === document.activeElement })),
              error: error === undefined ? formError : (formError === error ? error : formError),
            }
            assert.deepEqual(state, { listed, sending, value, disabled: false, focused, error: error ?? '' }, `${mode}: comments, ${row}`)
          })
        }
        const refused = 'fixture refused the save'
        const checkingText = 'checking whether this comment was saved…'
        const retryText = 'could not confirm whether this comment was saved. check the connection and retry.'
        const mine = ['ok one', 'fail one', 'reload fail', 'reload ok', 'late commit', 'away fail', 'mixed flight', 'A fails', 'B sends', 'A ok', 'B fails', 'same', 'held one', 'lost reply', 'lands first', 'offline retry', 'same by other']
        const clear = async () => { await field.fill(''); await field.focus() }

        // NM-89: sessionStorage persistence failure must refuse dispatch, preserve editable text, expose honest storage error, and leave no outbox ghost.
        const postsBeforeStorageFail = postedKeys.length
        await page.evaluate(() => {
          window.__origSetItem = Storage.prototype.setItem
          Storage.prototype.setItem = function () {
            throw new DOMException('QuotaExceededError', 'QuotaExceededError')
          }
        })
        try {
          await field.fill('storage blocked draft')
          await button('comment').click()
          await eventually(async () => {
            const err = (await page.locator('.tasks-comments .form-error').textContent() ?? '').trim()
            assert.match(err, /storage/i, `${mode}: storage failure must show honest form error`)
            assert.equal(await field.inputValue(), 'storage blocked draft', `${mode}: storage failure must preserve editable text`)
            assert.equal(await page.locator('.comment.sending').count(), 0, `${mode}: storage failure must leave no outbox ghost`)
          })
          assert.equal(postedKeys.length, postsBeforeStorageFail, `${mode}: storage failure must not dispatch POST`)
        } finally {
          await page.evaluate(() => {
            if (window.__origSetItem) {
              Storage.prototype.setItem = window.__origSetItem
              delete window.__origSetItem
            }
          })
        }
        await clear()

        await send('ok one')
        settle('ok')
        await expect('success', { listed: ['ok one'], value: '', focused: true })

        await send('fail one')
        settle('fail')
        await expect('failure', { listed: ['ok one'], value: 'fail one', focused: true, error: refused })
        await clear()

        // Reload mid-send where server refuses the replay: shows honest checking status until refusal, reuses exact Idempotency-Key.
        const keysBeforeReloadFail = postedKeys.length
        await send('reload fail')
        const reloadFailKey = postedKeys[keysBeforeReloadFail].key
        assert.equal(await page.evaluate(() => !window.dispatchEvent(new Event('beforeunload', { cancelable: true }))), true, `${mode}: comments, an unconfirmed comment guards reload`)
        await reload()
        await waitForPosts(2, 'reload fail replay')
        assert.equal(postedKeys.at(-1).key, reloadFailKey, `${mode}: reload replay must reuse exact Idempotency-Key`)
        await expect('checking after reload before replay settles', { listed: ['ok one'], sending: ['reload fail'], value: '', focused: false })
        await eventually(async () => {
          assert.equal((await page.locator('.comment.sending [role="status"]').first().textContent()).trim(), checkingText)
        })
        settle('fail')
        settle('fail')
        await expect('refusal after reload mid-send replay', { listed: ['ok one'], value: 'reload fail', focused: false, error: refused })
        await clear()

        // Reload mid-send where server committed early: replay deduplicates via Idempotency-Key -> listed once.
        response = 'early'
        const keysBeforeReloadOk = postedKeys.length
        await send('reload ok')
        const reloadOkKey = postedKeys[keysBeforeReloadOk].key
        await reload()
        await waitForPosts(2, 'reload ok replay')
        assert.equal(postedKeys.at(-1).key, reloadOkKey, `${mode}: early-commit reload replay must reuse exact Idempotency-Key`)
        settle('ok')
        settle('ok')
        await expect('success after reload mid-send', { listed: ['ok one', 'reload ok'], value: '', focused: false })
        response = 'held'

        // NM-89: Reload during send + late server commit must NOT show false "not saved" or duplicate.
        const keysBeforeLate = postedKeys.length
        await send('late commit')
        const lateKey = postedKeys[keysBeforeLate].key
        await reload()
        await waitForPosts(2, 'late commit replay')
        assert.equal(postedKeys.at(-1).key, lateKey, `${mode}: late-commit replay must reuse exact Idempotency-Key`)
        // Comments list already finished without 'late commit'; UI must still say checking, NEVER 'not saved'.
        await expect('late commit checking before server commits', { listed: ['ok one', 'reload ok'], sending: ['late commit'], value: '', focused: false })
        await eventually(async () => {
          assert.equal((await page.locator('.comment.sending [role="status"]').first().textContent()).trim(), checkingText)
        })
        // Original POST commits late on server, then replay returns the exact same committed comment.
        settle('ok')
        settle('ok')
        await expect('late commit settled once without false not-saved', { listed: ['ok one', 'reload ok', 'late commit'], value: '', focused: false })

        // NM-89: Leaving while only a comment is sending shows honest wording with NO discard button.
        await field.focus()
        await send('away fail')
        await back()
        await choose('leave anyway', true, ['stay here', 'leave anyway'], sendingDialog)
        await wait('/tasks')
        await page.getByRole('link', { name: /NM-2.*ticket 2/ }).click()
        await wait(panel('id=NM-2'))
        settle('fail')
        await eventually(async () => {
          const stored = await readCommentStorage()
          assert.equal(stored?.outbox.length, 0, `${mode}: away fail must clear outbox while on another ticket`)
          assert.equal(stored?.values.body, 'away fail', `${mode}: away fail must restore body while on another ticket`)
        })
        await back()
        await wait('/tasks')
        await openFirst()
        await expect('failure after opening another ticket and returning', { listed: ['ok one', 'reload ok', 'late commit'], value: 'away fail', focused: false, error: refused })
        await clear()

        // NM-89: Leaving with BOTH an in-flight comment and unsaved typed text discards ONLY editable text and preserves the outbox.
        await send('mixed flight')
        await field.fill('discardable text')
        await back()
        await choose('discard unsaved draft', false, ['keep editing', 'discard unsaved draft', 'leave and keep draft'], dialog)
        await wait('/tasks')
        settle('ok')
        await eventually(async () => {
          assert.equal(await readCommentStorage(), null, `${mode}: mixed flight confirmation must clear persisted outbox`)
        })
        await openFirst()
        await expect('mixed discard clears typed text but keeps in-flight send', { listed: ['ok one', 'reload ok', 'late commit', 'mixed flight'], value: '', focused: false })

        await send('A fails')
        await send('B sends')
        settle('fail')
        await expect('A fails while B sends', { listed: ['ok one', 'reload ok', 'late commit', 'mixed flight'], sending: ['B sends'], value: 'A fails', focused: true, error: refused })
        settle('ok')
        await expect('B lands after A failed', { listed: ['ok one', 'reload ok', 'late commit', 'mixed flight', 'B sends'], value: 'A fails', focused: true, error: refused })
        await clear()

        await send('A ok')
        await send('B fails')
        settle('ok')
        settle('fail')
        await expect('A ok + B fails', { listed: ['ok one', 'reload ok', 'late commit', 'mixed flight', 'B sends', 'A ok'], value: 'B fails', focused: true, error: refused })
        await clear()

        // The reload after the first reply lists the first one while the second still sends; every frame shows both.
        const before = await page.locator('.comment').count()
        const keysBeforeSame = postedKeys.length
        await send('same')
        await send('same')
        assert.notEqual(postedKeys[keysBeforeSame].key, postedKeys[keysBeforeSame + 1].key, `${mode}: two intentional identical sends must use distinct Idempotency-Keys`)
        await eventually(async () => {
          assert.equal(await page.locator('.comment').count(), before + 2, `${mode}: both pending sends visible before sampling`)
        })
        await page.evaluate(() => {
          window.fewest = Infinity
          const sample = () => {
            window.fewest = Math.min(window.fewest, document.querySelectorAll('.comment').length)
            window.sampling = requestAnimationFrame(sample)
          }
          sample()
        })
        settle('ok')
        await expect('first same settled while second still sending', {
          listed: ['ok one', 'reload ok', 'late commit', 'mixed flight', 'B sends', 'A ok', 'same'],
          sending: ['same'],
          value: '',
          focused: true,
        })
        settle('ok')
        await expect('same text twice', { listed: ['ok one', 'reload ok', 'late commit', 'mixed flight', 'B sends', 'A ok', 'same', 'same'], value: '', focused: true })
        assert.equal(await page.evaluate(() => { cancelAnimationFrame(window.sampling); return window.fewest }), before + 2, `${mode}: comments, same text twice never hides one`)

        await send('held one')
        await page.keyboard.type('typed during send')
        settle('ok')
        await expect('typing during send', { listed: ['ok one', 'reload ok', 'late commit', 'mixed flight', 'B sends', 'A ok', 'same', 'same', 'held one'], value: 'typed during send', focused: true })
        await field.fill('')

        // NM-89: A lost reply while the comments list loads shows honest checking status, never "cannot reach service" under a saved comment.
        holdLists = true
        const keysBeforeLost = postedKeys.length
        await send('lost reply')
        const lostReplyKey = postedKeys[keysBeforeLost].key
        await send('lands first')
        // First settle drops the reply after saving, triggering an automatic idempotent replay (queued behind 'lands first').
        settle('lost')
        await waitForPosts(2, 'lost reply auto-replay')
        assert.equal(postedKeys.at(-1).key, lostReplyKey, `${mode}: auto-replay must reuse exact Idempotency-Key`)
        // Settle 'lands first' while list read and 'lost reply' replay are still pending.
        settle('ok')
        const saved = ['ok one', 'reload ok', 'late commit', 'mixed flight', 'B sends', 'A ok', 'same', 'same', 'held one']
        await expect('lost reply checking while lands first confirmed', {
          listed: [...saved, 'lands first'],
          sending: ['lost reply'],
          value: '',
          focused: true,
        })
        await eventually(async () => {
          assert.equal((await page.locator('.comment.sending [role="status"]').first().textContent()).trim(), checkingText)
        })
        // Settle 'lost reply' replay (server deduplicates via Idempotency-Key) and release list reads.
        settle('ok')
        holdLists = false
        heldLists.splice(0).forEach(release => release())
        await expect('lost reply saved once with no stale error', { listed: [...saved, 'lost reply', 'lands first'], value: '', focused: true })

        // NM-89: Offline replay enters honest retry state with same Idempotency-Key; clicking retry deduplicates without error.
        const countBeforeOffline = comments.length
        const keysBeforeOffline = postedKeys.length
        await send('offline retry')
        const offlineKey = postedKeys[keysBeforeOffline].key
        settle('lost')
        await waitForPosts(1, 'offline auto-replay')
        assert.equal(postedKeys.at(-1).key, offlineKey)
        settle('lost-before-save')
        await expect('offline retry waiting', { listed: [...saved, 'lost reply', 'lands first', 'offline retry'], sending: ['offline retry'], value: '', focused: true })
        const pendingStatus = page.locator('.comment.sending [role="status"]').first()
        await eventually(async () => {
          assert.ok((await pendingStatus.textContent()).includes(retryText), `${mode}: expected honest retry status`)
        })
        const retryBtn = button('retry', pendingStatus)
        await retryBtn.click()
        await waitForPosts(1, 'manual retry replay')
        assert.equal(postedKeys.at(-1).key, offlineKey, `${mode}: manual retry must reuse exact Idempotency-Key`)
        settle('ok')
        await expect('offline retry confirmed once', { listed: [...saved, 'lost reply', 'lands first', 'offline retry'], value: '', focused: false })
        assert.equal(comments.length, countBeforeOffline + 1, `${mode}: manual retry must not duplicate comment`)

        // NM-89: >500 comments + identical text posted by another author still deduplicates cleanly via Idempotency-Key.
        const otherAuthor = { name: 'other', login: 'other@example.org' }
        const countBeforeBulk = comments.length
        for (let i = 0; i < 505; i++) {
          comments.push({
            id: `bulk-${i}`,
            body: i === 504 ? 'same by other' : `bulk note ${i}`,
            author: otherAuthor,
            created_at: when,
          })
        }
        const keysBeforeBulk = postedKeys.length
        await send('same by other')
        const bulkKey = postedKeys[keysBeforeBulk].key
        settle('lost')
        await waitForPosts(1, 'bulk replay')
        assert.equal(postedKeys.at(-1).key, bulkKey, `${mode}: >500 comment replay must reuse exact Idempotency-Key`)
        settle('ok')
        await expect('>500 comments same text by other settled', {
          listed: [...saved, 'lost reply', 'lands first', 'offline retry', 'same by other', 'same by other'],
          value: '',
          focused: true,
        })
        assert.equal(comments.length, countBeforeBulk + 505 + 1, `${mode}: >500 comments + same text by other must create exactly one comment`)
        comments.length = countBeforeBulk + 1 // trim bulk filler before subsequent runs
        comments.pop()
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
          await sendingDialog.waitFor()
          held.shift()('ok')
          await wait('/tasks')
          await eventually(async () => {
            assert.equal(await sendingDialog.count(), 0, `${mode}: open leave-while-sending dialog must close once the last comment send succeeds`)
            assert.equal(await page.getByRole('link', { name: /NM-1.*ticket 1/ }).evaluate(node => node === document.activeElement), true,
              `${mode}: settling an open leave-draft dialog on save success must return focus to NM-1 row`)
          })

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
      if (commentsOnly) {
        await commentRows()
        assert.deepEqual(errors, [])
        console.log(`${mode}: comment idempotency and outbox checks passed`)
        await page.close()
        continue
      }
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
