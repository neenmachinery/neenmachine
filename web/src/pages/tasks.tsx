import { useQuery, useQueryClient } from '@tanstack/react-query'
import { feedRunning, lastCursor, refreshTickets, useTaskChanges } from './tasksQuery'
import { type MouseEvent, useCallback, useEffect, useLayoutEffect, useRef } from 'react'
import { Link, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useLocation, useNavigationType, useSearchParams } from 'react-router'
import { selectId } from '../ListDetail'
import { notice } from '../notice'
import { queryClient } from '../queryClient'
import { PageHeader, SearchField } from '../ui'
import { useUrlSearch } from '../useUrlSearch'
import { get, type ChangePage, isChangePage, query } from './tasksApi'
import { docsQuery, projectQuery, projectsQuery, refreshEntities } from './tasksEntities'
import { views, type View, pageSize, NEW, validLabel, readFilters, statusOptions, priorityOptions, plural, LabelFilter, Choices, ProjectPicker, ArcPicker } from './tasksFilters'
import { ticketDrafts } from './tasksForms'
import { Projects, Tickets, Docs } from './tasksLists'

// The Query cache owns every row; the loader only starts the page: the change feed's first cursor, and the shown
// view's first reads from the cache (or the network on a first visit), so the page opens with its rows.
export async function loader({ request: { url, signal } }: LoaderFunctionArgs) {
  const { view, project, q, archived } = readFilters(new URL(url).searchParams)
  // The feed starts where the last page's feed stopped, so a page entered again (Back, Forward) waits for no read.
  // Else the cursor is read beside these reads and before any ticket query of this page (a running feed keeps its
  // own). The feed reads it itself if this fails.
  const reading = feedRunning() ? null
    : lastCursor() ?? get<ChangePage>('/changes', isChangePage, signal).then(({ next_cursor }) => next_cursor, () => null)
  // A failed read shows on the page, with its retry.
  const ensure = (read: Promise<unknown>) => read.catch(() => {})
  await Promise.all([
    view === 'projects' && ensure(queryClient.ensureInfiniteQueryData(projectsQuery(q, archived))),
    view !== 'projects' && project && ensure(queryClient.ensureQueryData(projectQuery(project))),
    view === 'docs' && project && ensure(queryClient.ensureInfiniteQueryData(docsQuery(project, q))),
  ])
  return { cursor: await reading }
}

// Views, filters and selection change only the URL within the page: the cache shows their rows at once (also on
// back and forward) and refreshes them. Only entering the page runs the loader.
export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  return currentUrl.pathname === nextUrl.pathname ? false : defaultShouldRevalidate
}

