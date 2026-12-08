import { expect, test } from 'bun:test'
import { rowSettle } from '../src/pages/boardTrash'

// A row action: one tap trashes or restores its row, the row leaves, and the next row's same button moves into place.
function rows(gapMs: number) {
  let clock = 0
  const list = { contains: () => true }
  const settle = rowSettle(() => list as unknown as Element, () => clock)
  const button = { closest: () => button }
  const acted: number[] = []
  const tap = (row: number) => {
    let dropped = false
    settle.click({ target: button as unknown as Element, preventDefault() {}, stopPropagation() { dropped = true } })
    if (dropped) return
    acted.push(row)
    settle.left() // the request finished before the second tap: the row leaves at once
  }
  tap(1)
  clock += gapMs
  tap(2)
  return acted
}

test('a double tap on a row action acts on one row, not on the row that moved under it', () => {
  expect(rows(120)).toEqual([1])
  expect(rows(399)).toEqual([1])
})

test('a deliberate second tap after the double-tap gap acts on the next row', () => {
  expect(rows(400)).toEqual([1, 2])
})

test('clicks outside the list or off its links and buttons are never dropped', () => {
  let clock = 0
  let inside = false
  const settle = rowSettle(() => ({ contains: () => inside }) as unknown as Element, () => clock)
  settle.left()
  const stopped = (closest: unknown) => {
    let dropped = false
    settle.click({ target: { closest: () => closest } as unknown as Element, preventDefault() {}, stopPropagation() { dropped = true } })
    return dropped
  }
  expect(stopped({})).toBe(false) // the undo notice, outside the list
  inside = true
  expect(stopped(null)).toBe(false) // row text, not an action
  expect(stopped({})).toBe(true)
  clock += 400
  expect(stopped({})).toBe(false)
})
