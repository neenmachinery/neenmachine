import { type MouseEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { Link, replace, type LoaderFunctionArgs, useLocation, useNavigate } from 'react-router'
import { openDialog } from '../Dialog'
import { store, stored } from '../storage'
import { Ago } from '../Time'
import { type ParamChanges, setUrlParams, useUrlParams, useUrlSearch } from '../urlParams'
import { Button, focusLanding, Glyph, holdsFocus, ignoreHotkey, PageHeader, SearchField, Segmented, Select } from '../ui'
import { continueShelf, type FilterChoice, pageFilters, type SeriesEntry, seriesShelf } from './pageFilters'
import { Publication } from './pagePublication'
import { nearHit } from './pageSnippet'
import { keptPublication } from './publicationDraft'
import { clock, pageLink, type PageMatch, type PublishedPage } from './pagesApi'
import { libraryFocus, maxTextQuery, pagesOffline, readerState, usePages, useTextSearch, useUnsavedOpens, type LibraryState, type TextSearch } from './pagesQuery'
// The reader's styles come with the library, so a tap before the idle prefetch finishes does not wait on them.

// Old links opened a page in a side panel with `?id=`; the reader at /pages/:id is the only way to open one now.
// The old entry is replaced, so back from the reader does not land on it and redirect again.
export function loader({ request }: LoaderFunctionArgs) {
  const id = new URL(request.url).searchParams.get('id')
  return id ? replace(pageLink(id)) : null
}

type View = 'cards' | 'list'
const viewKey = 'nm:pages:view'
const navKeys = ['j', 'k', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight']

// The video's length, or "8 min read" for a text page.
function length({ duration_sec: seconds, reading_time_min: minutes }: PublishedPage) {
  if (seconds !== null) return clock(seconds)
  return minutes === null ? null : `${minutes} min read`
}

// Why a page matched in its text: the server's plain text parts as text nodes, the matched words marked, and the
// caption's time for a caption hit (the page opens at its start; it does not seek).
// Library and shelf cards share tracks; a single track puts the cover beside the text.
const cardGrid = "@container/page-cards m-0 grid list-none gap-y-[28px] grid-cols-[repeat(auto-fill,minmax(16.5rem,1fr))] gap-x-[20px] [@media(max-width:700px)]:gap-y-[20px]"
const tileGrid = "m-0 grid list-none gap-y-[8px] grid-cols-[repeat(auto-fill,minmax(16.5rem,1fr))] gap-x-[20px] p-0 [&>li]:grid"
const cardLayout = "flex flex-col gap-[2px] rounded-float text-inherit no-underline focus-visible:outline-2 focus-visible:outline-fg focus-visible:outline-offset-4 hover:[&_.page-cover]:border-line-strong hover:[&_.page-card-title]:underline hover:[&_.page-card-title]:decoration-line-strong hover:[&_.page-card-title]:underline-offset-[.2em] [@container_page-cards_(width<calc(33rem+20px))]:grid [@container_page-cards_(width<calc(33rem+20px))]:grid-cols-[8.5rem_minmax(0,1fr)] [@container_page-cards_(width<calc(33rem+20px))]:auto-rows-min [@container_page-cards_(width<calc(33rem+20px))]:gap-x-[12px] [@container_page-cards_(width<calc(33rem+20px))]:[&>:not(.page-cover,.page-stack)]:col-start-2 [@container_page-cards_(width<calc(33rem+20px))]:[&_:is(.page-cover,.page-stack)]:[grid-row:1/span_4] [@container_page-cards_(width<calc(33rem+20px))]:[&_.page-cover]:m-0"
const cardCover = "page-cover relative mb-[8px] block aspect-video overflow-hidden rounded-panel border border-line-soft bg-canvas"
const cardPadding = "px-(--spacing-gutter) pt-[8px] pb-[40px]"
const rowList = "rows pt-[4px] border-t border-line-soft [&+.pages-text]:mt-[16px] [&_.row-title]:flex-[0_1_auto] [@media(max-width:700px)]:[&_.row-title]:whitespace-normal [@media(max-width:700px)]:[&_.row-title]:wrap-anywhere"
const metaLine = "flex flex-wrap gap-x-[13px] overflow-hidden font-mono text-[12px]/[18px] whitespace-nowrap text-muted [&>*+*]:relative [&>:not(.page-done)+*]:before:absolute [&>:not(.page-done)+*]:before:start-[-9px] [&>:not(.page-done)+*]:before:content-['·']"

function Snippet({ match }: { match: PageMatch }) {
  return <span className="line-clamp-2 wrap-anywhere whitespace-normal text-[13px]/[1.4] font-normal text-muted [&_mark]:rounded-control [&_mark]:bg-[color-mix(in_srgb,var(--color-fg)_18%,transparent)] [&_mark]:text-fg">{match.at !== null && <><span className="me-[4px] text-muted tabular-nums">caption {clock(match.at)}</span>{' '}</>}
    {nearHit(match.snippet, emWidth, lead).map((part, at) => part.hit ? <mark key={at}>{part.text}</mark> : part.text)}</span>
}

// A text's rendered width in em of the page font, so the snippet's lead is cut by width and not by character count.
let ruler: CanvasRenderingContext2D | null = null
function emWidth(text: string) {
  if (!ruler) {
    ruler = document.createElement('canvas').getContext('2d')!
    ruler.font = `100px ${getComputedStyle(document.body).fontFamily}`
  }
  return ruler.measureText(text).width / 100
}
// About one line of the narrowest snippet (a phone card's text column, ~17em), so the first mark starts by line 2.
const lead = 16

function Cover({ page }: { page: PublishedPage }) {
  const [failed, setFailed] = useState(false)
  // The title is the link's name, so the cover adds nothing for a screen reader. A tone per kind tells fallbacks apart.
  return <span className={`${cardCover} data-[kind=video]:[--kind-tone:#c2410c] data-[kind=lesson]:[--kind-tone:#15803d] data-[kind=explainer]:[--kind-tone:#1d4ed8] data-[kind=interactive]:[--kind-tone:#7e22ce] data-[kind=report]:[--kind-tone:#0f766e] dark:data-[kind=video]:[--kind-tone:#fb923c] dark:data-[kind=lesson]:[--kind-tone:#4ade80] dark:data-[kind=explainer]:[--kind-tone:#60a5fa] dark:data-[kind=interactive]:[--kind-tone:#c084fc] dark:data-[kind=report]:[--kind-tone:#2dd4bf] [&:not([data-kind=page]):has(>.page-cover-fallback)]:bg-[color-mix(in_srgb,var(--kind-tone)_9%,var(--color-canvas))]`} data-kind={page.kind ?? 'page'}>{page.cover_url && !failed
    ? <img className="block size-full object-cover" src={page.cover_url} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />
    : <span className="page-cover-fallback grid h-full place-content-center text-[color:var(--kind-tone,var(--color-muted))] [&_.glyph]:size-[28px]"><Glyph name={page.kind ?? 'page'} /></span>}</span>
}

// `part`: the page's place among its series' live parts, when the series has at least two.
type Part = { n: number; m: number }

function Meta({ page, part, row }: { page: PublishedPage; part?: Part; row?: boolean }) {
  const time = length(page)
  return <span className={`${metaLine} ${row ? "flex-nowrap pl-[12px] [@media(max-width:700px)]:[&>:not(:last-child,.page-done,.page-part)]:hidden [@media(max-width:700px)]:[&:not(:has(.page-part))>:last-child]:before:content-none" : "mt-[2px]"}`}>{page.done_at && <span className="page-done relative -me-[8px] inline-flex items-center [&_.glyph]:size-[12px] [&_.glyph]:text-positive" title="done"><Glyph name="done" /><span className="sr-only">done</span></span>}
    {part && <span className="page-part">part {part.n} of {part.m}</span>}{page.kind && <span>{page.kind}</span>}{time && <span>{time}</span>}<Ago iso={page.updated_at} /></span>
}

// A library filter: the trigger shows the active value; options show counts, and those with no match are disabled.
function LibraryFilter({ label, value, all, choices, glyphs = false, onChange }: {
  label: string; value: string; all: string; choices: FilterChoice[]; glyphs?: boolean; onChange: (value: string) => void
}) {
  return <span className="[&_.choice-trigger]:w-full [&_.choice-trigger-label]:absolute [&_.choice-trigger-label]:size-px [&_.choice-trigger-label]:overflow-hidden [&_.choice-trigger-label]:[clip-path:inset(50%)] [&_.choice-trigger-label]:whitespace-nowrap [&_.choice-value]:flex-1 [&_.choice-value]:text-start">
    <Select label={label} value={value} onValueChange={onChange} fit active={!!value} options={choices.map(choice => ({ value: choice.value, label: choice.value || all,
      // No count on `all …`: pages with no kind or several tags keep the counts from adding up to it.
      hint: choice.value ? String(choice.count) : undefined, disabled: choice.disabled,
      // `all …` keeps an empty glyph slot, so every label starts at the same edge.
      icon: glyphs ? choice.value ? <Glyph name={choice.value} /> : <svg className="glyph" width="16" height="16" aria-hidden="true" /> : undefined }))} />
  </span>
}

const allSeriesKey = 'nm:pages:all-series'

// One item per series, on the library's tracks, one row until `show n more series`: it opens the first part not done.
// A card with a stack edge, or a tile in list view. Not in the j/k order and no data-id: back from the reader focuses
// the part's row in the library. Expanded stays expanded in this tab, so back from a part opened from it shows it again.
function SeriesShelf({ series, view, read }: { series: SeriesEntry[]; view: View; read: (event: MouseEvent<HTMLAnchorElement>, id: string) => void }) {
  const [all, setAll] = useState(() => stored(allSeriesKey, true) === '1')
  const [tracks, setTracks] = useState(series.length)
  const list = useRef<HTMLUListElement>(null)
  const more = useRef<HTMLButtonElement>(null)
  // The grid's own track count (auto-fill), measured before paint and on every resize.
  useLayoutEffect(() => {
    const grid = list.current!
    const count = () => getComputedStyle(grid).gridTemplateColumns.split(' ').length
    setTracks(count())
    const observer = new ResizeObserver(() => {
      const focused = !!more.current && document.activeElement === more.current
      // A ResizeObserver callback runs before paint: commit the new count now, so the old one is never painted.
      flushSync(() => setTracks(count()))
      // The button goes once every series fits: focus goes on to the first series.
      if (focused && !more.current) focusLanding(grid.querySelector('a')!)
    })
    observer.observe(grid)
    return () => observer.disconnect()
  }, [view])
  const hidden = Math.max(0, series.length - tracks)
  const toggle = () => {
    setAll(!all)
    store(allSeriesKey, all ? null : '1', true)
  }
  return <section className="pages-series px-(--spacing-gutter) pt-[4px] pb-[16px]" aria-labelledby="pages-series-title">
    <div className="mb-[8px] flex items-baseline justify-between gap-[8px]"><h2 id="pages-series-title" className="m-0 text-[13px]">series</h2>
      {!!hidden && <Button ref={more} className="ghost pages-series-more -mt-[12px] -mr-[11px] -mb-[2px]" aria-expanded={all} aria-controls="pages-series-list" onClick={toggle}>
        {all ? 'show fewer' : `show ${hidden} more series`}</Button>}</div>
    <ul ref={list} id="pages-series-list" className={view === 'cards' ? `${cardGrid} p-0` : tileGrid}>{(all ? series : series.slice(0, tracks)).map(entry => {
      const link = { to: pageLink(entry.next.id), onClick: (event: MouseEvent<HTMLAnchorElement>) => read(event, entry.next.id),
        'aria-label': `${entry.title}, series, ${entry.parts.length} parts, ${entry.done} done, opens part ${entry.parts.indexOf(entry.next) + 1}` }
      const meta = <span className={`${metaLine} ${view === 'cards' ? 'mt-[2px]' : ''}`}>{entry.done === entry.parts.length && <span className="page-done relative -me-[8px] inline-flex items-center [&_.glyph]:size-[12px] [&_.glyph]:text-positive" title="all done"><Glyph name="done" /></span>}
        <span>{entry.parts.length} parts</span><span>{entry.done} done</span></span>
      return <li key={entry.slug}>{view === 'cards'
        ? <Link {...link} className={cardLayout}><span className="page-stack relative isolate mt-[8px] block before:absolute before:-z-1 before:-top-[8px] before:inset-x-[14px] before:h-[16px] before:border before:border-line-strong before:rounded-panel before:bg-canvas before:content-[''] dark:before:border-[rgb(255_255_255_/_0.3)] after:absolute after:-z-1 after:-top-[4px] after:inset-x-[7px] after:h-[16px] after:border after:border-line-strong after:rounded-panel after:bg-canvas after:content-[''] dark:after:border-[rgb(255_255_255_/_0.3)]"><Cover key={entry.parts[0].cover_url} page={entry.parts[0]} /></span>
          <span className="page-card-title line-clamp-2 wrap-anywhere font-mono leading-[1.35]" title={entry.title}>{entry.title}</span>{meta}</Link>
        : <Link {...link} className="flex min-h-(--spacing-target-pointer) items-center gap-[10px] rounded-panel border border-line-soft px-[12px] py-[8px] text-inherit no-underline [&>.glyph]:flex-none [&>.glyph]:text-muted focus-visible:outline-2 focus-visible:outline-fg focus-visible:outline-offset-2 hover:border-line-strong hover:bg-hover pointer-coarse:min-h-(--spacing-target-coarse)"><Glyph name="series" />
          <span className="flex min-w-0 flex-col gap-[2px]"><span className="line-clamp-2 wrap-anywhere font-mono font-medium leading-[1.35]" title={entry.title}>{entry.title}</span>{meta}</span></Link>}</li>
    })}</ul>
  </section>
}

// The card in the next grid row up or down, nearest to this one's left edge. The local results and the text hits are
// separate grids, so each group keeps its own columns.
function nextRow(rows: HTMLElement[], from: HTMLElement, direction: 1 | -1) {
  const box = from.getBoundingClientRect()
  const beyond = rows.map(row => ({ row, rect: row.getBoundingClientRect() })).filter(({ rect }) => (rect.top - box.top) * direction > 1)
  if (!beyond.length) return from
  const edge = direction > 0 ? Math.min(...beyond.map(({ rect }) => rect.top)) : Math.max(...beyond.map(({ rect }) => rect.top))
  return beyond.filter(({ rect }) => Math.abs(rect.top - edge) <= 1)
    .reduce((best, item) => Math.abs(item.rect.left - box.left) < Math.abs(best.rect.left - box.left) ? item : best).row
}

type Shown = { page: PublishedPage; match?: PageMatch }[]

// The text search's part of a search, under the local results: its hits, each with the snippet it matched on, or why
// there are none for this query. `others`: the local search found pages.
function TextHits({ text, hits, others, results, retryLanding }: { text: TextSearch; hits: Shown; others: boolean; results: (shown: Shown) => ReactNode; retryLanding: () => HTMLElement | null | undefined }) {
  const section = useRef<HTMLElement>(null)
  const retried = useRef(false)
  // The retry button goes once a retry works: focus goes on to the first hit, else stays in this section. Not when
  // focus has moved on meanwhile (typing a new search).
  useEffect(() => {
    if (!retried.current || text.state === 'failed') return
    retried.current = false
    if (document.activeElement !== document.body) return
    const target = section.current?.querySelector<HTMLElement>('a[data-id]') ?? section.current ?? retryLanding()
    if (target) focusLanding(target)
  }, [text.state, retryLanding])
  // Nothing to show: no region either.
  if (text.state === 'answer' && !hits.length && !others) return null
  return <section ref={section} tabIndex={-1} className="pages-text" aria-labelledby={hits.length ? 'pages-text-title' : undefined}
    aria-label={hits.length ? undefined : 'in page text'} aria-busy={text.state === 'waiting' || undefined}>
    {!!hits.length && <><h2 id="pages-text-title" className="m-0 px-(--spacing-gutter) pt-[4px] text-[13px] [&:has(+.rows)]:pb-[8px]">in page text</h2>{results(hits)}</>}
    {text.state === 'long' && <p className="m-0 px-(--spacing-gutter) pt-[8px] pb-[16px] text-[13px] text-muted [&_p]:m-0 [&_p]:mb-[8px]" role="status">page text search takes up to {maxTextQuery} characters; this search has {text.length}.</p>}
    {text.state === 'offline' && <p className="m-0 px-(--spacing-gutter) pt-[8px] pb-[16px] text-[13px] text-muted [&_p]:m-0 [&_p]:mb-[8px]" role="status">text search needs a connection.</p>}
    {text.state === 'failed' && <div className="m-0 px-(--spacing-gutter) pt-[8px] pb-[16px] text-[13px] text-muted [&_p]:m-0 [&_p]:mb-[8px]" role="alert"><p>could not search page text.</p>
      <Button busy={text.retrying} onClick={() => { retried.current = true; void text.retry() }}>retry text search</Button></div>}
    {text.state === 'answer' && !hits.length && others && <p className="m-0 px-(--spacing-gutter) pt-[8px] pb-[16px] text-[13px] text-muted [&_p]:m-0 [&_p]:mb-[8px]">no other matches in page text.</p>}
  </section>
}

export function Component() {
  const navigate = useNavigate()
  const location = useLocation()
  const focus = libraryFocus(location.state as LibraryState | null)
  const [search, setSearch] = useUrlSearch({ drop: [] })
  const params = useUrlParams()
  const [view, setView] = useState<View>(() => stored(viewKey) === 'list' ? 'list' : 'cards')
  const [publishing, setPublishing] = useState(false)
  const list = useRef<HTMLDivElement>(null)
  const { query, online } = usePages()
  const library = query.data ?? []
  const filterParams = { query: search, kind: params.get('kind') ?? '', tag: params.get('tag') ?? '', status: params.get('status') ?? '' }
  // The server's text search for the box's query. Its hits show under the local results, never among them.
  const text = useTextSearch(search, params.get('q') ?? '')
  const { items, hits, kind, tag, status, kinds, tagMenu, statusMenu } = pageFilters(library, filterParams, text.hits)
  const found = items.length + hits.length

  const narrowed = !!(search.trim() || kind || tag || status)
  // Continue shows on the whole library only: a search or filter result is the list itself.
  const unsaved = useUnsavedOpens()
  const shelf = narrowed ? [] : continueShelf(library.map(page => {
    const attempt = unsaved.get(page.id)
    return attempt ? { ...page, last_opened_at: attempt.at } : page
  }))
  const series = seriesShelf(library)
  const shelved = !!shelf.length || (!narrowed && !!series.length)
  const parts = new Map<string, Part>(series.flatMap(({ parts }) => parts.map((page, at) => [page.id, { n: at + 1, m: parts.length }] as const)))
  const filter = (changes: ParamChanges) => void setUrlParams(changes)
  const showView = (next: View) => {
    setView(next)
    store(viewKey, next)
  }
  const showAll = () => {
    filter({ q: '', kind: '', tag: '', status: '' })
    // The button goes away with the empty state; the search box is where the next query starts.
    list.current?.querySelector<HTMLInputElement>('input[type="search"]')?.focus()
  }

  const publishButton = <Button disabled={!online} aria-haspopup="dialog" onClick={event => openDialog(event, () => setPublishing(true))}>
    <Glyph name="upload" />{!publishing && keptPublication(location.pathname) ? 'resume draft' : 'publish page'}</Button>
  const retry = <Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry pages</Button>

  // Back from the reader lands on the page that was open. When it is not shown (revoked, or no longer in the filter),
  // on the empty state's `show all` if the list is empty, else on the heading. After the shell's heading focus (a
  // layout effect), so this wins. A reload keeps the state: a palette opened during the load keeps focus.
  // A text hit's row waits for this query's answer. Lands once per page, and only while focus is still where the
  // shell put it (the heading) or nowhere: a slow answer does not take focus from where the user moved it.
  const loaded = !!query.data
  const landed = useRef<string>(undefined)
  useEffect(() => {
    if (!loaded || !focus || landed.current === focus) return
    const row = list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(focus)}"]`)
    if (!row && text.state === 'waiting') return
    landed.current = focus
    const heading = document.querySelector<HTMLElement>('main.pages h1')
    if (holdsFocus() || ![document.body, heading].includes(document.activeElement as HTMLElement | null)) return
    if (row) row.focus()
    else {
      const empty = list.current?.querySelector<HTMLElement>('.empty-state button')
      if (empty) focusLanding(empty)
      else if (heading) focusLanding(heading)
    }
  }, [loaded, focus, text.state])

  // Touch has no hover prefetch: load the reader once the library is idle, so a first tap opens it at once. Safari has no requestIdleCallback.
  useEffect(() => {
    const idle = window.requestIdleCallback ?? ((run: () => void) => setTimeout(run, 1))
    idle(() => void import('./pageReader').catch(() => {}))
  }, [])

  // j/k and the arrows move between pages (enter opens the focused one); down from the search box enters the list.
  // In the card grid, left and right move by one card, up and down by one grid row. Keys on the other toolbar
  // controls (view switch, filters) and their open menus belong to those controls.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!navKeys.includes(event.key)) return
      const target = event.target as HTMLElement
      const fromSearch = target instanceof HTMLInputElement && target.type === 'search' && !!list.current?.contains(target)
      if (fromSearch ? event.key !== 'ArrowDown' || event.metaKey || event.ctrlKey || event.altKey
        : ignoreHotkey(event) || !!target.closest?.('.pages-toolbar')) return
      const rows = [...list.current?.querySelectorAll<HTMLElement>('a[data-id]') ?? []]
      if (!rows.length) return
      const grid = !!list.current?.querySelector(':scope > .page-cards, :scope > .pages-text > .page-cards')
      const step = ({ j: 1, k: -1, ArrowDown: 1, ArrowUp: -1, ...(grid && { ArrowRight: 1, ArrowLeft: -1 }) } as Record<string, number>)[event.key]
      if (!step) return
      event.preventDefault()
      const at = rows.indexOf(document.activeElement as HTMLElement)
      if (at < 0) rows[0].focus()
      else if (grid && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) nextRow(rows, rows[at], step as 1 | -1).focus()
      else rows[Math.min(Math.max(at + step, 0), rows.length - 1)].focus()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  // Opening a page first records it on this entry (with the search typed so far), so browser back to here focuses its row as well.
  const openReader = async (id: string, changes: ParamChanges = {}) => {
    const library = await setUrlParams(changes, { state: { focus: id } satisfies LibraryState })
    if (library) await navigate(pageLink(id), { state: readerState(library) })
  }
  const read = (event: MouseEvent<HTMLAnchorElement>, id: string) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    void openReader(id)
  }
  // Keep the search only if Back can show this page in its local results or fresh text hits.
  const published = async (page: PublishedPage) => {
    const start = window.location.href
    const shown = (params: typeof filterParams) => pageFilters([page, ...library], params).items.some(item => item.id === page.id)
    const hiddenBySearch = !shown({ ...filterParams, kind: '', tag: '', status: '' }) && !await text.matchesPublished(page.id)
    const hiddenByFilters = !shown({ ...filterParams, query: '' })
    if (window.location.href !== start) return
    await openReader(page.id, { ...(hiddenBySearch && { q: null }), ...(hiddenByFilters && { kind: null, tag: null, status: null }) })
    return hiddenBySearch || hiddenByFilters ? 'filters cleared to show it.' : undefined
  }
  const open = (page: PublishedPage) => ({ to: pageLink(page.id), 'data-id': page.id, onClick: (event: MouseEvent<HTMLAnchorElement>) => read(event, page.id) })
  // The library's pages as cards or rows; a text hit shows its snippet in place of the subtitle.
  const results = (shown: Shown) => view === 'cards'
    ? <ul className={`${cardGrid} ${cardPadding}`}>{shown.map(({ page, match }) => <li key={page.id}>
      <Link {...open(page)} className={cardLayout}>
        <Cover key={page.cover_url} page={page} />
        <span className="page-card-title line-clamp-2 wrap-anywhere font-mono leading-[1.35]" title={page.title}>{page.title}</span>
        {match ? <Snippet match={match} /> : page.subtitle && <span className="line-clamp-2 wrap-anywhere text-[13px]/[1.4] text-muted">{page.subtitle}</span>}
        <Meta page={page} part={parts.get(page.id)} />
        {!!page.tags.length && <span className="mt-[6px] flex flex-wrap gap-x-[8px]">{page.tags.slice(0, 3).map(value => <span key={value} className="max-w-full truncate text-[12px]/[20px] text-muted before:content-['#']" title={value}>{value}</span>)}
          {page.tags.length > 3 && <span className="max-w-full truncate text-[12px]/[20px] text-muted">+{page.tags.length - 3}</span>}</span>}
      </Link>
    </li>)}</ul>
    : <ul className={rowList}>{shown.map(({ page, match }) => <li key={page.id} className="row">
      <Link {...open(page)} className={`min-h-(--spacing-row) pointer-coarse:min-h-(--spacing-target-coarse) ${match ? 'py-[6px]' : ''}`}><Glyph name={page.kind ?? 'page'} />{match
        ? <span className="flex min-w-0 flex-1 flex-col"><span className="row-title truncate" title={page.title}>{page.title}</span><Snippet match={match} /></span>
        : <><span className="row-title truncate" title={page.title}>{page.title}</span>{page.subtitle && <span className="min-w-0 flex-[1_1_0] truncate text-[13px] text-muted [@media(max-width:700px)]:hidden">{page.subtitle}</span>}</>}</Link>
      <Meta row page={page} part={parts.get(page.id)} />
    </li>)}</ul>
  return <main className="pages flex h-full max-w-none flex-col p-0 [&_.page-header]:flex-none [@media(max-width:700px)]:[&_.input]:text-[16px] pointer-coarse:[&_.input]:text-[16px]">
    <title>pages · neenmachine</title>
    <PageHeader title="pages" focusable>{(!query.data || query.data.length > 0) && publishButton}</PageHeader>
    <div ref={list} className="min-h-0 flex-1 overflow-auto">
      <div className="@container/pages-toolbar px-(--spacing-gutter) pt-[12px] pb-[8px] empty:hidden [&>*+*]:mt-[8px]">
        {(!!library.length || query.isPending) && <div className="flex items-center gap-[8px] [&_.segmented]:ml-auto [&_.search-field]:min-w-0 [&_.search-field]:max-w-[16rem] [&_.search-field]:flex-1 [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:grid [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:grid-cols-[repeat(auto-fill,minmax(16.5rem,1fr))] [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:gap-x-[20px] [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:[&_.search-field]:w-full [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:[&_.search-field]:max-w-none [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:[&_.segmented]:[grid-column:-2/-1]">
          <SearchField label="search pages" placeholder="search pages…" value={search} onChange={setSearch} />
          {/* While a search or filter narrows the library, a quiet count beside the search; in the row, so the list does not move.
              While the page text answer is still out, the count would be short: it says so instead. */}
          <p className="m-0 whitespace-nowrap text-[12px] text-muted tabular-nums [@media(max-width:700px)]:absolute [@media(max-width:700px)]:size-px [@media(max-width:700px)]:overflow-hidden [@media(max-width:700px)]:[clip-path:inset(50%)]" role="status">{text.state === 'waiting' ? 'searching…' : narrowed && !!found && `${found} ${found === 1 ? 'page' : 'pages'}`}</p>
          <Segmented label="show pages as" name="pages-view" value={view} onChange={showView}
            options={[{ value: 'cards', label: 'cards' }, { value: 'list', label: 'list' }]} />
        </div>}
        {/* One fixed row, kept while loading so the shelf does not jump down. */}
        {(query.isPending || kinds.length > 0 || tagMenu.length > 0 || statusMenu.length > 0) && <div className="grid grid-cols-[repeat(3,minmax(0,13rem))] gap-[8px] min-h-(--spacing-target-pointer) pointer-coarse:min-h-(--spacing-target-coarse) [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:grid [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:grid-cols-[repeat(auto-fill,minmax(16.5rem,1fr))] [@container_pages-toolbar_(width>=calc(49.5rem+40px))]:gap-x-[20px]">
          {kinds.length > 0 && <LibraryFilter label="kind" value={kind} all="all kinds" choices={kinds} glyphs onChange={value => filter({ kind: value })} />}
          {tagMenu.length > 0 && <LibraryFilter label="tags" value={tag} all="all tags" choices={tagMenu} onChange={value => filter({ tag: value })} />}
          {statusMenu.length > 0 && <LibraryFilter label="status" value={status} all="all statuses" choices={statusMenu} onChange={value => filter({ status: value })} />}
        </div>}
        {!online && <p className="text-muted" role="status">{pagesOffline}{query.data && ' showing saved results.'}</p>}
        {query.isError && <div className="wrap-anywhere" role="alert"><p>{query.data ? 'could not refresh pages. showing saved results.' : 'could not load pages.'}</p>{retry}</div>}
      </div>
      {/* Not in the j/k order and no data-id: back from the reader focuses the page's row in the list below. */}
      {!!shelf.length && <section className="@container px-(--spacing-gutter) pt-[4px] pb-[16px]" aria-labelledby="pages-continue-title">
        <h2 id="pages-continue-title" className="m-0 mb-[8px] text-[13px]">continue</h2>
        <ul className={`${tileGrid} [@container_(width<calc(49.5rem+40px))]:has-[>:nth-child(3)]:grid-cols-[minmax(0,1fr)]`}>{shelf.map(page => <li key={page.id}>
          <Link className="flex min-h-(--spacing-target-pointer) items-center gap-[10px] rounded-panel border border-line-soft px-[12px] py-[8px] text-inherit no-underline [&>.glyph]:flex-none [&>.glyph]:text-muted focus-visible:outline-2 focus-visible:outline-fg focus-visible:outline-offset-2 hover:border-line-strong hover:bg-hover pointer-coarse:min-h-(--spacing-target-coarse)" to={pageLink(page.id)} onClick={event => read(event, page.id)}><Glyph name={page.kind ?? 'page'} />
            <span className="flex min-w-0 flex-col gap-[2px]"><span className="line-clamp-2 wrap-anywhere font-mono font-medium leading-[1.35]" title={page.title}>{page.title}</span>
              <span className={metaLine}>{parts.has(page.id) && <span className="page-part">part {parts.get(page.id)!.n} of {parts.get(page.id)!.m}</span>}
                {page.kind && <span>{page.kind}</span>}{unsaved.has(page.id)
                  ? <span className="text-deleted">open not saved</span> : <span>opened <Ago iso={page.last_opened_at!} /></span>}</span></span></Link>
        </li>)}</ul>
      </section>}
      {!narrowed && !!series.length && <SeriesShelf series={series} view={view} read={read} />}
      {shelved && !!items.length && <h2 className="m-0 px-(--spacing-gutter) pt-[4px] text-[13px] [&:has(+.rows)]:pb-[8px]">all pages</h2>}
      {!!items.length && results(items.map(page => ({ page })))}
      {text.state !== 'off' && !!library.length && <TextHits text={text} hits={hits} others={!!items.length} results={results}
        retryLanding={() => list.current?.querySelector<HTMLInputElement>('input[type="search"]')} />}
      {query.isPending && online && <>
        <span className="sr-only" role="status">loading pages…</span>
        <ul className={view === 'cards' ? `page-skeleton ${cardGrid} ${cardPadding} [&_i]:block [&_i]:[--bar:linear-gradient(var(--color-line-soft),var(--color-line-soft))]` : `page-skeleton ${rowList}`} aria-hidden="true">
          {[0, 1, 2, 3, 4, 5].map(at => <li key={at} className={view === 'cards' ? cardLayout : 'row items-center gap-[16px] px-(--spacing-gutter) min-h-(--spacing-row) pointer-coarse:min-h-(--spacing-target-coarse) [&>i]:block [&>i]:h-[10px] [&>i]:rounded-control [&>i]:bg-line-soft'}>{view === 'cards'
            ? <><span className={cardCover} /><i className="h-[1lh] font-mono leading-[1.35] [background:var(--bar)_0_50%/70%_10px_no-repeat]" />
                <i className="h-[2lh] text-[13px]/[1.4] [background:var(--bar)_0_25%/90%_8px_no-repeat,var(--bar)_0_75%/60%_8px_no-repeat]" />
                <i className="mt-[2px] h-[1lh] font-mono text-[12px]/[18px] [background:var(--bar)_0_50%/40%_8px_no-repeat]" />
                <i className="mt-[6px] h-[20px] w-[48px] rounded-control bg-line-soft" /></>
            : <><i className="w-[70%]" /><i className="w-[45%]" /></>}</li>)}
        </ul>
      </>}
      {!query.data?.length && query.data && <div className="empty-state px-gutter py-4 text-muted [&_p]:m-0 [&_p]:mb-2.5"><p>no published pages yet. publish from an artifact, a folder, or an HTML or ZIP file.</p>{publishButton}</div>}
      {!!query.data?.length && !found && (text.state === 'off' || text.state === 'answer') && <div className="empty-state px-gutter py-4 text-muted [&_p]:m-0 [&_p]:mb-2.5"><p>no pages match{search.trim() && ` “${search.trim()}”`}{(kind || tag) && (search.trim() ? ' with these filters' : ' these filters')}.</p>
        <Button onClick={showAll}>show all</Button></div>}
    </div>
    {publishing && <Publication command={{ action: 'publish' }} onClose={() => setPublishing(false)} onSaved={published} />}
  </main>
}
