// Source-only: node check/visual-tokens.mjs --source-only
// Manual check against a built preview: node check/visual-tokens.mjs http://127.0.0.1:4173
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { readdirSync, readFileSync } from 'node:fs'
import postcss from 'postcss'
import { chromium, webkit } from 'playwright'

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
      '"./skeleton.css"', '"./style.css"', '"./primitives.css"'],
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
  assert.deepEqual(files, ['app.css', 'pages/board.css', 'pages/boards.css', 'pages/pageReader.css', 'primitives.css', 'skeleton.css', 'style.css'])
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
      assert.equal(rules[0].name, 'layer')
      assert.equal(rules[0].params, order)
      assert.equal(rules[0].nodes, undefined)
      for (const node of rules.slice(1)) {
        assert(node.type === 'atrule' && (['import', 'font-face', 'theme'].includes(node.name) ||
          node.name === 'layer' && node.params === 'base'), `${file}: unexpected ${node}`)
      }
    } else {
      const authored = rules.filter(node => !topImports.includes(node))
      assert(authored.length === 1 && authored[0].name === 'layer' && authored[0].params === 'legacy' && authored[0].nodes,
        `${file}: put temporary authored CSS in one @layer legacy block`)
      authored[0].walkAtRules('layer', () => assert.fail(`${file}: unexpected nested layer`))
    }
    css.walkDecls(node => {
      if (!node.important) return
      assert(existingImportant.delete(`${file}:${node.parent.selector}:${node.prop}:${node.value}`), `${file}: new or changed ${node}`)
    })
  }
  const git = (...args) => execFileSync('git', args, { cwd: web, encoding: 'utf8' }).trim()
  assert.equal(git('diff', '--name-only', 'origin/main...HEAD', '--', 'kit/v1'), '', 'published kit changed in this branch')
  assert.equal(git('status', '--short', '--', 'kit/v1'), '', 'published kit changed in the worktree')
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
  <textarea class="input">follow-up checklist</textarea><input class="choice-input" value="ready">
  <div class="agent-compose"><textarea class="input">check the backup</textarea></div>
  <div class="page-notes-compose"><textarea class="input">add a note</textarea></div>
  <input class="board-title-input input" value="ux board">
  <button class="button primary" data-ui="button">create</button><span class="tasks-key">UX-1</span><time>${now}</time>
  <i class="status-dot"></i><i class="agent-spinner"></i><span class="board-connection live">live</span>
  <button class="choice-radio"><i class="choice-radio-mark"></i></button>
  <button class="choice-box"></button><i class="choice-menu-box"></i><button class="viewer-nav">next</button>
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
    const want = el.matches('.status-dot, .choice-radio-mark, .agent-spinner') ? '50%' : '0px'
    return ['borderTopLeftRadius', 'borderTopRightRadius', 'borderBottomLeftRadius', 'borderBottomRightRadius']
      .filter(prop => style[prop] !== want).map(prop => `${el.tagName}.${el.className} ${prop}=${style[prop]} expected ${want}`)
  }))
  assert.deepEqual(rounded, [])
  for (const [selector, want] of [['.choice-box', '0px'], ['.choice-radio', '50%'], ['.board-connection', '50%']]) {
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
        assert.deepEqual([...external], [], 'no external font or CDN requests')
        console.log(`${engine.name()} ${colorScheme} ${phone ? 390 : 1440}: pass, minimum contrast ${minimum}:1; ${fontResponses.join(', ')}`)
      } finally { await page.close() }
    }
  } finally { await browser.close() }
}
