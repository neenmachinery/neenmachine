import { expect, test } from 'bun:test'
import { spawnSync } from 'node:child_process'
import { paletteKey, paletteOptions } from '../src/AppShell'
import { shellQuote } from '../src/pages/artifacts'

test('shellQuote makes any filename one inert shell word', () => {
  expect(shellQuote("a'b")).toBe(`'a'\\''b'`)
  for (const name of ["a'b; rm -rf ~", '$(touch pwned)`id`', "'", '', 'x\ny', '-o', 'résumé *.pdf']) {
    const out = spawnSync('sh', ['-c', `printf %s ${shellQuote(name)}`], { encoding: 'utf8' })
    expect(out.stdout).toBe(name)
  }
})

const pages = [{ path: '/', name: 'home' }, { path: '/activity', name: 'activity' }, { path: '/artifacts', name: 'artifacts' }, { path: '/tts', name: 'tts' }]

test('the palette lists only pages for empty text and filters them by name or path', () => {
  expect(paletteOptions(pages, '  ').map((option) => option.value)).toEqual(['/', '/activity', '/artifacts', '/tts'])
  expect(paletteOptions(pages, 'ART').filter((option) => option.group === 'pages').map((option) => option.value)).toEqual(['/artifacts'])
  expect(paletteOptions(pages, '/tt').filter((option) => option.group === 'pages').map((option) => option.value)).toEqual(['/tts'])
})

test('palette searches hand the exact trimmed text to activity and artifacts everywhere', () => {
  const text = ' a&b #1 ü+? '
  const [activity, artifacts] = paletteOptions(pages, text).filter((option) => option.group === 'actions').map((option) => new URL(option.value, 'http://x'))
  expect(activity.pathname).toBe('/activity')
  expect([...activity.searchParams]).toEqual([['q', 'a&b #1 ü+?']])
  expect(artifacts.pathname).toBe('/artifacts')
  expect([...artifacts.searchParams]).toEqual([['q', 'a&b #1 ü+?'], ['everywhere', '1']])
})

test('⌘K or ctrl+K opens the palette, with no other modifier', () => {
  const key = (key: string, mods: Partial<Record<'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey', boolean>>) =>
    paletteKey({ key, metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, ...mods })
  expect(key('k', { metaKey: true })).toBe(true)
  expect(key('K', { ctrlKey: true })).toBe(true)
  expect(key('k', {})).toBe(false)
  expect(key('k', { metaKey: true, shiftKey: true })).toBe(false)
  expect(key('k', { ctrlKey: true, altKey: true })).toBe(false)
  expect(key('j', { metaKey: true })).toBe(false)
})
