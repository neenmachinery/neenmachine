import type { PageMatch } from './pagesApi'

// A search snippet shows in two lines at most: the text before its first marked word is cut to at most `lead` wide
// (in em, as it renders), so that word always shows, however wide the characters before it are (CJK, emoji). The cut
// keeps whole graphemes (an accent stays on its letter, a flag keeps its pair) and starts at a word when one starts in
// the first half of the kept width, after a `…`. The word joiner keeps a line from breaking after the `…` alone, which
// would cost a whole line of a narrow card. Text only.
const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' })

export function nearHit(parts: PageMatch['snippet'], width: (text: string) => number, lead: number): PageMatch['snippet'] {
  const first = parts.findIndex(part => part.hit)
  if (first <= 0) return parts
  const before = [...graphemes.segment(parts.slice(0, first).map(part => part.text).join(''))].map(({ segment }) => segment)
  // Whole graphemes from the end while they fit; `at` is the first one kept.
  let at = before.length
  let used = 0
  while (at > 0 && used + width(before[at - 1]) <= lead) used += width(before[--at])
  if (at === 0) return parts
  const kept = before.slice(at)
  // The first word start (a space, then a non-space) within the first half of the kept width, in the same unit.
  let start = 0
  for (let i = 0, from = 0; i < kept.length - 1 && from < lead / 2; from += width(kept[i++])) {
    if (/^\s+$/.test(kept[i]) && !/^\s+$/.test(kept[i + 1])) { start = i + 1; break }
  }
  return [{ text: `…\u2060${kept.slice(start).join('')}`, hit: false }, ...parts.slice(first)]
}
