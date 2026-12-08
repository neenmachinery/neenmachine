import { expect, test } from 'bun:test'
import { type PageFilters, pageFilters } from '../src/pages/pageFilters'
import type { PageKind, PublishedPage } from '../src/pages/pagesApi'

const page = (id: string, kind: PageKind | null, tags: string[], title = `page ${id}`): PublishedPage => ({
  id, title, url: `https://pages.test:10000/p/${id}/`, updated_at: '2026-12-01T00:00:00Z', size: 1, file_count: 1,
  subtitle: null, kind, tags, duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null,
})

// 12 pages, all five kinds. `notes` is on every page and `solo` on one (no option); `interactive` is a kind name (no
// option). Eleven tags on two or more pages.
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
const menus = (filters: PageFilters) => ({ kinds: values(filters.kinds), tags: values(filters.tagMenu) })

test('pageFilters: every selection and query keeps the same options, with counts, states and thresholds', () => {
  const at = (library: PublishedPage[], query = '', kind = '', tag = '') => pageFilters(library, { query, kind, tag })
  const base = at(shelf)
  const baseMenus = menus(base)

  // Visibility thresholds and fixed order.
  const cases: [string, PageFilters, Partial<ReturnType<typeof menus>> & { kind?: string; tag?: string }][] = [
    ['shelf: `all` first, kinds in fixed order, tags by count then name', base, {
      kinds: ['', 'video', 'lesson', 'explainer', 'interactive', 'report'],
      tags: ['', 'math', 'graphs', 'ops', 'algebra', 'storage', 'web', 'databases', 'sqlite', 'testing', 'typography', 'zines'] }],
    ['one kind: no kind menu; tags on 2 of 4 pages get options', at([page('a', 'lesson', ['x', 'y']), page('b', 'lesson', ['x', 'y']), page('c', 'lesson', []), page('d', 'lesson', [])]),
      { kinds: [], tags: ['', 'x', 'y'] }],
    ['a single qualifying tag is no choice: no tags menu', at([page('a', 'lesson', ['x']), page('b', 'lesson', ['x']), page('c', 'lesson', [])]),
      { kinds: [], tags: [] }],
    ['two kinds: the kind menu shows; no shared tag: no tags menu', at([page('a', 'lesson', []), page('b', 'report', [])]), { kinds: ['', 'lesson', 'report'], tags: [] }],
    ['a linked kind no page has filters nothing and adds no option', at([page('a', 'lesson', []), page('b', 'report', [])], '', 'video'),
      { kinds: ['', 'lesson', 'report'], kind: '' }],
    ['with one kind there is no kind menu, so a kind link filters nothing', at([page('a', 'lesson', []), page('b', null, [])], '', 'lesson'),
      { kinds: [], kind: '' }],
    ['tags on every page, on one page, or named like a kind get no option', at([page('a', null, ['all', 'one', 'report']), page('b', null, ['all', 'report'])]),
      { tags: [] }],
    ['an unknown kind filters nothing', at(shelf, '', 'bogus<b>'), { kind: '' }],
    ['?kind=VIDEO is video', at(shelf, '', 'VIDEO'), { kind: 'video' }],
    ['?tag=MATH is math (tags are stored in lower case)', at(shelf, '', '', ' MATH '), { tag: 'math', tags: baseMenus.tags }],
    ['a linked tag with no option joins the end of the menu', at(shelf, '', '', 'solo'), { tags: [...baseMenus.tags, 'solo'], tag: 'solo' }],
    ['a linked tag in a small library makes a menu to clear it', at([page('a', null, ['x']), page('b', null, [])], '', '', 'x'), { tags: ['', 'x'] }],
  ]
  for (const [name, filters, expected] of cases) {
    expect({ name, ...menus(filters), kind: filters.kind, tag: filters.tag }).toMatchObject({ name, ...expected })
  }

  // Counts: each option's count is the size of the result it would show.
  expect(base.kinds.map(choice => [choice.value, choice.count])).toEqual(
    [['', 12], ['video', 2], ['lesson', 2], ['explainer', 2], ['interactive', 2], ['report', 2]])
  expect(base.tagMenu[0]).toMatchObject({ value: '', count: 12, active: true, disabled: false })

  // Every selection a menu offers, under every query (including one with no results), keeps the same options, and
  // every option's count, disabled flag and active flag follow the rules.
  const selections = [
    ...base.kinds.map(choice => ({ kind: choice.value, tag: '' })),
    ...base.tagMenu.map(choice => ({ kind: '', tag: choice.value })),
  ]
  for (const query of ['', 'algebra', 'zz no match']) {
    for (const start of [{ kind: '', tag: '' }, ...selections]) {
      const filters = at(shelf, query, start.kind, start.tag)
      expect({ query, start, menus: menus(filters) }).toEqual({ query, start, menus: baseMenus })
      for (const [group, choices] of [['kind', filters.kinds], ['tag', filters.tagMenu]] as const) {
        for (const choice of choices) {
          const picked = { kind: filters.kind, tag: filters.tag, [group]: choice.value }
          const label = { query, start, group, value: choice.value }
          expect({ ...label, active: choice.active }).toEqual({ ...label, active: filters[group] === choice.value })
          expect({ ...label, count: choice.count }).toEqual({ ...label, count: at(shelf, query, picked.kind, picked.tag).items.length })
          // `all …` is never disabled: picking it clears the filter.
          expect({ ...label, disabled: choice.disabled }).toEqual({ ...label, disabled: choice.value !== '' && !choice.active && choice.count === 0 })
        }
      }
    }
  }

  // No results: every option stays, disabled except the active ones and `all …`; picking `all …` clears.
  const none = at(shelf, 'zz no match', 'lesson', 'ops')
  expect(none.items).toEqual([])
  expect([...none.kinds, ...none.tagMenu].filter(choice => !choice.disabled).map(choice => choice.value)).toEqual(['', 'lesson', '', 'ops'])
  expect({ kind: at(shelf, 'zz no match', '', 'ops').kind, tag: at(shelf, 'zz no match', 'lesson', '').tag }).toEqual({ kind: '', tag: '' })
})
