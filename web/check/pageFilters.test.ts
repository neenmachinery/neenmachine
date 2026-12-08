import { expect, test } from 'bun:test'
import { type PageFilters, pageFilters } from '../src/pages/pageFilters'
import type { PageKind, PublishedPage } from '../src/pages/pagesApi'

const page = (id: string, kind: PageKind | null, tags: string[], title = `page ${id}`): PublishedPage => ({
  id, title, url: `https://pages.test:10000/p/${id}/`, updated_at: '2026-12-01T00:00:00Z', size: 1, file_count: 1,
  subtitle: null, kind, tags, duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null,
})

// 12 pages, all five kinds. `notes` is on every page and `solo` on one (no chip); `interactive` is a kind name (no chip).
// Ten tags on two or more pages: eight chips, two in `more`.
const shelf = [
  page('1', 'video', ['notes', 'math', 'algebra', 'graphs', 'interactive']),
  page('2', 'video', ['notes', 'math', 'algebra', 'storage']),
  page('3', 'lesson', ['notes', 'math', 'graphs', 'ops', 'sqlite']),
  page('4', 'lesson', ['notes', 'math', 'ops', 'testing', 'solo']),
  page('5', 'explainer', ['notes', 'math', 'storage', 'typography', 'interactive'], 'Algebra, deliberately'),
  page('6', 'explainer', ['notes', 'graphs', 'ops', 'sqlite']),
  page('7', 'interactive', ['notes', 'algebra', 'testing', 'web']),
  page('8', 'interactive', ['notes', 'storage', 'web', 'typography']),
  page('9', 'report', ['notes', 'ops', 'web', 'zines']),
  page('10', 'report', ['notes', 'graphs', 'zines', 'databases']),
  page('11', null, ['notes', 'databases']),
  page('12', null, ['notes']),
]

const values = (choices: { value: string }[]) => choices.map(choice => choice.value)
const row = (filters: PageFilters) => ({ kinds: values(filters.kinds), chips: values(filters.chips), more: values(filters.more) })

