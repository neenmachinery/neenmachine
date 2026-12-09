import { pageKinds, type PageHit, type PageKind, type PageMatch, type PublishedPage } from './pagesApi'

// One menu option. `count` is the number of results it would show (it follows the search and the other filter). An
// option with no match is disabled in place, except the active one and `all …`, which stay enabled so a filter can
// always be cleared.
export type FilterChoice = { value: string; count: number; active: boolean; disabled: boolean }

// Reading state: never opened, opened and not done, or marked done.
export const pageStatuses = ['unread', 'reading', 'done'] as const
export type PageStatus = typeof pageStatuses[number]
export const pageStatus = (page: PublishedPage): PageStatus => page.done_at ? 'done' : page.last_opened_at ? 'reading' : 'unread'

// The Continue shelf: up to three pages being read, last opened first, with only the last opened part of a series
// (stepping through a series opens each part; the series card already leads there). A series whose last opened part
// is done is not offered: the parts stepped through on the way are not being read.
export const continueShelf = (library: PublishedPage[]) => library.filter(page => page.last_opened_at)
  .sort((a, b) => b.last_opened_at!.localeCompare(a.last_opened_at!))
  .filter((page, at, opened) => !page.series || opened.findIndex(other => other.series?.slug === page.series!.slug) === at)
  .filter(page => !page.done_at).slice(0, 3)

// A series: the live pages that share a page.json series slug, by position. A revoked page has left the library, so
// part numbers count only live parts and previous and next skip it.
const inSeriesOrder = (a: PublishedPage, b: PublishedPage) => a.series!.position - b.series!.position || a.id.localeCompare(b.id)
export const seriesParts = (library: PublishedPage[], slug: string) => library.filter(page => page.series?.slug === slug).sort(inSeriesOrder)

// A series' one title, wherever it shows or is searched: its lowest-position live part's, as parts may disagree.
export const seriesTitle = (parts: PublishedPage[]) => parts[0].series!.title
const seriesTitles = (library: PublishedPage[]) => {
  const titles = new Map<string, string>()
  for (const page of library.filter(page => page.series).sort(inSeriesOrder)) if (!titles.has(page.series!.slug)) titles.set(page.series!.slug, page.series!.title)
  return titles
}

// The Series shelf: one entry per series with at least two live parts. Series in progress first, then those not
// started, then finished ones, so a narrow shelf's first slots go to what is being read. In progress: the newest open of
// any part first; library order within the others (a series where its newest part is). It opens the first part not
// done, or the first part once all are done.
export type SeriesEntry = { slug: string; title: string; parts: PublishedPage[]; done: number; next: PublishedPage }
const shelfRank = ({ parts, done }: SeriesEntry) => done === parts.length ? 2 : done || parts.some(page => page.last_opened_at) ? 0 : 1
// ISO times sort as text.
const lastOpened = ({ parts }: SeriesEntry) => parts.reduce((last, page) => page.last_opened_at && page.last_opened_at > last ? page.last_opened_at : last, '')
export const seriesShelf = (library: PublishedPage[]): SeriesEntry[] =>
  [...new Set(library.flatMap(page => page.series ? [page.series.slug] : []))].map(slug => seriesParts(library, slug))
    .filter(parts => parts.length >= 2).map(parts => ({
      slug: parts[0].series!.slug, title: seriesTitle(parts), parts,
      done: parts.filter(page => page.done_at).length, next: parts.find(page => !page.done_at) ?? parts[0],
    })).sort((a, b) => shelfRank(a) - shelfRank(b) || (shelfRank(a) ? 0 : lastOpened(b).localeCompare(lastOpened(a))))

export type PageFilters = {
  kind: PageKind | ''
  tag: string
  status: PageStatus | ''
  items: PublishedPage[]
  // The text search's hits the local search did not find, in its order, that pass the other filters: the library's
  // copy of each page (its current reading state), with the match.
  hits: { page: PublishedPage; match: PageMatch }[]
  // The kind menu: `all kinds` first, then each kind in a fixed order. Empty (no menu) when the library has < 2 kinds.
  kinds: FilterChoice[]
  // The tags menu: `all tags` first, then the tags on at least two pages, most used first. Empty (no menu) when fewer
  // than two tags qualify and none is active (one tag is no choice).
  tagMenu: FilterChoice[]
  // The status menu: `all statuses`, then unread, reading, done. Empty (no menu) while every page has one status and
  // none is active.
  statusMenu: FilterChoice[]
}

