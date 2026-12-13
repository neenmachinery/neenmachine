// Run against loopback Vite preview. Only the nominated write for each case is fulfilled locally.
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'
import { agent, artifactResponses, board, boardApi, boardPath, boards, editor, folders, home, presence, stubBoardWatch, tasks } from './route-width-fixtures.mjs'

const base = process.argv[2]
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/)
const renamed = 'Retain snapshot readers across the regional archive migration 日本語'
const paste = 'Retain snapshot readers\r\n across the regional archive\r migration\n 日本語'
const button = (page, name) => page.getByRole('button', { name, exact: true })
const caseFor = [
  { path: '/artifacts', field: '#new-folder-name', opener: page => button(page, 'new folder'),
    method: 'POST', api: '/artifacts/api/folders', key: 'name', response: { ...folders[0], id: 'created', name: renamed } },
  { path: '/agent?id=archive', field: '[aria-label="conversation title"]', opener: page => button(page, 'more conversation actions'),
    select: page => page.getByRole('menuitem', { name: 'rename', exact: true }).press('Enter'), method: 'PATCH', api: '/agent/api/conversations/archive', key: 'title',
    response: { ...agent['/agent/api/conversations/archive'], title: renamed } },
  { path: '/tasks?view=tickets&project=ARC&id=ARC-247', field: '#ticket-title', opener: page => button(page, 'edit'), method: 'PATCH',
    api: '/tasks/api/tickets/ARC-247', key: 'title', response: { ...tasks['/tasks/api/tickets/ARC-247'], title: renamed, version: 2 } },
  { path: '/board', field: '#board-title', method: 'POST', api: '/board/api/boards', key: 'title', response: { ...board, title: renamed } },
  { path: boardPath, field: '[aria-label="board title"]', opener: page => button(page, 'rename board'),
    method: 'PATCH', api: boardApi, key: 'title', response: { ...board, title: renamed }, inline: true },
]

for (const engine of [chromium, webkit]) {
  const browser = await engine.launch()
  try {
    for (const spec of caseFor) {
      const context = await browser.newContext({ viewport: spec.inline ? { width: 390, height: 844 } : { width: 1440, height: 900 }, serviceWorkers: 'block' })
      try {
        const page = await context.newPage()
        page.setDefaultTimeout(5000)
        const writes = []
        await page.addInitScript(() => {
          window.submitCount = 0
          document.addEventListener('submit', () => { window.submitCount++ }, true)
        })
        const submitCount = () => page.evaluate(() => window.submitCount)
        const responses = { ...home, ...agent, ...artifactResponses, ...tasks, ...boards, ...editor }
        await context.route('**/*', async route => {
          const req = route.request(), url = new URL(req.url())
          if (url.origin !== base) return route.abort()
          if (url.pathname === `${boardApi}/presence` && req.method() === 'POST') {
            return route.fulfill({ json: { presence_id: presence.presence_id, cursor: 0, presence } })
          }
          if (url.pathname === `${boardApi}/presence/${presence.presence_id}`) {
            if (req.method() === 'PATCH') return route.fulfill({ json: presence })
            if (req.method() === 'DELETE') return route.fulfill({ status: 204 })
          }
          if (req.method() !== 'GET') {
            writes.push([req.method(), url.pathname, req.postDataJSON()?.[spec.key]])
            if (req.method() === spec.method && url.pathname === spec.api) {
              responses[spec.api] = spec.method === 'PATCH' ? spec.response : responses[spec.api]
              return route.fulfill({ status: spec.method === 'POST' ? 201 : 200, json: spec.response })
            }
            return route.abort()
          }
          const reply = responses[url.pathname]
          if (typeof reply === 'function') return route.fulfill(reply(url))
          if (reply) return route.fulfill('contentType' in reply ? reply : { json: reply })
          if (url.pathname.includes('/api/')) return route.fulfill({ status: 404, json: { detail: 'no fixture response' } })
          return route.continue()
        })
        if (spec.inline) await stubBoardWatch(page)
        await page.goto(base + spec.path)
        const field = page.locator(`textarea${spec.field}`)
        const opener = spec.opener?.(page)
        const open = async () => {
          await opener?.and(page.locator(':visible')).press('Enter')
          await spec.select?.(page)
          if (opener) await field.and(page.locator(':focus')).waitFor()
          else await field.focus()
        }
        await open()
        if (spec.inline) {
          assert.equal(await field.inputValue(), board.title)
          await page.evaluate(() => document.fonts.ready.then(() => undefined))
          const { minimum, height, clientHeight, scrollHeight, clientWidth, scrollWidth } = await field.evaluate(node => ({
            minimum: parseFloat(getComputedStyle(node).minHeight), height: node.getBoundingClientRect().height,
            clientHeight: node.clientHeight, scrollHeight: node.scrollHeight, clientWidth: node.clientWidth, scrollWidth: node.scrollWidth,
          }))
          assert.ok(height > minimum && height > 44, `390px board title grows above target height: ${height}px (min ${minimum}px)`)
          assert.ok(scrollHeight <= clientHeight, `390px board title fits vertically: ${scrollHeight} <= ${clientHeight}`)
          assert.ok(scrollWidth <= clientWidth, `390px board title fits horizontally: ${scrollWidth} <= ${clientWidth}`)
          console.log(`${engine.name()} 390px board title: ${height}px field, content ${scrollWidth}×${scrollHeight} in ${clientWidth}×${clientHeight}`)
        }
        await field.fill('discard this name')
        if (opener && !spec.path.startsWith('/tasks')) {
          await field.press('Escape')
          await opener.and(page.locator(':focus')).waitFor()
          await field.waitFor({ state: 'hidden' })
          assert.deepEqual(writes, [], `${spec.path}: Escape must not write`)
          await open()
          assert.notEqual(await field.inputValue(), 'discard this name')
        }
        await field.selectText()
        // Emulate the edit a clipboard paste produces, without changing the host clipboard.
        await field.evaluate((node, text) => {
          node.setRangeText(text, node.selectionStart, node.selectionEnd, 'end')
          node.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertFromPaste', data: text }))
        }, paste)
        assert.equal(await field.inputValue(), renamed, `${spec.path}: pasted CR/LF must not enter the name`)
        await field.evaluate(node => {
          node.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }))
          for (const ctrlKey of [false, true]) node.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, key: 'Enter', isComposing: true, ctrlKey }))
          node.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '日本語' }))
        })
        assert.equal(await submitCount(), 0, `${spec.path}: IME Enter must not submit`)
        assert.deepEqual(writes, [])
        const response = page.waitForResponse(res => new URL(res.url()).pathname === spec.api && res.request().method() === spec.method, { timeout: 5000 })
        await field.press(spec.path.startsWith('/tasks') ? 'Control+Enter' : 'Enter')
        assert.ok((await response).ok())
        await field.waitFor({ state: 'hidden' })
        assert.deepEqual(writes, [[spec.method, spec.api, renamed]])
        if (spec.path !== '/board') assert.equal(await submitCount(), spec.inline ? 0 : 1, `${spec.path}: Enter submits once, or saves directly for the inline board title`)
        console.log(`${engine.name()} ${spec.path}: paste normalization, composing Enter and one single-line write passed`)
      } finally {
        await context.close()
      }
    }
  } finally {
    await browser.close()
  }
}
