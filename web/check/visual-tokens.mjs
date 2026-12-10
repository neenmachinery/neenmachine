// Run against Vite dev: node check/visual-tokens.mjs DEV_URL EMPTY_EVIDENCE_DIR [--observe]
import assert from 'node:assert/strict'
import { chromium, webkit } from 'playwright'
import { readdir, writeFile } from 'node:fs/promises'
import { join } from 'node:path'

const [url, out, mode, ...extra] = process.argv.slice(2)
assert(url && out && (!mode || mode === '--observe') && !extra.length, 'usage: visual-tokens.mjs DEV_URL EMPTY_EVIDENCE_DIR [--observe]')
const base = new URL(url).origin
assert.equal(new URL(base).hostname, '127.0.0.1', 'use a loopback dev server')
assert.deepEqual(await readdir(out), [], 'evidence directory must be empty')
const observe = mode === '--observe'
const now = '2026-12-10T12:00:00.000Z'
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
  <span class="tasks-key">UX-1</span><time>${now}</time><i class="status-dot"></i><i class="agent-spinner"></i>`

function luminance(rgb) {
  const [r, g, b] = rgb.map(v => v / 255).map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

async function check(page, colorScheme) {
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
  for (const [selector, size, leading] of [['#visual > h1', 20, 26], ['#visual > h2', 16, 21], ['#visual .page-header h1', 14, 18],
    ['.sidebar nav a', 13, 20], ['#visual th', 12, 18], ['#visual code', 13, 18], ['.revision, #visual .tasks-key, #visual time', 12, 18]])
    await addProbe(selector, ['JetBrains Mono', `${size}px`, `${leading}px`])
  const numerals = await page.locator('.revision, #visual :is(time, code, .tasks-key)').evaluateAll(els => els.map(el => getComputedStyle(el).fontVariantNumeric))
  assert(numerals.every(value => value === 'tabular-nums'), 'tabular numerals in keys and metadata')
  for (const heading of await page.locator('#visual :is(h1,h2,h3,h4,h5,h6)').all()) {
    const [family, weight] = await heading.evaluate(el => { const s = getComputedStyle(el); return [s.fontFamily, s.fontWeight] })
    assert.match(family, /JetBrains Mono/)
    assert.equal(weight, '400')
  }
  const neutral = color => page.evaluate(color => {
    const ctx = document.createElement('canvas').getContext('2d')
    ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1)
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data
    return a > 0 && Math.max(r, g, b) - Math.min(r, g, b) <= 1
  }, color)
  assert(await neutral(styles.selection), `selection is not neutral: ${styles.selection}`)
  return minimum.toFixed(2)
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
    if (border.some(width => width !== '0px')) bad.push('border')
    if (s.boxShadow !== wantShadow) bad.push('shadow')
    if ((!overlay && s.backgroundImage !== 'none') || (fill ? String(pixel(s.backgroundColor)) !== String(pixel(fill)) : pixel(s.backgroundColor)[3] !== 0)) bad.push('background')
    if (focus ? s.outlineStyle !== 'solid' || s.outlineWidth !== '2px' || String(pixel(s.outlineColor)) !== String(pixel(wantColor)) : s.outlineStyle !== 'none') bad.push('outline')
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
const sweepPage = page => page.locator(actionable).evaluateAll(controlContract, { ...args, sweep: true })
const offenders = values => values.filter(v => v.bad.length)
const gallery = '/check/choices-harness.html?states'
const choice = (page, role, name) => page.getByRole(role, { name, exact: true })
const btn = (page, name) => choice(page, 'button', name)
async function attr(locator, key, expected) { assert.equal(await locator.getAttribute(key), expected, key) }
async function marker(locator, expected, selector) {
  const result = await locator.evaluate((el, selector) => {
    const s = getComputedStyle(selector ? el.querySelector(selector) : el, '::before')
    return [s.content.match(/^(['"])(.*?)\1(?:\s*\/|$)/)?.[2] ?? s.content, s.fontFamily, s.borderWidth, s.boxShadow]
  }, selector)
  if (!observe) {
    assert.equal(result[0], expected)
    assert.match(result[1], /JetBrains Mono/)
    assert.deepEqual(result.slice(2), ['0px', 'none'])
  }
  return result
}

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
  hover: async ({ page, phone, specimen }) => {
    const ghost = btn(page, 'ghost')
    if (!phone) { await ghost.hover(); assert(await ghost.evaluate(el => el.matches(':hover'))) }
    else await ghost.tap()
    await specimen(ghost)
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
  },
  selected: async ({ page, specimen }) => {
    const trigger = page.locator('.choice-trigger')
    await tabTo(page, trigger)
    await page.keyboard.press('Enter')
    const option = page.getByRole('option', {selected: true})
    await specimen(option)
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
    result.markers.push(await marker(item, '[x]', '.choice-menu-box'))
  },
  unchecked: async ({ page, specimen, result }) => {
    const check = checkbox(page, 'unchecked example'), opt = radio(page, 'dense')
    for (const el of [check, opt]) { await attr(el, 'aria-checked', 'false'); await specimen(el) }
    result.markers = [await marker(check, '[ ]'), await marker(opt, '( )')]
  },
  indeterminate: async ({ page, specimen, result }) => {
    const check = checkbox(page, 'mixed example')
    const mixed = await check.getAttribute('data-indeterminate')
    if (observe && mixed === null) { result.status = 'not available on base'; return }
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
    if (!observe) assert.deepEqual(after, before)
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
      if (!observe && await el.evaluate(node => node.matches('.choice-trigger'))) {
        const pseudo = await el.evaluate(node => {
          const s = getComputedStyle(node, '::before')
          return [s.display, s.content, s.borderWidth, s.backgroundImage, s.boxShadow, s.outlineStyle]
        })
        assert.deepEqual(pseudo, ['none', 'none', '0px', 'none', 'none', 'none'])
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
      if (!observe || content !== '[-]') result.markers.push(await marker(el, content))
      await specimen(el)
    }
    await tabTo(page, secondary(page))
    await specimen(secondary(page))
  },
  'desktop/phone': async ({ page, specimen, phone }) => {
    for (const el of [secondary(page), btn(page, 'inspect'), choice(page, 'textbox', 'action field'), page.locator('.choice-trigger'), checkbox(page, 'checked example'), radio(page, 'normal')]) {
      await specimen(el)
      const {width, height} = await el.boundingBox(), min = phone ? 44 : 40
      if (!observe) assert(width >= min && height >= min, `measured ${width}×${height} on ${el}`)
    }
  },
}

// Response shapes from the interaction, bulk, notes and dock checks; no request reaches a running service.
const project = { id: '1'.repeat(32), key: 'UX', name: 'fixture project' }
const author = {name:'fixture', login:null}
const audit = { created_at:now, updated_at:now, created_by:author, updated_by:author }
const arc = { id: '2'.repeat(32), title: 'fixture arc', status: 'active' }
const tickets = [1,2,3].map(number => ({ ...audit, id: String(number).padStart(32,'0'), key:`UX-${number}`, number,
  title:`fixture ticket ${number}`, status:'todo', priority:'none', version:1, labels:['design','ui'], arc, project, body:'', links:[], comment_count:0 }))
const list = (items = []) => ({items,total:items.length,limit:50,offset:0})
const artifact = { id:'ux-artifact-id',name:'ux-route-artifact.bin',mime:'application/octet-stream',kind:'other',size:12,
  sha256:'a'.repeat(64),created_at:now,folder_id:null,raw_url:'/artifacts/api/files/ux-artifact-id/raw',download_url:'/artifacts/api/files/ux-artifact-id/raw?download=1' }
const folder = {id:'ux-folder',name:'ux folder',parent_id:null,created_at:now}
const published = {id:'ux-page-id',title:'reader fixture',url:`${base}/ux-fixture-page.html`,updated_at:now,size:128,file_count:1,version:1,
  subtitle:null,kind:null,tags:[],duration_sec:null,reading_time_min:null,author:null,source_ticket:null,cover_url:null,last_opened_at:null,done_at:null,progress:{section:'proof',media:{clip:45}},series:null}
const activity = {id:1,source:'neenmachine',kind:'ticket_status_changed',title:'fixture ticket changed',url:'/tasks?view=tickets&project=UX&id=UX-1',scope:null,actor:null,occurred_at:now}
const conversation = {id:'example',title:'fixture conversation',updated_at:now,archived_at:null,running:false,preview:'fixture history',pending_approvals:0}
const transcript = Array.from({length:32}, (_, n) => ({id:`fixture-${n}`,role:n%2?'assistant':'user',text:`fixture transcript ${n}`,state:null,tool:null,delivery_id:null}))
const responses = {
  '/api/services': home,
  '/tasks/api/projects': list([{...project,...audit,archived:false,version:1,description:'',ticket_count:3,open_ticket_count:3,doc_count:0,arc_count:1}]),
  '/tasks/api/projects/UX/arcs': list([{...arc,...audit,project,version:1,description:'',progress:{done:0,total:3}}]),
  '/tasks/api/tickets': {items:tickets,next_cursor:null,has_more:false},
  '/tasks/api/tickets/UX-1': tickets[0],
  '/tasks/api/tickets/UX-1/comments': list(),
  '/tasks/api/changes': {items:[],next_cursor:0,has_more:false,reset_required:false},
  '/tasks/api/views': list(),
  '/activity/api/events': {events:[activity],next:null},
  '/activity/api/events/1/detail': {event:activity,error:null,detail:{type:'neenmachine_ticket',url:activity.url,ticket:{...tickets[0],body_truncated:false},change:{type:'status',before:'in_progress',after:'todo'},comments:[],comments_truncated:false}},
  '/activity/api/sources': {sources:[{name:'linear',status:'never',last_polled_at:null},{name:'neenmachine',status:'ok',last_polled_at:now},{name:'github',status:'failed',error:'fixture poll failure',last_polled_at:now}],
    kinds:{github:['pr_opened'],linear:[],neenmachine:['ticket_status_changed']}},
  '/artifacts/api/files': {folders:[folder],path:[],items:[artifact],total:1},
  '/artifacts/api/files?folder=ux-folder': {folders:[],path:[folder],items:[],total:0},
  '/artifacts/api/files/ux-artifact-id': artifact,
  '/artifacts/api/limits': {max_bytes:2000000},
  '/artifacts/api/pages': [published],
  '/artifacts/api/pages/ux-page-id': published,
  '/artifacts/api/page-notes': {notes:[{id:1,page_id:published.id,version:1,section:'proof',media:'clip',at:45,body:'fixture reader note',author:'reader',created_at:now,
    status:'open',resolved_at:null,resolved_by:null,resolved_version:null}],next_after:1,has_more:false,reset_required:false},
  ...Object.fromEntries(['messages','joins','machines','enrollment-tokens'].map(name => [`/relay/api/admin/${name}`,{items:[],next_cursor:null}])),
  '/agent/api/status': {engine:'ready',approval_mode:'auto',host_context:true},
  '/agent/api/approvals': {approvals:[]},
  '/agent/api/conversations': {conversations:[conversation]},
  '/agent/api/conversations/example': {...conversation, messages:transcript, approvals:[], last_event_id:0},
  '/agent/api/conversations/example/audit': {events:[]},
}

async function routeSpecimens({ page, state, phone, specimen, result, sweep, routeState }) {
  const go = async path => {
    try { await page.goto(base + path) }
    catch (error) {
      // Vite can reload the first lazy route while optimizing its dependencies.
      if (!String(error).includes('net::ERR_ABORTED')) throw error
      console.log('retrying interrupted Vite navigation:', path)
      await page.goto(base + path)
    }
  }
  const tap = el => press(el, phone)
  const hover = async el => { if (!phone) await el.hover(); else await el.waitFor() }
  const cases = {
    tasks: async () => {
      await go('/tasks')
      await page.getByText('fixture ticket 1', {exact:true}).waitFor()
      if (phone) {
        const select = page.locator('.tasks-tickets .list-bulk[data-idle] .list-select-mode')
        await select.waitFor()
        await page.locator('.tasks-tickets .list-column').evaluate(el => el.scrollTop = el.scrollHeight)
        await specimen(select, false, ['style.css:1725', '.tasks-tickets .list-bulk[data-idle] .button { background: var(--bg); box-shadow: var(--shadow-pop); }', 'shadow'])
        await sweep()
        await tap(select)
        const pressed = page.locator('.tasks-tickets .list-bulk .list-select-mode')
        await attr(pressed, 'aria-pressed', 'true')
        await specimen(pressed, false, ['style.css:324', '.list-bulk [aria-pressed=true] { background: var(--bg-selected); }', 'background'])
      }
    },
    tags: async () => {
      await go('/tasks?id=UX-1')
      const tags = page.locator('.tasks-controls a.tasks-tag')
      await hover(tags.first())
      await specimen(tags, false, ['style.css:1255–1262', '.tasks-controls a.tasks-tag { border: 1px solid var(--line-control); }', 'border'])
    },
    artifact: async () => {
      await go('/artifacts/ux-artifact-id')
      await tap(btn(page, 'file actions'))
      await tap(choice(page, 'menuitem', 'move to folder'))
      const folder = page.locator(':is(button,a).menu-row').first()
      await hover(folder)
      await specimen(folder, false, !phone && ['style.css:665', ':is(button, a).menu-row:hover:not(:disabled) { background: var(--bg-hover); }', 'background'])
    },
    poll: async () => {
      await go('/activity')
      const poll = page.locator('.poll-status > .button')
      await specimen(poll)
      await hover(poll)
      await specimen(poll, false, !phone && ['synthetic filled hover; base :831 had background:none', '.poll-status .button:hover:not(:disabled) { background: var(--bg-hover); }', 'background'])
    },
    dock: async () => {
      await go('/activity?id=1')
      await tap(page.locator(phone ? '.agent-preview-trigger' : '.agent-shell-trigger'))
      const remove = btn(page, 'remove page context')
      await specimen(remove, false, ['style.css:2006', '.agent-context-chip { background: var(--bg); border: 1px solid var(--line-soft); }', 'wrapper'])
    },
    relay: async () => {
      await go('/relay')
      const selected = page.locator('.relay-views .button.ghost.toggle[aria-pressed=true]')
      await specimen(selected, false, ['style.css:642', '.button.toggle:is([aria-pressed=true], [aria-selected=true]) { background: var(--bg-selected); color: var(--fg); }', 'background'])
      await specimen(selected, false, ['style.css:1119', '.relay-views { border: 1px solid var(--line-control); }', 'wrapper'])
    },
    publish: async () => {
      await go('/pages')
      await tap(btn(page,'publish page'))
      await tap(radio(page,'folder'))
      await tap(choice(page,'combobox','browse folders'))
      await tap(choice(page,'option','ux folder'))
      const crumb = page.locator('.publication-path button')
      await hover(crumb)
      await specimen(crumb, false, !phone && ['style.css:1643', '.publication-path button:hover { background: var(--bg-hover); color: var(--fg); }', 'background'])
      const use = btn(page,'use this folder')
      await specimen(use)
      await tap(use)
      await attr(btn(page,'using this folder'), 'aria-pressed', 'true')
      await specimen(btn(page,'using this folder'))
    },
    notes: async () => {
      await go('/pages/ux-page-id')
      const opener = page.locator('.page-reader-notes')
      await specimen(opener)
      if (phone) await specimen(page.locator('.page-reader-bar .page-reader-open'))
      await tap(opener)
      const chip = page.locator('.page-notes-chip').first()
      await attr(chip,'aria-pressed','true')
      await specimen(chip, false, ['pageReader.css:82', '.page-notes-chip[aria-pressed="true"] { border-color: var(--line-strong); background: var(--bg-selected); color: var(--fg); }', 'background'])
      await tap(chip)
      await attr(chip,'aria-pressed','false')
      await specimen(chip)
    },
    board: async () => {
      await go('/board/fixture')
      await specimen(page.locator('.board-unavailable .button'), false, ['style.css:209–211', '.button { border: 1px solid var(--line-control); background: var(--bg); }', 'border'])
    },
    agent: async () => {
      await go('/agent?id=example')
      const send = btn(page, 'send message')
      const field = page.locator('.agent-compose textarea')
      await specimen(send, false, ['style.css:1903', '.agent-compose > .primary:disabled { background: var(--bg-selected); color: var(--muted); opacity: 1; }', 'background'])
      await field.fill('send fixture message')
      const before = await send.boundingBox()
      await tap(send)
      await page.waitForFunction(() => document.querySelector('.agent-compose > button')?.getAttribute('aria-disabled') === 'true')
      await specimen(send)
      result.agentGeometry = { before, sending:await send.boundingBox() }
      routeState.rejectSend()
      await page.waitForFunction(() => document.querySelector('.agent-compose > button')?.hasAttribute('data-failed'))
      await specimen(send)
      result.agentGeometry.retry = await send.boundingBox()
      if (!observe) assert.deepEqual(result.agentGeometry, {before,sending:before,retry:before})
      if (state !== 'keyboard focus-visible' && state !== 'desktop/phone') return
      const history = page.locator('.agent-history')
      await page.evaluate(() => document.fonts.ready)
      await page.waitForFunction(() => { const el = document.querySelector('.agent-history'); return el && el.scrollTop > 96 })
      await history.evaluate(el => el.scrollTo({top: 0, behavior: 'instant'}))
      const jump = page.locator('.agent-jump')
      await jump.waitFor()
      if (state === 'keyboard focus-visible') {
        await page.keyboard.press('Shift')
        await jump.evaluate(el => el.focus({preventScroll:true, focusVisible:true}))
        assert(await jump.evaluate(el => el.matches(':focus-visible')))
      }
      await specimen(jump, false, ['style.css:2040–2041', '.agent-jump { background: var(--bg); border: 1px solid var(--line-control); }', 'background'])
    },
  }
  for (const name of ({default:['tasks','poll','board'], hover:['artifact','tags','publish'], 'active/pressed':['tasks','notes'], selected:['relay','tasks'],
    'busy/loading':['agent'], 'error/retry':['agent'], 'open/closed':['publish'], 'keyboard focus-visible':['agent'],
    'desktop/phone':['tasks','tags','artifact','poll','dock','relay','publish','notes','agent','board']})[state] || []) {
    await cases[name]()
    await sweep()
  }
}

const results = [], errors = [], forcedSupport = {}
async function capture(browser, state, colorScheme, phone, forced = false) {
  const width = phone ? 390 : 1440, height = phone ? 844 : 900
  const engine = browser.browserType().name()
  const key = `${engine}-${width}x${height}-${forced ? 'forced' : colorScheme}-${state.replaceAll(/[ /]/g,'-')}`
  const result = {engine, width, height, colorScheme, forced, state, specimens:[], sweeps:[], mutations:[]}
  results.push(result)
  const page = await browser.newPage({viewport:{width,height}, colorScheme, hasTouch:phone,isMobile:phone,deviceScaleFactor:1,reducedMotion:'reduce',serviceWorkers:'block',timezoneId:'UTC',locale:'en-US', ...(forced && {forcedColors:'active'})})
  const routeState = {}
  const external = new Set(), fonts = new Set()
  page.setDefaultTimeout(5000)
  try {
    await page.clock.setFixedTime(new Date(now))
    page.on('response', response => {
      if (response.ok() && response.request().resourceType() === 'font') fonts.add(new URL(response.url()).pathname)
    })
    await page.route('**/*', async route => {
      const request = route.request(), {origin, pathname, search} = new URL(request.url())
      if (origin !== base) {external.add(origin); return route.abort()}
      if (pathname === '/ux-fixture-page.html') return route.fulfill({contentType:'text/html',body:'<p>reader fixture</p>'})
      if (!pathname.includes('/api/')) return route.continue()
      if (pathname.endsWith('/events') && pathname.startsWith('/agent/api/')) return route.fulfill({contentType:'text/event-stream',body:': ready\n\n'})
      if (pathname === '/agent/api/messages' && request.method() === 'POST') {
        await new Promise(resolve => { routeState.rejectSend = resolve; page.once('close', resolve) })
        if (page.isClosed()) return
        return route.fulfill({status:409,json:{error:'fixture delivery refused',code:'message_conflict'}})
      }
      const data = (pathname === '/artifacts/api/files' && new URLSearchParams(search).get('folder') === folder.id
        ? responses['/artifacts/api/files?folder=ux-folder'] : responses[pathname+search] ?? responses[pathname])
      if (data && (request.method() === 'GET' || pathname === '/artifacts/api/pages/ux-page-id' && request.method() === 'PATCH')) return route.fulfill({json:data})
      return route.fulfill({status:404,json:{}})
    })
    const specimen = async (el, overlay = false, mutation) => {
      await el.first().waitFor()
      const values = await readControl(el, overlay)
      result.specimens.push({url:page.url().slice(base.length), values})
      assert(values.length)
      if (observe) return
      assert.deepEqual(offenders(values), [])
      if (!mutation) return
      const [rule, css, expected] = mutation
      const tag = await page.addStyleTag({content:css})
      try {
        const violations = offenders(await readControl(el,overlay))
        assert(violations.some(value => value.bad.includes(expected)), `mutation ${rule} did not reproduce ${expected}`)
        result.mutations.push({rule,violations})
      } finally { await tag.evaluate(el => el.remove()) }
      assert.deepEqual(offenders(await readControl(el,overlay)), [])
    }
    const sweep = async () => {
      const values = await sweepPage(page), violations = offenders(values)
      result.sweeps.push({url:page.url().slice(base.length), count:values.length, offenders:violations})
      if (!observe) assert.deepEqual(violations, [])
    }
    const shot = async () => {
      if (result.screenshot || result.status) return
      await page.evaluate(async () => { await document.fonts.ready; await new Promise(resolve => requestAnimationFrame(resolve)) })
      result.screenshot = `${key}.png`
      await page.screenshot({path:join(out,result.screenshot),animations:'disabled',caret:'hide',scale:'css'})
    }
    await page.goto(base + gallery + (state === 'disabled' ? '&disabled' : ''))
    await page.getByRole('heading',{name:'control states'}).waitFor()
    if (forced) assert(await page.evaluate(() => matchMedia('(forced-colors: active)').matches))
    const ctx = {page, state, phone, specimen, result, sweep, shot, routeState}
    await rows[state](ctx)
    await shot()
    if (result.status) return
    await sweep()
    if (!forced) await routeSpecimens(ctx)
    if (state === 'desktop/phone') {
      await page.goto(base)
      await page.getByText('ux-shell-service', {exact:true}).waitFor()
      await page.evaluate(async html => {
        const section = document.createElement('section'); section.id = 'visual'; section.innerHTML = html; document.body.prepend(section)
        await Promise.all(['IBM Plex Sans','JetBrains Mono'].flatMap(family => [400,500].map(weight => document.fonts.load(`${weight} 15px "${family}"`))))
        await document.fonts.ready
      }, probes)
      assert.deepEqual([...fonts].filter(path => /\/(IBM|JetBrains).*\.woff2$/.test(path)).map(path => path.split('/').at(-1)).sort(),
        ['IBMPlexSans-Medium.woff2','IBMPlexSans-Regular.woff2','JetBrainsMono-Medium.woff2','JetBrainsMono-Regular.woff2'])
      result.minimumContrast = await check(page,colorScheme)
      await sweep()
    }
    assert.deepEqual([...external],[])
    result.status = 'captured'
    console.log('captured',key)
  } catch (error) {
    result.status = 'failed'; result.error = String(error)
    errors.push(key); console.error(key, error.message, '\n', page.url(), (await page.locator('body').innerText({timeout:500}).catch(() => '')).slice(0,800))
  } finally { await page.close() }
}

for (const engine of observe ? [chromium] : [chromium, webkit]) {
  const browser = await engine.launch()
  try {
    for (const colorScheme of ['light','dark']) for (const phone of [false,true]) for (const state of Object.keys(rows)) {
      await capture(browser,state,colorScheme,phone)
    }
    if (!observe && engine === chromium) for (const phone of [false,true]) await capture(browser,'forced-colors/high-contrast','light',phone,true)
    if (engine === webkit) {
      const page = await browser.newPage()
      try {
        await page.emulateMedia({forcedColors:'active'})
        forcedSupport.webkit = await page.evaluate(() => matchMedia('(forced-colors: active)').matches) ? 'supported' : 'emulateMedia resolved but the media query did not match'
      } catch (error) { forcedSupport.webkit = String(error) }
      finally { await page.close() }
      console.log('WebKit forced-colors:', forcedSupport.webkit)
      if (forcedSupport.webkit === 'supported') for (const phone of [false,true]) await capture(browser,'forced-colors/high-contrast','light',phone,true)
    }
  } finally { await browser.close() }
}
await writeFile(join(out,'result.json'),JSON.stringify({observe,forcedSupport,results},null,2)+'\n')
assert.deepEqual(errors,[])
assert.equal(results.filter(row => row.status === 'captured').length,observe ? 52 : forcedSupport.webkit === 'supported' ? 116 : 114)
assert.equal(results.filter(row => row.status === 'not available on base').length,observe ? 4 : 0)