export function Component() {
  const { cursor } = useLoaderData<typeof loader>()
  const [params, setParams] = useSearchParams()
  const filters = readFilters(params)
  const { key } = useLocation()
  const navigationType = useNavigationType()
  const main = useRef<HTMLElement>(null)
  const panelOpeners = useRef(new Map<string, string>())

  // The view changes unmount ListDetail and its opener. Remember the action, not the DOM node.
  const rememberPanelOpener = (event: MouseEvent<HTMLElement>) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    const opener = (event.target as Element).closest<HTMLElement>('a[data-panel-opener]')?.dataset.panelOpener
    if (opener) panelOpeners.current.set(key, opener)
  }
  useEffect(() => {
    if (navigationType !== 'POP') return
    const opener = panelOpeners.current.get(key)
    // Run after ListDetail focuses the restored sheet on phones.
    if (opener) main.current?.querySelector<HTMLElement>(`a[data-panel-opener="${CSS.escape(opener)}"]`)?.focus()
  }, [key, navigationType])

  const client = useQueryClient()
  const refresh = () => { void refreshTickets(client); void refreshEntities(client) }
  const [search, setSearch] = useUrlSearch({ drop: ['id'] })
  const ticketList = () => main.current?.querySelector<HTMLElement>('.tasks-tickets .list-column')
  // Updates that would move ticket rows wait while the reader is scrolled into the list.
  const changes = useTaskChanges(cursor, (key) => ticketDrafts.has(key), () => !ticketList()?.scrollTop)
  const anchor = useRef<{ id: string; top: number }>(null)
  // The feed's controls go away once they have done their job. When one had focus, focus moves on to the list
  // (or the current view), not to the page.
  const dropped = useRef(false)
  // Stable, so React runs its cleanup only when the control unmounts (before it leaves the document).
  const keepFocus = useCallback((node: HTMLElement | null) => () => { if (node === document.activeElement) dropped.current = true }, [])
  useLayoutEffect(() => {
    if (!dropped.current) return
    dropped.current = false
    ;(ticketList() ?? main.current?.querySelector<HTMLElement>('.tasks-views a[aria-current]'))?.focus({ preventScroll: true })
  })
  const showUpdates = () => {
    const list = ticketList()
    const top = list?.getBoundingClientRect().top ?? 0
    const row = [...list?.querySelectorAll<HTMLElement>('.rows [data-id]') ?? []].find((row) => row.getBoundingClientRect().bottom > top)
    anchor.current = row ? { id: row.dataset.id!, top: row.getBoundingClientRect().top - top } : null
    void changes.showUpdates().finally(() => requestAnimationFrame(() => {
      // Then on to the row the reader was looking at.
      const list = ticketList(), active = document.activeElement
      const target = anchor.current && list?.querySelector<HTMLElement>(`.rows [data-id="${CSS.escape(anchor.current.id)}"]`)
      if (active === list || active === document.body) {
        ;(target || list)?.focus({ preventScroll: true })
        // The row's scroll margin keeps it clear of the sticky group label.
        target?.scrollIntoView({ block: 'nearest' })
      }
      anchor.current = null
    }))
  }

  const setFilter = (changes: Record<string, string | null>) => setParams((current) => {
    const next = new URLSearchParams(current)
    for (const [name, value] of Object.entries(changes)) {
      if (value) next.set(name, value)
      else next.delete(name)
    }
    return next
  }, { replace: true, preventScrollReset: true })
  const select = (id: string | null) => setParams((current) => selectId(current, id), { replace: true, preventScrollReset: true })
  const created = (id: string, text: string) => {
    notice.success(text)
    select(id)
    refresh()
  }
  const deleted = (text: string) => {
    notice.success(text)
    select(null)
    refresh()
  }

  const { view, project } = filters
  const current = useQuery({ ...projectQuery(project), enabled: !!project && view !== 'projects' }).data
  const viewUrl = (name: View) => `/tasks?${query({ view: name, project: name === 'projects' ? undefined : project })}`
  const newLabel = { projects: 'new project', tickets: 'new ticket', docs: 'new doc' }[view]
  // The rows of the ticket view's query.
  const ticketsPath = `/tickets?${query({ project, status: filters.status.join(','), priority: filters.priority.join(','),
    label: validLabel(filters.label) ? filters.label : undefined, arc: filters.arc, q: filters.q, limit: String(pageSize) })}`

  return (
    <main ref={main} className="tasks" onClickCapture={rememberPanelOpener}>
      <title>{`${view}${current ? ` · ${current.key}` : ''} · tasks · neenmachine`}</title>
      <PageHeader title="tasks">
        <span className="tasks-feed" role="status">
          {changes.paused && <span className="tasks-feed-text muted">updates paused</span>}
          {changes.paused === 'failed' && <button ref={keepFocus} type="button" className="button ghost" onClick={() => void changes.retry()}>retry</button>}
          {view === 'tickets' && changes.updates > 0 && <button ref={keepFocus} type="button" className="button" onClick={showUpdates}>{plural(changes.updates, 'update')}</button>}
        </span>
        <nav className="tasks-views" aria-label="views">
          {views.map((name) => <Link key={name} className="button ghost" to={viewUrl(name)} aria-current={name === view ? 'page' : undefined}>{name}</Link>)}
        </nav>
        {(view !== 'docs' || current) && (
          <button type="button" className="button primary" onClick={() => setParams((current) => selectId(current, NEW), { preventScrollReset: true })}>{newLabel}</button>
        )}
      </PageHeader>

      <div className="filter-bar" role="search" aria-label={view}>
        {view !== 'projects' && <ProjectPicker value={project} all={view === 'tickets' ? 'all active projects' : undefined}
          placeholder={view === 'docs' ? 'choose a project' : 'all active projects'} onValueChange={(key) => setFilter({ project: key, arc: null, id: null, tab: null })} />}
        {view === 'tickets' && <>
          {project && <span className="tasks-arc-filter"><ArcPicker key={project} project={project} value={filters.arc}
            fixed={[{ value: '', label: 'all arcs' }, { value: 'none', label: 'unassigned' }]} onValueChange={(arc) => setFilter({ arc, id: null, tab: null })} /></span>}
          <Choices label="status" all={statusOptions} value={filters.status} onChange={(value) => setFilter({ status: value.join(',') })} />
          <Choices label="priority" all={priorityOptions} value={filters.priority} onChange={(value) => setFilter({ priority: value.join(',') })} />
          <LabelFilter key={filters.label} value={filters.label} onChange={(label) => setFilter({ label })} />
          {(project || filters.arc || filters.status.length > 0 || filters.priority.length > 0 || filters.label) && (
            <button type="button" className="button ghost filter-clear" onClick={(event) => {
              event.currentTarget.parentElement?.querySelector('button')?.focus()
              setFilter({ project: null, arc: null, status: null, priority: null, label: null, id: null, tab: null })
            }}>clear</button>
          )}
        </>}
        {view === 'projects' && (
          <button type="button" className="button ghost toggle" aria-pressed={filters.archived} onClick={() => setFilter({ archived: filters.archived ? null : 'all' })}>include archived</button>
        )}
        {(view !== 'docs' || project) && (
          <SearchField label={`search ${view}`} placeholder={`search ${view}`} value={search} onChange={setSearch} />
        )}
      </div>

      {view === 'projects' && <Projects filters={filters}
        onCreated={(project) => created(project.key, `created project ${project.key}.`)} onDeleted={(key) => deleted(`deleted project ${key}.`)} onChanged={refresh} />}
      {view === 'tickets' && <Tickets path={ticketsPath} filters={filters} anchor={anchor}
        onCreated={(ticket) => created(ticket.key, `created ${ticket.key}.`)} onDeleted={(key) => deleted(`deleted ${key}.`)} onChanged={refresh} />}
      {view === 'docs' && <Docs filters={filters} project={current}
        onCreated={(doc) => created(doc.id, `created ${doc.title}.`)} onDeleted={(title) => deleted(`deleted ${title}.`)} onChanged={refresh} />}
    </main>
  )
}
