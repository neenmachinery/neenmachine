import { useEffect, useRef, useState } from 'react'
import { Link, redirect, type LoaderFunctionArgs, useNavigate } from 'react-router'
import { openDialog } from '../Dialog'
import { Ago } from '../Time'
import { useUrlSearch } from '../useUrlSearch'
import { Button, Glyph, PageHeader, SearchField } from '../ui'
import { Publication } from './pagePublication'
import { pageLink } from './pagesApi'
import { lastRead, pagesOffline, usePages } from './pagesQuery'

// Old links opened a page in a side panel with `?id=`; the reader at /pages/:id is the only way to open one now.
export function loader({ request }: LoaderFunctionArgs) {
  const id = new URL(request.url).searchParams.get('id')
  return id ? redirect(pageLink(id)) : null
}

export function Component() {
  const navigate = useNavigate()
  const [search, setSearch] = useUrlSearch({ drop: [] })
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
    if (!loaded || !lastRead.id) return
    list.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(lastRead.id)}"]`)?.focus()
    lastRead.id = ''
  }, [loaded])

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
          <Link to={pageLink(page.id)} state={{ library: true }} data-id={page.id}><Glyph name="html" /><span className="row-title">{page.title}</span></Link>
          <span className="cell time"><Ago iso={page.updated_at} /></span>
        </li>)}
      </ul>}
      {query.isPending && online && <p className="empty-state" role="status">loading pages…</p>}
      {!query.data?.length && query.data && <div className="empty-state"><p>no published pages yet. publish from an artifact, a folder, or an HTML or ZIP file.</p>{publishButton(publish)}</div>}
      {!!query.data?.length && !items.length && <div className="empty-state"><p>no matching pages.</p>
        <button type="button" className="button" onClick={() => setSearch('')}>clear search</button></div>}
    </div>
    {publishing && <Publication command={{ action: 'publish' }} onClose={() => setPublishing(false)} onSaved={page => void navigate(pageLink(page.id))} />}
  </main>
}
