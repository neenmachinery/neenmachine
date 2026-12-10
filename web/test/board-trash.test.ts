import { afterAll, beforeAll, expect, test } from 'bun:test'
import { useGlobals } from './globals'
import { dispatch, pressGlobals } from './press-window'
import { actsOnOnePress } from '../src/onePress'
import { rowSettle } from '../src/pages/boardTrash'

useGlobals(pressGlobals)
// onePress listens from its first guard on (an earlier file may have loaded it without a window).
let unguard = () => {}
beforeAll(() => { unguard = actsOnOnePress({ localName: 'div', contains: () => false } as unknown as Element)! })
afterAll(() => unguard())

// A row action: one tap trashes or restores its row, the row leaves, and the next row's same button moves into place.
// A tap is a pointerdown, a pointerup and a click at `at` ms; a key is a click with detail 0. onePress sees each event
// first (window capture), then the list's settle (document capture).
let clock = 0
const noop = () => {}
function press(settle: ReturnType<typeof rowSettle>, target: object, at: number, detail = 1, x = 0) {
  const timeStamp = clock + at
  if (detail) {
    dispatch('pointerdown', { target, timeStamp, clientX: x, clientY: 0, preventDefault: noop, stopPropagation: noop })
    dispatch('pointerup', { target, timeStamp })
  }
  let dropped = false
  const click = { target, detail, timeStamp, preventDefault: noop, stopPropagation: () => { dropped = true }, stopImmediatePropagation: noop }
  dispatch('click', click)
  settle.click(click as unknown as MouseEvent)
  return !dropped
}

const control = { closest: () => control }
// `apart`: the second tap is on another row's control, that many px below the first (0: the row that moved up).
function rows(gap: number, { leaves = true, detail = 1, inside = true, on = control as object, apart = 0 } = {}) {
  clock += 100_000
  const settle = rowSettle(() => ({ contains: () => inside }) as unknown as Element)
  const acted: number[] = []
  for (const [row, at] of [[1, 1000], [2, 1000 + gap]]) {
    if (!press(settle, row === 2 && apart ? { closest: () => control } : on, at, detail, row === 2 ? apart : 0)) continue
    acted.push(row)
    if (leaves) settle.left() // the request finished before the second tap: the row leaves at once
  }
  return acted
}

test('a double tap on a row action acts on one row, not on the row that moved under it', () => {
  expect(rows(120)).toEqual([1])
  expect(rows(450)).toEqual([1])
})

test('a deliberate second tap after the double-press window acts on the next row', () => {
  expect(rows(550)).toEqual([1, 2])
})

// Restoring one board, then another further down (NM-196).
test('a tap on another row at another spot acts, even after a row left', () => {
  expect(rows(300, { apart: 40 })).toEqual([1, 2])
})

test('a double tap acts twice when no row left in between', () => {
  expect(rows(120, { leaves: false })).toEqual([1, 2])
})

// Keys are not a double tap: focus moved to the next row's control as its row left, so Enter acts on what is focused.
test('a key on the next row acts', () => {
  expect(rows(120, { detail: 0 })).toEqual([1, 2])
})

test('clicks outside the list or off its links and buttons are never dropped', () => {
  expect(rows(120, { inside: false })).toEqual([1, 2]) // the undo notice, outside the list
  expect(rows(120, { on: { closest: () => null } })).toEqual([1, 2]) // row text, not an action
})
