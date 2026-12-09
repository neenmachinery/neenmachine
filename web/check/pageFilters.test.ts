import { expect, test } from 'bun:test'
import { continueShelf, type PageFilters, pageFilters, type PageStatus, seriesShelf } from '../src/pages/pageFilters'
import type { PageKind, PublishedPage } from '../src/pages/pagesApi'

// `opened` is the day of December the page was last opened; a done page was opened on the 1st.
const page = (id: string, kind: PageKind | null, tags: string[], title = `page ${id}`, status: PageStatus = 'unread', opened = 1): PublishedPage => ({
  id, title, url: `https://pages.test:10000/p/${id}/`, updated_at: '2026-12-01T00:00:00Z', size: 1, file_count: 1, version: 1,
  subtitle: null, kind, tags, duration_sec: null, reading_time_min: null, author: null, source_ticket: null, cover_url: null,
  last_opened_at: status === 'unread' ? null : `2026-12-${String(opened).padStart(2, '0')}T00:00:00Z`,
  done_at: status === 'done' ? '2026-12-02T00:00:00Z' : null, progress: null, series: null,
})

// 12 pages, all five kinds. `notes` is on every page and `solo` on one (no option); `interactive` is a kind name (no
// option). Eleven tags on two or more pages. Two pages done, four being read, the rest unread.
const shelf = [
  page('1', 'video', ['notes', 'math', 'algebra', 'graphs', 'interactive'], 'page 1', 'done'),
  page('2', 'video', ['notes', 'math', 'algebra', 'storage'], 'page 2', 'done'),
  page('3', 'lesson', ['notes', 'math', 'graphs', 'ops', 'sqlite'], 'page 3', 'reading', 3),
  page('4', 'lesson', ['notes', 'math', 'ops', 'testing', 'solo'], 'page 4', 'reading', 7),
  page('5', 'explainer', ['notes', 'math', 'storage', 'typography', 'interactive'], 'Algebra, deliberately', 'reading', 5),
  page('6', 'explainer', ['notes', 'graphs', 'ops', 'sqlite'], 'page 6', 'reading', 4),
  page('7', 'interactive', ['notes', 'algebra', 'testing', 'web']),
  page('8', 'interactive', ['notes', 'storage', 'web', 'typography']),
  page('9', 'report', ['notes', 'ops', 'web', 'zines']),
  page('10', 'report', ['notes', 'graphs', 'zines', 'databases']),
  page('11', null, ['notes', 'databases']),
  page('12', null, ['notes']),
]

const values = (choices: { value: string }[]) => choices.map(choice => choice.value)
const menus = (filters: PageFilters) => ({ kinds: values(filters.kinds), tags: values(filters.tagMenu), statuses: values(filters.statusMenu) })

