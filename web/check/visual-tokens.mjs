// Source-only: node check/visual-tokens.mjs --source-only
// Manual check against a built preview: node check/visual-tokens.mjs http://127.0.0.1:4173
import assert from 'node:assert/strict'
import { settledOpen } from './settled-overlay.mjs'
import { execFileSync } from 'node:child_process'
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import postcss from 'postcss'
import { chromium, webkit } from 'playwright'

function auditAtRules(css, file, first, topImports) {
  css.walkAtRules(node => {
    assert.notEqual(node.name.toLowerCase(), 'apply', `${file}: do not use @apply`)
    if (node.name.toLowerCase() === 'import') assert(topImports.includes(node), `${file}: nested CSS import`)
    if (node.name === 'layer' && node !== first) assert(node.nodes, `${file}: unexpected layer order declaration`)
  })
}

function auditEntryLayer(file, rules, order) {
  assert.deepEqual(rules.filter(node => node.name === 'source').map(node => node.params),
    ['"./**/*.{ts,tsx}"', '"../check/choices-harness.tsx"'])
  assert.equal(rules.find(node => node.name === 'theme')?.params, 'static')
  assert.equal(rules[0].name, 'layer')
  assert.equal(rules[0].params, order)
  assert.equal(rules[0].nodes, undefined)
  for (const node of rules.slice(1)) {
    assert(node.type === 'atrule' && (['import', 'font-face', 'theme', 'source'].includes(node.name) ||
      node.name === 'layer' && ['base', 'vendor-overrides', 'code'].includes(node.params) || node.name === 'utility' && node.params === 'focus-indicator'), `${file}: unexpected ${node}`)
  }
}

