// Page kit v2 Mermaid check: the real nm-page.js and its vendored Mermaid build, served from web/kit/, so the
// diagrams render with the kit's exact options. A label with <br/> that wraps must draw, and a render error must
// show a visible notice (escaped as text) with the source still readable, never a silent blank.
// No server or build: node check/page-kit-mermaid.mjs (SWEEP_BROWSER=chromium|webkit, default both).
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { extname, join, normalize } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, webkit } from 'playwright'

const kit = fileURLToPath(new URL('../kit/', import.meta.url))
const ORIGIN = 'https://kit.test'
const TYPES = { '.js': 'text/javascript', '.css': 'text/css', '.woff2': 'font/woff2', '.html': 'text/html' }

const escape = text => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
const page = blocks => `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>kit mermaid</title>
<link rel="stylesheet" href="/_kit/v2/nm-page.css"><script defer src="/_kit/v2/nm-page.js"></script></head>
<body><main>${blocks.map(([id, source]) => `<figure id="${id}"><div class="panel diagram"><pre class="mermaid">${escape(source)}</pre></div></figure>`).join('')}</main></body></html>`

// The repro from NM-307: a <br/> label long enough to wrap threw "splitLineToFitWidth does not support newlines".
const REPRO = 'flowchart TD\n  Z["0. restart + advance 15 to 26<br/>(you, first)"] --> Y[next]'
const BROKEN = 'flowchart TD\n  A[open --> '
const FORCED = 'flowchart LR\n  F[forced] --> G[error]'
const HOSTILE = '<img src=x onerror="window.nmInjected=1">'

const browsers = [['chromium', chromium], ['webkit', webkit]].filter(([name]) => !process.env.SWEEP_BROWSER || name === process.env.SWEEP_BROWSER)
assert.ok(browsers.length, `SWEEP_BROWSER must be chromium or webkit, not ${process.env.SWEEP_BROWSER}`)

for (const [name, type] of browsers) {
  const browser = await type.launch()
  try {
    const context = await browser.newContext()
    await context.route('**/*', route => {
      const url = new URL(route.request().url())
      if (url.origin !== ORIGIN) return route.abort()
      if (url.pathname === '/page.html') {
        return route.fulfill({ contentType: TYPES['.html'], body: page([['repro', REPRO], ['broken', BROKEN], ['forced', FORCED]]) })
      }
      const file = normalize(url.pathname.replace(/^\/_kit\//, ''))
      if (!url.pathname.startsWith('/_kit/') || file.startsWith('..')) return route.fulfill({ status: 404, body: '' })
      return route.fulfill({ contentType: TYPES[extname(file)] || 'application/octet-stream', body: readFileSync(join(kit, file)) })
    })
    const tab = await context.newPage()
    const errors = []
    tab.on('pageerror', error => errors.push(error.message))
    // Force one render error whose message is markup, so the notice must show it as text.
    await tab.addInitScript(({ forced, hostile }) => {
      let real
      Object.defineProperty(window, 'mermaid', {
        configurable: true,
        get: () => real,
        set(value) {
          const render = value.render.bind(value)
          value.render = (id, source) => source === forced ? Promise.reject(new Error(hostile)) : render(id, source)
          real = value
        },
      })
    }, { forced: FORCED, hostile: HOSTILE })
    await tab.goto(`${ORIGIN}/page.html`)

    const repro = tab.locator('#repro')
    await repro.locator('svg').waitFor({ timeout: 20_000 })
    assert.equal(await repro.locator('.diagram-error').count(), 0, `${name}: the <br/> label must not fail`)
    assert.ok(await repro.locator('pre.mermaid').isHidden(), `${name}: the drawn diagram replaces its source`)
    // Wrapped lines are separate tspans, so compare the label without whitespace.
    const label = (await repro.locator('svg .node text').allTextContents()).join('').replace(/\s/g, '')
    assert.ok(label.includes('0.restart+advance15to26(you,first)'), `${name}: both label lines are drawn (${label})`)
    assert.ok(await repro.locator('svg .node text tspan').count() > 2, `${name}: the long label wraps`)

    for (const [id, expected] of [['broken', /^diagram failed: \S/], ['forced', /^diagram failed: <img src=x onerror="window\.nmInjected=1">$/]]) {
      const block = tab.locator(`#${id}`)
      const notice = block.locator('.diagram-error')
      await notice.waitFor({ timeout: 20_000 })
      assert.ok(await notice.isVisible(), `${name}: ${id} shows a visible notice`)
      assert.match(await notice.textContent(), expected, `${name}: ${id} notice names the error`)
      assert.equal(await notice.locator('*').count(), 0, `${name}: ${id} notice is text only`)
      assert.equal(await block.locator('svg').count(), 0, `${name}: ${id} draws nothing`)
      const source = block.locator('pre.mermaid')
      assert.ok(await source.isVisible(), `${name}: ${id} keeps its source readable`)
      assert.equal(await source.textContent(), id === 'broken' ? BROKEN : FORCED, `${name}: ${id} source is unchanged`)
      const [color, bad] = await notice.evaluate(el => {
        const probe = document.body.appendChild(document.createElement('span'))
        probe.style.color = 'var(--bad)'
        const colors = [getComputedStyle(el).color, getComputedStyle(probe).color]
        probe.remove()
        return colors
      })
      assert.equal(color, bad, `${name}: ${id} notice uses the kit's --bad color`)
    }
    assert.equal(await tab.evaluate(() => window.nmInjected), undefined, `${name}: an error message never runs as HTML`)
    assert.deepEqual(errors, [], `${name}: no uncaught page errors`)
    console.log(`page kit mermaid (${name}): ok`)
  } finally {
    await browser.close()
  }
}
