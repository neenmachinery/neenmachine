import { pageKinds, type PageKind, type PublishedPage } from './pagesApi'

// One menu option. `count` is the number of results it would show (it follows the search and the other filter). An
// option with no match is disabled in place, except the active one and `all …`, which stay enabled so a filter can
// always be cleared.
export type FilterChoice = { value: string; count: number; active: boolean; disabled: boolean }

export type PageFilters = {
  kind: PageKind | ''
  tag: string
  items: PublishedPage[]
  // The kind menu: `all kinds` first, then each kind in a fixed order. Empty (no menu) when the library has < 2 kinds.
  kinds: FilterChoice[]
  // The tags menu: `all tags` first, then the tags on at least two pages, most used first. Empty (no menu) when fewer
  // than two tags qualify and none is active (one tag is no choice).
  tagMenu: FilterChoice[]
}

const matchesSearch = (page: PublishedPage, query: string) => {
  const needle = query.trim().toLowerCase()
  return [page.title, page.subtitle ?? '', ...page.tags].some(text => text.toLowerCase().includes(needle))
}

// The options come from the whole library in a fixed order, so choosing a filter or typing a search never adds,
// removes or moves one: only counts and disabled states change.
export function pageFilters(library: PublishedPage[], { query, kind: kindParam, tag: tagParam }: { query: string; kind: string; tag: string }): PageFilters {
  // A kind filters only when its menu shows: an unknown kind (a typo, an old link) or one no page has filters
  // nothing, so no option has to appear for it. Tags are stored in lower case.
  const libraryKinds = pageKinds.filter(value => library.some(page => page.kind === value))
  const kind = libraryKinds.length >= 2 ? libraryKinds.find(value => value === kindParam.toLowerCase()) ?? '' : ''
  const tag = tagParam.trim().toLowerCase()
  const searched = library.filter(page => matchesSearch(page, query))
  const ofKind = (page: PublishedPage, value = kind) => !value || page.kind === value
  const withTag = (page: PublishedPage, value = tag) => !value || page.tags.includes(value)
  const choice = (value: string, active: boolean, count: number): FilterChoice =>
    ({ value, count, active, disabled: value !== '' && !active && count === 0 })
  const kindChoice = (value: PageKind | '') => choice(value, value === kind, searched.filter(page => ofKind(page, value) && withTag(page)).length)
  const tagChoice = (value: string) => choice(value, value === tag, searched.filter(page => withTag(page, value) && ofKind(page)).length)

  // Tags worth an option: on at least two pages (one page is found by search), not on every page, and not a kind
  // name (the kind menu has it). Most used first, then by name. An active tag without an option (from a link) joins
  // the end, so it shows and can be cleared.
  const counts = new Map<string, number>()
  for (const page of library) for (const value of page.tags) counts.set(value, (counts.get(value) ?? 0) + 1)
  const tags = [...counts].filter(([value, count]) => count >= 2 && count < library.length && !(pageKinds as readonly string[]).includes(value))
    .sort(([a, x], [b, y]) => y - x || a.localeCompare(b)).map(([value]) => value)
  if (tag && !tags.includes(tag)) tags.push(tag)
  return {
    kind, tag,
    items: searched.filter(page => ofKind(page) && withTag(page)),
    kinds: libraryKinds.length >= 2 ? (['', ...libraryKinds] as const).map(kindChoice) : [],
    tagMenu: tags.length >= 2 || tag ? [tagChoice(''), ...tags.map(tagChoice)] : [],
  }
}
