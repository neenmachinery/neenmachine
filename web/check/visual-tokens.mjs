// Source-only: node check/visual-tokens.mjs --source-only
// Manual check against a built preview: node check/visual-tokens.mjs http://127.0.0.1:4173
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import postcss from 'postcss'
import { chromium, webkit } from 'playwright'

// Raw route styles and the public DOM parts that replace them. Keep the inventory
// in the same check that probes computed target geometry and popup hit testing.
const rawContract = {
  button: ['Button and Dialog.Close', 'surface, feedback, disabled state, Tasks height'],
  'icon-button': ['IconButton and Dialog.Close', 'surface, focus offset, coarse size'],
  input: ['Input and SearchField', 'field surface, focus, type, Tasks height'],
  select: ['Select trigger and popup', 'native select surface and focus only'],
  'menu-row': ['Menu and CheckMenu items', 'row surface, hover, coarse height'],
  'nav a': ['LinkButton and ListRow', 'active and pressed navigation feedback'],
  'data-ui': ['Button, IconButton and Menu item', 'raw hit size and focus ring'],
  'choice-positioner': ['Select, Menu, Combobox, Popover and Tooltip positioners', 'raw saved-view menu and submenu stacking'],
  '[aria-pressed]': ['Button', 'raw bulk-selection fill'],
}
const rawFamilies = Object.keys(rawContract)
const rawOwners = Object.fromEntries(rawFamilies.map(family => [family, new Set()]))
const ownershipTable = () => rawFamilies.map(family => ({ family, publicDOM: rawContract[family][0],
  rawOwns: rawContract[family][1], selectors: [...rawOwners[family]] }))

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
    'app.css': ['"tailwindcss/theme.css" layer(theme)', '"tailwindcss/utilities.css" layer(utilities) source(none)',
      '"./skeleton.css"', '"./style.css"'],
    'pages/board.css': ['"@excalidraw/excalidraw/index.css" layer(vendor)'],
  }
  const order = 'theme, base, vendor, legacy, components, vendor-overrides, utilities'
  const existingImportant = new Set([
    'style.css:.picker-head:margin:0',
    'skeleton.css:.content:has(> .skeleton-page.route-pending) > :not(.route-pending):display:none',
    `pages/board.css:.board-canvas .excalidraw label[title^="Embeddable"],
.board-canvas .excalidraw label[title^="Laser"],
.board-canvas .excalidraw label[title^="Keep selected"],
.board-canvas .excalidraw label[title^="Hand"],
.board-canvas .excalidraw .App-toolbar__extra-tools-trigger,
.board-canvas .excalidraw [data-testid="main-menu-trigger"],
.board-canvas .excalidraw label[title="Library"],
.board-canvas .excalidraw .help-icon,
.board-canvas .excalidraw .disable-zen-mode:display:none`,
    'pages/board.css:.board-editor *, .board-history-sheet *, .board-image-dialog *:animation-duration:0s',
    'pages/board.css:.board-editor *, .board-history-sheet *, .board-image-dialog *:transition-duration:0s',
  ])
  const files = readdirSync(new URL('src/', web), { recursive: true }).filter(path => path.endsWith('.css')).sort()
  assert.deepEqual(files, ['app.css', 'pages/board.css', 'pages/boards.css', 'pages/pageReader.css', 'skeleton.css', 'style.css'])
  for (const file of files) {
    const css = postcss.parse(read(`src/${file}`), { from: `src/${file}` })
    const rules = css.nodes.filter(node => node.type !== 'comment')
    const topImports = rules.filter(node => node.name === 'import')
    // Exact import allowlist also rejects the full Tailwind entry (which includes Preflight).
    assert.deepEqual(topImports.map(node => node.params), imports[file] ?? [], `${file}: unexpected CSS import`)
    css.walkAtRules(node => {
      assert.notEqual(node.name.toLowerCase(), 'apply', `${file}: do not use @apply`)
      if (node.name.toLowerCase() === 'import') assert(topImports.includes(node), `${file}: nested CSS import`)
      if (node.name === 'layer' && node !== rules[0]) assert(node.nodes, `${file}: unexpected layer order declaration`)
    })
    if (file === 'app.css') {
      assert.deepEqual(rules.filter(node => node.name === 'source').map(node => node.params),
        ['"./ui.tsx"', '"./choices.tsx"', '"./Dialog.tsx"', '"../check/choices-harness.tsx"'])
      assert.equal(rules[0].name, 'layer')
      assert.equal(rules[0].params, order)
      assert.equal(rules[0].nodes, undefined)
      for (const node of rules.slice(1)) {
        assert(node.type === 'atrule' && (['import', 'font-face', 'theme', 'source'].includes(node.name) ||
          node.name === 'layer' && node.params === 'base'), `${file}: unexpected ${node}`)
      }
    } else {
      const authored = rules.filter(node => !topImports.includes(node))
      assert(authored.length === 1 && authored[0].name === 'layer' && authored[0].params === 'legacy' && authored[0].nodes,
        `${file}: put temporary authored CSS in one @layer legacy block`)
      authored[0].walkAtRules('layer', () => assert.fail(`${file}: unexpected nested layer`))
    }
    if (file === 'style.css') css.walkRules(rule => {
      for (const selector of rule.selectors) {
        if (!selector.includes(':not(:where([data-primitive]))') && !selector.includes(':where(:not([data-primitive]))') && selector !== '.select' && !selector.startsWith('.select ') && !selector.startsWith(':is(.input:not(:where([data-primitive])), .select)')) continue
        for (const family of rawFamilies) {
          const pattern = family === 'data-ui' ? /\[data-ui=/ : family === 'nav a' ? /nav a/ : family === '[aria-pressed]' ? /^\.list-bulk \[aria-pressed=/ : new RegExp(`\\.${family}(?![\\w-])`)
          if (pattern.test(selector)) rawOwners[family].add(selector.replace(/::[\w-]+$/, ''))
        }
      }
    })
    css.walkDecls(node => {
      if (!node.important) return
      assert(existingImportant.delete(`${file}:${node.parent.selector}:${node.prop}:${node.value}`), `${file}: new or changed ${node}`)
    })
  }
  const git = (...args) => execFileSync('git', args, { cwd: web, encoding: 'utf8' }).trim()
  assert.equal(git('diff', '--name-only', 'origin/main...HEAD', '--', 'kit/v1'), '', 'published kit changed in this branch')
  assert.equal(git('status', '--short', '--', 'kit/v1'), '', 'published kit changed in the worktree')
  for (const [family, selectors] of Object.entries(rawOwners)) assert(selectors.size, `missing raw owner inventory: ${family}`)
  console.table(ownershipTable().map(({ selectors, ...row }) => ({ ...row, selectors: selectors.length })))
  console.log('tailwind coexistence source audit: pass')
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
const names = ['bg', 'fg', 'muted', 'green', 'added', 'red', 'deleted', 'yellow', 'orange', 'indigo', 'purple']
const viewFixture = { id: '1'.repeat(32), name: 'proof saved view', url: '/tasks?status=todo', version: 1 }
const rawRouteProof = []
const palette = {
  light: '#fafafa #181818 #535353 #11653f #11653f #a51d14 #a51d14 #6d5200 #8a3d00 #4f46a5 #6838aa',
  dark: '#111111 #f5f5f5 #c6c6c6 #72e2a5 #72e2a5 #ffb0aa #ffb0aa #f7d774 #ffba78 #c5caff #dabaff',
}
const probes = `
  <h1>overview</h1><h2>services</h2><header class="page-header"><h1>tickets</h1></header>
  <div class="markdown"><h3>checks</h3><h4>setup</h4><h5>status</h5><h6>report</h6>
    <p>Run <code>status</code> before reopening the workspace.</p><ul><li>check the backup first</li></ul>
    <table><tr><th>revision</th></tr></table></div>
  <p class="chat-text">No action needed.</p><p class="agent-user-text">Check service health.</p>
  <div class="agent-assistant"><div class="markdown"><p>The agent is ready.</p><div class="agent-markdown-plain">All checks passed.</div></div></div>
  <p class="page-note-text">The proof skips a step.</p><p class="lede">Review the active services.</p>
  <label for="visual-input">search</label><input class="input" id="visual-input" value="service">
  <textarea class="input">follow-up checklist</textarea>
  <div class="agent-compose"><textarea class="input">check the backup</textarea></div>
  <div class="page-notes-compose"><textarea class="input">add a note</textarea></div>
  <input class="board-title-input input" value="ux board">
  <button class="button primary" data-ui="button">create</button><span class="tasks-key">UX-1</span><time>${now}</time>
  <i class="status-dot"></i><i class="agent-spinner"></i><span class="board-connection live">live</span>
  <button class="viewer-nav">next</button>
  <div class="board-canvas"><div class="excalidraw"><div class="App-menu_top"><div class="App-toolbar">toolbar</div></div></div></div>`

function luminance(rgb) {
  const [r, g, b] = rgb.map(v => v / 255).map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

async function check(page, colorScheme, phone) {
  const addProbe = async (selector, expected) => {
    const roles = await page.locator(selector).evaluateAll(els => els.map(el => {
      const s = getComputedStyle(el)
      return [s.fontFamily.split(',')[0].replaceAll('"', '').replaceAll("'", ''), s.fontSize, s.lineHeight, s.fontWeight, s.fontVariantNumeric]
    }))
    assert(roles.length, `missing ${selector}`)
    for (const role of roles) assert.deepEqual(role.slice(0, expected.length), expected, selector)
  }
  const styles = await page.evaluate(({ names }) => {
    const root = getComputedStyle(document.documentElement)
    // Vite may serialize #111111 as #111 when it minifies the stylesheet.
    const tokens = Object.fromEntries([...names, 'accent', 'on-accent'].map(key => [key, root.getPropertyValue(`--${key}`).trim().replace(/^#([0-9a-f])([0-9a-f])([0-9a-f])$/, '#$1$1$2$2$3$3')]))
    const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1
    const ctx = canvas.getContext('2d', { willReadFrequently: true })
    const bg = root.backgroundColor
    const swatch = document.createElement('span'); document.body.append(swatch)
    // Resolve CSS variables (including color-mix()) on an element, then composite
    // the result over the root ground, as a row would on the page.
    const color = (name, under = bg) => {
      swatch.style.backgroundColor = `var(--${name})`
      ctx.clearRect(0, 0, 1, 1)
      ctx.fillStyle = under; ctx.fillRect(0, 0, 1, 1)
      ctx.fillStyle = getComputedStyle(swatch).backgroundColor; ctx.fillRect(0, 0, 1, 1)
      return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
    }
    const grounds = Object.fromEntries(['bg', 'bg-hover', 'bg-selected', 'bg-picked'].map(name => [name, color(name)]))
    const text = Object.fromEntries(names.slice(1).map(name => [name, color(name)]))
    swatch.remove()
    return { tokens, grounds, text, fg: root.color, bg, selection: getComputedStyle(document.body, '::selection').backgroundColor }
  }, { names })
  const expected = Object.fromEntries(names.map((name, i) => [name, palette[colorScheme].split(' ')[i]]))
  assert.deepEqual(styles.tokens, { ...expected, accent: expected.fg, 'on-accent': expected.bg })
  let minimum = Infinity
  for (const [token, text] of Object.entries(styles.text)) for (const [state, ground] of Object.entries(styles.grounds)) {
    const levels = [luminance(text), luminance(ground)].sort((a, b) => b - a)
    const contrast = (levels[0] + 0.05) / (levels[1] + 0.05)
    minimum = Math.min(contrast, minimum)
    assert(contrast >= 4.5, `${colorScheme} --${token} on --${state}: ${contrast.toFixed(2)}:1`)
  }
  assert.equal(new Set(Object.values(styles.grounds).map(String)).size, 4, 'row states have distinct grounds')
  for (const selector of ['.markdown p', '.markdown li', '.chat-text', '.agent-user-text', '.agent-assistant > .markdown', '.agent-markdown-plain', '.page-note-text', '.lede'])
    await addProbe(`#visual ${selector}`, ['IBM Plex Sans', '15px', '24px'])
  await addProbe('#visual :is(.input, .choice-input)', ['IBM Plex Sans', phone ? '16px' : '15px', '24px'])
  for (const [selector, size, leading] of [['#visual > h1', 20, 26], ['#visual > h2', 16, 21], ['#visual .page-header h1', 14, 18],
    ['.sidebar nav a', 13, 20], ['#visual .button', 13, 20], ['#visual label, #visual th', 12, 18], ['#visual code', 13, 18], ['.revision, #visual .tasks-key, #visual time', 12, 18]])
    await addProbe(selector, ['JetBrains Mono', `${size}px`, `${leading}px`])
  const numerals = await page.locator('.revision, #visual :is(time, code, .tasks-key)').evaluateAll(els => els.map(el => getComputedStyle(el).fontVariantNumeric))
  assert(numerals.every(value => value === 'tabular-nums'), 'tabular numerals in keys and metadata')
  for (const heading of await page.locator('#visual :is(h1,h2,h3,h4,h5,h6)').all()) {
    const [family, weight] = await heading.evaluate(el => { const s = getComputedStyle(el); return [s.fontFamily, s.fontWeight] })
    assert.match(family, /JetBrains Mono/)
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
    const want = el.matches('.status-dot, .agent-spinner') ? '50%' : '0px'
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

for (const engine of [chromium, webkit]) {
  const browser = await engine.launch()
  try {
    for (const colorScheme of Object.keys(palette)) for (const phone of [false, true]) {
      const page = await browser.newPage({ colorScheme, hasTouch: phone, isMobile: phone, reducedMotion: 'reduce', serviceWorkers: 'block',
        viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 } })
      try {
        const external = new Set(), fonts = new Set()
        let recordFonts = false
        await page.route('**/*', route => {
          const url = new URL(route.request().url())
          if (url.origin !== base) { external.add(url.href); return route.abort() }
          if (url.pathname === '/api/services') return route.fulfill({ json: home })
          if (url.pathname === '/tasks/api/views') return route.fulfill({ json: { items: [viewFixture], total: 1, limit: 100, offset: 0 } })
          if (url.pathname === '/tasks/api/projects') return route.fulfill({ json: { items: [], total: 0, limit: 50, offset: 0 } })
          if (url.pathname.startsWith('/tasks/api/')) return route.fulfill({ json: { items: [], next_cursor: null, has_more: false } })
          if (url.pathname.includes('/api/')) return route.fulfill({ status: 404, json: {} })
          return route.continue()
        })
        page.on('response', res => {
          const { origin, pathname } = new URL(res.url())
          if (recordFonts && res.ok() && origin === base && res.request().resourceType() === 'font' && pathname.endsWith('.woff2')) fonts.add(pathname)
        })
        // Load route-owned styles through Vite's route chunks rather than copying CSS into the probes.
        const lazySheets = []
        for (const [path, sheet] of [['/board/fixture', 'board'], ['/pages', 'pageReader']]) {
          const pending = page.waitForResponse(res => res.ok() && new URL(res.url()).pathname.match(`^/assets/${sheet}-[^/]+\\.css$`))
          const [, response] = await Promise.all([page.goto(base + path), pending])
          lazySheets.push(response.url())
        }
        // The board bootstrap loads canvas fonts; measure the app shell after the lazy sheets resolve.
        recordFonts = true
        await page.goto(base)
        await page.getByText('ux-shell-service', { exact: true }).waitFor()
        await page.evaluate(html => {
          const fixture = document.createElement('section')
          fixture.id = 'visual'; fixture.innerHTML = html
          document.body.prepend(fixture)
        }, probes)
        const loaded = await page.evaluate(async () => {
          const faces = ['400 15px "IBM Plex Sans"', '500 15px "IBM Plex Sans"', '400 15px "JetBrains Mono"', '500 15px "JetBrains Mono"']
          const matches = await Promise.all(faces.map(face => document.fonts.load(face, 'Neenmachine 123')))
          await document.fonts.ready
          return matches.map(([face]) => face?.status === 'loaded')
        })
        assert.deepEqual(loaded, [true, true, true, true])
        const fontResponses = [...fonts].sort()
        assert.deepEqual(fontResponses.map(path => path.replace(/-[\w-]{8}\.woff2$/, '')),
          ['/assets/IBMPlexSans-Medium', '/assets/IBMPlexSans-Regular', '/assets/JetBrainsMono-Medium', '/assets/JetBrainsMono-Regular'], 'four hashed local font responses')
        for (const url of lazySheets) await page.addStyleTag({ url })
        const minimum = await check(page, colorScheme, phone)
        rawRouteProof.push({ engine: engine.name(), colorScheme, phone, ...await checkRawTasks(page, phone) })
        assert.deepEqual([...external], [], 'no external font or CDN requests')
        console.log(`${engine.name()} ${colorScheme} ${phone ? 390 : 1440}: pass, minimum contrast ${minimum}:1; ${fontResponses.join(', ')}`)
      } finally { await page.close() }
    }
  } finally { await browser.close() }
}

async function checkRawTasks(page, phone) {
  await page.goto(`${base}/tasks?status=todo`)
  const target = async (locator, minimum) => {
    const measured = await locator.evaluate(node => {
      const { left, top, bottom, width, height } = node.getBoundingClientRect()
      return { width, height, hit: [top + 1, bottom - 1].every(y =>
        node.contains(document.elementFromPoint(left + width / 2, y))), migrated: node.hasAttribute('data-primitive') }
    }, undefined, { timeout: 5000 })
    assert(!measured.migrated && measured.width > 0 && measured.height >= minimum && measured.hit, JSON.stringify(measured))
    return measured
  }
  const geometry = phone
    ? [await target(page.getByRole('button', { name: /^filters/ }), 44)]
    : [await target(page.getByRole('button', { name: 'status: todo', exact: true }), 40),
      await target(page.getByRole('button', { name: 'any priority', exact: true }), 40)]
  await page.locator('[data-task-view-trigger]').click({ timeout: 5000 })
  const item = page.getByRole('menuitem', { name: 'save current filters', exact: true })
  const stacking = await item.evaluate(node => {
    const positioner = node.closest('.choice-positioner')
    const backdrop = document.querySelector('.choice-backdrop[data-open]')
    const { x, y, width, height } = node.getBoundingClientRect()
    return { positioner: getComputedStyle(positioner).zIndex, backdrop: getComputedStyle(backdrop).zIndex,
      hit: node.contains(document.elementFromPoint(x + width / 2, y + height / 2)), migrated: positioner.hasAttribute('data-primitive') }
  }, undefined, { timeout: 5000 })
  assert(!stacking.migrated && stacking.hit && stacking.positioner !== 'auto' && stacking.positioner === stacking.backdrop, JSON.stringify(stacking))
  await item.click({ timeout: 5000 })
  await page.getByRole('dialog', { name: 'save view' }).waitFor({ timeout: 5000 })
  return { geometry, stacking }
}

// BEGIN computed control contract (also used by the scratch route capture).
const actionable = 'button, a[href], input:not([type=hidden], [type=range], [type=file], [type=color]), select, textarea, [role=button], [role=combobox], [role=checkbox], [role=radio], [role=switch], [role=menuitem], [role=menuitemcheckbox], [role=menuitemradio], [role=option], [role=tab]'
const excluded = '.sidebar, .site-menu, .tasks-views, .row > a, .list-select-row, .finder-row, [data-ui="list-row"], .board-canvas .excalidraw, .board-zoom, .board-peers, .viewer-button'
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
  const all = []
  for (const el of elements) {
    const s = getComputedStyle(el)
    if (sweep && (!area(el) || s.visibility !== 'visible' || el.closest(excluded))) continue
    const primary = el.matches('.button.primary:not(.agent-compose > *)')
    const border = borders.map(side => s[`border${side}Width`])
    const focus = el.matches(':focus-visible')
    const forced = matchMedia('(forced-colors: active)').matches
    const wantColor = token('color', forced ? 'Highlight' : 'var(--accent)')
    const wantShadow = overlay ? token('boxShadow', 'var(--shadow-pop)') : 'none'
    const fill = overlay || primary ? token('backgroundColor', overlay ? 'var(--bg)' : 'var(--fg)') : null
    const bad = []
    if (s.borderRadius !== '0px') bad.push('radius')
    if (border.some(width => width !== '0px')) bad.push('border')
    if (s.boxShadow !== wantShadow) bad.push('shadow')
    if ((!overlay && s.backgroundImage !== 'none') || (fill ? String(pixel(s.backgroundColor)) !== String(pixel(fill)) : pixel(s.backgroundColor)[3] !== 0)) bad.push('background')
    if (focus && !overlay ? s.outlineStyle !== 'solid' || s.outlineWidth !== '2px' || String(pixel(s.outlineColor)) !== String(pixel(wantColor)) : s.outlineStyle !== 'none') bad.push('outline')
    const wrappers = []
    for (let parent = el.parentElement; !overlay && parent && !parent.matches(surfaces); parent = parent.parentElement) {
      if (area(parent) > 6 * area(el) || parent.querySelectorAll(actionable).length > 6 || parent.matches('.agent-compose-card, .agent-compose')) continue
      const p = getComputedStyle(parent)
      const boxed = borders.every(side => parseFloat(p[`border${side}Width`]) > 0 && !/^(hidden|none)$/.test(p[`border${side}Style`]) && pixel(p[`border${side}Color`])[3] > 0)
      const under = ground(parent.parentElement)
      if (boxed || p.boxShadow !== 'none' || String(pixel(...under, p.backgroundColor)) !== String(pixel(...under))) {
        wrappers.push(parent.className || parent.tagName)
        bad.push('wrapper')
      }
    }
    all.push({ element: `${el.tagName}.${el.className}`, label: el.getAttribute('aria-label') || el.textContent.trim().slice(0, 60),
      border, background: s.backgroundColor, shadow: s.boxShadow, outline: s.outline, focus, primary, wrappers, bad })
  }
  swatch.remove()
  return all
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
  assert.match(result[0][1], /JetBrains Mono/)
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

// The state fixture is a dev-only entry, intentionally absent from the production build.
if (process.argv[3]) {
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
            const owners = Object.fromEntries(Object.entries(rawOwners).map(([family, selectors]) => [family, [...selectors]]))
            result.ownership = await page.locator('[data-primitive]').evaluateAll((nodes, owners) => ({
              identities: nodes.length,
              overlap: Object.entries(owners).flatMap(([family, selectors]) => selectors.flatMap(selector =>
                nodes.some(node => node.matches(selector)) ? [{ family, selector }] : [])),
            }), owners)
            assert(result.ownership.identities > 0)
            assert.deepEqual(result.ownership.overlap, [])
            if (!shots) await shot()
          } catch (error) {
            errors.push(`${name}: ${error.message}`)
          } finally { await page.context().close() }
        }
      }
    } finally { await browser.close() }
  }
  writeFileSync(join(out, 'result.json'), JSON.stringify({ ownership: ownershipTable(), rawRouteProof, results, errors }, null, 2))
  assert.deepEqual(errors, [])
  assert.equal(results.length, Object.keys(rows).length * 8 + 4)
  console.log(`${results.length} state rows passed (${results.reduce((n, row) => n + row.specimens.length, 0)} computed specimens)`)
}
