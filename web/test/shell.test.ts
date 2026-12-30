import { expect, test } from 'bun:test'
import { spawnSync } from 'node:child_process'
import { navMatches, paletteOptions, shouldCloseSiteMenu, ticketKey } from '../src/AppShell'
import { boardBlockedChords, shortcuts, type Shortcut } from '../src/shortcuts'
import { shellQuote } from '../src/pages/artifactCommands'

test('shellQuote makes any filename one inert shell word', () => {
  expect(shellQuote("a'b")).toBe(`'a'\\''b'`)
  for (const name of ["a'b; rm -rf ~", '$(touch pwned)`id`', "'", '', 'x\ny', '-o', 'résumé *.pdf']) {
    const out = spawnSync('sh', ['-c', `printf %s ${shellQuote(name)}`], { encoding: 'utf8' })
    expect(out.stdout).toBe(name)
  }
})

test('the app registers one agent page at the internal route', async () => {
  const source = await Bun.file(new URL('../src/main.tsx', import.meta.url)).text()
  const pages = /const pages: Page\[\] = \[([\s\S]*?)\n\]/.exec(source)?.[1] ?? ''
  const agentPaths = [...pages.matchAll(/\{ path: '([^']+)', name: 'agent'/g)].map((match) => match[1])
  expect(agentPaths).toEqual(['/agent'])
})

const pages = [{ path: '/', name: 'home' }, { path: '/activity', name: 'activity' }, { path: '/artifacts', name: 'artifacts' }, { path: '/health', name: 'machine health' }, { path: '/relay', name: 'relay' }]

test('the palette lists only pages for empty text and filters them by name or path', () => {
  expect(paletteOptions(pages, '  ').map((option) => option.value)).toEqual(['/', '/activity', '/artifacts', '/health', '/relay'])
  expect(paletteOptions(pages, 'ART').filter((option) => !option.value.includes('?')).map((option) => option.value)).toEqual(['/artifacts'])
  expect(paletteOptions(pages, '/re').filter((option) => !option.value.includes('?')).map((option) => option.value)).toEqual(['/relay'])
})

test('palette search handoffs name their scope and keep the exact trimmed text', () => {
  const text = ' a&b #1 ü+? '
  const handoffs = paletteOptions(pages, text).slice(-5)
  expect(handoffs.every(option => option.action)).toBe(true)
  const [pageSearch, activity, artifacts, documents, tasks] = handoffs.map((option) => new URL(option.value, 'http://x'))
  expect(pageSearch.pathname).toBe('/pages')
  expect([...pageSearch.searchParams]).toEqual([['q', 'a&b #1 ü+?']])
  expect(activity.pathname).toBe('/activity')
  expect([...activity.searchParams]).toEqual([['q', 'a&b #1 ü+?']])
  expect(artifacts.pathname).toBe('/artifacts')
  expect([...artifacts.searchParams]).toEqual([['q', 'a&b #1 ü+?'], ['everywhere', '1']])
  expect(documents.pathname).toBe('/documents')
  expect([...documents.searchParams]).toEqual([['q', 'a&b #1 ü+?']])
  expect(tasks.pathname).toBe('/tasks')
  expect([...tasks.searchParams]).toEqual([['q', 'a&b #1 ü+?']])
})

test('the palette offers boards and published pages by title, then a search of pages', () => {
  const published = [{ id: 'a b', title: 'Manim spike' }, { id: 'c', title: 'graph theory' }]
  const boards = [{ id: 'b/1', title: 'manim storyboard' }, { id: 'b2', title: 'roadmap' }]
  const options = paletteOptions(pages, ' manim ', { published, boards }).map((option) => [option.value, option.label])
  expect(options.slice(0, 3)).toEqual([['/board/b%2F1', 'manim storyboard'], ['/pages/a%20b', 'Manim spike'], ['/pages?q=manim', 'search pages for “manim”']])
})

test('a ticket key is a project key, a dash and a number; anything else is not', () => {
  for (const [text, key] of [['NM-12', 'NM-12'], [' nm-7 ', 'NM-7'], ['Ab3-1', 'AB3-1'], ['abcdefghij-999999999', 'ABCDEFGHIJ-999999999']]) expect(ticketKey(text)).toBe(key)
  for (const text of ['', 'NM', 'NM-', '-12', 'N-12', '1NM-12', 'NM-0', 'NM-012', 'NM-1x', 'NM 12', 'NM--12', 'NM-12-3', 'abcdefghijk-1', 'NM-1234567890', 'nm_x-1', 'ÜM-1', 'NM-１'])
    expect(ticketKey(text)).toBeNull()
})

test('a typed ticket key is the first row and opens that ticket in all tickets', () => {
  const [first] = paletteOptions(pages, ' nm-12 ')
  expect([first.value, first.label, first.hint]).toEqual(['/tasks?view=tickets&id=NM-12', 'open ticket NM-12', undefined])
  expect(paletteOptions(pages, 'NM 12').some((option) => option.label.startsWith('open ticket'))).toBe(false)
})

// Every compared key has an owner; blocked canvas chords are not advertised as help.
// Tab, Home, End and Space are the standard keys of menus, tabs and the resize handle; `=` is `+` without shift.
test('every bound key is in the shortcut table', () => {
  const { readdirSync, readFileSync } = require('node:fs') as typeof import('node:fs')
  const dir = new URL('../src/', import.meta.url).pathname
  const files = readdirSync(dir, { recursive: true }).map(String).filter((name) => /\.tsx?$/.test(name))
  const bound = new Set<string>()
  for (const name of files) {
    const text = readFileSync(dir + name, 'utf8')
    for (const [, , key] of text.matchAll(/\bkey\s*[!=]=?=\s*(['"])(.+?)\1/g)) bound.add(key)
    // Key lists: `['a', "b"].includes(event.key)`.
    for (const [, list] of text.matchAll(/\[([^[\]]*)\]\.includes\(event\.key\)/g)) {
      for (const [, , key] of list.matchAll(/(['"])(.+?)\1/g)) bound.add(key)
    }
    // Key maps: `{ j: 1, ArrowDown: 1 }[event.key]`, and a named record looked up with `[event.key]`.
    const maps = [...text.matchAll(/\{([^{}]*)\}\[event\.key\]/g)].map((match) => match[1])
    for (const [, record] of text.matchAll(/(\w+)\[event\.key\]/g)) {
      const body = new RegExp(`const ${record}\\b[^=]*=([\\s\\S]*?)\\n\\s*const `).exec(text)
      if (body) maps.push(body[1])
    }
    for (const map of maps) for (const [, key] of map.matchAll(/(?:^|[{,]\s*)'?([^\s':,{}]+)'?:/g)) bound.add(key)
  }
  // The scan still finds the handlers it guards.
  for (const key of ['j', 'Escape', 'Enter', 'ArrowLeft', '+', '0']) expect(bound).toContain(key)
  const documented = new Set([...Object.values(shortcuts).flatMap((group) => Object.values(group).flatMap((shortcut) => shortcut.keys)), 'Tab', 'Home', 'End', ' ', '='])
  const blocked = new Set(boardBlockedChords.map(chord => chord.key.toLowerCase()))
  // Raw comparisons must use the help table. A blocked key may only be read through the chord list,
  // not a separate literal in a canvas handler; the rest of the app can use the same key in another scope.
  expect([...bound].filter((key) => !documented.has(key))).toEqual([])
  const boardSource = readFileSync(`${dir}pages/board.tsx`, 'utf8')
  expect([...boardSource.matchAll(/\bkey\s*[!=]=?=\s*(['"])(.+?)\1/g)]
    .map(([, , key]) => key).filter(key => blocked.has(key.toLowerCase()))).toEqual([])
  // SearchField owns bare slash only on pages that mount that field, not on Board's canvas.
  const { search: _pageSearch, ...global } = shortcuts.everywhere
  const canvasHelp: Shortcut[] = [...Object.values(global), ...Object.values(shortcuts.board)]
  const chords = boardBlockedChords.map(({ key, mod, shift, alt }) => `${Boolean(mod)}:${Boolean(alt)}:${shift ?? '*'}:${key.toLowerCase()}`)
  expect(new Set(chords).size).toBe(chords.length)
  expect(boardBlockedChords.filter(chord => canvasHelp.some(help =>
    Boolean(help.mod) === Boolean(chord.mod) && !chord.alt && chord.shift !== true &&
    help.keys.some(key => key.toLowerCase() === chord.key.toLowerCase())))).toEqual([])
})

test('navMatches keeps exact / matching and prefix matching for detail routes', () => {
  expect(navMatches('/', '/')).toBe(true)
  expect(navMatches('/', '/board')).toBe(false)
  expect(navMatches('/board', '/board')).toBe(true)
  expect(navMatches('/board', '/board/abc123')).toBe(true)
  expect(navMatches('/board', '/board/trash')).toBe(true)
  expect(navMatches('/board', '/boards')).toBe(false)
  expect(navMatches('/artifacts', '/artifacts/file-1')).toBe(true)
  expect(navMatches('/pages', '/pages/page-1')).toBe(true)
  expect(navMatches('/documents', '/documents')).toBe(true)
})

test('shouldCloseSiteMenu ignores settlement of an already-pending token and closes on new route or desktop resize', () => {
  const dest = (pathname: string) => ({ pathname, search: '', hash: '', state: null, key: 'k' })
  const opened = { token: 4, pathname: '/board' }
  // Settlement of the navigation that predated opening keeps the same token: menu stays open.
  expect(shouldCloseSiteMenu(opened, { token: 4, destination: dest('/board') }, false)).toBe(false)
  // Same-pathname query/search write after opening does not close the menu.
  expect(shouldCloseSiteMenu(opened, { token: 5, destination: dest('/board') }, false)).toBe(false)
  // A new route navigation after opening closes the menu.
  expect(shouldCloseSiteMenu(opened, { token: 5, destination: dest('/activity') }, false)).toBe(true)
  // Crossing to desktop width always closes the phone menu.
  expect(shouldCloseSiteMenu(opened, { token: 4, destination: dest('/board') }, true)).toBe(true)
  expect(shouldCloseSiteMenu(null, { token: 4, destination: dest('/board') }, false)).toBe(false)
})
