import { useTicketPages } from './tasksQuery'
import { type RefObject, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router'
import { ListDetail } from '../ListDetail'
import { Ago } from '../Time'
import { Glyph } from '../ui'
import { type Arc, type Doc, failure, get, isDoc, isPage, isProject, type Page, type Project, type Ticket, type TrashEntry } from './tasksApi'
import { NEW, validLabel, statusName, type Filters, StatusGlyph, plural } from './tasksFilters'
import { ProjectForm, TicketForm, DocForm, RestoreFromTrash } from './tasksForms'
import { ProjectPanel, TicketPanel, DocPanel } from './tasksPanels'

// The loader's first page, then the "more" pages added here until the next load.
function usePaging<T extends { id: string }>(first: Page<T> | null, path: string, valid: (body: any) => boolean) {
  const [state, setState] = useState({ first, items: first?.items ?? [], total: first?.total ?? 0 })
  const [more, setMore] = useState('idle')
  const shown = useRef(first)
  shown.current = first
  if (state.first !== first) {
    setState({ first, items: first?.items ?? [], total: first?.total ?? 0 })
    setMore('idle')
  }
  async function loadMore() {
    setMore('loading')
    try {
      const page = await get<Page<T>>(`${path}&offset=${state.items.length}`, isPage(valid))
      if (shown.current !== first) return
      setState((current) => ({ ...current, total: page.total, items: [...current.items, ...page.items.filter((item) => !current.items.some(({ id }) => id === item.id))] }))
      setMore('idle')
    } catch (error) {
      setMore(failure(error))
    }
  }
  return { ...state, more, loadMore }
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

type ListActions<T> = { backFocus: RefObject<HTMLButtonElement | null>; onCreated: (item: T) => void; onDeleted: (entry: TrashEntry) => void; onChanged: () => void }

export function Projects({ data, path, q, backFocus, onCreated, onDeleted, onChanged }: { data: Page<Project>; path: string; q: string } & ListActions<Project>) {
  const paging = usePaging(data, path, isProject)
  // Projects are selected by key, so a link names the project.
  const rows = useMemo(() => paging.items.map((project) => ({ ...project, id: project.key })), [paging.items])
  return (
    <ListDetail items={rows} backFocus={backFocus}
      title={(project) => <><span className="tasks-key">{project.key}</span><span className="row-title">{project.name}</span></>}
      meta={(project) => <>
        {project.archived && <span className="cell tasks-tag">archived</span>}
        <span className="cell tasks-count">{project.open_ticket_count} open</span>
        <Cell iso={project.updated_at} />
      </>}
      href={(project) => `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`}
      panel={(id, row) => id === NEW
        ? <ProjectForm onSaved={onCreated} />
        : <ProjectPanel key={id} projectKey={id} item={row} onChanged={onChanged} onDeleted={onDeleted} />}>
      {rows.length === 0 && <p className="list-note muted">{q ? 'no projects match.' : 'no projects yet. choose new project to start one.'}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}

export function Tickets({ path, filters, projects, arcs, anchor, backFocus, onCreated, onDeleted, onChanged }:
  { path: string; filters: Filters; projects: Project[]; arcs?: Arc[]; anchor: RefObject<{ id: string; top: number } | null> } & ListActions<Ticket>) {
  const paging = useTicketPages(path)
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
  const filtered = filters.arc || filters.status.length || filters.priority.length || filters.labels.some(validLabel) || filters.q
  return (<div ref={box} className="tasks-tickets" onFocus={(event) => {
    const id = (event.target as HTMLElement).closest<HTMLElement>('.rows [data-id]')?.dataset.id
    focused.current = id ? { id, index: rows.findIndex((row) => row.id === id) } : null
  }}>
    <ListDetail items={rows} backFocus={backFocus} group={(ticket) => statusName(ticket.status)}
      title={(ticket) => <><span className="tasks-key">{ticket.key}</span><span className="row-title">{ticket.title}</span></>}
      meta={(ticket) => <>
        <span className="tasks-ticket-scope">
          <span className="cell" title={ticket.project.name}>{ticket.project.name}</span>
          {ticket.arc && <span className="tasks-ticket-dot" aria-hidden="true">·</span>}
          <span className="cell" title={ticket.arc?.title}>{ticket.arc?.title}</span>
        </span>
        <span className="tasks-ticket-state">
          <span className="tasks-ticket-status"><StatusGlyph status={ticket.status} />{statusName(ticket.status)}</span>
          <span className={`cell tasks-priority ${ticket.priority}`}>{ticket.priority === 'none' ? 'no priority' : ticket.priority}</span>
        </span>
        <span className="cell tasks-labels" title={ticket.labels.join(', ')}>{ticket.labels.map((label) => <span key={label} className="tasks-tag">{label}</span>)}</span>
        <Cell iso={ticket.updated_at} />
      </>}
      href={() => null}
      panel={(id) => id === NEW
        ? <TicketForm key={JSON.stringify([filters.project, filters.arc])} projects={projects} project={filters.project} arcs={arcs} arc={filters.arc} onSaved={onCreated} />
        : <TicketPanel key={id} ticketKey={id} onChanged={onChanged} onDeleted={onDeleted} />}>
      <p className="sr-only" aria-live="polite">{plural(rows.length, 'ticket')}{paging.hasMore ? ' shown, more available' : ''}</p>
      {paging.error ? <p className="alert" role="alert">{failure(paging.error)}</p>
        : paging.loading ? <p className="list-note muted" role="status">loading…</p>
        : paging.missing ? <p className="list-note muted">{filters.arc && filters.arc !== 'none' ? <>arc unavailable. <Link to={`/tasks?${new URLSearchParams({ view: filters.view, ...(filters.project ? { project: filters.project } : {}) })}`}>clear arc filter</Link>.</> : <>project {filters.project} is in trash, or the link is wrong. <RestoreFromTrash q={filters.project ?? ''} />, or see <Link to="/tasks?view=tickets">all tickets</Link>.</>}</p>
        : rows.length === 0 && (filtered || projects.length
          ? <p className="list-note muted">{filtered ? 'no tickets match these filters.' : filters.view === 'history' ? 'no tickets in history yet. done and canceled tickets move here after seven days.' : 'no tickets in this queue. choose new ticket to add one.'}</p>
          : <div className="empty-state">
            <p>no projects yet. create a project first, then add tickets to it.</p>
            <span className="empty-actions"><Link className="button" data-panel-opener="empty-tickets" to={`/tasks?view=projects&id=${NEW}`}>new project</Link></span>
          </div>)}
      <More left={paging.hasMore ? null : 0} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  </div>)
}

export function Docs({ data, path, filters, project, missing, backFocus, onCreated, onDeleted, onChanged }:
  { data: Page<Doc> | null; path: string; filters: Filters; project?: Project; missing: boolean } & ListActions<Doc>) {
  const paging = usePaging(data, path, isDoc)
  return (
    <ListDetail items={paging.items} backFocus={backFocus}
      title={(doc) => <><Glyph name="text" /><span className="row-title">{doc.title}</span></>}
      meta={(doc) => <Cell iso={doc.updated_at} />}
      href={() => null}
      panel={(id, row) => id === NEW
        ? project ? <DocForm key={project.key} project={project.key} onSaved={onCreated} /> : <p className="muted">choose a project first.</p>
        : <DocPanel key={id} docId={id} item={row} onChanged={onChanged} onDeleted={onDeleted} />}>
      {!filters.project ? <p className="list-note muted">docs belong to a project. choose one above or <Link to="/tasks?view=projects">browse projects</Link>.</p>
        : missing ? <p className="list-note muted">project {filters.project} is in trash, or the link is wrong. <RestoreFromTrash q={filters.project} />.</p>
        : paging.items.length === 0 && <p className="list-note muted">{filters.q ? 'no docs match.' : `no docs in ${filters.project} yet. choose new doc to write one.`}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}
