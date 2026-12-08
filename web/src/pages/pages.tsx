import { type KeyboardEvent as KeyEvent, type MouseEvent, useEffect, useRef, useState } from 'react'
import { Link, replace, type LoaderFunctionArgs, useLocation, useNavigate, useSearchParams } from 'react-router'
import { openDialog } from '../Dialog'
import { store, stored } from '../storage'
import { Ago } from '../Time'
import { useUrlSearch } from '../useUrlSearch'
import { Button, FilterMenu, Glyph, ignoreHotkey, Menu, PageHeader, SearchField, Segmented, useDesktop } from '../ui'
import { Publication } from './pagePublication'
import { pageKinds, pageLink, type PageKind, type PublishedPage } from './pagesApi'
import { pagesOffline, usePages, type LibraryState, type ReaderState } from './pagesQuery'

// Old links opened a page in a side panel with `?id=`; the reader at /pages/:id is the only way to open one now.
// The old entry is replaced, so back from the reader does not land on it and redirect again.
export function loader({ request }: LoaderFunctionArgs) {
  const id = new URL(request.url).searchParams.get('id')
  return id ? replace(pageLink(id)) : null
}

type View = 'cards' | 'list'
const viewKey = 'nm:pages:view'
const filterHeightKey = 'nm:pages:filter-height'
const shownTags = 8
const navKeys = ['j', 'k', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight']

// "4:05" or "1:02:09" for a video, "8 min read" for a text page.
function length({ duration_sec: seconds, reading_time_min: minutes }: PublishedPage) {
  if (seconds !== null) {
    const [h, m, s] = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    const pad = (n: number) => String(n).padStart(2, '0')
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`
  }
  return minutes === null ? null : `${minutes} min read`
}

// Tags worth a chip: on at least two pages (one page is found by search), not on every page, and not a kind name
// (the kind filter has it). Most used first, then by name. Each with its count over the whole library.
function tagFacet(pages: PublishedPage[]) {
  const counts = new Map<string, number>()
  for (const page of pages) for (const tag of page.tags) counts.set(tag, (counts.get(tag) ?? 0) + 1)
  return [...counts].filter(([tag, count]) => count >= 2 && count < pages.length && !(pageKinds as readonly string[]).includes(tag))
    .sort(([a, x], [b, y]) => y - x || a.localeCompare(b))
}

function Cover({ page }: { page: PublishedPage }) {
  const [failed, setFailed] = useState(false)
  // The title is the link's name, so the cover adds nothing for a screen reader. A tone per kind tells fallbacks apart.
  return <span className="page-cover" data-kind={page.kind ?? 'page'}>{page.cover_url && !failed
    ? <img src={page.cover_url} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />
    : <span className="page-cover-fallback"><Glyph name={page.kind ?? 'page'} /></span>}</span>
}

function Meta({ page }: { page: PublishedPage }) {
  const time = length(page)
  return <span className="page-meta">{page.kind && <span>{page.kind}</span>}{time && <span>{time}</span>}<Ago iso={page.updated_at} /></span>
}

// One tab stop for the whole chip row; the arrow keys, Home and End move between its enabled chips.
function moveInRow(event: KeyEvent<HTMLElement>) {
  const chips = [...event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled)')]
  const at = chips.indexOf(document.activeElement as HTMLElement)
  const to = ({ ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: chips.length - 1 } as Record<string, number>)[event.key]
  if (at < 0 || to === undefined) return
  event.preventDefault()
  chips[(to + chips.length) % chips.length].focus()
}

// The count keeps the width of its library-wide maximum, so a chip never changes width while filters change.
const Count = ({ n, max = n }: { n: number; max?: number }) =>
  <span className="pages-chip-count" style={{ minWidth: `${String(max).length}ch` }}>{n}</span>

export function Component() {
  const navigate = useNavigate()
  const location = useLocation()
  const here = location.pathname + location.search
  const focus = (location.state as LibraryState | null)?.focus
  const [search, setSearch] = useUrlSearch({ drop: [] })
  const [params, setParams] = useSearchParams()
  // An unknown kind in the URL (a typo, an old link) filters nothing.
  const kindParam = params.get('kind')?.toLowerCase() ?? ''
  const kind = pageKinds.find(value => value === kindParam) ?? ''
  const tag = params.get('tag') ?? ''
  const [view, setView] = useState<View>(() => stored(viewKey) === 'list' ? 'list' : 'cards')
  const [publishing, setPublishing] = useState(false)
  const list = useRef<HTMLDivElement>(null)
  const strip = useRef<HTMLDivElement>(null)
  const filterRow = useRef<HTMLDivElement>(null)
  const [edges, setEdges] = useState('')
  const [rove, setRove] = useState('')
  const desktop = useDesktop()
  const { query, items: searched, online } = usePages(search)
  const library = query.data ?? []
  const ofKind = (page: PublishedPage) => !kind || page.kind === kind
  const withTag = (page: PublishedPage) => !tag || page.tags.includes(tag)
  const items = searched.filter(page => ofKind(page) && withTag(page))
  // The filter row is computed from the whole library in a fixed order, so choosing a filter or typing a search never
  // adds, removes or moves a control: only counts change (they follow the search and the other filter), and a control
  // with no match is disabled in place. The active one stays enabled so it can be cleared.
  const kindCount = (value: PageKind) => searched.filter(page => page.kind === value && withTag(page)).length
  const tagCount = (value: string) => searched.filter(page => page.tags.includes(value) && ofKind(page)).length
  const libraryKinds = pageKinds.filter(value => library.some(page => page.kind === value))
  const kinds = libraryKinds.length >= 2 || kind ? pageKinds.filter(value => value === kind || libraryKinds.includes(value)) : []
  const facet = tagFacet(library)
  const shown = facet.slice(0, shownTags)
  const moreTags = facet.slice(shownTags)
  // A tag from the URL or the `more tags` menu that has no chip of its own gets one at the end, so it can be seen and cleared.
  const extra = tag && !shown.some(([value]) => value === tag) ? [tag, library.filter(page => page.tags.includes(tag)).length] as const : null
  const chips = extra ? [...shown, extra] : shown
  const enabled = chips.filter(([value]) => value === tag || tagCount(value) > 0).map(([value]) => value)
  // The chip toolbar is one tab stop that remembers the chip last focused. A wide screen shows the extra chip on its own.
  const roving = enabled.filter(value => !desktop || value !== extra?.[0])
  const tabStop = roving.includes(rove) ? rove : roving[0]

  const filter = (changes: Record<string, string>) => setParams(current => {
    const next = new URLSearchParams(current)
    for (const [name, value] of Object.entries(changes)) {
      if (value) next.set(name, value)
      else next.delete(name)
    }
    return next
  }, { replace: true, preventScrollReset: true })
  const showView = (next: View) => {
    setView(next)
    store(viewKey, next)
  }
  const showAll = () => {
    filter({ q: '', kind: '', tag: '' })
    // The button goes away with the empty state; the search box is where the next query starts.
    list.current?.querySelector<HTMLInputElement>('input[type="search"]')?.focus()
  }

  const publishButton = <Button disabled={!online} aria-haspopup="dialog" onClick={event => openDialog(event, () => setPublishing(true))}>
    <Glyph name="upload" />publish page</Button>
  const retry = <Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry pages</Button>

  // Back from the reader lands on the page that was open. After the shell's heading focus (a layout effect), so this wins.
  const loaded = !!query.data
  useEffect(() => {
    if (loaded && focus) list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(focus)}"]`)?.focus()
  }, [loaded, focus])

  // A phone shows the tag chips as one sideways strip: keep the active tag in view, and fade an edge that hides more.
  // Wider screens wrap the row instead, so nothing scrolls there.
  const hasFilters = kinds.length > 0 || chips.length > 0
  useEffect(() => {
    if (loaded) store(filterHeightKey, String(filterRow.current?.offsetHeight ?? 0))
    const row = strip.current
    if (!row) return
    const active = row.querySelector('[aria-pressed="true"]')
    if (active) {
      const [box, item] = [row.getBoundingClientRect(), active.getBoundingClientRect()]
      // Land on a chip edge (the strip's snap padding), so the fade only covers the end of the chip before it.
      if (item.left < box.left || item.right > box.right) row.scrollLeft += item.left - box.left - parseFloat(getComputedStyle(row).scrollPaddingLeft || '0')
    }
    // A chip cut by an edge shows only its outline (data-cut), so no label shows cut mid-word.
    const measure = () => {
      setEdges(`${row.scrollLeft > 1 ? 'start ' : ''}${row.scrollLeft + row.clientWidth < row.scrollWidth - 1 ? 'end' : ''}`.trim())
      const box = row.getBoundingClientRect()
      for (const chip of row.children) {
        const { left, right } = chip.getBoundingClientRect()
        chip.toggleAttribute('data-cut', left < box.left - 1 || right > box.right + 1)
      }
    }
    measure()
    const resize = new ResizeObserver(measure)
    resize.observe(row)
    row.addEventListener('scroll', measure, { passive: true })
    return () => { resize.disconnect(); row.removeEventListener('scroll', measure) }
  }, [hasFilters, tag, loaded, desktop])

  // j/k and the arrows move between pages (enter opens the focused one); down from the search box enters the list.
  // In the card grid, left and right move by one card, up and down by one grid row. Keys on the other toolbar
  // controls (view switch, filters) belong to those controls.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!navKeys.includes(event.key)) return
      const target = event.target as HTMLElement
      const fromSearch = target instanceof HTMLInputElement && target.type === 'search' && !!list.current?.contains(target)
      if (fromSearch ? event.key !== 'ArrowDown' || event.metaKey || event.ctrlKey || event.altKey
        : ignoreHotkey(event) || !!target.closest?.('.pages-toolbar')) return
      const rows = [...list.current?.querySelectorAll<HTMLElement>('a[data-id]') ?? []]
      if (!rows.length) return
      const grid = !!list.current?.querySelector('.page-cards')
      const columns = grid ? rows.filter(row => row.offsetTop === rows[0].offsetTop).length : 1
      const step = ({ j: 1, k: -1, ArrowDown: columns, ArrowUp: -columns, ...(grid && { ArrowRight: 1, ArrowLeft: -1 }) } as Record<string, number>)[event.key]
      if (!step) return
      event.preventDefault()
      const at = rows.indexOf(document.activeElement as HTMLElement)
      rows[at < 0 ? 0 : Math.min(Math.max(at + step, 0), rows.length - 1)].focus()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [])

  // Opening a page first records it on this entry, so browser back to here focuses its row as well.
  const read = (event: MouseEvent<HTMLAnchorElement>, id: string) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    void Promise.resolve(navigate(here, { replace: true, state: { focus: id } satisfies LibraryState }))
      .then(() => navigate(pageLink(id), { state: { library: here } satisfies ReaderState }))
  }
  const open = (page: PublishedPage) => ({ to: pageLink(page.id), 'data-id': page.id, onClick: (event: MouseEvent<HTMLAnchorElement>) => read(event, page.id) })
  const tagChip = ([value, max]: readonly [string, number], stop = value === tabStop) => <button key={value} type="button" className="pages-chip" aria-pressed={value === tag}
    disabled={!enabled.includes(value)} tabIndex={stop ? 0 : -1} onFocus={() => setRove(value)}
    onClick={() => filter({ tag: value === tag ? '' : value })}>{value}<Count n={tagCount(value)} max={max} /></button>
  const more = moreTags.length > 0 && <Menu label="more tags" trigger={<button type="button" className="pages-chip pages-more" aria-label={`${moreTags.length} more tags`}>
    {moreTags.length} more<span className="pages-more-word"> tags</span></button>}>
    {moreTags.map(([value, max]) => <button key={value} type="button" aria-current={value === tag || undefined} onClick={() => filter({ tag: value === tag ? '' : value })}>
      {value}<Count n={tagCount(value)} max={max} /></button>)}
  </Menu>
  // A second click on the checked kind clears it, like a second click on a tag chip. (A radio fires no change then.)
  const kindAgain = (event: MouseEvent<HTMLElement>) => {
    const input = event.target as HTMLInputElement
    if (kind && input.type === 'radio' && input.value === kind) filter({ kind: '' })
  }

  return <main className="pages">
    <title>pages · neenmachine</title>
    <PageHeader title="pages">{(!query.data || query.data.length > 0) && publishButton}</PageHeader>
    <div ref={list} className="pages-list">
      <div className="pages-toolbar">
        {(!!library.length || query.isPending) && <div className="pages-toolbar-row">
          <SearchField label="search pages" placeholder="search pages…" value={search} onChange={setSearch} />
          <Segmented label="show pages as" name="pages-view" value={view} onChange={showView}
            options={[{ value: 'cards', label: 'cards' }, { value: 'list', label: 'list' }]} />
        </div>}
        {/* While loading, the filter row's last height is kept, so the shelf does not jump down when the row arrives. */}
        {query.isPending && stored(filterHeightKey) !== '0' && <div className="pages-filter-row" aria-hidden="true" style={{ minHeight: `${stored(filterHeightKey) ?? 0}px` }} />}
        {hasFilters && <div ref={filterRow} className="pages-filter-row">
          {kinds.length > 0 && (desktop
            ? <div className="pages-kinds" onClick={kindAgain}><Segmented label="filter by kind" name="pages-kind" value={kind} onChange={value => filter({ kind: value })}
              options={[{ value: '' as const, label: 'all kinds' }, ...kinds.map(value => ({ value, label: <><Glyph name={value} />{value}</>, disabled: value !== kind && !kindCount(value) }))]} /></div>
            : <FilterMenu label="kind" value={kind} active={!!kind} onChange={value => filter({ kind: value })}
              options={[{ value: '', label: 'all kinds' }, ...kinds.map(value => ({ value, label: value, icon: <Glyph name={value} />, hint: String(kindCount(value)) }))]} />)}
          {(shown.length > 0 || (!desktop && extra)) && <div ref={strip} className="pages-chips" role="toolbar" aria-label="filter by tag" data-edges={edges || undefined} onKeyDown={moveInRow}>
            {shown.map(entry => tagChip(entry))}{desktop ? more : extra && tagChip(extra)}</div>}
          {/* Wide screens: the extra chip comes after the whole tag group, so it never pushes the group to another line. */}
          {desktop ? extra && tagChip(extra, true) : more}
        </div>}
        {!online && <p className="muted" role="status">{pagesOffline}{query.data && ' showing saved results.'}</p>}
        {query.isError && <div className="pages-feedback" role="alert"><p>{query.data ? 'could not refresh pages. showing saved results.' : 'could not load pages.'}</p>{retry}</div>}
      </div>
      {!!items.length && (view === 'cards'
        ? <ul className="page-cards">{items.map(page => <li key={page.id}>
          <Link {...open(page)} className="page-card">
            <Cover key={page.cover_url} page={page} />
            <span className="page-card-title" title={page.title}>{page.title}</span>
            {page.subtitle && <span className="page-card-subtitle">{page.subtitle}</span>}
            <Meta page={page} />
            {!!page.tags.length && <span className="page-tags">{page.tags.slice(0, 3).map(value => <span key={value} className="page-tag">{value}</span>)}
              {page.tags.length > 3 && <span className="page-tag-more">+{page.tags.length - 3}</span>}</span>}
          </Link>
        </li>)}</ul>
        : <ul className="rows page-rows">{items.map(page => <li key={page.id} className="row">
          <Link {...open(page)}><Glyph name={page.kind ?? 'page'} /><span className="row-title" title={page.title}>{page.title}</span>
            {page.subtitle && <span className="page-row-subtitle">{page.subtitle}</span>}</Link>
          <Meta page={page} />
        </li>)}</ul>)}
      {query.isPending && online && <>
        <span className="sr-only" role="status">loading pages…</span>
        <ul className={`page-skeleton ${view === 'cards' ? 'page-cards' : 'rows page-rows'}`} aria-hidden="true">
          {[0, 1, 2, 3, 4, 5].map(at => <li key={at} className={view === 'cards' ? undefined : 'row'}>{view === 'cards' && <span className="page-cover" />}<i /><i /></li>)}
        </ul>
      </>}
      {!query.data?.length && query.data && <div className="empty-state"><p>no published pages yet. publish from an artifact, a folder, or an HTML or ZIP file.</p>{publishButton}</div>}
      {!!query.data?.length && !items.length && <div className="empty-state"><p>no pages match{search.trim() && ` “${search.trim()}”`}{(kind || tag) && ' with these filters'}.</p>
        <Button onClick={showAll}>show all</Button></div>}
    </div>
    {publishing && <Publication command={{ action: 'publish' }} onClose={() => setPublishing(false)} onSaved={page => void navigate(pageLink(page.id), { state: { library: here } satisfies ReaderState })} />}
  </main>
}