function auditStylesheets() {
  const web = new URL('../', import.meta.url)
  const read = (path) => readFileSync(new URL(path, web), 'utf8')
  const { devDependencies } = JSON.parse(read('package.json'))
  for (const name of ['tailwindcss', '@tailwindcss/vite']) {
    assert.match(devDependencies[name], /^4\./, `${name} must be pinned to v4`)
    assert.match(JSON.parse(read(`node_modules/${name}/package.json`)).version, /^4\./)
  }
  const config = read('vite.config.ts')
  assert.match(config, /import tailwindcss from ['"]@tailwindcss\/vite['"]/)
  assert.match(config, /plugins:\s*\[[^\n]*\btailwindcss\(/)
  assert.deepEqual([...read('src/main.tsx').matchAll(/^import ['"](.*\.css)['"]/gm)].map(match => match[1]), ['./app.css'])

  const imports = {
    'app.css': ['"tailwindcss/theme.css" layer(theme)', '"tailwindcss/utilities.css" layer(utilities) source(none)'],
    'pages/board.css': ['"@excalidraw/excalidraw/index.css" layer(vendor)'],
  }
  // NM-312: the code layer sits above utilities so code, tables and times keep Ioskeley Mono.
  const order = 'theme, base, vendor, vendor-overrides, utilities, code'
  const files = readdirSync(new URL('src/', web), { recursive: true }).filter(path => path.endsWith('.css')).sort()
  assert.deepEqual(files, ['app.css', 'pages/board.css'])
  for (const file of files) {
    const css = postcss.parse(read(`src/${file}`), { from: `src/${file}` })
    const rules = css.nodes.filter(node => node.type !== 'comment')
    const topImports = rules.filter(node => node.name === 'import')
    // Exact import allowlist also rejects the full Tailwind entry (which includes Preflight).
    assert.deepEqual(topImports.map(node => node.params), imports[file] ?? [], `${file}: unexpected CSS import`)
    auditAtRules(css, file, rules[0], topImports)
    if (file === 'app.css') auditEntryLayer(file, rules, order)
    else if (file === 'pages/board.css') {
      const [dependency, overrides] = rules
      assert(rules.length === 2 && dependency === topImports[0] && overrides.name === 'layer' && overrides.params === 'vendor-overrides' && overrides.nodes,
        `${file}: expected the lazy vendor import followed by one vendor-overrides layer`)
      overrides.walkAtRules(rule => assert.equal(rule.name, 'media', `${file}: unexpected adapter at-rule`))
      overrides.walkRules(rule => {
        for (const selector of rule.selectors) assert.match(selector, /^\.board-canvas \.excalidraw(?:$|[ :])/, `${file}: app-owned selector ${selector}`)
      })
    }
    css.walkDecls(node => assert(!node.important, `${file}: unexpected ${node}`))
  }
  const git = (...args) => execFileSync('git', args, { cwd: web, encoding: 'utf8' }).trim()
  assert.equal(git('diff', '--name-only', 'origin/main...HEAD', '--', 'kit/v1'), '', 'published kit changed in this branch')
  assert.equal(git('status', '--short', '--', 'kit/v1'), '', 'published kit changed in the worktree')
  console.log('final Tailwind source audit: pass')
}

auditStylesheets()
if (process.argv[2] === '--source-only') process.exit(0)

assert(process.argv[2], 'pass the built preview URL')
const base = new URL(process.argv[2]).origin
const now = new Date().toISOString()
// Populated Home response from interaction-sweep.mjs. The appended probes cover
// styles whose real controls and content normally live on different routes.
const home = { checked_at: now, error: null, revision: 'ux-shell-revision',
  storage: { data: { total: 1000, free: 500 }, artifacts: { total: 1000, free: 500 }, shared: true },
  services: [{ name: 'ux-shell-service', route: '/ux-shell', health: { state: 'up', latency_ms: 2, detail: null }, schedule: [] }] }
const semanticNames = ['canvas', 'fg', 'muted', 'positive', 'added', 'danger', 'deleted', 'warning', 'orange', 'indigo', 'purple']
const viewFixture = { id: '1'.repeat(32), name: 'proof saved view', url: '/tasks?status=todo', version: 1,
  created_at: now, updated_at: now, created_by: { name: 'proof', login: null }, updated_by: { name: 'proof', login: null } }
const organizeProof = []
const baseNames = 'rail toolbar stripe selected line-strong'.split(' ')
const dataNames = 'data-accent data-bad data-1 data-2'.split(' ')
const codeNames = 'bg bar line fg dim keyword string number function type comment operator attribute added deleted prompt'.split(' ').map(name => `code-${name}`)
const names = [...semanticNames, ...baseNames, ...dataNames, ...codeNames]
const palette = {
  light: '#e8e8e8 #0f0f0f #555555 #11653f #11653f #a51d14 #a51d14 #6d5200 #8a3d00 #4f46a5 #6838aa'
    + ' #eeeeee #d7d7d7 #dfdfdf #d4d4d4 #c9c9c9 #11653f #a51d14 #8a3d00 #4f46a5'
    + ' #f2f2f2 #e2e2e2 #cfcfcf #3c3836 #7c6f64 #9d0006 #79740e #8f3f71 #427b58 #b57614 #928374 #af3a03 #076678 #79740e #9d0006 #af3a03',
  dark: '#171717 #f0f0f0 #aaaaaa #6fc29a #6fc29a #ff7b70 #ff7b70 #f7d774 #e8955c #a5a0f0 #dabaff'
    + ' #111111 #282828 #202020 #2b2b2b #363636 #6fc29a #ff7b70 #e8955c #a5a0f0'
    + ' #1c1c1c #242424 #333333 #f0f0f0 #a89984 #fb4934 #b8bb26 #d3869b #8ec07c #fabd2f #928374 #fe8019 #83a598 #b8bb26 #fb4934 #fe8019',
}
const kitCss = readFileSync(new URL('../kit/v2/nm-page.css', import.meta.url), 'utf8')
const syntax = { keyword: 'keyword', string: 'string', number: 'number', title: 'function', type: 'type', comment: 'comment',
  operator: 'operator', attr: 'attribute', addition: 'added', deletion: 'deleted', params: 'fg' }
const probes = `
  <h1>overview</h1><h2>services</h2><header class="content-header"><h1 class="m-0 text-xl">tickets</h1></header>
  <div class="markdown"><h3>checks</h3><h4>setup</h4><h5>status</h5><h6>report</h6>
    <p class="text-base/[1.6]">Run <code>status</code> before reopening the workspace.</p><ul><li class="text-base/[1.6]">check the backup first</li></ul>
    <table><tr><th>revision</th></tr></table></div>
  <p class="agent-user-text text-base/[1.6]">Check service health.</p>
  <div class="agent-assistant"><div class="markdown text-base/[1.6]"><p>The agent is ready.</p><div class="agent-markdown-plain">All checks passed.</div></div></div>
  <pre id="syntax"><code class="hljs">${Object.keys(syntax).map(name => `<span class="hljs-${name}">${name}</span>`).join(' ')}</code></pre>
  <p class="page-note-text text-base/[1.6]">The proof skips a step.</p><p class="lede font-mono text-base">Review the active services.</p>
  <label for="visual-input">search</label><input class="input rounded-control font-mono text-base [@media(max-width:700px)]:text-input-touch" id="visual-input" value="service">
  <textarea class="input rounded-control font-mono text-base [@media(max-width:700px)]:text-input-touch">follow-up checklist</textarea>
  <div class="agent-compose"><textarea class="input rounded-control font-mono text-base [@media(max-width:700px)]:text-input-touch">check the backup</textarea></div>
  <div class="page-notes-compose"><textarea class="input rounded-control font-mono text-base [@media(max-width:700px)]:text-input-touch">add a note</textarea></div>
  <input class="board-title-input input rounded-control font-mono text-base [@media(max-width:700px)]:text-input-touch" value="ux board">
  <span id="visual-primary"></span><span class="font-mono text-2xs text-muted" id="visual-key">UX-1</span><time>${now}</time>
  <i class="agent-spinner rounded-[50%]"></i><span class="board-connection before:mr-[5px] before:mb-px before:inline-block before:size-[6px] before:rounded-[50%] before:bg-positive">live</span>
  <button class="viewer-nav">next</button>
  <div class="board-canvas"><div class="excalidraw"><div class="App-menu_top"><div class="App-toolbar">toolbar</div></div></div></div>`

function luminance(rgb) {
  const [r, g, b] = rgb.map(v => v / 255).map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

async function assertTypography(locator, expected) {
  const roles = await locator.evaluateAll(els => els.map(el => {
    const s = getComputedStyle(el)
    return [s.fontFamily.split(',')[0].replaceAll('"', '').replaceAll("'", ''), s.fontSize, s.lineHeight]
  }))
  assert(roles.length, `missing ${locator}`)
  for (const role of roles) assert.deepEqual(role, expected, `${locator}`)
}

async function check(page, colorScheme, phone) {
  const addProbe = (selector, expected) => assertTypography(page.locator(selector), expected)
  const styles = await page.evaluate(({ names, semanticNames }) => {
    const root = getComputedStyle(document.documentElement)
    // Vite may serialize #aaaaaa as #aaa when it minifies the stylesheet.

    const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1
    const ctx = canvas.getContext('2d', { willReadFrequently: true })
    const bg = root.backgroundColor
    const swatch = document.createElement('span'); document.body.append(swatch)
    // Resolve CSS variables (including color-mix()) on an element, then composite
    // the result over the root ground, as a row would on the page.
    const pixels = (css, under = bg) => {
      ctx.clearRect(0, 0, 1, 1)
      ctx.fillStyle = under; ctx.fillRect(0, 0, 1, 1)
      ctx.fillStyle = css; ctx.fillRect(0, 0, 1, 1)
      return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
    }
    const color = name => {
      swatch.style.backgroundColor = `var(--color-${name})`
      return pixels(getComputedStyle(swatch).backgroundColor)
    }
    const tokens = Object.fromEntries(names.map(name => [name, `#${color(name).map(channel => channel.toString(16).padStart(2, '0')).join('')}`]))
    const grounds = Object.fromEntries(['canvas', 'hover', 'selected', 'picked', 'rail', 'toolbar', 'stripe'].map(name => [name, color(name)]))
    const text = Object.fromEntries(semanticNames.slice(1).map(name => [name, color(name)]))
    const block = document.querySelector('#syntax')
    const codeGround = pixels(getComputedStyle(block).backgroundColor)
    const codeText = Object.fromEntries([...block.querySelectorAll('code, span')].map(node => [node.className, pixels(getComputedStyle(node).color)]))
    swatch.remove()
    return { tokens, grounds, text, codeGround, codeText, fg: root.color, bg, selection: getComputedStyle(document.body, '::selection').backgroundColor }
  }, { names, semanticNames })
  const expected = Object.fromEntries(names.map((name, i) => [name, palette[colorScheme].split(' ')[i]]))
  assert.deepEqual(styles.tokens, expected)
  let minimum = Infinity
  for (const [token, text] of Object.entries(styles.text)) for (const [state, ground] of Object.entries(styles.grounds)) {
    const levels = [luminance(text), luminance(ground)].sort((a, b) => b - a)
    const contrast = (levels[0] + 0.05) / (levels[1] + 0.05)
    minimum = Math.min(contrast, minimum)
    assert(contrast >= 4.5, `${colorScheme} --${token} on --${state}: ${contrast.toFixed(2)}:1`)
  }
  assert.equal(new Set(['canvas', 'hover', 'selected', 'picked'].map(name => String(styles.grounds[name]))).size, 4, 'row states have distinct grounds')
  const hex = rgb => `#${rgb.map(channel => channel.toString(16).padStart(2, '0')).join('')}`
  assert.equal(hex(styles.codeGround), expected['code-bg'], 'code uses the neutral surface')
  const codeRatios = {}
  for (const [name, rgb] of Object.entries(styles.codeText)) {
    const token = name === 'hljs' ? 'fg' : syntax[name.slice(5)]
    const [high, low] = [luminance(rgb), luminance(styles.codeGround)].sort((a, b) => b - a)
    const contrast = (high + 0.05) / (low + 0.05)
    assert(contrast >= 4.5, `${colorScheme} ${name} on code-bg: ${contrast.toFixed(2)}:1`)
    if (colorScheme === 'dark') assert.equal(hex(rgb), expected[`code-${token}`], `${name} uses the exact dark token`)
    codeRatios[name] = contrast.toFixed(2)
  }
  const kitFrame = await page.evaluateHandle(css => {
    const frame = document.createElement('iframe')
    frame.hidden = true
    document.body.append(frame)
    const doc = frame.contentDocument
    const style = doc.createElement('style')
    style.textContent = css
    doc.head.append(style)
    doc.body.innerHTML = '<pre>default code</pre>'
    return frame
  }, kitCss)
  const kitColors = await kitFrame.evaluate(frame => {
    const style = frame.contentWindow.getComputedStyle(frame.contentDocument.querySelector('pre'))
    return [style.color, style.backgroundColor].map(color => color.match(/\d+/g).map(Number))
  })
  await kitFrame.evaluate(frame => frame.remove())
  await kitFrame.dispose()
  assert.deepEqual(kitColors.map(hex), [expected['code-fg'], expected['code-bg']], 'kit code tokens agree with the app')
  const [kitInk, kitPaper] = kitColors.map(luminance)
  const kitContrast = (Math.max(kitInk, kitPaper) + 0.05) / (Math.min(kitInk, kitPaper) + 0.05)
  assert(kitContrast >= 4.5, `${colorScheme} rendered kit code contrast: ${kitContrast.toFixed(2)}:1`)
  console.log(`${colorScheme} rendered kit code contrast: ${kitContrast.toFixed(2)}:1`)
  console.log(`${colorScheme} rendered code contrast: ${JSON.stringify(codeRatios)}`)
  for (const selector of ['.markdown p', '.markdown li', '.agent-assistant > .markdown', '.agent-markdown-plain', '.agent-user-text', '.page-note-text'])
    await addProbe(`#visual ${selector}`, ['Community Sans', '14px', '22.4px'])
  await addProbe('#visual .lede', ['Community Sans', '14px', '22px'])
  await addProbe('#visual :is(.input, .choice-input)', ['Community Sans', phone ? '16px' : '14px', phone ? '24px' : '22px'])
  for (const [selector, size, leading] of [['#visual > h1', 19, 25], ['#visual > h2', 17, 23], ['#visual .content-header h1', 19, 25]])
    await addProbe(selector, ['Community Sans', `${size}px`, `${leading}px`])
  // NM-312: Community Sans for prose and controls (the font-mono utility included); Ioskeley Mono for code, table
  // headers and times.
  for (const [selector, size, leading] of [['.sidebar nav a', 12, 18], ['#visual .button', 12, 18], ['#visual label', 11, 17], ['.revision, #visual-key', 11, 17]])
    await addProbe(selector, ['Community Sans', `${size}px`, `${leading}px`])
  for (const [selector, size, leading] of [['#visual code', 12, 18], ['#visual th, #visual time', 11, 17]])
    await addProbe(selector, ['Ioskeley Mono', `${size}px`, `${leading}px`])
  const codeFamilies = await page.locator('#visual :is(pre, code, kbd, samp, table, th, time, .font-code)').evaluateAll(els => els.map(el => getComputedStyle(el).fontFamily))
  assert(codeFamilies.length >= 4 && codeFamilies.every(family => /^"?Ioskeley Mono"?,/.test(family)), `code, tables and times use Ioskeley Mono: ${codeFamilies}`)
  const numerals = await page.locator('.revision, #visual :is(time, code, #visual-key)').evaluateAll(els => els.map(el => getComputedStyle(el).fontVariantNumeric))
  assert(numerals.every(value => value === 'tabular-nums'), 'tabular numerals in keys and metadata')
  for (const heading of await page.locator('#visual :is(h1,h2,h3,h4,h5,h6)').all()) {
    const [family, weight] = await heading.evaluate(el => { const s = getComputedStyle(el); return [s.fontFamily, s.fontWeight] })
    assert.match(family, /^"?Community Sans"?,/)
    assert.equal(weight, '400')
  }
  const button = page.locator('#visual .primary')
  assert.deepEqual(await button.evaluate(el => { const s = getComputedStyle(el); return [s.backgroundColor, s.color] }), [styles.fg, styles.bg])
  await page.keyboard.press('Tab')
  await button.focus()
  assert(await button.evaluate(el => el.matches(':focus-visible')), 'primary has visible keyboard focus')
  assert.deepEqual(await button.evaluate(el => { const s = getComputedStyle(el); return [s.outlineColor, s.outlineStyle] }), [styles.fg, 'solid'])
  const neutral = color => page.evaluate(color => {
    const ctx = document.createElement('canvas').getContext('2d')
    ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1)
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data
    return a > 0 && Math.max(r, g, b) - Math.min(r, g, b) <= 1
  }, color)
  assert(await neutral(styles.selection), `selection is not neutral: ${styles.selection}`)
  if (!phone) {
    await button.hover()
    const hover = await button.evaluate(el => getComputedStyle(el).backgroundColor)
    assert(await neutral(hover), `primary hover is not neutral: ${hover}`)
    await page.mouse.down()
    try { assert(await neutral(await button.evaluate(el => getComputedStyle(el).backgroundColor)), 'primary press is neutral') }
    finally { await page.mouse.up() }
  }
  const rounded = await page.locator('#visual *, #root *').evaluateAll(els => els.flatMap(el => {
    if (!el.getClientRects().length || getComputedStyle(el).visibility === 'hidden') return []
    const style = getComputedStyle(el)
    const want = el.matches('.agent-spinner') ? '50%' : '0px'
    return ['borderTopLeftRadius', 'borderTopRightRadius', 'borderBottomLeftRadius', 'borderBottomRightRadius']
      .filter(prop => style[prop] !== want).map(prop => `${el.tagName}.${el.className} ${prop}=${style[prop]} expected ${want}`)
  }))
  assert.deepEqual(rounded, [])
  for (const [selector, want] of [['.board-connection', '50%']]) {
    const radius = await page.locator(`#visual ${selector}`).evaluate(el => getComputedStyle(el, '::before').borderRadius)
    assert.equal(radius, want, `${selector}::before`)
  }
  return minimum.toFixed(2)
}

const visualProject = { id: '2'.repeat(32), key: 'UX', name: 'proof project', description: '', archived: false,
  version: 1, ticket_count: 0, open_ticket_count: 0, doc_count: 0, arc_count: 0,
  created_at: now, updated_at: now, created_by: viewFixture.created_by, updated_by: viewFixture.updated_by }
const visualFolder = { id: 'proof-folder', name: 'proof folder', parent_id: null, created_at: now }
const visualFile = { id: 'proof-file', name: 'proof.txt', kind: 'text', mime: 'text/plain', size: 3, sha256: '0'.repeat(64),
  created_at: now, folder_id: null, raw_url: '/artifacts/api/files/proof-file/raw', download_url: '/artifacts/api/files/proof-file/raw?download=1' }
const relayMessage = { id: '3'.repeat(32), from: 'office/project/sender', to: 'studio/project/receiver',
  from_session_id: '4'.repeat(32), to_session_id: '5'.repeat(32), kind: 'note', title: 'Relay typography proof',
  body: 'No action needed.', in_reply_to: null, created_at: now, expires_at: '2099-01-01T00:00:00Z',
  delivery_state: 'pending import', acknowledged_at: null }
const emptyRelayPage = { items: [], next_cursor: null }
const visualReplies = {
  '/relay/api/admin/messages': { ...emptyRelayPage, items: [relayMessage] },
  '/relay/api/admin/joins': emptyRelayPage,
  '/relay/api/admin/machines': emptyRelayPage,
  '/relay/api/admin/enrollment-tokens': emptyRelayPage,
  '/api/services': home,
  '/tasks/api/views': { items: [viewFixture], total: 1, limit: 100, offset: 0 },
  '/tasks/api/projects': { items: [visualProject], total: 1, limit: 50, offset: 0 },
  '/artifacts/api/files': { folders: [visualFolder], items: [], path: [], total: 0 },
  '/artifacts/api/files?folder=proof-folder': { folders: [], items: [], path: [visualFolder], total: 0 },
  '/artifacts/api/files/proof-file': visualFile,
}

function installVisualFixtures(page, external, writes) {
  return page.route('**/*', async function fulfillVisualFixture(route) {
    const { origin, pathname, search, href } = new URL(route.request().url())
    const method = route.request().method()
    if (method !== 'GET' && method !== 'HEAD') {
      writes.push(`${method} ${pathname}`)
      return route.abort()
    }
    if (origin !== base) { external.add(href); return route.abort() }
    if (pathname === visualFile.raw_url) return route.fulfill({ body: 'raw', contentType: 'text/plain' })
    const response = visualReplies[pathname + search] ?? visualReplies[pathname]
    if (response) return route.fulfill({ json: response })
    if (pathname.startsWith('/tasks/api/')) return route.fulfill({ json: { items: [], next_cursor: null, has_more: false } })
    if (pathname.includes('/api/')) return route.fulfill({ status: 404, json: {} })
    return route.continue()
  })
}

const savedOnly = process.argv.includes('--saved-view-only')
async function compareStyles(locator, label, expected, failures) {
  const differences = await locator.evaluate((node, expected) => {
    const style = getComputedStyle(node)
    const swatch = document.createElement('span')
    node.after(swatch)
    const diff = Object.entries(expected).flatMap(([prop, value]) => {
      swatch.style[prop] = value
      const want = value.startsWith('var(') ? getComputedStyle(swatch)[prop] : value
      return style[prop] === want ? [] : [`${prop}: ${style[prop]} !== ${want}`]
    })
    swatch.remove()
    return diff
  }, expected)
  failures.push(...differences.map(diff => `${label} ${diff}`))
}

async function savedStacking(item) {
  return item.evaluate(node => {
    const positioner = node.closest('.choice-positioner')
    const backdrop = document.querySelector('.choice-backdrop[data-open]')
    const { x, y, width, height } = node.getBoundingClientRect()
    return { positioner: getComputedStyle(positioner).zIndex, backdrop: getComputedStyle(backdrop).zIndex,
      hit: node.contains(document.elementFromPoint(x + width / 2, y + height / 2)), migrated: positioner.hasAttribute('data-primitive') }
  })
}

async function savedMenuStyles(menu, item, label, minimum, failures) {
  await compareStyles(menu, label, { backgroundColor: 'var(--color-canvas)', boxShadow: 'var(--shadow-pop)',
    overflowY: 'auto', overscrollBehaviorY: 'contain', paddingTop: '4px' }, failures)
  await compareStyles(item, `${label} item`, { display: 'flex', paddingLeft: '8px',
    minHeight: minimum, minWidth: minimum, touchAction: 'manipulation' }, failures)
  await settledOpen(menu.page(), await menu.elementHandle())
  await item.scrollIntoViewIfNeeded()
  const stack = await savedStacking(item)
  if (!stack.migrated || !stack.hit || stack.positioner === 'auto' || stack.positioner !== stack.backdrop)
    failures.push(`${label} stacking: ${JSON.stringify(stack)}`)
  return stack
}

async function checkSavedView(page, phone) {
  const failures = []
  const trigger = page.locator('[data-task-view-trigger]')
  const minimum = phone ? '44px' : '40px'
  await trigger.waitFor()
  await page.keyboard.press('Tab')
  await trigger.focus()
  await compareStyles(trigger, 'saved-view trigger', { display: 'flex', backgroundColor: 'rgba(0, 0, 0, 0)',
    minHeight: minimum, minWidth: minimum, paddingLeft: '9px', outlineStyle: 'solid', outlineWidth: '2px',
    outlineColor: 'var(--color-fg)' }, failures)
  await page.keyboard.press('ArrowDown')
  const menu = page.getByRole('menu', { name: 'ticket views', exact: true })
  const save = menu.getByRole('menuitem', { name: 'save current filters' })
  const subTrigger = menu.getByRole('menuitem', { name: viewFixture.name })
  const top = await savedMenuStyles(menu, save, 'saved-view menu', minimum, failures)
  await subTrigger.focus()
  await page.keyboard.press('ArrowRight')
  const sub = page.getByRole('menu', { name: viewFixture.name, exact: true, includeHidden: true })
  const open = sub.getByRole('menuitem', { name: 'open view' })
  await open.and(page.locator('[data-highlighted]:focus-visible')).waitFor()
  const nested = await savedMenuStyles(sub, open, 'saved-view submenu', minimum, failures)
  await assertPrimitiveIdentity(page)
  for (const [label, row] of [['submenu item', open], ['submenu trigger', subTrigger]])
    await compareStyles(row, label, { backgroundColor: 'var(--color-selected)' }, failures)
  await compareStyles(open, 'submenu keyboard focus', { outlineWidth: '2px', outlineStyle: 'solid', outlineColor: 'var(--color-fg)' }, failures)
  await page.keyboard.press('Escape')
  await sub.waitFor({ state: 'detached' })
  assert(await menu.and(page.locator('[data-open]')).isVisible(), 'one Escape keeps the top saved-view menu open')
  assert.equal(await subTrigger.and(page.locator(':focus')).count(), 1,
    'one Escape returns focus to the saved-view submenu opener')
  await page.keyboard.press('Escape')
  await trigger.and(page.locator(':focus')).waitFor()
  await page.keyboard.press('ArrowDown')
  await save.focus()
  await page.keyboard.press('Enter')
  const dialog = page.getByRole('dialog', { name: 'save view', exact: true, includeHidden: true })
  await dialog.getByRole('textbox', { name: 'name' }).and(page.locator(':focus')).waitFor()
  assert(!(await menu.isVisible()), 'saved-view menu closes before dialog Escape')
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'detached' })
  assert.equal(await trigger.and(page.locator(':focus')).count(), 1,
    'one Escape closes the save-view dialog and returns focus to the saved-view opener')
  await (phone ? trigger.tap() : trigger.click())
  await (phone ? subTrigger.tap() : subTrigger.click())
  await open.waitFor()
  const pointer = await savedMenuStyles(sub, open, 'pointer submenu', minimum, failures)
  await page.keyboard.press('Escape')
  await sub.waitFor({ state: 'hidden' })
  await (phone ? save.tap() : save.click())
  await dialog.waitFor()
  assert.deepEqual(failures, [], 'saved-view public DOM contract')
  return { top, nested, pointer }
}

async function checkOrganize(page, phone) {
  await page.goto(`${base}/artifacts`)
  const organize = btn(page, 'organize')
  const done = btn(page, 'done')
  await organize.waitFor()
  const target = async (button, selected) => {
    assert.equal(await button.getAttribute('aria-pressed'), String(selected))
    await button.scrollIntoViewIfNeeded()
    const geometry = await button.evaluate(node => {
      const { left, top, bottom, right, width, height } = node.getBoundingClientRect()
      const x = left + width / 2, y = top + height / 2
      return { width, height, hit: [[x, top + 1], [x, bottom - 1], [left + 1, y], [right - 1, y]].every(([x, y]) =>
        node.contains(document.elementFromPoint(x, y))) }
    })
    const minimum = phone ? 44 : 40
    assert(geometry.width >= minimum && geometry.height >= minimum && geometry.hit, `organize target: ${JSON.stringify(geometry)}`)
    assert.equal(await button.getAttribute('data-primitive'), '')
    assert.equal(await button.getAttribute('data-ui'), 'button')
    return geometry
  }
  const idle = await target(organize, false)
  await page.keyboard.press('Tab')
  await organize.press('Enter')
  await done.waitFor()
  assert(await done.evaluate(node => document.activeElement === node && node.matches(':focus-visible')), 'organize keeps visible keyboard focus')
  await page.mouse.move(0, 0)
  const failures = []
  await compareStyles(done, 'selected organize', { borderTopColor: 'var(--color-fg)', textDecorationLine: 'underline',
    outlineStyle: 'solid', outlineWidth: '2px', outlineColor: 'var(--color-fg)' }, failures)
  assert.deepEqual(failures, [])
  const selected = await target(done, true)
  await press(done, phone)
  await organize.waitFor()
  await target(organize, false)
  return { idle, selected }
}

async function checkShellNav(page, phone) {
  await page.goto(base)
  await page.locator('main.home .rows').getByText('ux-shell-service', { exact: true }).waitFor()
  const menu = page.getByRole('dialog', { name: 'main' })
  if (phone) {
    await btn(page, 'open menu').tap()
    await menu.waitFor()
    await menu.evaluate(node => Promise.all(node.getAnimations().map(animation => animation.finished)))
  }
  const nav = phone ? menu.getByRole('navigation') : page.locator('#site-nav')
  const current = nav.locator('a[aria-current=page]')
  assert.equal(await current.count(), 1)
  assert.equal(await current.getAttribute('href'), '/')
  assert.equal(await current.locator('svg[aria-hidden=true] path[d]').count(), 1)
  assert.equal(await current.getAttribute('data-primitive'), '')
  const failures = []
  await compareStyles(current, 'current shell link', { backgroundColor: 'var(--color-selected)', color: 'var(--color-fg)', textDecorationLine: 'none', borderWidth: '0px' }, failures)
  assert.deepEqual(failures, [])
  const target = await current.evaluate(node => {
    const { x, y, width, height } = node.getBoundingClientRect()
    return { width, height, hit: [y + 1, y + height - 1].every(top =>
      node.contains(document.elementFromPoint(x + width / 2, top))) }
  })
  assert(target.width > 0 && target.height >= (phone ? 44 : 40) && target.hit, JSON.stringify(target))
  if (phone) {
    await page.keyboard.press('Escape')
    await menu.waitFor({ state: 'hidden' })
  }
  return target
}

async function assertPrimitiveIdentity(page) {
  const raw = await page.locator('.button:not([data-primitive]), .icon-button:not([data-primitive]), .input:not([data-primitive]), [data-ui]:not([data-primitive])').evaluateAll(nodes => nodes.map(node => node.outerHTML.slice(0, 180)))
  assert.deepEqual(raw, [], 'public primitive identities must belong to primitives')
}

// BEGIN computed control contract (also used by the scratch route capture).
const actionable = 'button, a[href], input:not([type=hidden], [type=range], [type=file], [type=color]), select, textarea, [role=button], [role=combobox], [role=checkbox], [role=radio], [role=switch], [role=menuitem], [role=menuitemcheckbox], [role=menuitemradio], [role=option], [role=tab]'
const excluded = '.sidebar, .site-menu, .tasks-views, .row > a, .list-select-row, .finder-row, [data-ui="list-row"], .board-canvas .excalidraw, .board-zoom, .viewer-button'
const surfaces = 'main, .dialog, .choice-popup, .agent-sheet, .detail-panel, .notices .notice, .chat-bubble, .agent-user-text, .markdown, pre'
function controlContract(elements, { actionable, excluded, surfaces, sweep = false, overlay = false }) {
  const ctx = document.createElement('canvas').getContext('2d', { willReadFrequently: true })
  const pixel = (...colors) => {
    ctx.clearRect(0, 0, 1, 1)
    for (const color of colors) { ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1) }
    return [...ctx.getImageData(0, 0, 1, 1).data]
  }
  const swatch = document.createElement('i')
  document.body.append(swatch)
  const token = (prop, value) => { swatch.style[prop] = value; return getComputedStyle(swatch)[prop] }
  const borders = ['Top', 'Right', 'Bottom', 'Left']
  const ground = el => {
    const stack = []
    for (; el; el = el.parentElement) stack.unshift(getComputedStyle(el).backgroundColor)
    return stack
  }
  const area = el => { const r = el.getBoundingClientRect(); return r.width * r.height }
  const visibleArea = (el, style) => !sweep || (area(el) && style.visibility === 'visible' && !el.closest(excluded))
  const samePixel = (a, b) => String(pixel(a)) === String(pixel(b))
  const forced = matchMedia('(forced-colors: active)').matches
  const wantColor = token('color', forced ? 'Highlight' : 'var(--color-fg)')
  const wantShadow = overlay ? token('boxShadow', 'var(--shadow-pop)') : 'none'
  const fillToken = overlay ? 'var(--color-canvas)' : 'var(--color-fg)'

  function hasVisibleBorder(s, side) {
    return parseFloat(s[`border${side}Width`]) > 0 && !/^(hidden|none)$/.test(s[`border${side}Style`]) && pixel(s[`border${side}Color`])[3] > 0
  }

  function hasBox(parent) {
    const s = getComputedStyle(parent)
    const under = ground(parent.parentElement)
    return borders.every(side => hasVisibleBorder(s, side)) || s.boxShadow !== 'none' ||
      String(pixel(...under, s.backgroundColor)) !== String(pixel(...under))
  }

  function boxedWrappers(el) {
    const wrappers = []
    if (overlay) return wrappers
    for (let parent = el.parentElement; parent && !parent.matches(surfaces); parent = parent.parentElement) {
      if (area(parent) > 6 * area(el) || parent.querySelectorAll(actionable).length > 6 || parent.matches('.agent-compose-card, .agent-compose')) continue
      if (hasBox(parent)) wrappers.push(parent.className || parent.tagName)
    }
    return wrappers
  }

  function validBackground(s, fill) {
    if (!overlay && s.backgroundImage !== 'none') return false
    return fill ? samePixel(s.backgroundColor, fill) : pixel(s.backgroundColor)[3] === 0
  }

  function validOutline(s, focus) {
    if (!focus || overlay) return s.outlineStyle === 'none'
    return s.outlineStyle === 'solid' && s.outlineWidth === '2px' && samePixel(s.outlineColor, wantColor)
  }

  function inspectControl(el) {
    const s = getComputedStyle(el)
    if (!visibleArea(el, s)) return []
    const primary = el.matches('.button.primary:not(.agent-compose > *)')
    const border = borders.map(side => s[`border${side}Width`])
    const focus = el.matches(':focus-visible')
    const fill = overlay || primary ? token('backgroundColor', fillToken) : null
    const wrappers = boxedWrappers(el)
    const checks = {
      radius: s.borderRadius === '0px',
      border: el.matches('button, a.button')
        ? borders.every(side => s[`border${side}Width`] === '1px' && hasVisibleBorder(s, side))
        : border.every(width => width === '0px'),
      shadow: s.boxShadow === wantShadow,
      background: validBackground(s, fill),
      outline: validOutline(s, focus),
    }
    const bad = Object.keys(checks).filter(key => !checks[key]).concat(wrappers.map(() => 'wrapper'))
    return [{ element: `${el.tagName}.${el.className}`, label: el.getAttribute('aria-label') || el.textContent.trim().slice(0, 60),
      border, background: s.backgroundColor, shadow: s.boxShadow, outline: s.outline, focus, primary, wrappers, bad }]
  }

  try { return elements.flatMap(inspectControl) }
  finally { swatch.remove() }
}
// END computed control contract.

const args = { actionable, excluded, surfaces }
const readControl = (locator, overlay = false) => locator.evaluateAll(controlContract, { ...args, overlay })
const offenders = values => values.filter(v => v.bad.length)
const gallery = '/check/choices-harness.html?states'
const choice = (page, role, name) => page.getByRole(role, { name, exact: true })
const btn = (page, name) => choice(page, 'button', name)
async function attr(locator, key, expected) { assert.equal(await locator.getAttribute(key), expected, key) }
async function marker(locator, expected) {
  const result = await locator.evaluate(el => [...el.querySelectorAll(':scope > span[aria-hidden="true"]')]
    .filter(node => node.getClientRects().length).map(node => {
      const s = getComputedStyle(node)
      return [node.textContent, s.fontFamily, s.borderWidth, s.boxShadow]
    }))
  assert.equal(result.length, 1)
  assert.equal(result[0][0], expected)
  // NM-312: markers keep their shape in the code font (`[ ]` and `( )` collapse in Community Sans).
  assert.match(result[0][1], /^"?Ioskeley Mono"?,/)
  assert.deepEqual(result[0].slice(2), ['0px', 'none'])
  return result[0]
}

const decoration = el => el.evaluate(node => getComputedStyle(node).textDecorationLine)
const secondary = p => p.locator('[data-state-case="secondary"]')
const checkbox = (p, name) => choice(p, 'checkbox', name)
const radio = (p, name) => choice(p, 'radio', name)
const press = (el, phone) => phone ? el.tap() : el.click()
async function tabTo(page, target) {
  for (let i = 0; i < 150; i++) {
    await page.keyboard.press(page.context().browser().browserType().name() === 'webkit' ? 'Alt+Tab' : 'Tab')
    if (await target.evaluate(el => el === document.activeElement)) return
  }
  assert.fail(`Tab did not reach ${target}`)
}

const rows = {
  default: async ({ page, specimen }) => {
    const el = secondary(page)
    assert(await el.isEnabled())
    await specimen(el)
  },
  hover: async ({ page, specimen }) => {
    const ghost = btn(page, 'ghost')
    const fine = await page.evaluate(() => matchMedia('(hover:hover) and (pointer:fine)').matches)
    if (fine) { await ghost.hover(); assert(await ghost.evaluate(el => el.matches(':hover'))) }
    else { await ghost.tap(); await page.mouse.move(0, 0) }
    await specimen(ghost)
    assert.equal(await decoration(ghost), fine ? 'underline' : 'none')
  },
  'active/pressed': async ({ page, phone, specimen, shot }) => {
    const el = secondary(page)
    if (!phone) await el.hover()
    const touch = phone && await page.context().newCDPSession(page).catch(() => null)
    if (touch) {
      const r = await el.boundingBox()
      await touch.send('Input.dispatchTouchEvent', {type: 'touchStart', touchPoints: [{x:r.x+r.width/2,y:r.y+r.height/2}]})
    } else {
      await el.hover()
      await page.mouse.down()
    }
    try { await specimen(el); await shot() }
    finally {
      if (touch) await touch.send('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []})
      else await page.mouse.up()
    }
    if (phone && !touch) {
      await el.tap()
      await specimen(el)
    }
    await tabTo(page, el)
    await page.keyboard.down('Space')
    try { await specimen(el) } finally { await page.keyboard.up('Space') }
    const toggle = btn(page, 'toggle')
    await press(toggle, phone)
    await attr(toggle, 'aria-pressed', 'true')
    await specimen(toggle)
    assert.equal(await decoration(toggle), 'underline')
  },
  selected: async ({ page, specimen }) => {
    const trigger = page.locator('.choice-trigger')
    await tabTo(page, trigger)
    await page.keyboard.press('Enter')
    const option = page.getByRole('option', {selected: true})
    await specimen(option)
    assert(await option.locator(':scope > .choice-check').isVisible())
  },
  checked: async ({ page, phone, specimen, shot, result }) => {
    const check = checkbox(page, 'checked example')
    await attr(check, 'aria-checked', 'true')
    await specimen(check)
    result.markers = [await marker(check, '[x]')]
    await shot()
    await press(btn(page, 'gallery checks'), phone)
    const item = page.getByRole('menuitemcheckbox').first()
    await attr(item, 'aria-checked', 'true')
    await specimen(item)
    result.markers.push(await marker(item, '[x]'))
  },
  unchecked: async ({ page, specimen, result }) => {
    const check = checkbox(page, 'unchecked example'), opt = radio(page, 'dense')
    for (const el of [check, opt]) { await attr(el, 'aria-checked', 'false'); await specimen(el) }
    result.markers = [await marker(check, '[ ]'), await marker(opt, '( )')]
  },
  indeterminate: async ({ page, specimen, result }) => {
    const check = checkbox(page, 'mixed example')
    const mixed = await check.getAttribute('data-indeterminate')
    assert.notEqual(mixed, null)
    await attr(check, 'aria-checked', 'mixed')
    await specimen(check)
    result.markers = [await marker(check, '[-]')]
  },
  disabled: async ({ page, phone, specimen, shot, result }) => {
    const button = btn(page, 'disabled action'), check = checkbox(page, 'checked example')
    for (const el of [button, check]) { assert(await el.isDisabled()); await specimen(el) }
    result.markers = [await marker(check, '[x]')]
    await shot()
    await press(btn(page, 'gallery checks'), phone)
    const row = page.getByRole('menuitemcheckbox').nth(1)
    assert(await row.isDisabled())
    await specimen(row)
  },
  'busy/loading': async ({ page, phone, specimen, result }) => {
    const action = page.locator('[data-state-case="busy"]')
    const before = await action.boundingBox()
    await press(btn(page, 'toggle loading'), phone)
    await attr(action, 'aria-disabled', 'true')
    const after = await action.boundingBox()
    result.geometry = {before, after}
    assert.deepEqual(after, before)
    await specimen(action)
  },
  'error/retry': async ({ page, phone, specimen, result }) => {
    await press(btn(page, 'gallery dialog'), phone)
    const action = btn(page, 'retry')
    await action.waitFor()
    await page.locator('.dialog[data-open]').evaluate(async el => {
      await document.fonts.ready
      await new Promise(resolve => requestAnimationFrame(resolve))
      await Promise.all(el.getAnimations().map(animation => animation.finished))
    })
    const before = await action.boundingBox()
    await press(action, phone)
    await page.getByText('the write failed; retry', {exact: true}).waitFor()
    assert.notEqual(await action.getAttribute('data-failed'), null)
    const after = await action.boundingBox()
    result.geometry = {before, after}
    assert.deepEqual(after, before)
    await specimen(action)
  },
  'open/closed': async ({ page, specimen, shot }) => {
    for (const trigger of [page.locator('.choice-trigger'), btn(page, 'gallery menu'), btn(page, 'gallery dialog')]) {
      await specimen(trigger)
      await tabTo(page, trigger)
      await page.keyboard.press('Enter')
      const overlay = page.locator(':is(.choice-popup, .dialog)[data-open]')
      await specimen(overlay, true)
      await shot()
      await page.keyboard.press('Escape')
      await overlay.waitFor({state:'hidden'})
      await page.waitForFunction(el => el === document.activeElement, await trigger.elementHandle())
    }
  },
  'keyboard focus-visible': async ({ page, phone, specimen, shot }) => {
    for (const el of [secondary(page), choice(page, 'textbox', 'action field'), page.locator('.choice-trigger'), checkbox(page, 'checked example')]) {
      await tabTo(page, el)
      assert(await el.evaluate(node => node.matches(':focus-visible')))
      await specimen(el)
      if (await el.evaluate(node => node.matches('.choice-trigger'))) {
        const pseudo = await el.evaluate(node => {
          const s = getComputedStyle(node, '::before')
          return [s.content, s.borderWidth, s.backgroundImage, s.boxShadow, s.outlineStyle]
        })
        assert.deepEqual(pseudo, ['none', '0px', 'none', 'none', 'none'])
      }
      await shot()
    }
    await press(secondary(page), phone)
    assert(!await secondary(page).evaluate(el => el.matches(':focus-visible')))
    await specimen(secondary(page))
  },
  'forced-colors/high-contrast': async ({ page, specimen, result }) => {
    result.markers = []
    for (const [el, content] of [[checkbox(page, 'checked example'), '[x]'], [checkbox(page, 'unchecked example'), '[ ]'],
      [checkbox(page, 'mixed example'), '[-]'], [radio(page, 'normal'), '(*)'], [radio(page, 'dense'), '( )']]) {
      result.markers.push(await marker(el, content))
      await specimen(el)
    }
    await tabTo(page, secondary(page))
    await specimen(secondary(page))
  },
  'desktop/phone': async ({ page, specimen, phone }) => {
    for (const el of [secondary(page), btn(page, 'inspect'), choice(page, 'textbox', 'action field'), page.locator('.choice-trigger'), checkbox(page, 'checked example'), radio(page, 'normal')]) {
      await specimen(el)
      const {width, height} = await el.boundingBox(), min = phone ? 44 : 40
      assert(width >= min && height >= min, `measured ${width}×${height} on ${el}`)
    }
  },
}

for (const engine of process.env.SWEEP_BROWSER === 'chromium' ? [chromium] : [chromium, webkit]) {
  const browser = await engine.launch()
  try {
    for (const colorScheme of Object.keys(palette)) for (const phone of [false, true]) {
      const page = await browser.newPage({ colorScheme, hasTouch: phone, isMobile: phone, reducedMotion: savedOnly ? 'no-preference' : 'reduce', serviceWorkers: 'block',
        viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 } })
      const writes = []
      try {
        page.setDefaultTimeout(5000)
        const external = new Set(), fonts = new Set()
        let recordFonts = false
        await installVisualFixtures(page, external, writes)
        page.on('response', res => {
          const { origin, pathname } = new URL(res.url())
          if (recordFonts && res.ok() && origin === base && res.request().resourceType() === 'font' && pathname.endsWith('.woff2')) fonts.add(pathname)
        })
        await page.goto(`${base}/tasks?status=todo`)
        const primary = await page.getByRole('button', { name: 'new ticket', exact: true }).evaluate(node => node.outerHTML)
        await checkSavedView(page, phone)
        if (savedOnly) {
          console.log(`${engine.name()} ${colorScheme} ${phone ? 390 : 1440}: saved-view contract passed`)
          continue
        }
        await page.goto(`${base}/relay`)
        await page.getByRole('link', { name: /Relay typography proof/ }).click()
        const relayBody = page.getByRole('region', { name: 'message history' }).getByText(relayMessage.body, { exact: true })
        await relayBody.waitFor()
        await assertTypography(relayBody, ['Community Sans', '14px', '22.4px'])
        // Load route-owned styles through Vite's route chunks rather than copying CSS into the probes.
        const lazySheets = []
        for (const [path, sheet] of [['/board/fixture', 'board']]) {
          const pending = page.waitForResponse(res => res.ok() && new URL(res.url()).pathname.match(`^/assets/${sheet}-[^/]+\\.css$`))
          const [, response] = await Promise.all([page.goto(base + path), pending])
          lazySheets.push(response.url())
        }
        // The board bootstrap loads canvas fonts; measure the app shell after the lazy sheets resolve.
        recordFonts = true
        await page.goto(base)
        await page.locator('main.home .rows').getByText('ux-shell-service', { exact: true }).waitFor()
        await page.evaluate(({ html, primary }) => {
          const fixture = document.createElement('section')
          fixture.id = 'visual'; fixture.innerHTML = html
          fixture.querySelector('#visual-primary').outerHTML = primary
          document.body.prepend(fixture)
        }, { html: probes, primary })
        const loaded = await page.evaluate(async () => {
          // Community Sans v1.0 is one variable file: every UI weight and the slant come from a real face (400 700).
          const faces = ['400 15px "Community Sans"', '700 15px "Community Sans"', 'italic 400 15px "Community Sans"', '400 15px "Ioskeley Mono"', '500 15px "Ioskeley Mono"']
          const matches = await Promise.all(faces.map(face => document.fonts.load(face, 'Neenmachine 123')))
          await document.fonts.ready
          return matches.map(([face]) => face?.status === 'loaded' && (face.family !== 'Community Sans' || face.weight === '400 700'))
        })
        assert.deepEqual(loaded, [true, true, true, true, true])
        const fontResponses = [...fonts].sort()
        assert.deepEqual(fontResponses.map(path => path.replace(/-[\w-]{8}\.woff2$/, '')),
          ['/assets/CommunitySans-1.0', '/assets/IoskeleyMono-Medium-ui', '/assets/IoskeleyMono-Regular-ui'],
          'the hashed local UI font and the two first-use code subset responses')
        for (const url of lazySheets) await page.addStyleTag({ url })
        const minimum = await check(page, colorScheme, phone)
        organizeProof.push({ engine: engine.name(), colorScheme, phone, organize: await checkOrganize(page, phone), shell: await checkShellNav(page, phone) })
        assert.deepEqual([...external], [], 'no external font or CDN requests')
        console.log(`${engine.name()} ${colorScheme} ${phone ? 390 : 1440}: pass, minimum contrast ${minimum}:1; ${fontResponses.join(', ')}`)
      } finally {
        await page.close()
        assert.deepEqual(writes, [], 'public-route visual checks must not write')
      }
    }
  } finally { await browser.close() }
}

// The state fixture is a dev-only entry, intentionally absent from the production build.
if (!savedOnly && process.argv[3]) {
  const stateBase = new URL(process.argv[3]).origin
  assert.equal(new URL(stateBase).hostname, '127.0.0.1')
  const out = process.argv[4]
  assert(out, 'pass an empty evidence directory after the gallery dev URL')
  mkdirSync(out, { recursive: true })
  assert.deepEqual(readdirSync(out), [])
  const results = [], errors = []
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch()
    try {
      for (const phone of [false, true]) for (const colorScheme of ['light', 'dark', 'forced']) {
        const forced = colorScheme === 'forced'
        const states = forced ? ['forced-colors/high-contrast'] : Object.keys(rows)
        for (const state of states) {
          const width = phone ? 390 : 1440
          const result = { engine: engine.name(), width, colorScheme, state, specimens: [] }
          results.push(result)
          const name = `${result.engine}-${width}-${colorScheme}-${state.replaceAll(/[^a-z-]/g, '-')}`
          const page = await browser.newPage({ viewport: { width, height: phone ? 844 : 900 }, hasTouch: phone, isMobile: phone,
            colorScheme: forced ? 'light' : colorScheme, forcedColors: forced ? 'active' : 'none', reducedMotion: 'reduce' })
          page.setDefaultTimeout(3500)
          let shots = 0
          const shot = () => page.screenshot({ path: join(out, `${name}-${++shots}.png`), fullPage: true, timeout: 5000 })
          try {
            await page.goto(`${stateBase}${gallery}${state === 'disabled' ? '&disabled' : ''}`)
            await page.getByRole('heading', { name: 'control states' }).waitFor()
            await page.evaluate(() => document.fonts.ready)
            assert.equal(await page.evaluate(() => matchMedia('(forced-colors: active)').matches), forced)
            const specimen = async (el, overlay = false) => {
              await el.waitFor()
              const values = await readControl(el, overlay)
              assert(values.length)
              result.specimens.push(...values)
              assert.deepEqual(offenders(values), [])
            }
            await rows[state]({ page, phone, specimen, shot, result })
            await assertPrimitiveIdentity(page)
            if (!shots) await shot()
          } catch (error) {
            errors.push(`${name}: ${error.message}`)
          } finally { await page.context().close() }
        }
      }
    } finally { await browser.close() }
  }
  writeFileSync(join(out, 'result.json'), JSON.stringify({ organizeProof, results, errors }, null, 2))
  assert.deepEqual(errors, [])
  assert.equal(results.length, Object.keys(rows).length * 8 + 4)
  console.log(`${results.length} state rows passed (${results.reduce((n, row) => n + row.specimens.length, 0)} computed specimens)`)
}
