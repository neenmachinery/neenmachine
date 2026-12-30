import { expect, test } from 'bun:test'
import { agoText, untilText } from '../src/Time'

const now = Date.parse('2026-12-30T12:00:00Z')
const at = (minutes: number) => new Date(now + minutes * 60_000)

test('past times read as ago and a small future skew stays "just now"', () => {
  expect(agoText(at(-0.5), now)).toBe('just now')
  expect(agoText(at(5), now)).toBe('just now')
  expect(agoText(at(-52), now)).toBe('52 min ago')
  expect(agoText(at(-11 * 60), now)).toBe('11 h ago')
  expect(agoText(at(-3 * 24 * 60), now)).toBe('3 d ago')
})

test('future times read as "in", never "just now"', () => {
  expect(untilText(at(52), now)).toBe('in 52 min')
  expect(untilText(at(0.5), now)).toBe('in 1 min')
  expect(untilText(at(11 * 60), now)).toBe('in 11 h')
  expect(untilText(at(3 * 24 * 60), now)).toBe('in 3 d')
  expect(untilText(at(30 * 24 * 60), now)).toMatch(/^on /)
  expect(untilText(at(-1), now)).toBe('now')
})