// A search matches a page's title, subtitle, tags, or its series' title, so a series' name finds all its parts.
const matchesSearch = (page: PublishedPage, query: string, series: string) => {
  const needle = query.trim().toLowerCase()
  return [page.title, page.subtitle ?? '', ...page.tags, series].some(text => text.toLowerCase().includes(needle))
}

// A search that matches a series' title lists the parts it found together, in position order, where the first of them is.
const seriesTogether = (items: PublishedPage[], query: string, titles: Map<string, string>) => {
  const needle = query.trim().toLowerCase()
  const slug = (page: PublishedPage) => needle && page.series && titles.get(page.series.slug)!.toLowerCase().includes(needle) ? page.series.slug : ''
  const listed = new Set<string>()
  return items.flatMap(page => {
    const series = slug(page)
    if (!series) return [page]
    if (listed.has(series)) return []
    listed.add(series)
    return items.filter(part => part.series?.slug === series).sort(inSeriesOrder)
  })
}

// The options come from the whole library in a fixed order, so choosing a filter or typing a search never adds,
// removes or moves one: only counts and disabled states change. `text`: the text search's answer for this query; its
// pages count as found, in the menus too.
export function pageFilters(library: PublishedPage[], { query, kind: kindParam, tag: tagParam, status: statusParam }: { query: string; kind: string; tag: string; status: string }, text: PageHit[] = []): PageFilters {
  // A kind filters only when its menu shows: an unknown kind (a typo, an old link) or one no page has filters
  // nothing, so no option has to appear for it. Tags are stored in lower case.
  const libraryKinds = pageKinds.filter(value => library.some(page => page.kind === value))
  const kind = libraryKinds.length >= 2 ? libraryKinds.find(value => value === kindParam.toLowerCase()) ?? '' : ''
  const tag = tagParam.trim().toLowerCase()
  const status = pageStatuses.find(value => value === statusParam.toLowerCase()) ?? ''
  const titles = seriesTitles(library)
  const local = library.filter(page => matchesSearch(page, query, page.series ? titles.get(page.series.slug)! : ''))
  const localIds = new Set(local.map(page => page.id))
  const byId = new Map(library.map(page => [page.id, page]))
  const textOnly = text.flatMap(({ id, match }) => !localIds.has(id) && byId.has(id) ? [{ page: byId.get(id)!, match }] : [])
  const searched = [...local, ...textOnly.map(({ page }) => page)]
  const ofKind = (page: PublishedPage, value = kind) => !value || page.kind === value
  const withTag = (page: PublishedPage, value = tag) => !value || page.tags.includes(value)
  const inStatus = (page: PublishedPage, value = status) => !value || pageStatus(page) === value
  const choice = (value: string, active: boolean, count: number): FilterChoice =>
    ({ value, count, active, disabled: value !== '' && !active && count === 0 })
  const kindChoice = (value: PageKind | '') => choice(value, value === kind, searched.filter(page => ofKind(page, value) && withTag(page) && inStatus(page)).length)
  const tagChoice = (value: string) => choice(value, value === tag, searched.filter(page => withTag(page, value) && ofKind(page) && inStatus(page)).length)
  const statusChoice = (value: PageStatus | '') => choice(value, value === status, searched.filter(page => inStatus(page, value) && ofKind(page) && withTag(page)).length)
  const statuses = new Set(library.map(pageStatus))

  // Tags worth an option: on at least two pages (one page is found by search), not on every page, and not a kind
  // name (the kind menu has it). Most used first, then by name. An active tag without an option (from a link) joins
  // the end, so it shows and can be cleared.
  const counts = new Map<string, number>()
  for (const page of library) for (const value of page.tags) counts.set(value, (counts.get(value) ?? 0) + 1)
  const tags = [...counts].filter(([value, count]) => count >= 2 && count < library.length && !(pageKinds as readonly string[]).includes(value))
    .sort(([a, x], [b, y]) => y - x || a.localeCompare(b)).map(([value]) => value)
  if (tag && !tags.includes(tag)) tags.push(tag)
  return {
    kind, tag, status,
    items: seriesTogether(local.filter(page => ofKind(page) && withTag(page) && inStatus(page)), query, titles),
    hits: textOnly.filter(({ page }) => ofKind(page) && withTag(page) && inStatus(page)),
    kinds: libraryKinds.length >= 2 ? (['', ...libraryKinds] as const).map(kindChoice) : [],
    tagMenu: tags.length >= 2 || tag ? [tagChoice(''), ...tags.map(tagChoice)] : [],
    statusMenu: statuses.size >= 2 || status ? (['', ...pageStatuses] as const).map(statusChoice) : [],
  }
}