test('pageFilters: every selection and query keeps the same options, with counts, states and thresholds', () => {
  const at = (library: PublishedPage[], query = '', kind = '', tag = '', status = '') => pageFilters(library, { query, kind, tag, status })
  const base = at(shelf)
  const baseMenus = menus(base)

  // Visibility thresholds and fixed order.
  const cases: [string, PageFilters, Partial<ReturnType<typeof menus>> & { kind?: string; tag?: string; status?: string }][] = [
    ['shelf: `all` first, kinds and statuses in fixed order, tags by count then name', base, {
      kinds: ['', 'video', 'lesson', 'explainer', 'interactive', 'report'],
      tags: ['', 'math', 'graphs', 'ops', 'algebra', 'storage', 'web', 'databases', 'sqlite', 'testing', 'typography', 'zines'],
      statuses: ['', 'unread', 'reading', 'done'] }],
    ['every page unread: no status menu', at([page('a', null, []), page('b', null, [])]), { statuses: [] }],
    ['one page opened: all three statuses show', at([page('a', null, [], 'a', 'reading'), page('b', null, [])]), { statuses: ['', 'unread', 'reading', 'done'] }],
    ['a linked status makes a menu to clear it, even when every page has one status', at([page('a', null, [])], '', '', '', 'done'),
      { statuses: ['', 'unread', 'reading', 'done'], status: 'done' }],
    ['?status=READING is reading; an unknown status filters nothing', at(shelf, '', '', '', 'READING'), { status: 'reading' }],
    ['an unknown status filters nothing', at(shelf, '', '', '', 'archived'), { status: '' }],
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
    expect({ name, ...menus(filters), kind: filters.kind, tag: filters.tag, status: filters.status }).toMatchObject({ name, ...expected })
  }

  // Counts: each option's count is the size of the result it would show.
  expect(base.kinds.map(choice => [choice.value, choice.count])).toEqual(
    [['', 12], ['video', 2], ['lesson', 2], ['explainer', 2], ['interactive', 2], ['report', 2]])
  expect(base.tagMenu[0]).toMatchObject({ value: '', count: 12, active: true, disabled: false })
  expect(base.statusMenu.map(choice => [choice.value, choice.count])).toEqual([['', 12], ['unread', 6], ['reading', 4], ['done', 2]])
  expect(at(shelf, '', '', '', 'done').items.map(item => item.id)).toEqual(['1', '2'])

  // Every selection a menu offers, under every query (including one with no results), keeps the same options, and
  // every option's count, disabled flag and active flag follow the rules.
  const selections = [
    ...base.kinds.map(choice => ({ kind: choice.value, tag: '', status: '' })),
    ...base.tagMenu.map(choice => ({ kind: '', tag: choice.value, status: '' })),
    ...base.statusMenu.map(choice => ({ kind: '', tag: '', status: choice.value })),
    { kind: 'lesson', tag: 'ops', status: 'reading' },
  ]
  for (const query of ['', 'algebra', 'zz no match']) {
    for (const start of [{ kind: '', tag: '', status: '' }, ...selections]) {
      const filters = at(shelf, query, start.kind, start.tag, start.status)
      expect({ query, start, menus: menus(filters) }).toEqual({ query, start, menus: baseMenus })
      for (const [group, choices] of [['kind', filters.kinds], ['tag', filters.tagMenu], ['status', filters.statusMenu]] as const) {
        for (const choice of choices) {
          const picked = { kind: filters.kind, tag: filters.tag, status: filters.status, [group]: choice.value }
          const label = { query, start, group, value: choice.value }
          expect({ ...label, active: choice.active }).toEqual({ ...label, active: filters[group] === choice.value })
          expect({ ...label, count: choice.count }).toEqual({ ...label, count: at(shelf, query, picked.kind, picked.tag, picked.status).items.length })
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

test('continueShelf: up to three pages being read, last opened first; none without one', () => {
  expect(continueShelf(shelf).map(item => item.id)).toEqual(['4', '5', '6'])
  expect(continueShelf([page('a', null, []), page('b', null, [], 'b', 'done')])).toEqual([])
})

test('series: one title per series, its name finds every part, and Continue keeps one part per series', () => {
  const part = (id: string, position: number, title: string, status: PageStatus = 'unread', opened = 1, slug = 'la'): PublishedPage =>
    ({ ...page(id, 'lesson', [], `part ${id}`, status, opened), series: { slug, title, position } })
  // Parts disagree on the title: the lowest-position live part's wins everywhere.
  const library = [part('c', 3, 'Linear algebra, renamed', 'reading', 9), part('a', 1, 'Linear algebra', 'done'), part('b', 2, 'LA', 'reading', 8),
    page('x', 'report', [], 'week 49', 'reading', 7), part('solo', 1, 'Graphs', 'unread', 1, 'graphs')]
  const [entry] = seriesShelf(library)
  expect(seriesShelf(library).length).toBe(1)
  expect([entry.title, entry.parts.map(page => page.id), entry.done, entry.next.id]).toEqual(['Linear algebra', ['a', 'b', 'c'], 1, 'b'])
  const found = (query: string) => pageFilters(library, { query, kind: '', tag: '', status: '' }).items.map(page => page.id).sort()
  expect(found('linear algebra')).toEqual(['a', 'b', 'c'])
  // Only the series' one title matches, not another part's own copy of it.
  expect(found('renamed')).toEqual([])
  expect(found('graphs')).toEqual(['solo'])
  expect(continueShelf(library).map(page => page.id)).toEqual(['c', 'x'])
  // Its last opened part done: the series leaves Continue, not falling back to a part stepped through on the way.
  expect(continueShelf(library.map(page => page.id === 'c' ? { ...page, done_at: '2026-12-10T00:00:00Z' } : page)).map(page => page.id)).toEqual(['x'])
  // The shelf: in progress first, the series opened most recently first among them (not library order); then unread; then all done.
  const shelfOf = (...parts: PublishedPage[]) => seriesShelf(parts).map(entry => entry.slug)
  expect(shelfOf(part('n1', 1, 'New', 'reading', 5, 'new'), part('n2', 2, 'New', 'unread', 1, 'new'), part('u1', 1, 'Unread', 'unread', 1, 'unread'),
    part('u2', 2, 'Unread', 'unread', 1, 'unread'), part('d1', 1, 'Done', 'done', 1, 'done'), part('d2', 2, 'Done', 'done', 1, 'done'), ...library))
    .toEqual(['la', 'new', 'unread', 'done'])
})

test('search: a match on a series title lists its parts together in position order, where the first one found is', () => {
  const part = (id: string, position: number): PublishedPage => ({ ...page(id, 'lesson', []), series: { slug: 'la', title: 'Linear algebra', position } })
  // Library order is newest first: the last part comes first, and another page that matches sits between the parts.
  const library = [page('p', null, [], 'plain'), part('c', 3), page('x', null, [], 'linear algebra notes'), part('a', 1), part('b', 2)]
  const found = (query: string) => pageFilters(library, { query, kind: '', tag: '', status: '' }).items.map(page => page.id)
  expect(found('linear algebra')).toEqual(['a', 'b', 'c', 'x'])
  // A search that matches the parts' own titles only keeps library order.
  expect(found('page')).toEqual(['c', 'a', 'b'])
})
