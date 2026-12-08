import { type MouseEvent, type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, replace, type LoaderFunctionArgs, useLocation, useNavigate, useSearchParams } from 'react-router'
import { store, stored } from '../AppShell'
import { openDialog } from '../Dialog'
import { Ago } from '../Time'
import { useUrlSearch } from '../useUrlSearch'
import { Button, Glyph, ignoreHotkey, PageHeader, SearchField } from '../ui'
import { Publication } from './pagePublication'
import { pageKinds, pageLink, type PublishedPage } from './pagesApi'
import { pagesOffline, usePages, type LibraryState, type ReaderState } from './pagesQuery'

// Old links opened a page in a side panel with `?id=`; the reader at /pages/:id is the only way to open one now.
// The old entry is replaced, so back from the reader does not land on it and redirect again.
export function loader({ request }: LoaderFunctionArgs) {
  const id = new URL(request.url).searchParams.get('id')
  return id ? replace(pageLink(id)) : null
}

type View = 'cards' | 'list'
const viewKey = 'nm:pages:view'
const shownTags = 12

// "4:05" or "1:02:09" for a video, "8 min read" for a text page.
function length({ duration_sec: seconds, reading_time_min: minutes }: PublishedPage) {
  if (seconds !== null) {
    const [h, m, s] = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    const pad = (n: number) => String(n).padStart(2, '0')
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`
  }
  return minutes === null ? null : `${minutes} min read`
}

// The values worth a filter chip: those that pick out part of the library, not all of it (or none of it).
function facet(pages: PublishedPage[], values: (page: PublishedPage) => string[]) {
  const counts = new Map<string, number>()
  for (const page of pages) for (const value of values(page)) counts.set(value, (counts.get(value) ?? 0) + 1)
  return [...counts].filter(([, count]) => count < pages.length).sort(([a, x], [b, y]) => y - x || a.localeCompare(b)).map(([value]) => value)
}
// A filter from the URL stays visible as a chip, so it can be seen and cleared.
const keep = (values: string[], selected: string) => !selected || values.includes(selected) ? values : [selected, ...values]

function Cover({ page }: { page: PublishedPage }) {
  const [failed, setFailed] = useState(false)
  // The title is the link's name, so the cover adds nothing for a screen reader.
  return <span className="page-cover">{page.cover_url && !failed
    ? <img src={page.cover_url} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />
    : <span className="page-cover-fallback"><Glyph name={page.kind ?? 'page'} /><span>{page.kind ?? 'page'}</span></span>}</span>
}

function Meta({ page }: { page: PublishedPage }) {
  const time = length(page)
  return <span className="page-meta">{page.kind && <span>{page.kind}</span>}{time && <span>{time}</span>}<Ago iso={page.updated_at} /></span>
}

function Chips({ label, values, selected, count, onSelect, glyphs = false, children }: {
  label: string; values: string[]; selected: string; count: (value: string) => number; onSelect: (value: string) => void; glyphs?: boolean
  children?: ReactNode
}) {
  return <div className="pages-chips" role="group" aria-label={label}>{values.map(value => {
    const n = count(value)
    return <button key={value} type="button" className="pages-chip" aria-pressed={value === selected} disabled={!n && value !== selected}
      onClick={() => onSelect(value === selected ? '' : value)}>{glyphs && <Glyph name={value} />}{value}<span className="pages-chip-count">{n}</span></button>
  })}{children}</div>
}

export function Component() {
  const navigate = useNavigate()
  const location = useLocation()
  const here = location.pathname + location.search
  const focus = (location.state as LibraryState | null)?.focus
  const [search, setSearch] = useUrlSearch({ drop: [] })
  const [params, setParams] = useSearchParams()
  const kind = params.get('kind') ?? ''
  const tag = params.get('tag') ?? ''
  const [view, setView] = useState<View>(() => stored(viewKey) === 'list' ? 'list' : 'cards')
  const [allTags, setAllTags] = useState(false)
  const [publishing, setPublishing] = useState(false)
  const list = useRef<HTMLDivElement>(null)
  const { query, items: searched, online } = usePages(search)
  const library = query.data ?? []
  const ofKind = (page: PublishedPage) => !kind || page.kind === kind
  const withTag = (page: PublishedPage) => !tag || page.tags.includes(tag)
  const items = searched.filter(page => ofKind(page) && withTag(page))
  // Chips come from the whole library, so they stay put while typing; counts follow the search and the other filter.
  const kinds = keep(facet(library, page => page.kind ? [page.kind] : []).sort((a, b) => pageKinds.indexOf(a as never) - pageKinds.indexOf(b as never)), kind)
  const tagValues = keep(facet(library, page => page.tags), tag)
  const tags = allTags ? tagValues : tagValues.filter((value, at) => at < shownTags || value === tag)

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

  const publishButton = <Button disabled={!online} aria-haspopup="dialog" onClick={event => openDialog(event, () => setPublishing(true))}>
    <Glyph name="upload" />publish page</Button>
  const retry = <Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry pages</Button>

  // Back from the reader lands on the page that was open. After the shell's heading focus (a layout effect), so this wins.
  const loaded = !!query.data
  useEffect(() => {
    if (loaded && focus) list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(focus)}"]`)?.focus()
  }, [loaded, focus])

  // j/k and the arrows move between pages (enter opens the focused one); down from the search box enters the list.
  // In the card grid, left and right move by one card, up and down by one grid row.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const rows = [...list.current?.querySelectorAll<HTMLElement>('a[data-id]') ?? []]
      const grid = !!list.current?.querySelector('.page-cards')
      const columns = grid ? rows.filter(row => row.offsetTop === rows[0]?.offsetTop).length : 1
      const steps: Record<string, number> = { j: 1, k: -1, ArrowDown: columns, ArrowUp: -columns, ...(grid && { ArrowRight: 1, ArrowLeft: -1 }) }
      const step = steps[event.key]
      const fromSearch = event.target instanceof HTMLInputElement && list.current?.contains(event.target)
      if (!step || (fromSearch ? event.key !== 'ArrowDown' || event.metaKey || event.ctrlKey || event.altKey : ignoreHotkey(event))) return
      if (!rows.length) return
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

  return <main className="pages">
    <title>pages · neenmachine</title>
    <PageHeader title="pages">{(!query.data || query.data.length > 0) && publishButton}</PageHeader>
    <div ref={list} className="pages-list">
      <div className="pages-toolbar">
        {!!library.length && <div className="pages-toolbar-row">
          <SearchField label="search pages" placeholder="search pages…" value={search} onChange={setSearch} />
          <fieldset className="segmented">
            <legend className="sr-only">show pages as</legend>
            {(['cards', 'list'] as const).map(value => <label key={value}>
              <input type="radio" name="pages-view" checked={view === value} onChange={() => showView(value)} />{value}
            </label>)}
          </fieldset>
        </div>}
        {(kinds.length > 0 || tags.length > 0) && <div className="pages-filters">
          {kinds.length > 0 && <Chips label="filter by kind" glyphs values={kinds} selected={kind} onSelect={value => filter({ kind: value })}
            count={value => searched.filter(page => page.kind === value && withTag(page)).length} />}
          {tags.length > 0 && <Chips label="filter by tag" values={tags} selected={tag} onSelect={value => filter({ tag: value })}
            count={value => searched.filter(page => page.tags.includes(value) && ofKind(page)).length}>
            {tagValues.length > shownTags && <button type="button" className="pages-chip pages-more" aria-expanded={allTags}
              onClick={() => setAllTags(!allTags)}>{allTags ? 'fewer tags' : `${tagValues.length - shownTags} more tags`}</button>}
          </Chips>}
        </div>}
        {!online && <p className="muted" role="status">{pagesOffline}{query.data && ' showing saved results.'}</p>}
        {query.isError && <div className="pages-feedback" role="alert"><p>{query.data ? 'could not refresh pages. showing saved results.' : 'could not load pages.'}</p>{retry}</div>}
      </div>
      {!!items.length && (view === 'cards'
        ? <ul className="page-cards">{items.map(page => <li key={page.id}>
          <Link {...open(page)} className="page-card">
            <Cover page={page} />
            <span className="page-card-title" title={page.title}>{page.title}</span>
            {page.subtitle && <span className="page-card-subtitle">{page.subtitle}</span>}
            <Meta page={page} />
            {!!page.tags.length && <span className="page-tags">{page.tags.slice(0, 3).map(value => <span key={value} className="page-tag">{value}</span>)}
              {page.tags.length > 3 && <span className="page-tag-more">+{page.tags.length - 3}</span>}</span>}
          </Link>
        </li>)}</ul>
        : <ul className="rows page-rows">{items.map(page => <li key={page.id} className="row">
          <Link {...open(page)}><Glyph name={page.kind ?? 'page'} /><span className="row-title">{page.title}</span>
            {page.subtitle && <span className="page-row-subtitle">{page.subtitle}</span>}</Link>
          <Meta page={page} />
        </li>)}</ul>)}
      {query.isPending && online && <p className="empty-state" role="status">loading pages…</p>}
      {!query.data?.length && query.data && <div className="empty-state"><p>no published pages yet. publish from an artifact, a folder, or an HTML or ZIP file.</p>{publishButton}</div>}
      {!!query.data?.length && !items.length && <div className="empty-state"><p>no pages match{search.trim() && ` “${search.trim()}”`}{(kind || tag) && ' with these filters'}.</p>
        <Button onClick={() => filter({ q: '', kind: '', tag: '' })}>show all</Button></div>}
    </div>
    {publishing && <Publication command={{ action: 'publish' }} onClose={() => setPublishing(false)} onSaved={page => void navigate(pageLink(page.id), { state: { library: here } satisfies ReaderState })} />}
  </main>
}
