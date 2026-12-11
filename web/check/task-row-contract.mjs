import assert from 'node:assert/strict'

// Browser expectations for linked ListDetail task rows, independent of the product CSS.
export const taskRowMinimum = coarse => coarse ? 44 : 40

const currentAttribute = 'aria-current'
const done = 'M3 8.5 6.5 12 13 4.5'
const chevron = 'M6 3.5 10.5 8 6 12.5'

export function taskRowState({ current = false, picked = false } = {}) {
  return {
    row: { 'data-current': current ? 'true' : null, 'data-picked': picked ? 'true' : null },
    link: { [currentAttribute]: current ? 'true' : null, 'aria-description': picked ? 'selected' : null },
    markers: [...picked ? [done] : [], ...current ? [chevron] : []],
  }
}

export function currentTaskRow(page, link) {
  return link.and(page.locator(`[${currentAttribute}="true"]`))
}

export async function assertTaskRowState(link, state) {
  const expected = taskRowState(state)
  const row = link.locator('..')
  for (const [locator, attrs] of [[row, expected.row], [link, expected.link]]) {
    for (const [name, value] of Object.entries(attrs)) assert.equal(await locator.getAttribute(name), value, name)
  }
  const markers = await link.locator(':scope > span[aria-hidden="true"] > svg:visible > path').evaluateAll(paths =>
    paths.map(path => path.getAttribute('d')).sort())
  assert.deepEqual(markers, expected.markers, 'visible non-color row markers')
}
