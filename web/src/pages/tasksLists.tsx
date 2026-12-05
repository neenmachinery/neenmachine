import { onlineManager, useInfiniteQuery } from '@tanstack/react-query'
import { useTicketPages } from './tasksQuery'
import { docsQuery, projectsQuery, useOffsetPages } from './tasksEntities'
import { type RefObject, useEffect, useLayoutEffect, useMemo, useRef } from 'react'
import { Link } from 'react-router'
import { ListDetail } from '../ListDetail'
import { Ago } from '../Time'
import { Glyph } from '../ui'
import { type Doc, failure, type Project, type Ticket } from './tasksApi'
import { NEW, validLabel, statusName, type Filters, StatusGlyph, plural } from './tasksFilters'
import { ProjectForm, TicketForm, DocForm } from './tasksForms'
import { ProjectPanel, TicketPanel, DocPanel } from './tasksPanels'

// What an entity list says besides its rows: loading, a failed first read, or rows kept from an earlier read.
function ReadStatus({ list }: { list: Pick<ReturnType<typeof useOffsetPages>, 'loading' | 'error' | 'stale' | 'refetch'> }) {
  if (list.loading) return <p className="list-note muted" role="status">loading…</p>
  if (list.error) return <p className="alert" role="alert">{failure(list.error)} <button type="button" className="button" onClick={list.refetch}>retry</button></p>
  if (!list.stale) return null
  return onlineManager.isOnline()
    ? <p className="list-note muted" role="status">could not refresh; showing the rows read before. <button type="button" className="button ghost" onClick={list.refetch}>retry</button></p>
    : <p className="list-note muted" role="status">offline; showing the rows read before.</p>
}

// `left` is the count still to load, or null when the list has more but does not count them.
// The button stays focusable while loading; when the page arrives, focus moves from it to the first new row.
function More({ left, more, loadMore }: { left: number | null; more: string; loadMore: () => void }) {
  const button = useRef<HTMLButtonElement>(null)
  const resume = useRef<{ list: Element; shown: number } | null>(null)
  const loading = more === 'loading'
  const failed = !loading && more !== 'idle'
  useEffect(() => {
    if (loading || !resume.current) return
    const { list, shown } = resume.current
    resume.current = null
    const active = document.activeElement
    if (!failed && (active === button.current || active === document.body)) list.querySelectorAll<HTMLElement>('[data-id]')[shown]?.focus()
  }, [loading])
  if (left !== null && left <= 0) return null
  return (
    <p className="list-note">
      <button ref={button} type="button" className="button ghost" aria-disabled={loading} onClick={() => {
        if (loading) return
        const list = button.current?.closest('.list-column')
        resume.current = list ? { list, shown: list.querySelectorAll('[data-id]').length } : null
        loadMore()
      }}>
        {loading ? 'loading…' : failed ? 'retry' : left === null ? 'show more' : `show more (${left} left)`}
      </button>
      {failed && <span role="alert"> {more}</span>}
    </p>
  )
}

function Cell({ iso }: { iso: string }) {
  return <span className="cell time"><Ago iso={iso} /></span>
}

type Callbacks<T> = { onCreated: (item: T) => void; onDeleted: (name: string) => void; onChanged: () => void }

