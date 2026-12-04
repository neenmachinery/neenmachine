import { expect, test } from 'bun:test'
import { selectRows, type SelectionGesture } from '../src/listSelection'

const row = (id: string, kind?: 'toggle' | 'range'): SelectionGesture => ({ type: 'row', id, [kind ?? 'toggle']: !!kind })
const arrow = (from: string, step: -1 | 1): SelectionGesture => ({ type: 'arrow', from, step })
const cases: [string, SelectionGesture, string, string | null, string, string, string | null][] = [
  ['click replaces', row('b'), 'abcd', 'a', 'ac', 'b', 'b'],
  ['toggle adds', row('b', 'toggle'), 'abcd', 'a', 'a', 'ab', 'b'],
  ['toggle removes', row('b', 'toggle'), 'abcd', 'a', 'ab', 'a', 'b'],
  ['shift click uses current order', row('d', 'range'), 'acdb', 'a', 'a', 'acd', 'a'],
  ['shift down extends', arrow('b', 1), 'abcd', 'a', 'ab', 'abc', 'a'],
  ['shift up extends', arrow('c', -1), 'abcd', 'd', 'cd', 'bcd', 'd'],
  ['shift up shrinks', arrow('c', -1), 'abcd', 'a', 'abc', 'ab', 'a'],
  ['filtered anchor falls back to focus', arrow('b', 1), 'bcd', 'a', 'a', 'bc', 'a'],
  ['restored anchor uses its new position', row('d', 'range'), 'badc', 'a', 'bc', 'ad', 'a'],
  ['loaded only, deduplicated', { type: 'loaded' }, 'abbc', null, 'z', 'abc', null],
  ['clear resets the anchor', { type: 'clear' }, 'abcd', 'a', 'ab', '', null],
]

test.each(cases)('%s', (_, gesture, order, anchor, ids, expected, nextAnchor) => {
  const state = { anchor, ids: new Set(ids) }
  expect(selectRows(state, [...order], gesture)).toEqual({ ids: new Set(expected), anchor: nextAnchor })
  expect([...state.ids].join('')).toBe(ids)
})
