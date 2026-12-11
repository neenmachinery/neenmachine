import assert from 'node:assert/strict'
import { test } from 'node:test'
import { taskRowMinimum, taskRowState } from './task-row-contract.mjs'

const done = 'M3 8.5 6.5 12 13 4.5'
const chevron = 'M6 3.5 10.5 8 6 12.5'

test('linked task row expectations by state and pointer', () => {
  for (const [name, state, current, picked, description, markers] of [
    ['plain', {}, null, null, null, []],
    ['current', { current: true }, 'true', null, null, [chevron]],
    ['picked', { picked: true }, null, 'true', 'selected', [done]],
    ['current and picked', { current: true, picked: true }, 'true', 'true', 'selected', [done, chevron]],
  ]) {
    assert.deepEqual(taskRowState(state), {
      row: { 'data-current': current, 'data-picked': picked },
      link: { 'aria-current': current, 'aria-description': description },
      markers,
    }, name)
  }
  for (const [coarse, minimum] of [[false, 40], [true, 44]]) {
    assert.equal(taskRowMinimum(coarse), minimum, coarse ? 'coarse target' : 'fine row height')
  }
})
