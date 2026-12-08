import { type MouseEvent, useEffect, useRef, useState } from 'react'
import { Link, replace, type LoaderFunctionArgs, useLocation, useNavigate } from 'react-router'
import { openDialog } from '../Dialog'
import { Ago } from '../Time'
import { useUrlSearch } from '../useUrlSearch'
import { Button, Glyph, Icon, ignoreHotkey, PageHeader, SearchField } from '../ui'
import { Publication } from './pagePublication'
import { pageLink } from './pagesApi'
import { pagesOffline, readerState, usePages, type LibraryState } from './pagesQuery'

// Old links opened a page in a side panel with `?id=`; the reader at /pages/:id is the only way to open one now.
// The old entry is replaced, so back from the reader does not land on it and redirect again.
export function loader({ request }: LoaderFunctionArgs) {
  const id = new URL(request.url).searchParams.get('id')
  return id ? replace(pageLink(id)) : null
}

export function Component() {
  const navigate = useNavigate()
  const location = useLocation()
  const focus = (location.state as LibraryState | null)?.focus
  const [search, setSearch] = useUrlSearch({ drop: [] })
  // q from the search box, not the URL: the URL takes the latest search 250 ms after the last key. Other params stay.
  const params = new URLSearchParams(location.search)
  if (search) params.set('q', search)
  else params.delete('q')
  const here = location.pathname + (params.size ? `?${params}` : '')
  const [publishing, setPublishing] = useState(false)
  const publish = useRef<HTMLButtonElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const { query, items, online } = usePages(search)
  const publishButton = (ref?: typeof publish) => <button ref={ref} type="button" className="button primary" disabled={!online}
    aria-haspopup="dialog" onClick={event => openDialog(event, () => setPublishing(true))}><Glyph name="upload" />publish page</button>
  const retry = <Button disabled={!online} busy={query.isFetching} onClick={() => void query.refetch()}>retry pages</Button>

  // Back from the reader lands on the row that was open. After the shell's heading focus (a layout effect), so this wins.
  const loaded = !!query.data
  useEffect(() => {
    if (loaded && focus) list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(focus)}"]`)?.focus()
  }, [loaded, focus])

  // Touch has no hover prefetch: load the reader once the library is idle, so a first tap opens it at once. Safari has no requestIdleCallback.
  useEffect(() => {
    const idle = window.requestIdleCallback ?? ((run: () => void) => setTimeout(run, 1))
    idle(() => void import('./pageReader').catch(() => {}))
  }, [])

  // j/k and the arrows move between rows (enter opens the focused row's link); down from the search box enters the list.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const steps: Record<string, number> = { j: 1, ArrowDown: 1, k: -1, ArrowUp: -1 }
      const step = steps[event.key]
      const fromSearch = event.target instanceof HTMLInputElement && list.current?.contains(event.target)
      if (!step || (fromSearch ? event.key !== 'ArrowDown' || event.metaKey || event.ctrlKey || event.altKey : ignoreHotkey(event))) return
      const rows = [...list.current?.querySelectorAll<HTMLElement>('a[data-id]') ?? []]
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
      .then(() => navigate(pageLink(id), { state: readerState(here) }))
  }

  return <main className="pages">
    <title>pages · neenmachine</title>
    <PageHeader title="pages">{(!query.data || query.data.length > 0) && publishButton(publish)}</PageHeader>
    <div ref={list} className="pages-list">
      <div className="pages-toolbar">
        {!!query.data?.length && <SearchField label="search pages" placeholder="search pages…" value={search} onChange={setSearch} />}
        {!online && <p className="muted" role="status">{pagesOffline}{query.data && ' showing saved results.'}</p>}
        {query.isError && <div className="pages-feedback" role="alert"><p>{query.data ? 'could not refresh pages. showing saved results.' : 'could not load pages.'}</p>{retry}</div>}
      </div>
      {!!items.length && <ul className="rows">
        {items.map(page => <li key={page.id} className="row">
          <Link to={pageLink(page.id)} onClick={event => read(event, page.id)} data-id={page.id}><Icon name="page" /><span className="row-title">{page.title}</span></Link>
          <span className="cell time"><Ago iso={page.updated_at} /></span>
        </li>)}
      </ul>}
      {query.isPending && online && <p className="empty-state" role="status">loading pages…</p>}
      {!query.data?.length && query.data && <div className="empty-state"><p>no published pages yet. publish from an artifact, a folder, or an HTML or ZIP file.</p>{publishButton(publish)}</div>}
      {!!query.data?.length && !items.length && <div className="empty-state"><p>no matching pages.</p>
        <button type="button" className="button" onClick={() => setSearch('')}>clear search</button></div>}
    </div>
    {publishing && <Publication command={{ action: 'publish' }} onClose={() => setPublishing(false)} onSaved={page => void navigate(pageLink(page.id), { state: readerState(here) })} />}
  </main>
}
