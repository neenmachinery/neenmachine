import { expect, test } from 'bun:test'
import { nearHit } from '../src/pages/pageSnippet'

// A fixed-width model of the page font: CJK and emoji are 1em, everything else .5em. Enough to see whether the cut
// follows width and keeps graphemes whole; the browser measures the real font.
const wide = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Extended_Pictographic}\p{Regional_Indicator}]/u
const width = (text: string) => [...text].reduce((sum, char) => sum + (wide.test(char) ? 1 : /\p{M}/u.test(char) ? 0 : .5), 0)
const hit = { text: 'zsword', hit: true }
const lead = (before: string) => nearHit([{ text: before, hit: false }, hit], width, 16)[0].text
const kept = (before: string) => lead(before).replace('…\u2060', '')

test('a lead that fits stays whole; a mark at the start or no mark at all is unchanged', () => {
  expect(lead('short lead ')).toBe('short lead ')
  const start = [hit, { text: ' after', hit: false }]
  expect(nearHit(start, width, 16)).toBe(start)
  const none = [{ text: 'no hit '.repeat(20), hit: false }]
  expect(nearHit(none, width, 16)).toBe(none)
})

test('the lead is cut by width: a CJK lead keeps half the characters a Latin one does', () => {
  const cjk = kept('東京タワーの夜景はとても綺麗です。週末には多くの観光客が訪れます。展望台からの眺めは素晴らしいです ')
  expect(width(cjk)).toBeLessThanOrEqual(16)
  expect([...cjk].length).toBeLessThanOrEqual(16)
  const latin = kept('x'.repeat(80))
  expect(latin).toHaveLength(32)
  const emoji = kept('🎉'.repeat(40) + ' ')
  expect(width(emoji)).toBeLessThanOrEqual(16)
})

test('the cut keeps graphemes whole: no lone accent, flags stay paired', () => {
  // A trailing letter puts an odd count of code points before the hit, so a cut by code points lands inside a pair.
  const accents = kept(`${'e\u0301'.repeat(60)}a`)
  expect(/^\p{M}/u.test(accents)).toBe(false)
  expect(accents.normalize('NFC')).toBe(`${'é'.repeat(31)}a`)
  const flags = kept(`${'🇨🇦🇫🇷'.repeat(20)}a`)
  // Every flag is a whole pair of regional indicators, in its original order.
  const pairs = [...new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(flags.slice(0, -1))].map(({ segment }) => segment)
  expect(pairs.every(pair => pair === '🇨🇦' || pair === '🇫🇷')).toBe(true)
  expect(pairs.every(pair => [...pair].length === 2)).toBe(true)
})

test('the cut starts at a word that starts in the first half of the kept width, counted in width', () => {
  // 30 x's, then words: the kept 32 half-em characters start inside the x run; the first word start is past it.
  expect(kept(`${'x'.repeat(30)} alpha beta gamma delta`)).toBe('alpha beta gamma delta')
  // A word start only in the second half of the window: the cut stays where the width put it.
  expect(kept(`${'y'.repeat(60)} end`)).toBe(`${'y'.repeat(28)} end`)
  // Wide characters: the window and the word start use the same width. A space after 3 CJK (3em of 16) starts the cut;
  // a space after 13 (13em) is in the second half and does not.
  expect(kept(`${'語'.repeat(30)} ${'か'.repeat(12)}`)).toBe('か'.repeat(12))
  expect(kept(`${'語'.repeat(30)} かな`)).toBe(`${'語'.repeat(13)} かな`)
})
