import { expect, test } from 'bun:test'
import { readdir, readFile } from 'node:fs/promises'
import { interactionGeometryViolations } from '../check/interaction-css.mjs'

const declaration = (value: string) => `.sidebar nav a { ${value} }`

test('migrated interactions cannot own target or focus geometry outside primitive styles', async () => {
  const source = new URL('../src/', import.meta.url)
  const stylesheets = (await readdir(source)).filter((name) => name.endsWith('.css'))
  const violations = (await Promise.all(stylesheets.map(async (name) =>
    interactionGeometryViolations(await readFile(new URL(name, source), 'utf8'), `src/${name}`)
  ))).flat()
  expect(violations).toEqual([])
})

test.each([
  ['direct class', '.brand'],
  ['direct data attribute', '[data-ui="button"]'],
  ['class inside :is', ':is(.brand)'],
  ['descendant inside :where', ':where(.sidebar nav a)'],
  ['data attribute inside descendant :is', '.shell :is([data-ui="button"])'],
  ['class inside nested functional selectors', ':is(:where(.brand))'],
])('recognizes migrated selectors in %s', (_, selector) => {
  expect(interactionGeometryViolations(`${selector} { height: 1px }`)).toHaveLength(1)
})

test('keeps legacy option row geometry page-owned', async () => {
  const css = await readFile(new URL('../src/style.css', import.meta.url), 'utf8')
  expect(css).toContain('min-height: var(--menu-row, 28px);\n  padding: 4px 8px;')
  expect(css).toContain('.menu-row { --menu-row: var(--target); }')
  expect(interactionGeometryViolations('.option { min-height: 28px; padding: 4px 8px }')).toEqual([])
})

test.each([
  'height: 40px',
  'min-height: var(--target)',
  'width: calc(100% - 1rem)',
  'min-width: max(40px, 2rem)',
  'padding: 0 8px',
  'padding-inline: clamp(4px, 1vw, 8px)',
  'outline: var(--ring-width) solid var(--accent)',
  'outline-offset: calc(var(--ring-width) * -1)',
  'overflow: hidden',
  'overflow-x: auto',
  'overflow: var(--interactive-overflow)',
])('rejects forbidden declaration regardless of value spelling: %s', (value) => {
  expect(interactionGeometryViolations(declaration(value))).toHaveLength(1)
})

test('allows primitive ownership and non-clipping overflow', async () => {
  const css = await readFile(new URL('../src/primitives.css', import.meta.url), 'utf8')
  expect(interactionGeometryViolations(css, 'src/primitives.css')).toEqual([])
  expect(interactionGeometryViolations('.palette-input { overflow: visible; overflow-wrap: anywhere; color: black }')).toEqual([])
})