test('pageFilters: every selection and query keeps the same controls, with counts, states and thresholds', () => {
  const at = (library: PublishedPage[], query = '', kind = '', tag = '') => pageFilters(library, { query, kind, tag })
  const base = at(shelf)
  const baseRow = row(base)

  // Visibility thresholds and fixed order.
  const cases: [string, PageFilters, Partial<ReturnType<typeof row>> & { hidden?: string | null; kind?: string; tag?: string }][] = [
    ['shelf: all kinds first, kinds in fixed order, 8 chips by count then name, the rest in more', base, {
      kinds: ['', 'video', 'lesson', 'explainer', 'interactive', 'report'],
      chips: ['math', 'graphs', 'ops', 'algebra', 'storage', 'web', 'databases', 'sqlite'],
      more: ['testing', 'typography', 'zines'], hidden: null }],
    ['one kind: no kind control; a tag on 2 of 3 pages gets a chip', at([page('a', 'lesson', ['x']), page('b', 'lesson', ['x']), page('c', 'lesson', [])]),
      { kinds: [], chips: ['x'], more: [] }],
    ['two kinds: the kind control shows', at([page('a', 'lesson', []), page('b', 'report', [])]), { kinds: ['', 'lesson', 'report'], chips: [] }],
    ['a linked kind no page has filters nothing and adds no control', at([page('a', 'lesson', []), page('b', 'report', [])], '', 'video'),
      { kinds: ['', 'lesson', 'report'], kind: '' }],
    ['with one kind there is no kind control, so a kind link filters nothing', at([page('a', 'lesson', []), page('b', null, [])], '', 'lesson'),
      { kinds: [], kind: '' }],
    ['tags on every page, on one page, or named like a kind get no chip', at([page('a', null, ['all', 'one', 'report']), page('b', null, ['all', 'report'])]),
      { chips: [], more: [] }],
    ['an unknown kind filters nothing', at(shelf, '', 'bogus<b>'), { kind: '' }],
    ['?kind=VIDEO is video', at(shelf, '', 'VIDEO'), { kind: 'video' }],
    ['?tag=MATH is the math chip (tags are stored in lower case)', at(shelf, '', '', ' MATH '), { tag: 'math', chips: baseRow.chips, hidden: null }],
    ['a more tag stays in the menu and shows on the more button; no chip is added', at(shelf, '', '', 'zines'),
      { chips: baseRow.chips, more: baseRow.more, hidden: 'zines' }],
    ['a linked tag with no chip joins the end of the menu', at(shelf, '', '', 'solo'),
      { chips: baseRow.chips, more: [...baseRow.more, 'solo'], hidden: 'solo' }],
    ['a linked tag in a small library makes a one-item menu', at([page('a', null, ['x']), page('b', null, [])], '', '', 'x'),
      { chips: [], more: ['x'], hidden: 'x' }],
  ]
  for (const [name, filters, expected] of cases) {
    const actual = { ...row(filters), hidden: filters.hidden?.value ?? null, kind: filters.kind, tag: filters.tag }
    expect({ name, ...actual }).toMatchObject({ name, ...expected })
  }

  // Counts: each control's count is the size of the result it would show, and it keeps the width of its library count.
  expect(base.kinds.map(choice => [choice.value, choice.count, choice.digits])).toEqual(
    [['', 12, 2], ['video', 2, 1], ['lesson', 2, 1], ['explainer', 2, 1], ['interactive', 2, 1], ['report', 2, 1]])
  expect(base.tagMenu[0]).toMatchObject({ value: '', count: 12, active: true, disabled: false })
  expect(values(base.tagMenu)).toEqual(['', ...baseRow.chips, ...baseRow.more])

  // Every selection a control offers, under every query (including one with no results), keeps the same row, and
  // every control's count, disabled flag, active flag and click target follow the rules.
  const selections = (filters: PageFilters) => [
    ...filters.kinds.map(choice => ({ kind: choice.value, tag: filters.tag })),
    ...[...filters.chips, ...filters.more].map(choice => ({ kind: filters.kind, tag: choice.value })),
  ]
  for (const query of ['', 'algebra', 'zz no match']) {
    for (const start of [{ kind: '', tag: '' }, ...selections(base)]) {
      const filters = at(shelf, query, start.kind, start.tag)
      expect({ query, start, row: row(filters) }).toEqual({ query, start, row: baseRow })
      for (const [group, choices] of [['kind', filters.kinds], ['tag', filters.tagMenu]] as const) {
        for (const choice of choices) {
          const picked = { kind: filters.kind, tag: filters.tag, [group]: choice.value }
          const label = { query, start, group, value: choice.value }
          expect({ ...label, active: choice.active }).toEqual({ ...label, active: filters[group] === choice.value })
          expect({ ...label, count: choice.count }).toEqual({ ...label, count: at(shelf, query, picked.kind, picked.tag).items.length })
          // `all …` is never disabled: it is how a narrow menu clears its filter.
          expect({ ...label, disabled: choice.disabled }).toEqual({ ...label, disabled: choice.value !== '' && !choice.active && choice.count === 0 })
          // A second selection of the same value clears it.
          const once = at(shelf, query, group === 'kind' ? choice.next : filters.kind, group === 'tag' ? choice.next : filters.tag)
          const again = (group === 'kind' ? once.kinds : once.tagMenu).find(next => next.value === choice.value)!
          if (choice.value) expect({ ...label, after: once[group], twice: again.next }).toEqual({ ...label, after: choice.active ? '' : choice.value, twice: choice.active ? choice.value : '' })
        }
      }
    }
  }

  // No results: every control stays, disabled except the active ones and `all …`.
  const none = at(shelf, 'zz no match', 'lesson', 'ops')
  expect(none.items).toEqual([])
  expect([...none.kinds, ...none.tagMenu].filter(choice => !choice.disabled).map(choice => choice.value)).toEqual(['', 'lesson', '', 'ops'])

  // A narrower row has room for fewer chips: the rest move to `more` in the same order, and an active tag past the
  // room shows on the `more` button.
  const narrow = pageFilters(shelf, { query: '', kind: '', tag: 'storage', room: 3 })
  expect({ ...row(narrow), hidden: narrow.hidden?.value }).toEqual({ kinds: baseRow.kinds, chips: baseRow.chips.slice(0, 3),
    more: [...baseRow.chips.slice(3), ...baseRow.more], hidden: 'storage' })
  expect({ spare: values(narrow.spare), overflow: narrow.overflow }).toEqual({ spare: baseRow.chips.slice(3), overflow: true })
  expect(values(narrow.tagMenu)).toEqual(values(base.tagMenu))
})