export function Projects({ filters, onCreated, onDeleted, onChanged }: { filters: Filters } & Callbacks<Project>) {
  const paging = useOffsetPages(projectsQuery(filters.q, filters.archived))
  // Projects are selected by key, so a link names the project.
  const rows = useMemo(() => paging.items.map((project) => ({ ...project, id: project.key })), [paging.items])
  return (
    <ListDetail items={rows}
      title={(project) => <><span className="tasks-key">{project.key}</span><span className="row-title">{project.name}</span></>}
      meta={(project) => <>
        {project.archived && <span className="cell tasks-tag">archived</span>}
        <span className="cell tasks-count">{project.open_ticket_count} open</span>
        <Cell iso={project.updated_at} />
      </>}
      href={(project) => `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`}
      toolbar={<ReadStatus list={paging} />}
      panel={(id) => id === NEW
        ? <ProjectForm onSaved={onCreated} />
        : <ProjectPanel key={id} projectKey={id} item={paging.items.find(({ key }) => key === id)} onChanged={onChanged} onDeleted={() => onDeleted(id)} />}>
      {!paging.loading && !paging.error && rows.length === 0 && <p className="list-note muted">{filters.q ? 'no projects match.' : 'no projects yet. choose new project to start one.'}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}

export function Tickets({ path, filters, anchor, onCreated, onDeleted, onChanged }:
  { path: string; filters: Filters; anchor: RefObject<{ id: string; top: number } | null> } & Callbacks<Ticket>) {
  const paging = useTicketPages(path)
  const noProjects = useInfiniteQuery(projectsQuery('', false)).data?.pages[0]?.items.length === 0
  const box = useRef<HTMLDivElement>(null)
  // Tickets are selected by their human key, so `?id=NM-12` opens even when NM-12 is not loaded.
  // Pages arrive in queue order (status group, most urgent, newest), so new rows append below the reader.
  const rows = useMemo(() => paging.items.map((ticket) => ({ ...ticket, id: ticket.key })), [paging.items])
  const focused = useRef<{ id: string; index: number }>(null)
  const rowAt = (id: string) => box.current?.querySelector<HTMLElement>(`.rows [data-id="${CSS.escape(id)}"]`)
  useLayoutEffect(() => {
    // After `N updates`, the row that was first on screen returns to the same place (after ListDetail's own adjustment).
    const list = box.current?.querySelector<HTMLElement>('.list-column')
    const row = anchor.current && rowAt(anchor.current.id)
    if (list && row) list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.current!.top
    // A focused row deleted elsewhere hands focus to the row that took its place, or the one before it.
    const gone = focused.current
    if (gone && document.activeElement === document.body && rows.length && !rows.some(({ id }) => id === gone.id)) {
      rowAt(rows[Math.min(gone.index, rows.length - 1)].id)?.focus({ preventScroll: true })
    }
  }, [paging.items])
  const filtered = filters.arc || filters.status.length || filters.priority.length || (validLabel(filters.label) && filters.label) || filters.q
  return (<div ref={box} className="tasks-tickets" onFocus={(event) => {
    const id = (event.target as HTMLElement).closest<HTMLElement>('.rows [data-id]')?.dataset.id
    focused.current = id ? { id, index: rows.findIndex((row) => row.id === id) } : null
  }}>
    <ListDetail items={rows} group={(ticket) => statusName(ticket.status)}
      title={(ticket) => <><StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span><span className="row-title">{ticket.title}</span></>}
      meta={(ticket) => <>
        <span className="cell tasks-labels">{ticket.arc && <span className="tasks-tag tasks-arc-tag">{ticket.arc.title}</span>}{ticket.labels.map((label) => <span key={label} className="tasks-tag">{label}</span>)}</span>
        <span className={`cell tasks-priority ${ticket.priority}`}>{ticket.priority === 'none' ? '' : ticket.priority}</span>
        <Cell iso={ticket.updated_at} />
      </>}
      href={() => null}
      panel={(id) => id === NEW
        ? <TicketForm project={filters.project} arc={filters.arc} onSaved={onCreated} />
        : <TicketPanel key={id} ticketKey={id} onChanged={onChanged} onDeleted={() => onDeleted(id)} />}>
      <p className="sr-only" aria-live="polite">{plural(rows.length, 'ticket')}{paging.hasMore ? ' shown, more available' : ''}</p>
      {paging.error ? <p className="alert" role="alert">{failure(paging.error)}</p>
        : paging.loading ? <p className="list-note muted" role="status">loading…</p>
        : paging.missing ? <p className="list-note muted">{filters.arc && filters.arc !== 'none' ? <>arc unavailable. <Link to={`/tasks?view=tickets&project=${encodeURIComponent(filters.project)}`}>choose another arc</Link>.</> : <>project {filters.project} does not exist. it was deleted, or the link is wrong. <Link to="/tasks">all tickets</Link></>}</p>
        : rows.length === 0 && (filtered || !noProjects
          ? <p className="list-note muted">{filtered ? 'no tickets match these filters.' : 'no tickets yet. choose new ticket to add one.'}</p>
          : <div className="empty-state">
            <p>no projects yet. create a project first, then add tickets to it.</p>
            <span className="empty-actions"><Link className="button" data-panel-opener="empty-tickets" to={`/tasks?view=projects&id=${NEW}`}>new project</Link></span>
          </div>)}
      <More left={paging.hasMore ? null : 0} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  </div>)
}

export function Docs({ filters, project, onCreated, onDeleted, onChanged }: { filters: Filters; project?: Project | null } & Callbacks<Doc>) {
  const paging = useOffsetPages({ ...docsQuery(filters.project, filters.q), enabled: !!filters.project })
  return (
    <ListDetail items={paging.items}
      title={(doc) => <><Glyph name="text" /><span className="row-title">{doc.title}</span></>}
      meta={(doc) => <Cell iso={doc.updated_at} />}
      href={() => null}
      panel={(id, row) => id === NEW
        ? project ? <DocForm project={project.key} onSaved={onCreated} /> : <p className="muted">choose a project first.</p>
        : <DocPanel key={id} docId={id} item={row} onChanged={onChanged} onDeleted={(title) => onDeleted(title)} />}
      toolbar={filters.project && !paging.missing && <ReadStatus list={paging} />}>
      {!filters.project ? <p className="list-note muted">docs belong to a project. choose one above or <Link to="/tasks?view=projects">browse projects</Link>.</p>
        : paging.missing ? <p className="list-note muted">project {filters.project} does not exist. it was deleted, or the link is wrong.</p>
        : !paging.loading && !paging.error && paging.items.length === 0 && <p className="list-note muted">{filters.q ? 'no docs match.' : `no docs in ${filters.project} yet. choose new doc to write one.`}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}
