// Run after `bun run build`: node check/agent-dock.mjs <screenshot-directory>
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import { resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'
import { preview } from 'vite'

const shots = process.argv[2]
if (!shots) throw new Error('pass the screenshot output directory')
await mkdir(shots, { recursive: true })
const now = '2026-12-07T12:00:00Z'
const activity = { id: 1, source: 'neenmachine', kind: 'service_up', title: 'agent service restarted', url: null, scope: null, actor: null, occurred_at: now }
const row = { id: 'example', title: 'service overview and the follow-up checklist for the scheduled restart across the workspace and every dependent service', updated_at: new Date().toISOString(), archived_at: null, running: false, preview: '# Service restart\n**The agent is ready** — run `status` before reopening the workspace.\n'.repeat(6), pending_approvals: 0 }
const older = { ...row, id: 'older', title: 'Previous handoff', updated_at: '2024-01-01T12:00:00Z', preview: 'No action needed.' }
const archivedRow = { ...older, id: 'archived', title: 'Completed review', archived_at: now }
const fresh = { ...row, id: 'fresh', title: 'ticket follow-up', preview: '' }
const blank = { ...fresh, id: 'blank', title: 'New conversation', updated_at: older.updated_at }
const untitledPreview = { ...blank, id: 'untitled-preview', preview: '**Check** the backup first.' }
const recent = [row, older, blank, untitledPreview, ...Array.from({ length: 3 }, (_, i) => ({ ...older, id: `prior-${i}`, title: `Prior work ${i + 1}` }))]
const publication = { id: 'a'.repeat(32), title: 'Release notes', updated_at: now, size: 1, file_count: 1, version: 1,
  subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, source_ticket: null,
  cover_url: null, last_opened_at: null, done_at: null, progress: null, series: null }
const author = { name: 'fixture', login: null }
const ticket = { id: '2'.repeat(32), key: 'ZETA-1', number: 1, title: 'OpenAI-compatible model backend (OpenRouter, Gemini API, local servers and more)', status: 'todo', priority: 'none', labels: [],
  comment_count: 0, version: 1, created_at: now, updated_at: now, created_by: author, updated_by: author, body: '', links: [],
  project: { id: '1'.repeat(32), key: 'ZETA', name: 'fixture' }, arc: null }
const message = (id, role, text, extra) => ({ id, role, text, state: null, tool: null, delivery_id: null, ...extra })
const notice = message('notice', 'notice', 'The account reached its limit. Choose another account, then send again.')
const toolNames = ['activity.list', 'tickets.list', 'artifact.get', 'pages.list', 'unfamiliar_tool']
const json = '{"status": "ready"}'
const markdown = ['# Service overview', '', 'The service is **back online**.', '', '- check the restart', '',
  '| Source | Status |', '|---|---|', '| Agent | Ready |', '', '```json', json, '```'].join('\n')
const history = [message('question', 'user', 'what needs attention this morning?'),
  ...Array.from({ length: 10 }, (_, i) => message(`tool-${i}`, 'tool', '', { tool: {
    call_id: `call-${i}`, name: toolNames[i % toolNames.length], status: i === 2 ? 'error' : 'done', summary: i === 2 ? 'artifact not found' : 'read complete',
  } })), message('answer', 'assistant', markdown), notice]
let mock
const server = await preview({ root: fileURLToPath(new URL('..', import.meta.url)), preview: { host: '127.0.0.1', port: Number(process.env.AGENT_DOCK_PORT ?? 0), strictPort: true },
  plugins: [{ name: 'agent-proof', configurePreviewServer(server) {
    server.middlewares.use((req, res, next) => {
      const { pathname: path, searchParams } = new URL(req.url, 'http://local')
      if (!path.includes('/api/')) return next()
      const reply = (body, code = 200) => res.writeHead(code, { 'Content-Type': 'application/json' }).end(JSON.stringify(body))
      switch (path) {
        case '/activity/api/events': return reply({ events: [activity], next: null })
        case '/activity/api/events/1/detail': return reply({ event: activity, detail: null, error: null })
        case '/activity/api/sources': return reply({ sources: ['github', 'linear', 'neenmachine'].map(name => ({ name, status: 'ok', last_polled_at: now })), kinds: { github: [], linear: [], neenmachine: ['service_up'] } })
        case '/api/services': return reply({ services: [], checked_at: now, revision: 'fixture', error: null, storage: null })
        case '/tasks/api/projects':
        case '/tasks/api/views': return reply({ items: [], total: 0, limit: 50, offset: 0 })
        case '/tasks/api/tickets': return reply({ items: [ticket], next_cursor: null, has_more: false })
        case '/tasks/api/tickets/ZETA-1': return reply(ticket)
        case '/tasks/api/changes': return reply({ items: [], next: 0, has_more: false, reset_required: false })
        case '/artifacts/api/pages': return reply([{ ...publication, url: `http://${req.headers.host}/fixture-page` }])
        case `/artifacts/api/pages/${publication.id}`: return reply({ ...publication, url: `http://${req.headers.host}/fixture-page` })
        case '/agent/api/status': return reply({ engine: 'ready', approval_mode: 'auto', host_context: mock.capable })
        case '/agent/api/approvals': return reply({ approvals: [] })
        case '/agent/api/conversations':
          if (req.method === 'POST') { mock.creates++; return reply(fresh, 201) }
          if (searchParams.get('archived') === 'true') return reply({ conversations: [archivedRow] })
          if (searchParams.get('q')) return reply({ conversations: [{ ...row, match: { message_id: 'answer', snippet: [{ text: '# **', hit: false }, { text: 'Service', hit: true }, { text: '** `status`', hit: false }] } }] })
          return reply({ conversations: mock.freshStarts ? [fresh, ...recent] : recent })
        case '/agent/api/conversations/blank': return reply({ ...blank, title: mock.blankMessage?.text ?? blank.title,
          messages: mock.blankMessage ? [mock.blankMessage] : [], approvals: [], last_event_id: mock.cursor })
        case '/agent/api/conversations/started': return reply({ ...blank, id: 'started', title: mock.started.text,
          messages: [mock.started], approvals: [], last_event_id: mock.cursor })
        case '/agent/api/conversations/fresh': return reply({ ...fresh, running: !!mock.freshRunning, messages: mock.freshMessages, approvals: [], last_event_id: mock.cursor })
        case '/agent/api/conversations/older': return reply({ ...older, messages: [], approvals: [], last_event_id: mock.cursor })
        case '/agent/api/conversations/example': return reply({ ...row, messages: mock.messages, approvals: [], last_event_id: mock.cursor })
        case '/agent/api/conversations/example/audit': return reply({ events: [] })
        case '/agent/api/conversations/older/events':
        case '/agent/api/conversations/blank/events':
        case '/agent/api/conversations/started/events':
        case '/agent/api/conversations/fresh/events':
        case '/agent/api/conversations/example/events': {
          mock.opens++
          const feeds = mock.feeds
          res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' }).write(': ready\n\n')
          feeds.set(res, path.split('/').at(-2))
          res.once('close', () => feeds.delete(res))
          return
        }
        case '/agent/api/conversations/fresh/abort':
          if (req.method !== 'POST') return reply({}, 405)
          mock.aborts++
          mock.freshRunning = false
          for (const [feed, conversation] of mock.feeds) if (conversation === fresh.id) {
            feed.write(`id: ${++mock.cursor}\nevent: turn\ndata: {"state":"idle","error":null}\n\n`)
          }
          return reply({}, 202)
        case '/agent/api/messages': {
          let raw = ''
          req.on('data', (chunk) => { raw += chunk })
          req.on('end', () => {
            const data = JSON.parse(raw)
            mock.sends.push(data)
            const user = message(data.delivery_id, 'user', data.text, { state: 'sent', delivery_id: data.delivery_id,
              context: data.context ? { ...data.context, label: 'Service restart · canonical' } : null })
            if (data.new_conversation && data.context?.kind === 'ticket') {
              mock.freshStarts++
              mock.freshMessages.push(user)
              mock.freshRunning = true
              return reply({ conversation_id: fresh.id, message: user }, 202)
            }
            if (data.new_conversation) {
              mock.starts = (mock.starts ?? 0) + 1
              mock.started = user
              return reply({ conversation_id: 'started', message: user }, 202)
            }
            const id = data.conversation_id ?? row.id
            if (id === blank.id) {
              mock.blankMessage = user
              for (const [feed, conversation] of mock.feeds) if (conversation === id) {
                feed.write(`id: ${++mock.cursor}\nevent: title\ndata: ${JSON.stringify({ title: user.text })}\n\n`)
              }
              return reply({ conversation_id: id, message: user }, 202)
            }
            const messages = id === fresh.id ? mock.freshMessages : mock.messages
            messages.push(user)
            for (const [feed, conversation] of mock.feeds) if (conversation === id) {
              feed.write(`id: ${++mock.cursor}\nevent: message\ndata: ${JSON.stringify(user)}\n\n`)
              if (id === fresh.id) feed.write(`id: ${++mock.cursor}\nevent: turn\ndata: {"state":"running","error":null}\n\n`)
            }
            reply({ conversation_id: id, message: user }, 202)
          })
          return
        }
        default: return reply({ items: [], conversations: [], next: null })
      }
    })
  } }] })
const base = `http://127.0.0.1:${server.httpServer.address().port}`
async function checkPageNew(page, touch, stem) {
  const writes = []
  const record = request => {
    if (request.method() !== 'GET') writes.push(`${request.method()} ${new URL(request.url()).pathname}`)
  }
  page.on('request', record)
  const cycles = Number(process.env.AGENT_NEW_CYCLES ?? 1)
  try {
    const main = page.locator('main.agent')
    const composer = main.getByPlaceholder('write a message')
    const draftComposer = page.locator('main.agent-draft').getByPlaceholder('write a message')
    const newConversation = main.getByRole('button', { name: 'new conversation', exact: true })
    const back = main.getByRole('button', { name: 'back to conversations', exact: true })
    const send = main.getByRole('button', { name: 'send message', exact: true })
    for (let cycle = 1; cycle <= cycles; cycle++) {
      // Keep each cycle in one document without hitting WebKit's history write limit across cycles.
      await page.goto(`${base}/agent?archived=true`)
      const label = `${stem} /agent New cycle ${cycle}`
      const starts = mock.starts ?? 0
      const creates = mock.creates
      const sends = mock.sends.length
      writes.length = 0
      await newConversation.click()
      await draftComposer.fill('unsent prior draft')
      if (touch) await back.click()
      await main.getByText(older.title, { exact: true }).click()
      await page.waitForURL(`${base}/agent?id=older`)
      await main.getByRole('heading', { name: older.title, exact: true }).waitFor()
      if (touch) await back.click()
      await newConversation.click()
      await page.waitForURL(`${base}/agent?tab=draft`)
      await draftComposer.waitFor()
      assert.equal(await draftComposer.inputValue(), '', `${label}: New again shows a blank composer after navigation`)
      assert.equal(await send.isDisabled(), true, `${label}: empty composer cannot send`)
      await draftComposer.evaluate(el => el.form.requestSubmit())
      assert.deepEqual(writes, [], `${label}: New and empty submit make zero non-GET requests`)
      const text = `First message from New ${cycle}`
      await composer.fill(text)
      await send.click()
      await page.waitForURL(`${base}/agent?id=started`)
      await main.getByRole('heading', { name: text, exact: true }).waitFor()
      assert.equal(await main.getByRole('region', { name: 'message history' }).getByText(text, { exact: true }).count(), 1)
      assert.deepEqual(writes, ['POST /agent/api/messages'])
      assert.deepEqual(mock.sends.slice(sends).map(body => body.text), [text], `${label}: send only the shown text`)
      assert.deepEqual([mock.creates - creates, (mock.starts ?? 0) - starts], [0, 1], 'one conversation, no empty intermediate record')
    }
    console.log(`${stem} /agent New regression: ${cycles}/${cycles} cycles, 0 writes on New or empty submit, 1 POST with shown text per cycle`)
  } finally { page.off('request', record) }
}

async function checkDraftRoundTrip(page, touch, stem) {
  const tasks = `${base}/tasks?id=${ticket.key}`
  await page.goto(tasks)
  const dock = page.locator('.agent-dock, .agent-sheet')
  const field = dock.getByRole('textbox', { name: 'message', exact: true })
  const composer = page.locator('main.agent').getByRole('textbox', { name: 'message', exact: true })
  const trigger = page.locator(touch ? '.agent-preview-trigger' : '.agent-shell-trigger')
  const openPage = touch ? dock.getByRole('link', { name: 'open agent page' }) :
    page.getByRole('navigation', { name: 'main' }).getByRole('link', { name: 'agent', exact: true })
  const switcher = dock.getByRole('button', { name: /^switch conversation:/ })
  const existing = page.getByRole('menuitem', { name: row.title, exact: true })
  await trigger.click()
  await switcher.click()
  await existing.click()
  const sends = mock.sends.length
  const creates = mock.creates
  for (let cycle = 1; cycle <= 20; cycle++) {
    const text = `unsent draft to share ${cycle}`
    await field.fill(text)
    await openPage.click()
    await page.waitForURL(`${base}/agent?id=example`)
    await composer.waitFor()
    assert.equal(await composer.inputValue(), text, `${stem} cycle ${cycle}: dock draft on /agent`)
    const revised = `${text} from /agent`
    await composer.fill(revised)
    await page.goBack()
    await page.waitForURL(tasks)
    if (touch) await trigger.click()
    await dock.getByRole('button', { name: `switch conversation: ${row.title}`, exact: true }).waitFor()
    assert.equal(await field.inputValue(), revised, `${stem} cycle ${cycle}: /agent draft back in dock`)
  }
  await switcher.click()
  await page.getByRole('menuitem', { name: 'New conversation', exact: true }).click()
  assert.equal(await field.inputValue(), '', 'New does not reuse the existing thread draft')
  await switcher.click()
  await existing.click()
  assert.equal(await field.inputValue(), 'unsent draft to share 20 from /agent', 'New does not clear the existing thread draft')
  assert.deepEqual([mock.sends.length, mock.creates], [sends, creates], 'route switches and New must not write')
  console.log(`${stem}: existing-thread draft survives dock to /agent and back: 20/20 cycles, 0 writes`)
}

async function checkPendingNew(page, stem) {
  await page.goto(`${base}/tasks?id=${ticket.key}`)
  const dock = page.getByRole('complementary', { name: 'agent dock' })
  const switcher = dock.getByRole('button', { name: /^switch conversation:/ })
  const dockNew = page.getByRole('menuitem', { name: 'New conversation', exact: true })
  const main = page.locator('main.agent')
  const pageNew = main.getByRole('button', { name: 'new conversation', exact: true })
  const field = dock.getByRole('textbox', { name: 'message', exact: true })
  const attempts = []
  let release
  const gate = new Promise(resolve => { release = resolve })
  await page.route('**/agent/api/messages', async route => {
    attempts.push(route.request().postDataJSON())
    if (attempts.length > 1) return route.continue()
    await gate
    await route.abort()
  })
  try {
    await page.locator('.agent-shell-trigger').click()
    await switcher.click()
    await dockNew.click()
    await dock.getByRole('button', { name: 'remove page context' }).click()
    await field.fill('Unconfirmed first send')
    const posted = page.waitForRequest('**/agent/api/messages')
    await dock.getByRole('button', { name: 'send message', exact: true }).click()
    await posted
    await switcher.click()
    await page.getByRole('menuitem', { name: row.title, exact: true }).click()
    await switcher.click()
    assert.equal(await dockNew.isDisabled(), true, 'dock New stays disabled after switching to an existing thread')
    await page.keyboard.press('Escape')
    await dock.getByRole('link', { name: 'open agent page' }).click()
    await page.waitForURL(`${base}/agent?id=${row.id}`)
    assert.equal(await pageNew.isDisabled(), true, '/agent New stays disabled with an off-screen first send')
    const failed = page.waitForEvent('requestfailed', { predicate: req => req.url().endsWith('/agent/api/messages') })
    release()
    await failed
    await pageNew.click()
    await page.waitForURL(`${base}/agent?tab=draft`)
    await main.getByText('Delivery not confirmed', { exact: true }).waitFor()
    assert.equal(await main.getByRole('textbox', { name: 'message', exact: true }).inputValue(), '')
    assert.equal(attempts.length, 1, 'route switches and New never retry delivery')
    await main.getByRole('button', { name: 'Retry safely', exact: true }).click()
    await page.waitForURL(`${base}/agent?id=started`)
    assert.equal(attempts[0].text, 'Unconfirmed first send')
    assert.ok(attempts[0].delivery_id)
    assert.deepEqual(attempts, [attempts[0], attempts[0]], 'explicit retry keeps the body and delivery ID')
    console.log(`${stem}: both New controls disabled during first send; explicit retry reuses body and delivery ID`)
  } finally {
    release()
    await page.unrouteAll({ behavior: 'ignoreErrors' })
  }
}

async function checkStartStage(page, touch, stem) {
  const main = page.locator('main.agent')
  const card = main.locator('.agent-compose-card')
  const railNew = main.getByRole('button', { name: 'new conversation', exact: true })
  const prompts = main.getByRole('group', { name: 'suggested prompts' }).getByRole('button')
  const count = mock.sends.length
  const creates = mock.creates
  await page.goto(`${base}/agent`)
  await railNew.waitFor()
  if (touch) {
    assert.equal(await card.isVisible(), false, 'no stray composer under mobile history')
    await page.screenshot({ path: resolve(shots, `start-list-${stem}.png`) })
  }
  for (const [id, suffix] of [[null, 'unselected'], [blank.id, 'blank']]) {
    if (!id && touch) continue
    if (id) await page.goto(`${base}/agent?id=${id}`)
    const first = prompts.first()
    await first.waitFor()
    assert.equal(await prompts.count(), 4)
    for (const prompt of await prompts.all()) assert.ok(await prompt.isVisible())
    const composer = await card.boundingBox()
    const thread = await main.locator('.agent-thread-start:visible').boundingBox()
    const midpoint = (composer.y + composer.height / 2 - thread.y) / thread.height
    if (!touch) assert.ok(midpoint >= 0.35 && midpoint <= 0.58, `composer midpoint: ${midpoint}`)
    console.log(`${stem} ${suffix} composer midpoint ${(100 * midpoint).toFixed(1)}%`)
    await page.screenshot({ path: resolve(shots, `start-${suffix}-${stem}.png`) })
    const title = await first.innerText()
    await page.waitForFunction(() => !document.querySelector('.agent-prompts button')?.disabled)
    await first.evaluate((button, isUnselected) => {
      button.click()
      button.click()
      if (isUnselected) document.querySelector('.agent-rail-bar button').click()
    }, !id)
    await page.waitForURL(`${base}/agent?id=${id ?? 'started'}`)
    await main.getByRole('heading', { name: title, exact: true }).waitFor()
    await main.getByRole('region', { name: 'message history' }).getByText(title, { exact: true }).waitFor()
    const { conversation_id, new_conversation, text } = mock.sends.at(-1)
    assert.deepEqual([conversation_id, new_conversation, text], [id, id ? undefined : true, title])
  }
  assert.equal(mock.sends.length - count, touch ? 1 : 2, 'one send per burst of clicks')
  assert.equal(mock.creates, creates, 'rapid rail press does not create a second conversation')
}

async function dockChrome(dock, touch, label) {
  assert.equal(await dock.locator('.agent-dock-bar').count(), 1)
  assert.equal(await dock.locator('.agent-thread-bar').count(), 0, `${label}: no duplicate thread bar`)
  await dock.evaluate(el => Promise.allSettled(el.getAnimations().map(animation => animation.finished)))
  const geometry = await dock.locator('.agent-dock-bar').evaluate(bar => {
    const rect = bar.getBoundingClientRect()
    return { height: rect.height, offset: rect.top - bar.closest('.agent-dock, .agent-sheet').getBoundingClientRect().top,
      fits: [...bar.querySelectorAll('button, a')].every(control => {
        const box = control.getBoundingClientRect()
        return box.left >= rect.left && box.right <= rect.right && box.top >= rect.top && box.bottom <= rect.bottom
      }) }
  })
  assert.equal(geometry.height, touch ? 44 : 48, `${label}: compact single bar`)
  assert.ok(geometry.fits, `${label}: controls stay inside that row`)
  assert.ok(geometry.offset <= (touch ? 12 : 0), `${label}: only the phone grab handle precedes the bar`)
  assert.ok(await dock.evaluate(el => el.scrollWidth <= el.clientWidth), `${label}: no horizontal overflow`)
}

async function resizeDock(page, dock, trigger) {
  const handle = dock.getByRole('separator', { name: 'resize agent dock' })
  const width = async () => (await dock.boundingBox()).width
  const drag = async delta => {
    const { x, y, width } = await handle.boundingBox()
    await page.mouse.move(x + width / 2, y + 100)
    await page.mouse.down()
    await page.mouse.move(x + width / 2 + delta, y + 100, { steps: 5 })
    await page.mouse.up()
  }
  await page.goto(new URL('/tasks', page.url()).href)
  await trigger.click()
  const rem = await page.evaluate(() => parseFloat(getComputedStyle(document.documentElement).fontSize))
  await drag(150)
  assert.equal(await width(), 22 * rem)
  await drag(-350)
  assert.equal(await width(), 36 * rem)
  await handle.press('ArrowRight')
  assert.equal(await width(), 36 * rem - 16)
  await page.reload()
  await trigger.click()
  assert.equal(await width(), 36 * rem - 16, 'resized dock keeps its width on reload')
  await dockChrome(dock, false, 'resized dock')
  await handle.press('Escape')
  await dock.waitFor({ state: 'hidden' })
  await trigger.and(page.locator(':focus')).waitFor()
}

async function fullPageChrome(page, main, touch, stem) {
  const bar = main.locator('.agent-thread-bar')
  const chat = main.getByRole('region', { name: 'message history' })
  const rail = main.locator('.list-column')
  const back = main.getByRole('button', { name: 'back to conversations' })
  await bar.waitFor()
  await chat.waitFor()

  const opening = await bar.boundingBox()
  const transcript = await chat.boundingBox()
  assert.equal(await bar.count(), 1)
  assert.equal(await main.locator('.panel-bar, .page-header').count(), 0)
  assert.ok(transcript.y <= 52 && opening.height <= 52, `${stem}: ${transcript.y}px before transcript; one ${opening.height}px bar`)
  assert.equal(await page.title(), `${row.title} · agent · neenmachine`)
  assert.equal(await back.isVisible(), touch)
  assert.equal(await page.locator('.sidebar').isVisible(), !touch)
  if (touch) {
    const composer = await main.locator('.agent-form').boundingBox()
    assert.ok(composer.y + composer.height - transcript.y >= 660, 'at least 660px for reading and composing')
    assert.ok(await bar.locator('h2').evaluate(el => el.scrollWidth > el.clientWidth && getComputedStyle(el).textOverflow === 'ellipsis'))
  } else assert.equal((await rail.boundingBox()).width, 264)
  await page.screenshot({ path: resolve(shots, `${stem}-agent-page.png`), animations: 'disabled' })
  console.log(`${stem}: transcript starts ${transcript.y}px down; thread bar ${opening.height}px`)

  const more = bar.getByRole('button', { name: 'more conversation actions' })
  await more.press('ArrowDown')
  const menu = page.getByRole('menu', { name: 'more conversation actions' })
  await menu.waitFor()
  assert.deepEqual(await menu.getByRole('menuitem').allTextContents(), ['transcript', 'audit', 'rename', 'archive', 'accounts and limits'])
  await page.screenshot({ path: resolve(shots, `${stem}-agent-menu.png`), animations: 'disabled' })
  await menu.getByRole('menuitem', { name: 'accounts and limits' }).click()
  const accounts = page.getByRole('dialog', { name: 'accounts and limits' })
  await accounts.getByRole('heading', { name: 'accounts and limits' }).and(page.locator(':focus')).waitFor()
  await page.keyboard.press(await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
  assert.ok(await accounts.isVisible())
  await page.keyboard.press('Escape')
  await accounts.waitFor({ state: 'hidden' })
  await more.and(page.locator(':focus')).waitFor()
  await page.waitForURL(`${base}/agent?id=example`)

  if (!touch) {
    const handle = main.getByRole('separator', { name: 'resize conversations' })
    for (const [dx, expected] of [[-200, 220], [200, 340]]) {
      const { x, y, width } = await handle.boundingBox()
      await page.mouse.move(x + width / 2, y + 140)
      await page.mouse.down()
      await page.mouse.move(x + width / 2 + dx, y + 140, { steps: 4 })
      await page.mouse.up()
      assert.equal((await rail.boundingBox()).width, expected)
    }
    await rail.getByRole('button', { name: 'archived', exact: true }).click()
    await rail.getByRole('link', { name: /Completed review/ }).waitFor()
    assert.equal((await rail.boundingBox()).width, 340)
    assert.equal(await chat.isVisible(), true, 'changing rail filter keeps the thread')
    await rail.getByRole('button', { name: 'active', exact: true }).click()
    await page.waitForURL(`${base}/agent?id=example`)
    assert.equal((await rail.boundingBox()).width, 340)
    await handle.dblclick()
    assert.equal((await rail.boundingBox()).width, 264)
  }
}

async function conversationHistory(page, main, touch, stem) {
  const rowLink = main.getByRole('link', { name: /service overview/ })
  if (touch) await main.getByRole('button', { name: 'back to conversations' }).click()
  else await main.getByRole('button', { name: 'more conversation actions' }).press('Escape')
  await page.waitForURL(`${base}/agent`)
  await rowLink.and(page.locator(':focus')).waitFor()
  assert.equal(await page.title(), 'agent · neenmachine')
  assert.deepEqual(await main.locator('.group-label').allTextContents(), ['Today', 'Older'])
  assert.match(await rowLink.locator('time').textContent(), /just now|min ago/)
  const preview = main.locator('.row').filter({ has: page.getByRole('link', { name: /service overview/ }) }).locator('.agent-preview')
  assert.match(await preview.textContent(), /^Service restart\s+The agent is ready — run status/)
  assert.doesNotMatch(await preview.textContent(), /[#*`]/)
  assert.ok(await preview.evaluate(el => el.scrollWidth > el.clientWidth && getComputedStyle(el).textOverflow === 'ellipsis'))
  await page.screenshot({ path: resolve(shots, `${stem}-agent-list.png`), animations: 'disabled' })
  await page.keyboard.press('/')
  const search = main.locator('.search-field').getByRole('searchbox', { name: 'search conversations' })
  await search.and(page.locator(':focus')).waitFor()
  await search.fill('service')
  await page.waitForURL(`${base}/agent?q=service`)
  assert.equal(await preview.locator('mark').textContent(), 'Service')
  assert.equal(await preview.textContent(), 'Service status')
  await main.getByRole('button', { name: 'clear search' }).click()
  await page.waitForURL(`${base}/agent`)
  await rowLink.click()
  const selected = `${base}/agent?id=example`
  await page.waitForURL(selected)
  const more = main.getByRole('button', { name: 'more conversation actions' })
  await more.waitFor()
  // This is the same history entry shape and focus handoff owned by the other ListDetail pages.
  await page.goBack()
  await page.waitForURL(`${base}/agent`)
  await rowLink.and(page.locator(':focus')).waitFor()
  await page.goForward()
  await page.waitForURL(selected)
  if (touch) await main.locator('.detail-panel').and(page.locator(':focus')).waitFor()
  else await rowLink.and(page.locator(':focus')).waitFor()
  await more.press('Escape')
  await page.waitForURL(`${base}/agent`)
  await rowLink.and(page.locator(':focus')).waitFor()
}

async function conversationMenu(page, scope, shot, afterEscape) {
  const more = scope.getByRole('button', { name: 'more conversation actions', exact: true })
  const menu = page.getByRole('menu', { name: 'more conversation actions', exact: true })
  const item = name => menu.getByRole('menuitem', { name, exact: true })
  await more.press('ArrowDown')
  await menu.waitFor()
  for (const name of ['transcript', 'audit', 'rename', 'archive']) assert.equal(await item(name).isEnabled(), true)
  await item('transcript').and(page.locator(':focus')).waitFor()
  await page.keyboard.press('ArrowDown')
  await item('audit').and(page.locator(':focus')).waitFor()
  if (shot) await page.screenshot({ path: shot, animations: 'disabled' })
  await page.keyboard.press('Escape')
  await menu.waitFor({ state: 'hidden' })
  assert.equal(await scope.isVisible(), true, 'menu Escape leaves the dock or sheet open')
  assert.equal(await more.evaluate(el => el === document.activeElement), true, 'menu Escape returns focus to its button')
  if (afterEscape) await afterEscape()
  await more.click()
  await item('rename').click()
  const input = scope.getByRole('textbox', { name: 'conversation title' })
  await input.waitFor()
  assert.equal(await input.evaluate(el => el === document.activeElement), true, 'rename takes focus from the menu')
  await input.press('Escape')
  await more.click()
  await item('audit').click()
  await scope.getByText('no audit events yet.').waitFor()
  await more.click()
  await item('transcript').click()
  await scope.getByText(history[0].text, { exact: true }).waitFor()
}

function emitFresh(type, data) {
  for (const [feed, conversation] of mock.feeds) if (conversation === fresh.id) {
    feed.write(`id: ${++mock.cursor}\nevent: ${type}\ndata: ${JSON.stringify(data)}\n\n`)
  }
}

async function checkActivity(page, dock, stem) {
  const names = ['ticket.get', 'pages.list', 'activity.list']
  const steps = names.map((name, i) => ({ name, call_id: `live-${i}`, status: 'running', summary: 'Reading' }))
  const group = dock.locator('.agent-tool-group')
  const summary = group.locator('summary')
  emitFresh('tool', steps[0])
  await summary.getByText('Reading ticket…', { exact: true }).waitFor()
  assert.equal(await summary.locator('.agent-spinner').isVisible(), true)
  assert.match(await summary.innerText(), /· 1 step$/)
  assert.equal(await dock.getByText('Thinking…', { exact: true }).count(), 0)
  await page.screenshot({ path: resolve(shots, `${stem}-reading.png`) })
  for (const step of steps) {
    const committed = message(step.call_id, 'tool', '', { tool: { ...step, status: 'done', summary: 'Read complete' } })
    mock.freshMessages.push(committed)
    emitFresh('message', committed)
  }
  await summary.getByText('Checked tickets, pages, and activity', { exact: true }).waitFor()
  assert.match(await summary.innerText(), /Checked tickets, pages, and activity.*· 3 steps/s)
  assert.equal(await summary.locator('.agent-step-done').isVisible(), true)
  await summary.click()
  assert.equal(await group.locator('.tool-step:visible').count(), 3)
  assert.equal(await group.locator('.chat-bubble').count(), 0)
  const { height } = await group.boundingBox()
  assert.ok(height <= 140, `expanded three-step disclosure is ${height}px (limit: 140px)`)
  await page.screenshot({ path: resolve(shots, `${stem}-timeline.png`) })
  await summary.click()
  console.log(`${stem} three-step disclosure: ${height}px`)
}

async function checkStream(page, dock, shot) {
  const user = dock.locator('.agent-user').last()
  const top = (await user.boundingBox()).y
  const body = dock.locator('.agent-assistant > .markdown')
  const chunks = ['# Streaming reply\n\n', ...Array.from({ length: 19 }, (_, i) => i === 4 ? '**part-6** ' : `part-${i + 2} `)]
  const delta = text => emitFresh('delta', { message_key: 'streamed', text })
  // Simulate a busy worker on the first snapshot only; later parses use the real worker immediately.
  await page.evaluate(heading => {
    const post = Worker.prototype.postMessage
    Worker.prototype.postMessage = function (job, ...args) {
      if (job.text !== heading) return post.call(this, job, ...args)
      Worker.prototype.postMessage = post
      setTimeout(() => post.call(this, job, ...args), 220)
    }
  }, chunks[0])
  emitFresh('turn', { state: 'running', error: null })
  delta(chunks[0])
  const sample = await body.evaluateHandle((el) => {
    const history = el.closest('.agent-history')
    const user = history.querySelector('.agent-user')
    const widths = new Set()
    let blank = false, minTop = Infinity, raf
    const measure = () => {
      widths.add(el.parentElement?.offsetWidth)
      blank ||= !el.isConnected || !el.innerText.trim()
      if (history.scrollHeight <= history.clientHeight) minTop = Math.min(minTop, user.getBoundingClientRect().top)
      raf = requestAnimationFrame(measure)
    }
    measure()
    return { read: () => ({ widths: [...widths], blank, minTop }), stop: () => cancelAnimationFrame(raf) }
  })
  try {
    let intermediate
    // Sample during the stream without waiting for rendering between deltas.
    for (let i = 1; i < chunks.length; i++) {
      await delay(30)
      delta(chunks[i])
      if (i === 9) intermediate = body.locator('strong').filter({ hasText: 'part-6' }).isVisible()
    }
    assert.equal(await intermediate, true, 'intermediate Markdown renders while deltas continue (before the final delta and commit)')
    const log = dock.getByRole('region', { name: 'message history' })
    const bottomGap = () => log.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
    const longTail = Array.from({ length: 28 }, (_, i) => `\n\nStreaming detail ${i + 1}.`).join('')
    delta(longTail)
    await body.getByText('Streaming detail 28.', { exact: true }).waitFor()
    await log.evaluate(el => { el.scrollTop = el.scrollHeight })
    await log.evaluate(el => new Promise(resolve => {
      el.addEventListener('scroll', resolve, { once: true })
      el.scrollTop -= 160
    }))
    assert.ok(await bottomGap() > 80, 'fixture scrolls more than 80px up during an active stream')
    delta('\n\nStill streaming.')
    await body.getByText('Still streaming.', { exact: true }).waitFor()
    const gap = await bottomGap()
    const jump = dock.getByRole('button', { name: 'Jump to bottom', exact: true })
    assert.ok(gap > 80 && await jump.isVisible(),
      `scrolling up during streaming keeps the reader in place and shows Jump to bottom (gap: ${gap}px)`)
    await page.screenshot({ path: shot.replace('-streaming.png', '-jump.png') })
    await jump.click()
    await jump.waitFor({ state: 'hidden' })
    assert.ok(await bottomGap() <= 1, 'Jump to bottom goes to the bottom')
    delta('\n\nFollowing again.')
    await body.getByText('Following again.', { exact: true }).waitFor()
    // ResizeObserver follows layout growth on the next rendering update.
    await page.waitForFunction(el => el.scrollHeight - el.clientHeight - el.scrollTop <= 1, await log.elementHandle())
      .catch(async () => assert.fail(`the next streamed update follows after Jump to bottom (gap: ${await bottomGap()}px)`))
    const final = message('streamed', 'assistant', chunks.join('') + '\n\n[Open ticket](/tasks?id=ZETA-1) · [Not an app link](//example.invalid) · [Not a web link](javascript:void)')
    mock.freshMessages.push(final)
    emitFresh('message', final)
    emitFresh('turn', { state: 'idle', error: null })
    const link = body.getByRole('link', { name: 'Open ticket' })
    await link.waitFor()
    assert.equal(await link.getAttribute('href'), '/tasks?id=ZETA-1')
    assert.equal(await link.getAttribute('target'), null, 'safe app links stay in the app')
    assert.equal(await body.getByRole('link', { name: /Not an? (app|web) link/ }).count(), 0)
    await page.screenshot({ path: shot })
    const { widths, blank, minTop } = await sample.evaluate(probe => probe.read())
    assert.equal(widths.length, 1, `assistant width is invariant: ${widths.join(', ')}`)
    assert.equal(blank, false, 'assistant text remains visible through worker replies and commit')
    assert.ok(Number.isFinite(minTop) && minTop >= top - .5, `preceding user stays put with room below: ${top} → ${minTop}`)
  } finally { await sample.evaluate(probe => probe.stop()); await sample.dispose() }
}

async function checkFeedback(page, stem) {
  const failures = []
  const verify = async (name, run) => {
    try { await run() } catch (error) {
      failures.push(error)
      await page.screenshot({ path: resolve(shots, `${stem}-${name}-failure.png`) })
    } finally { await page.unrouteAll({ behavior: 'ignoreErrors' }) }
  }
  const goto = () => page.goto(`${base}/agent?id=example`)
  const button = name => page.getByRole('button', { name, exact: true })
  const text = value => page.getByText(value, { exact: true }).filter({ visible: true })
  const field = page.getByRole('textbox', { name: 'message', exact: true })
  const banner = page.locator('.agent-banner')
  const noRaw = async () => assert.doesNotMatch(await page.locator('main.agent').innerText(), /stream:|status:|engine socket unreachable|delivery unknown|Failed to fetch|Load failed/i)
  const ready = () => page.waitForFunction(() => document.querySelector('.agent-compose textarea')?.disabled === false)
  const checkBanner = async () => {
    assert.equal(await banner.count(), 1)
    assert.equal(await banner.getByRole('status').count(), 1)
    const contrast = await banner.evaluate(el => {
      const canvas = document.createElement('canvas').getContext('2d', { willReadFrequently: true })
      const luminance = color => {
        canvas.fillStyle = color
        canvas.fillRect(0, 0, 1, 1)
        const rgb = [...canvas.getImageData(0, 0, 1, 1).data].slice(0, 3).map(n => n / 255)
        return rgb.reduce((sum, n, i) => sum + [0.2126, 0.7152, 0.0722][i] * (n <= 0.04045 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4), 0)
      }
      const { color, backgroundColor } = getComputedStyle(el)
      const values = [luminance(color), luminance(backgroundColor)]
      return (Math.max(...values) + .05) / (Math.min(...values) + .05)
    })
    assert.ok(contrast >= 4.5, `banner text meets 4.5:1 contrast (${contrast.toFixed(2)}:1)`)
    assert.equal(await banner.evaluate(el => el.nextElementSibling?.classList.contains('agent-compose-card')), true)
    console.log(`${stem} ${await banner.locator('strong').innerText()} contrast ${contrast.toFixed(2)}:1`)
  }
  const emit = (type, data) => {
    for (const [feed, id] of mock.feeds) if (id === 'example') {
      feed.write(`id: ${++mock.cursor}\nevent: ${type}\ndata: ${JSON.stringify(data)}\n\n`)
    }
  }

  await verify('offline', async () => {
    let online = false
    await page.route('**/agent/api/status', route => online ? route.continue() : route.fulfill({
      json: { engine: 'unavailable', reason: 'engine socket unreachable' },
    }))
    await goto()
    await text(/^(Agent offline|agent unavailable)$/i).first().waitFor()
    assert.equal(await button(/^(Retry|retry connection)$/i).filter({ visible: true }).count(), 1, 'engine unavailable has exactly one visible Retry action')
    assert.equal(await text('Agent offline').count(), 1, 'engine unavailable has exactly one offline banner')
    assert.equal(await page.locator('.agent-row-meta').getByText('unavailable', { exact: true }).count(), 0, 'no repeated unavailable conversation row text')
    await checkBanner()
    await noRaw()
    await page.screenshot({ path: resolve(shots, `${stem}-offline.png`) })
    online = true
    await button('Retry').click()
    await ready()
    await banner.waitFor({ state: 'hidden' })
    online = false
    for (let i = 0; i < 3; i++) emit('status', { engine: 'unavailable', reason: 'engine socket unreachable' })
    await text('Agent offline').waitFor()
    assert.equal(await button('Retry').count(), 1, 'repeated status events never stack banners')
    online = true
    emit('status', { engine: 'ready' })
    await ready()
    await banner.waitFor({ state: 'hidden' })
  })

  await verify('paused', async () => {
    let drop = true
    await page.route('**/example/events', route => drop ? route.abort() : route.continue())
    await goto()
    await page.getByText(/^(Live updates paused|stream: .+)$/).first().waitFor()
    assert.equal(await text('Live updates paused').count(), 1, 'aborted events render one Live updates paused banner')
    assert.equal(await banner.filter({ has: text('Live updates paused') }).count(), 1)
    assert.ok(await banner.evaluate(el => el.classList.contains('warn')), 'the stream banner is amber')
    await checkBanner()
    await noRaw()
    await page.screenshot({ path: resolve(shots, `${stem}-paused.png`) })
    const failed = page.waitForEvent('requestfailed', { predicate: req => req.url().endsWith('/example/events') })
    await button('Reconnect now').click()
    await failed
    assert.equal(await banner.count(), 1, 'another failed reconnect keeps one banner')
    drop = false
    await button('Reconnect now').click()
    await ready()
    await banner.waitFor({ state: 'hidden' })
    assert.equal([...mock.feeds.values()].filter(id => id === 'example').length, 1, 'reconnect leaves one live subscription')
  })

  await verify('delivery', async () => {
    const attempts = []
    await page.route('**/agent/api/messages', route => {
      attempts.push(route.request().postDataJSON())
      return attempts.length === 1 ? route.abort() : route.continue()
    })
    await goto()
    await field.fill('A draft that must not be sent twice')
    await button('send message').click()
    await text(/^(Delivery not confirmed|delivery unknown)$/).first().waitFor()
    assert.equal(await text('Delivery not confirmed').count(), 1, 'aborted POST renders one safe-delivery banner')
    assert.ok(await banner.evaluate(el => el.classList.contains('danger') && getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)'), 'the delivery banner has a tinted danger surface')
    assert.match(await banner.innerText(), /without sending it twice/)
    await checkBanner()
    await noRaw()
    await page.screenshot({ path: resolve(shots, `${stem}-delivery.png`) })
    assert.equal(await field.inputValue(), 'A draft that must not be sent twice')
    assert.equal(await button('send message').isDisabled(), true)
    await button('Keep editing').click()
    const revised = 'A separate draft for the next turn'
    await field.fill(revised)
    assert.equal(await button('send message').isDisabled(), true, 'editing does not authorize a fresh delivery while the original is unknown')
    await button('Retry safely').click()
    await banner.waitFor({ state: 'hidden' })
    assert.equal(await field.inputValue(), revised, 'resolving the original delivery preserves new edits')
    assert.equal(attempts.length, 2)
    assert.deepEqual(attempts[1], attempts[0], 'safe retry reuses the exact original delivery')
    assert.equal(mock.messages.filter(row => row.delivery_id === attempts[0].delivery_id).length, 1)
  })
  await verify('refused', async () => {
    await page.route('**/agent/api/messages', route => route.fulfill({ status: 409, json: { error: 'refused', detail: 'raw transport detail' } }))
    await goto()
    await field.fill('Keep this refused draft')
    await button('send message').click()
    await text('Message not sent').waitFor()
    assert.doesNotMatch(await banner.innerText(), /raw transport detail/)
    await button('Keep editing').click()
    await banner.waitFor({ state: 'hidden' })
    assert.equal(await field.inputValue(), 'Keep this refused draft')
    assert.equal(await button('send message').isEnabled(), true, 'a definite refusal can be dismissed without a resend')
  })

  await verify('confirmation-race', async () => {
    let body
    await page.route('**/agent/api/messages', async route => {
      body = route.request().postDataJSON()
      const confirmed = message('confirmed-before-http', 'user', body.text, { state: 'sent', delivery_id: body.delivery_id })
      mock.messages.push(confirmed)
      emit('message', confirmed)
      await page.getByRole('region', { name: 'message history' }).getByText(body.text, { exact: true }).waitFor()
      await route.abort()
    })
    await goto()
    await field.fill('Confirmed by events before the response')
    const failed = page.waitForEvent('requestfailed', { predicate: req => req.url().endsWith('/agent/api/messages') })
    await button('send message').click()
    await failed
    await page.waitForFunction(() => document.querySelector('.agent-compose textarea')?.value === '')
    assert.equal(await banner.count(), 0, 'SSE confirmation wins over a failed HTTP response')
    assert.equal(mock.messages.filter(row => row.delivery_id === body.delivery_id).length, 1)
  })
  await verify('dock-detach', async () => {
    mock.freshStarts = 0

    await page.goto(`${base}/activity?id=1`)
    const touch = page.viewportSize().width === 390
    await page.locator(touch ? '.agent-preview-trigger' : '.agent-shell-trigger').click()
    const dock = page.locator('.agent-dock, .agent-sheet')
    await ready()
    const persisted = message('persisted-unknown', 'user', 'Delivery recorded before disconnect', {
      state: 'delivery_unknown', delivery_id: 'persisted-delivery-id',
    })
    emit('message', persisted)
    await text('Delivery not confirmed').waitFor()
    await checkBanner()
    assert.equal(await dock.getByRole('button', { name: 'Retry safely', exact: true }).count(), 1)
    let failedOpens = 0
    await page.route('**/example/events', route => { failedOpens++; return route.abort() })
    for (const [feed, id] of mock.feeds) if (id === 'example') feed.end()
    await text('Live updates paused').waitFor()
    await page.screenshot({ path: resolve(shots, `${stem}-dock-paused.png`) })
    await dock.getByRole('button', { name: /^switch conversation:/ }).click()
    await page.getByRole('menuitem', { name: older.title }).click()
    await ready()
    await banner.waitFor({ state: 'hidden' })
    const afterSelection = failedOpens
    // The old selection's retry was due 2s after the stream closed.
    await delay(2200)
    assert.equal(failedOpens, afterSelection, 'leaving a paused thread cancels its pending reconnect')
  })
  for (const failure of failures) console.error(`${stem}:`, failure)
  if (failures.length) throw failures[0]
}

try {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const width of [1101, 1440, 390]) for (const scheme of ['light', 'dark']) {
        if (process.env.AGENT_DOCK_FOCUSED === '1' && !((width === 1101 && scheme === 'dark') || (width === 390 && scheme === 'light'))) continue
        const touch = width === 390
        mock = { capable: true, feeds: new Map(), messages: [...history], sends: [], aborts: 0, creates: 0, freshMessages: [], freshStarts: 0, cursor: 10, opens: 0 }
        const context = await browser.newContext({ viewport: { width, height: touch ? 844 : 900 }, hasTouch: touch,
          colorScheme: scheme, reducedMotion: touch ? 'reduce' : 'no-preference', serviceWorkers: 'block' })
        try {
          await context.addInitScript(() => {
            // Probe the clipboard boundary without reading or changing the host clipboard.
            Object.defineProperty(navigator.clipboard, 'writeText', { value: async text => { window.copiedText = text } })
          })
          const page = await context.newPage()
          page.setDefaultTimeout(6000)
          await page.goto(`${base}/activity?id=1`)
          const trigger = page.locator(touch ? '.agent-preview-trigger' : '.agent-shell-trigger')
          await trigger.waitFor()
          page.on('pageerror', error => console.error(error))
          const dock = touch ? page.getByRole('dialog', { name: 'agent', exact: true }) : page.getByRole('complementary', { name: 'agent dock' })
          const switcher = dock.getByRole('button', { name: /^switch conversation:/ })
          if (touch) await trigger.tap()
          else {
            assert.match(await trigger.innerText(), /^Agent\s*\]$/)
            const toggle = page.getByRole('button', { name: 'collapse sidebar', exact: true })
            await toggle.click()
            assert.equal(await trigger.innerText(), '')
            await trigger.hover()
            await page.getByRole('tooltip').filter({ hasText: 'agent dock' }).waitFor()
            await page.getByRole('button', { name: 'expand sidebar', exact: true }).click()
            const dockButton = switcher
            const opener = page.getByRole('combobox', { name: 'source all sources', exact: true })
            await trigger.click()
            assert.equal(await dockButton.evaluate(el => el === document.activeElement), true, 'click-open focuses the desktop dock')
            await page.keyboard.press('Escape')
            assert.equal(await dock.count(), 0, 'Escape closes the desktop dock after click-open')
            assert.equal(await trigger.evaluate(el => el === document.activeElement), true, 'Escape returns focus to the dock button')

            await opener.focus()
            await page.keyboard.press(']')
            assert.equal(await dockButton.evaluate(el => el === document.activeElement), true, 'shortcut-open focuses the desktop dock')
            await dockButton.dispatchEvent('keydown', { key: 'Escape', isComposing: true, bubbles: true })
            assert.equal(await dock.isVisible(), true, 'Escape during IME composition leaves the desktop dock open')
            await page.keyboard.press('Escape')
            assert.equal(await dock.count(), 0, 'Escape closes the desktop dock after shortcut-open')
            assert.equal(await opener.evaluate(el => el === document.activeElement), true, 'Escape returns focus to the shortcut opener')

            await page.keyboard.press(']')
          }
          const label = `${width}px ${touch ? 'sheet' : 'dock'}`
          const stem = `${engine.name()}-${width}-${scheme}`
          assert.equal(await dock.getByText('auto-approve', { exact: true }).count(), 0)
          await dock.getByRole('button', { name: `switch conversation: ${row.title}`, exact: true }).waitFor()
          assert.equal(await dock.evaluate(el => el.offsetWidth), touch ? 390 : await page.evaluate(() => 26 * parseFloat(getComputedStyle(document.documentElement).fontSize)))
          await dockChrome(dock, touch, label)
          await conversationMenu(page, dock, resolve(shots, `${stem}-menu.png`), touch ? undefined : async () => {
            await page.keyboard.press('Escape')
            assert.equal(await dock.count(), 0, 'second Escape closes the desktop dock')
            await page.keyboard.press(']')
          })
          const answer = dock.getByText('The service is', { exact: false })
          await answer.first().waitFor()
          await dock.locator('h3').filter({ hasText: 'Service overview' }).waitFor({ timeout: 1500 }).catch(async () => {
            assert.fail(`assistant markdown must render a semantic h3; received ${JSON.stringify(await answer.first().innerText())}`)
          })
          const assistant = dock.locator('.agent-assistant').first()
          for (const selector of ['strong', 'ul', 'table', 'pre > code.hljs']) await assistant.locator(selector).waitFor()
          assert.doesNotMatch(await assistant.innerText(), /# Service overview|\*\*|\|---\||```/)
          const callout = dock.locator('.agent-notice')
          assert.match(await callout.innerText(), /Notice.*account reached its limit/s)
          assert.notEqual(await callout.evaluate(el => getComputedStyle(el).backgroundColor),
            await assistant.evaluate(el => getComputedStyle(el).backgroundColor), `${scheme}: notice has a distinct surface`)
          if (width !== 1101) {
            for (const [name, raw] of [['Copy code', json], ['Copy message', markdown]]) {
              const button = assistant.getByRole('button', { name, exact: true })
              await button.press('Enter')
              await button.locator('..').getByRole('status').getByText('Copied', { exact: true }).waitFor()
              assert.equal(await page.evaluate(() => window.copiedText), raw, `${name} writes raw text`)
            }
            await callout.scrollIntoViewIfNeeded()
            await page.screenshot({ path: resolve(shots, `${stem}-transcript.png`) })
          }
          const composer = dock.getByRole('textbox', { name: 'message', exact: true })
          const chip = dock.locator('.agent-context-chip')
          await chip.filter({ hasText: activity.title }).waitFor().catch(async error => { console.error(await page.locator('body').innerText()); throw error })
          assert.equal(await dock.locator('.agent-compose-hint').isVisible(), !touch)
          const group = dock.locator('.agent-tool-group summary')
          assert.equal(await group.count(), 1)
          assert.match(await group.textContent(), /1 failed.*10 steps/s)
          assert.doesNotMatch(await group.textContent(), /unfamiliar_tool|activity\.list/)
          await group.click()
          await dock.locator('.tool-step').filter({ hasText: 'Inspecting artifact' }).getByText('failed', { exact: true }).waitFor()
          await dock.locator('.tool-step').getByText('Completed step', { exact: true }).first().waitFor()
          await group.click()
          await composer.fill('tell me more about the restart')
          await composer.dispatchEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true })
          assert.equal(mock.sends.length, 0)
          await composer.press('Shift+Enter')
          assert.ok((await composer.inputValue()).endsWith('\n'))
          if (touch) {
            await composer.press('Enter')
            assert.ok((await composer.inputValue()).endsWith('\n\n'), 'touch Enter inserts another newline')
            assert.equal(mock.sends.length, 0)
            await dock.getByRole('button', { name: 'send message', exact: true }).tap()
          } else await composer.press('Enter')
          await dock.getByText('Service restart · canonical', { exact: true }).waitFor()
          assert.deepEqual(mock.sends[0].context, { kind: 'activity', id: '1' })
          await composer.fill('draft to keep')
          const filename = `${engine.name()}-${width}-${scheme}.png`
          await page.screenshot({ path: resolve(shots, filename) })
          await dock.getByRole('button', { name: 'remove page context' }).click()
          assert.equal(await chip.count(), 0)
          await dock.getByRole('button', { name: 'send message', exact: true }).click()
          await dock.getByRole('region', { name: 'message history' }).getByText('draft to keep', { exact: true }).waitFor()
          assert.equal('context' in mock.sends[1], false)
          if (!touch) {
            await page.getByRole('link', { name: 'home', exact: true }).click()
            await page.waitForURL(`${base}/`)
            assert.equal(await chip.count(), 0)
            await dock.getByText('Service restart · canonical', { exact: true }).waitFor()
          }
          await composer.fill('unsent draft to share')
          const historyLength = await page.evaluate(() => history.length)
          if (touch) await dock.getByRole('link', { name: 'open agent page' }).click()
          else {
            const nav = page.getByRole('navigation', { name: 'main' }).getByRole('link', { name: 'agent', exact: true })
            assert.equal(await nav.getAttribute('href'), '/agent')
            await nav.click()
          }
          await page.locator('main.agent').getByText('Service restart · canonical', { exact: true }).waitFor()
            .catch(error => assert.fail(`${touch ? 'dock link' : 'plain /agent from sidebar'} keeps the dock conversation visible: ${error.message}`))
          await page.waitForURL(`${base}/agent?id=example`)
          const main = page.locator('main.agent')
          await fullPageChrome(page, main, touch, stem)
          assert.equal(await page.getByRole('textbox', { name: 'message', exact: true }).inputValue(), 'unsent draft to share')
          assert.equal(await page.evaluate(() => history.length), historyLength + 1, 'restoring the id replaces the nav entry')
          assert.equal(mock.opens, 1, 'route and surface switches reuse the original event stream')
          assert.equal(mock.feeds.size, 1, 'the original event stream is still open')
          const priorKey = await page.evaluate(() => window.history.state.key)
          const reentryLength = await page.evaluate(() => history.length)
          if (touch) {
            await page.keyboard.press(await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
            await page.getByRole('combobox', { name: 'page or search text' }).fill('agent')
            await page.getByRole('option', { name: /^agent\b/ }).click()
          } else await page.getByRole('navigation', { name: 'main' }).getByRole('link', { name: 'agent', exact: true }).click()
          await page.waitForFunction(key => window.history.state.key !== key, priorKey)
          await page.waitForURL(`${base}/agent?id=example`).catch(() => assert.fail('plain /agent re-entry keeps the selected thread'))
          await page.locator('main.agent').getByText('Service restart · canonical', { exact: true }).waitFor()
          assert.equal(await page.evaluate(() => history.length), reentryLength + 1, 're-entry replaces the plain URL')
          assert.equal(mock.opens, 1, 're-entry does not reopen the event stream')
          assert.equal(mock.feeds.size, 1)
          await conversationHistory(page, main, touch, stem)
          await page.goto(`${base}/tasks?id=${ticket.key}`)
          if (touch) await trigger.tap()
          else await trigger.click()
          await chip.filter({ hasText: `${ticket.key} ${ticket.title}` }).waitFor()
          await dock.getByRole('button', { name: 'Check this ticket for blockers', exact: true }).waitFor()
          const form = dock.locator('.agent-form')
          await dock.evaluate(el => Promise.allSettled(el.getAnimations().map(animation => animation.finished)))
          const bounds = await dock.boundingBox()
          const { height } = page.viewportSize()
          for (const [label, control] of [
            ['context chip', chip],
            ['remove context', chip.getByRole('button', { name: 'remove page context' })],
            ['send', form.locator('button[type=submit]')],
          ]) {
            const box = await control.boundingBox()
            assert.ok(box && box.x >= bounds.x && box.x + box.width <= Math.min(width, bounds.x + bounds.width) &&
              box.y >= Math.max(0, bounds.y) && box.y + box.height <= Math.min(height, bounds.y + bounds.height),
            `/tasks ${width}×${height}: ${label} stays inside dock and viewport (right ${box && box.x + box.width}, dock right ${bounds.x + bounds.width})`)
          }
          const recentMenu = page.getByRole('menu', { name: 'recent conversations' })
          const choose = name => recentMenu.getByRole('menuitem', { name, exact: true })
          const openSwitcher = () => touch ? switcher.tap() : switcher.press('ArrowDown')
          await openSwitcher()
          await choose(row.title).waitFor()
          const items = recentMenu.getByRole('menuitem')
          const newAction = items.last()
          const actionText = (await newAction.innerText()).trim()
          const labels = (await items.allTextContents()).map(text => text.trim())
          assert.deepEqual([await choose('New conversation').count(), labels.filter(label => label === actionText).length],
            [1, 1], 'the create action has a unique accessible name and visible label')
          const border = await newAction.evaluate(el => {
            const style = getComputedStyle(el)
            return ['top', 'right', 'bottom', 'left'].filter(side =>
              parseFloat(style.getPropertyValue(`border-${side}-width`)) > 0 &&
              !['transparent', 'rgba(0, 0, 0, 0)'].includes(style.getPropertyValue(`border-${side}-color`)))
          })
          assert.deepEqual(border, [], 'the unfocused create action has no visible border')
          const blankTime = await page.evaluate(at => new Intl.DateTimeFormat(undefined, {
            weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
          }).format(new Date(at)), blank.updated_at)
          const untitled = [`Untitled · ${blankTime}`, 'Untitled · Check the backup first.']
          assert.deepEqual(labels, [row.title, older.title, ...untitled, ...recent.slice(4, 6).map(row => row.title), 'New'])
          assert.equal(await newAction.locator('svg[aria-hidden=true]').count(), 1)
          await choose(untitled[0]).waitFor()
          await choose(untitled[1]).waitFor()
          if (touch) for (const target of [newAction, ...untitled.map(choose)]) {
            const { width, height } = await target.boundingBox()
            assert.ok(width >= 44 && height >= 44, 'switcher controls keep 44px touch targets')
          }
          await page.screenshot({ path: resolve(shots, `${stem}-switcher.png`), animations: 'disabled' })
          await page.keyboard.down('Escape')
          await recentMenu.waitFor({ state: 'hidden' })
          await switcher.and(page.locator(':focus')).waitFor()
          await page.keyboard.down('Escape')
          await page.keyboard.up('Escape')
          assert.equal(await dock.isVisible(), true, 'held Escape closes only the conversation menu')
          await openSwitcher()
          if (touch) await choose(older.title).tap()
          else {
            await choose(row.title).and(page.locator(':focus')).waitFor()
            await page.keyboard.press('ArrowDown')
            await choose(older.title).and(page.locator(':focus')).press('Enter')
          }
          await dock.getByRole('region', { name: older.title, exact: true }).waitFor()
          assert.equal(page.url(), `${base}/tasks?id=${ticket.key}`)
          assert.equal(mock.creates, 0, 'selecting recents does not create a conversation')
          await chip.filter({ hasText: `${ticket.key} ${ticket.title}` }).waitFor()
          await openSwitcher()
          if (touch) await choose('New conversation').tap()
          else await choose('New conversation').press('Enter')
          await recentMenu.waitFor({ state: 'hidden' })
          await page.waitForFunction(() => document.activeElement?.matches('.agent-form textarea')).catch(async error => {
            throw new Error(`New conversation should focus composer; active: ${await page.locator(':focus').evaluateAll(nodes => nodes.map(node => node.outerHTML.slice(0, 200)))}`, { cause: error })
          })
          assert.deepEqual([mock.creates, mock.sends.length], [0, 2], 'dock New makes no conversation or message write')
          await dock.getByRole('region', { name: 'message composer', exact: true }).waitFor()
          assert.equal(await dock.getByRole('link', { name: 'open agent page' }).getAttribute('href'), '/agent')
          assert.equal(page.url(), `${base}/tasks?id=${ticket.key}`)
          await chip.filter({ hasText: `${ticket.key} ${ticket.title}` }).waitFor()
          const send = dock.getByRole('button', { name: 'send message', exact: true })
          assert.equal(await send.isDisabled(), true, 'idle empty composer disables Send')
          const initialHeight = await composer.evaluate(el => el.clientHeight)
          const sixLines = Array.from({ length: 6 }, (_, i) => `Draft point ${i + 1}`).join('\n')
          await composer.fill(sixLines)
          const grownHeight = await composer.evaluate(el => el.clientHeight)
          assert.ok(grownHeight > initialHeight && grownHeight <= 200, 'six lines grow the textarea within the 200px cap')
          await page.screenshot({ path: resolve(shots, `composer-${filename}`), animations: 'disabled' })
          await composer.fill(`${sixLines}\n${sixLines}`)
          const { height: clamped, scrollHeight, overflowX } = await composer.evaluate(el => ({
            height: el.getBoundingClientRect().height, scrollHeight: el.scrollHeight,
            overflowX: el.scrollWidth > el.clientWidth || el.form.scrollWidth > el.form.clientWidth,
          }))
          assert.ok(clamped > grownHeight && clamped <= 200 && scrollHeight > clamped, 'long drafts clamp and scroll internally')
          assert.equal(overflowX, false, 'the textarea and form do not overflow horizontally')
          await composer.fill('follow up on the ticket')
          const historyRegion = dock.getByRole('region', { name: 'message history' })
          const user = historyRegion.getByText('follow up on the ticket', { exact: true })
          // Hold delivery before the server can emit any turn, message, tool or delta.
          const gate = Promise.withResolvers()
          await page.route('**/agent/api/messages', route => gate.promise.then(() => route.continue(), () => route.abort()))
          const deadline = setTimeout(() => gate.reject(new Error('Thinking check: message delivery gate was not released within 10s')), 10_000)
          const ack = page.waitForResponse(response => response.url().endsWith('/agent/api/messages') && response.status() === 202)
          // Either promise can reject before the assertions finish and cleanup awaits it.
          void gate.promise.catch(() => {})
          void ack.catch(() => {})
          try {
            if (touch) await send.tap()
            else await composer.press('Enter')
            const thinking = historyRegion.getByRole('status').filter({ hasText: 'Thinking…' })
            await thinking.waitFor()
            const sent = await user.boundingBox()
            const work = await thinking.boundingBox()
            const gap = work.y - (sent.y + sent.height)
            assert.ok(gap >= 0 && gap <= 200, `Thinking… is ${gap}px below the user turn`)
            assert.equal(mock.sends.length, 2, 'Thinking… is visible before delivery reaches the server')
            if (touch) assert.equal(await thinking.locator('.agent-spinner').evaluate(el => getComputedStyle(el).animationName), 'none')
            await page.screenshot({ path: resolve(shots, `${stem}-thinking.png`) })
          } finally {
            clearTimeout(deadline)
            gate.resolve()
            // Keep the route registered until cleanup so Playwright can wait for its handler.
            await page.unrouteAll({ behavior: 'wait' })
            await gate.promise
          }
          await ack
          await user.waitFor()
          const { conversation_id, new_conversation, delivery_id, context: sentContext } = mock.sends[2]
          assert.deepEqual([conversation_id, new_conversation, sentContext], [null, true, { kind: 'ticket', id: ticket.key }])
          assert.match(delivery_id, /^[0-9a-f-]{36}$/)
          assert.deepEqual([mock.creates, mock.sends.length, mock.freshStarts, mock.freshMessages.length], [0, 3, 1, 1],
            'first send creates exactly one conversation with one delivery and no separate POST')
          assert.equal(mock.freshMessages[0].delivery_id, delivery_id)
          assert.equal(page.url(), `${base}/tasks?id=${ticket.key}`)
          const stop = dock.getByRole('button', { name: 'stop generating', exact: true })
          await stop.waitFor()
          if (width !== 1101) await checkActivity(page, dock, stem)
          if (touch) await stop.tap()
          else await stop.click()
          await send.waitFor()
          assert.equal(mock.aborts, 1, 'Stop sends one abort request and restores Send')
          if (width === 1440) await checkStream(page, dock, resolve(shots, `${stem}-streaming.png`))
          const opens = mock.opens
          await dock.getByRole('link', { name: 'open agent page' }).click()
          await page.waitForURL(`${base}/agent?id=${fresh.id}`)
          await page.locator('main.agent').getByText('follow up on the ticket', { exact: true }).waitFor()
          assert.equal(mock.opens, opens, 'the new conversation stream is shared with /agent')
          mock.capable = false
          await page.goto(`${base}/activity?id=1`)
          if (touch) await trigger.tap()
          else await trigger.click()
          await composer.waitFor()
          assert.equal(await chip.count(), 0)
          await composer.fill('send without capability')
          await dock.getByRole('button', { name: 'send message', exact: true }).click()
          await dock.getByRole('region', { name: 'message history' }).getByText('send without capability', { exact: true }).waitFor()
          assert.equal('context' in mock.sends[3], false)
          if (!touch) {
            const outside = page.getByRole('combobox', { name: 'source all sources', exact: true })
            await outside.focus()
            assert.equal(await outside.evaluate(el => el === document.activeElement), true, 'the desktop dock allows focus outside it')
            await page.keyboard.press('Escape')
            assert.equal(await dock.isVisible(), true, 'Escape outside the desktop dock leaves it open')

            await switcher.focus()
            await page.keyboard.press(await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform) ? 'Meta+k' : 'Control+k'))
            const palette = page.getByRole('combobox', { name: 'page or search text' })
            await palette.waitFor()
            await page.keyboard.press('Escape')
            await palette.waitFor({ state: 'hidden' })
            assert.equal(await dock.isVisible(), true, 'Escape closes only the command palette')
          }
          mock.capable = true
          await page.goto(`${base}/pages/${publication.id}`)
          await page.getByRole('heading', { name: publication.title, exact: true }).waitFor()
          if (touch) await page.keyboard.press(']')
          else await trigger.click()
          await dock.getByRole('button', { name: 'Summarize key takeaways', exact: true }).waitFor()
          assert.equal(await dock.getByRole('button', { name: 'Check this ticket for blockers', exact: true }).count(), 0)
          await page.screenshot({ path: resolve(shots, `page-prompts-${stem}.png`), animations: 'disabled' })
          if (!touch) await resizeDock(page, dock, trigger)
          await checkPageNew(page, touch, stem)
          await checkStartStage(page, touch, stem)
          if ((width === 1440 && scheme === 'light') || (touch && scheme === 'dark')) await checkDraftRoundTrip(page, touch, stem)
          if (width === 1440 && scheme === 'light') await checkPendingNew(page, stem)
          await checkFeedback(page, stem)
          console.log(`pass ${engine.name()} ${width} ${scheme}`)
        } finally { await context.close() }
      }
    } finally { await browser.close() }
  }
} finally {
  for (const feed of mock?.feeds.keys() ?? []) feed.end()
  await new Promise((done) => server.httpServer.close(done))
}
