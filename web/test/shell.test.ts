import { expect, test } from 'bun:test'
import { spawnSync } from 'node:child_process'
import { paletteOptions } from '../src/AppShell'
import { shellQuote } from '../src/pages/artifacts'

test('shellQuote makes any filename one inert shell word', () => {
  expect(shellQuote("a'b")).toBe(`'a'\\''b'`)
  for (const name of ["a'b; rm -rf ~", '$(touch pwned)`id`', "'", '', 'x\ny', '-o', 'résumé *.pdf']) {
    const out = spawnSync('sh', ['-c', `printf %s ${shellQuote(name)}`], { encoding: 'utf8' })
    expect(out.stdout).toBe(name)
  }
})

const pages = [{ path: '/', name: 'home' }, { path: '/activity', name: 'activity' }, { path: '/artifacts', name: 'artifacts' }, { path: '/hello', name: 'hello' }]

test('the palette lists only pages for empty text and filters them by name or path', () => {
  expect(paletteOptions(pages, '  ').map((option) => option.value)).toEqual(['/', '/activity', '/artifacts', '/hello'])
  expect(paletteOptions(pages, 'ART').filter((option) => option.group === 'pages').map((option) => option.value)).toEqual(['/artifacts'])
  expect(paletteOptions(pages, '/he').filter((option) => option.group === 'pages').map((option) => option.value)).toEqual(['/hello'])
})

test('palette searches hand the exact trimmed text to activity and artifacts everywhere', () => {
  const text = ' a&b #1 ü+? '
  const [activity, artifacts] = paletteOptions(pages, text).filter((option) => option.group === 'actions').map((option) => new URL(option.value, 'http://x'))
  expect(activity.pathname).toBe('/activity')
  expect([...activity.searchParams]).toEqual([['q', 'a&b #1 ü+?']])
  expect(artifacts.pathname).toBe('/artifacts')
  expect([...artifacts.searchParams]).toEqual([['q', 'a&b #1 ü+?'], ['everywhere', '1']])
})
