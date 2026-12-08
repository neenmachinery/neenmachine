import { pageKinds, type PageKind, type PublishedPage } from './pagesApi'

// One filter control. `count` is the number of results it would show (it follows the search and the other filter);
// `digits` is the width of its library-wide count, so the control keeps one width while counts change. A control
// with no match is disabled in place, except the active one and `all …`, which stay enabled so a filter can always be
// cleared. `next` is the value a click sets: the active control clears.
export type FilterChoice = { value: string; count: number; digits: number; active: boolean; disabled: boolean; next: string }

export type PageFilters = {
  kind: PageKind | ''
  tag: string
  items: PublishedPage[]
  // `all kinds` first, then each kind in a fixed order. Empty when the kind filter is not shown.
  kinds: FilterChoice[]
  // Wide screens: the tag chips (as many as fit, at most `visibleTags`), then the `more` menu. An active tag without a chip (from the menu or a link) is
  // `hidden`; the `more` button shows it, and the menu lists it, so it never adds a chip to the row.
  chips: FilterChoice[]
  more: FilterChoice[]
  hidden: FilterChoice | null
  // The tags that would be chips with full room, past `room`: measured hidden, so the row knows how many fit.
  spare: FilterChoice[]
  // More chip-worthy tags than `visibleTags`, so `more` shows however wide the row is.
  overflow: boolean
  // Narrow screens: one tags menu, `all tags` first, then the chips and the `more` tags in the same order.
  tagMenu: FilterChoice[]
}

export const visibleTags = 8

export const matchesSearch = (page: PublishedPage, query: string) => {
  const needle = query.trim().toLowerCase()
  return [page.title, page.subtitle ?? '', ...page.tags].some(text => text.toLowerCase().includes(needle))
}

// The controls come from the whole library in a fixed order, so choosing a filter or typing a search never adds,
// removes or moves one: only counts and disabled states change. `room` is how many tag chips fit (from the width).
export function pageFilters(library: PublishedPage[], { query, kind: kindParam, tag: tagParam, room = visibleTags }:
  { query: string; kind: string; tag: string; room?: number }): PageFilters {
  // A kind filters only when its control shows: an unknown kind (a typo, an old link) or one no page has filters
  // nothing, so no control has to appear for it. Tags are stored in lower case.
  const libraryKinds = pageKinds.filter(value => library.some(page => page.kind === value))
  const kind = libraryKinds.length >= 2 ? libraryKinds.find(value => value === kindParam.toLowerCase()) ?? '' : ''
  const tag = tagParam.trim().toLowerCase()
  const searched = library.filter(page => matchesSearch(page, query))
  const ofKind = (page: PublishedPage, value = kind) => !value || page.kind === value
  const withTag = (page: PublishedPage, value = tag) => !value || page.tags.includes(value)
  const choice = (value: string, active: boolean, count: number, total: number): FilterChoice =>
    ({ value, count, digits: String(total).length, active, disabled: value !== '' && !active && count === 0, next: active ? '' : value })
  const kindChoice = (value: PageKind | '') => choice(value, value === kind,
    searched.filter(page => ofKind(page, value) && withTag(page)).length, library.filter(page => ofKind(page, value)).length)
  const tagChoice = (value: string) => choice(value, value === tag,
    searched.filter(page => withTag(page, value) && ofKind(page)).length, library.filter(page => withTag(page, value)).length)

  const kinds = libraryKinds.length >= 2 ? (['', ...libraryKinds] as const).map(kindChoice) : []
  // Tags worth a chip: on at least two pages (one page is found by search), not on every page, and not a kind name
  // (the kind filter has it). Most used first, then by name.
  const counts = new Map<string, number>()
  for (const page of library) for (const value of page.tags) counts.set(value, (counts.get(value) ?? 0) + 1)
  const facet = [...counts].filter(([value, count]) => count >= 2 && count < library.length && !(pageKinds as readonly string[]).includes(value))
    .sort(([a, x], [b, y]) => y - x || a.localeCompare(b)).map(([value]) => value)
  const chipTags = facet.slice(0, Math.min(room, visibleTags))
  const moreTags = facet.slice(chipTags.length)
  const hiddenTag = tag && !chipTags.includes(tag) ? tag : ''
  if (hiddenTag && !moreTags.includes(hiddenTag)) moreTags.push(hiddenTag)
  const chips = chipTags.map(tagChoice)
  const more = moreTags.map(tagChoice)
  return {
    kind, tag, kinds, chips, more,
    items: searched.filter(page => ofKind(page) && withTag(page)),
    hidden: more.find(entry => entry.value === hiddenTag) ?? null,
    spare: facet.slice(chipTags.length, visibleTags).map(tagChoice),
    overflow: facet.length > visibleTags,
    tagMenu: chips.length || more.length ? [choice('', !tag, searched.filter(page => ofKind(page)).length, library.length), ...chips, ...more] : [],
  }
}
