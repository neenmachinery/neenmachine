import { expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'

const css = readFileSync(new URL('../src/style.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
const blocks = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, selector, body]) => ({ selector: selector.trim(), body }))
const targetOwner = blocks.find(({ selector }) => selector.startsWith(':is(.button, .input, .select'))

test('one shared owner defines target size and focus-ring geometry', () => {
  expect(targetOwner?.body).toContain('min-width: var(--control)')
  expect(targetOwner?.body).toContain('min-height: var(--control)')
  for (const selector of ['.crumbs a', '.finder-crumb a', '.tasks-tag', '.published-url', '.publish-limits > summary']) {
    expect(targetOwner?.selector, `${selector} must use the shared interaction owner`).toContain(selector)
  }

  const root = blocks.find(({ selector }) => selector === ':root')?.body ?? ''
  expect(root).toContain('--focus-space: calc(var(--focus-ring-width) + var(--focus-ring-offset))')
  expect(blocks.find(({ selector }) => selector === ':focus-visible')?.body).toContain('outline: var(--focus-ring-width) solid var(--accent)')
})

test('page rules cannot override target size, focus outlines, or shared list ring space', () => {
  const pageTargetOverrides = blocks.filter(({ selector, body }) =>
    selector !== targetOwner?.selector && /(artifacts|finder|pages|publication|relay|tasks|activity|home)/.test(selector) &&
    /(?:min-)?(?:width|height):\s*var\(--(?:control|target-(?:pointer|touch))\)/.test(body),
  )
  expect(pageTargetOverrides.map(({ selector }) => selector), 'page target overrides').toEqual([])

  const outlineOwners = blocks.filter(({ body }) => /(?:^|;)\s*outline(?:-offset)?:/.test(body)).map(({ selector }) => selector)
  expect(outlineOwners, 'focus outline owners').toEqual([
    ':focus-visible',
    '.row > a:focus-visible',
    '.row:has(> a:focus-visible)',
    '.segmented label:has(:focus-visible)',
  ])

  const listPadding = blocks.filter(({ selector, body }) => selector.includes('.list-column') && /(?:^|;)\s*padding:/.test(body))
  expect(listPadding.map(({ selector, body }) => [selector, body.match(/padding:\s*([^;]+)/)?.[1]])).toEqual([
    ['.list-column', 'var(--focus-space)'],
  ])
})
