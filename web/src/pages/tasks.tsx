import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { feedRunning, refreshTickets, ticketListQuery, ticketQuery, useServerVersion, useTaskChanges, useTicketPages, useTicketStatusChange } from './tasksQuery'
import { Dialog, openDialog } from '../Dialog'
import { type FormEvent, type KeyboardEvent as KeyEvent, type MouseEvent, type ReactNode, type RefObject, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { data, Link, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useLocation, useNavigation, useNavigationType, useRevalidator, useSearchParams } from 'react-router'
import { ListDetail, selectId } from '../ListDetail'
import { Markdown } from '../Markdown'
import { Ago, Time } from '../Time'
import { notice } from '../notice'
import { FilterMenu, Glyph, LegacyMenu as Menu, type Option, PageHeader, SearchField, Select } from '../ui'
import { useUrlSearch } from '../useUrlSearch'
import {
  ApiError, type Arc, arcPath, arcStatuses, type ArcStatus, type Author, type Comment, type Doc, docPath, failure, formatLinks, get, invalidField,
  type ChangePage, isArc, isChangePage, isComment, isCommentAdded, isDoc, isPage, isProject, isTicket, type Page, parseLabels, parseLinks, priorities,
  type Priority, type Project, projectPath, query, request, type Status, statuses, type Ticket, ticketPath,
} from './tasksApi'

const views = ['projects', 'tickets', 'docs'] as const
type View = (typeof views)[number]
const pageSize = 50
// The panel of `?id=new` is the create form of the current view; no project key, ticket key or doc id is "new".
const NEW = 'new'

const validLabel = (value: string) => value === '' || /^[a-z0-9][a-z0-9_-]{0,31}$/.test(value)

const statusName = (status: string) => status.replace('_', ' ')
const list = (value: string | null, allowed: readonly string[]) => (value ?? '').split(',').filter((part) => allowed.includes(part))
const arcValue = (value: string | null, view: View) => {
  if (value === 'none' && view === 'tickets' || value === NEW && view === 'projects') return value
  return /^[0-9a-f]{32}$/.test(value ?? '') ? value! : ''
}

// The page state in the URL. An unknown view opens tickets, the daily view of all active projects.
export function readFilters(params: URLSearchParams) {
  const view = views.find((name) => name === params.get('view')) ?? 'tickets'
  const project = (params.get('project') ?? '').trim().toUpperCase()
  return {
    view,
    project,
    status: list(params.get('status'), statuses) as Status[],
    priority: list(params.get('priority'), priorities) as Priority[],
    label: params.get('label') ?? '',
    arc: view === 'tickets' && !project ? '' : arcValue(params.get('arc'), view),
    q: params.get('q') ?? '',
    archived: params.get('archived') === 'all',
  }
}
type Filters = ReturnType<typeof readFilters>

// A list that cannot exist (docs without a project) or whose project is gone is null.
async function orMissing<T>(load: Promise<T>, codes = ['project_not_found']): Promise<T | null> {
  try {
    return await load
  } catch (error) {
    if (error instanceof ApiError && codes.includes(error.code)) return null
    throw error
  }
}

export async function loader(args: LoaderFunctionArgs) {
  try {
    return await loadTasks(args)
  } catch (error) {
    if (error instanceof TypeError || (error instanceof ApiError && error.status >= 500)) throw error
    if (error instanceof ApiError) throw data(error.message, { status: error.status })
    throw data('the tasks service sent a response this page cannot read.', { status: 500 })
  }
}

async function loadTasks({ request: { url, signal } }: LoaderFunctionArgs) {
  const filters = readFilters(new URL(url).searchParams)
  const { view, project, q, arc } = filters
  // The change feed's first cursor, read beside the loader's reads and before any ticket query of this page,
  // once per page mount (a running feed keeps its own). The feed reads it itself if this fails.
  const reading = feedRunning() ? null : get<ChangePage>('/changes', isChangePage, signal).then(({ next_cursor }) => next_cursor, () => null)
  if (view === 'projects') {
    const path = `/projects?${query({ q, archived: filters.archived ? 'all' : undefined, limit: String(pageSize) })}`
    const list = await get<Page<Project>>(path, isPage(isProject), signal)
    return { filters, path, cursor: await reading, projects: [] as Project[], arcs: undefined as Arc[] | undefined, list }
  }
  const path = view === 'tickets'
    ? `/tickets?${query({ project, status: filters.status.join(','), priority: filters.priority.join(','), label: validLabel(filters.label) ? filters.label : undefined, arc, q, limit: String(pageSize) })}`
    : `${projectPath(project)}/docs?${query({ q, limit: String(pageSize) })}`
  // shortcut: the project pickers load the first 500 projects; page them when there are more.
  const [projects, rows, arcs] = await Promise.all([
    get<Page<Project>>('/projects?archived=all&limit=500', isPage(isProject), signal),
    view === 'tickets' || !project ? null : orMissing(get<Page<Doc>>(path, isPage(isDoc), signal)),
    view === 'tickets' && project ? orMissing(get<Page<Arc>>(`${projectPath(project)}/arcs?limit=${pageSize}`, isPage(isArc), signal)) : null,
  ])
  return { filters, path, cursor: await reading, projects: projects.items, arcs: arcs?.items, list: rows }
}

// Moving the selection (`?id=`) keeps the loaded rows and their "more" pages; other changes reload.
export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  const rest = (url: URL) => {
    const params = new URLSearchParams(url.search)
    params.delete('id')
    return `${url.pathname}?${params}`
  }
  return currentUrl.search !== nextUrl.search && rest(currentUrl) === rest(nextUrl) ? false : defaultShouldRevalidate
}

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

// Status glyphs in the Linear shapes; the group heading and the panel say the status in words.
const stroke = { fill: 'none', stroke: 'currentColor', strokeWidth: 1.5, strokeLinecap: 'round', strokeLinejoin: 'round' } as const
const statusGlyphs: Record<Status, [string, ReactNode]> = {
  backlog: ['grey', <circle cx="8" cy="8" r="5.5" {...stroke} strokeDasharray="2 2.3" />],
  todo: ['grey', <circle cx="8" cy="8" r="5.5" {...stroke} />],
  in_progress: ['yellow', <><circle cx="8" cy="8" r="5.5" {...stroke} /><path d="M8 4.5a3.5 3.5 0 0 1 0 7Z" fill="currentColor" /></>],
  done: ['indigo', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M5.5 8.25 7.25 10l3.25-3.5" {...stroke} stroke="var(--bg)" /></>],
  canceled: ['grey', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" {...stroke} stroke="var(--bg)" /></>],
}
function StatusGlyph({ status }: { status: Status }) {
  const [tone, shape] = statusGlyphs[status]
  return <svg className={`glyph ${tone}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">{shape}</svg>
}
function ArcStatusGlyph({ status }: { status: ArcStatus }) {
  const mapped: Record<ArcStatus, Status> = { planned: 'todo', active: 'in_progress', done: 'done', canceled: 'canceled' }
  return <StatusGlyph status={mapped[status]} />
}

const statusOptions: Option[] = statuses.map((value) => ({ value, label: statusName(value), icon: <StatusGlyph status={value} /> }))
const priorityOptions: Option[] = priorities.map((value) => ({ value, label: value === 'none' ? 'no priority' : value }))
const by = ({ name, login }: Author) => (login && login !== name ? `${name} (${login})` : name)
const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`

function Cell({ iso }: { iso: string }) {
  return <span className="cell time"><Ago iso={iso} /></span>
}

export function Component() {
  const data = useLoaderData<typeof loader>()
  const { filters } = data
  const [, setParams] = useSearchParams()
  const navigation = useNavigation()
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

  const { revalidate: refreshRoute } = useRevalidator()
  const client = useQueryClient()
  const revalidate = () => { void refreshTickets(client); return refreshRoute() }
  const [search, setSearch] = useUrlSearch({ drop: ['id'] })
  const ticketList = () => main.current?.querySelector<HTMLElement>('.tasks-tickets .list-column')
  // Updates that would move ticket rows wait while the reader is scrolled into the list.
  const changes = useTaskChanges(data.cursor, (key) => ticketDrafts.has(key), () => !ticketList()?.scrollTop)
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
    void revalidate()
  }
  const deleted = (text: string) => {
    notice.success(text)
    select(null)
    void revalidate()
  }

  const { view, project } = filters
  const current = data.projects.find(({ key }) => key === project)
  const active = data.projects.filter(({ archived }) => !archived)
  // Active projects, and the chosen one when it is archived (a direct link).
  const pickable = current?.archived ? [...active, current] : active
  const projectOptions = pickable.map(({ key, name, archived }) => ({ value: key, label: archived ? `${name} (archived)` : name, hint: key }))
  const viewUrl = (name: View) => `/tasks?${query({ view: name, project: name === 'projects' ? undefined : project })}`
  const arcOptions: Option[] = (data.arcs ?? []).map(({ id, title, status }) => ({ value: id, label: title, hint: statusName(status) }))
  const newLabel = { projects: 'new project', tickets: 'new ticket', docs: 'new doc' }[view]
  const pending = navigation.state === 'loading' && navigation.location.pathname === '/tasks'
  const missing = view === 'docs' && project && !data.list

  return (
    <main ref={main} className="tasks" aria-busy={pending || undefined} onClickCapture={rememberPanelOpener}>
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
        {(view !== 'docs' || (current && !missing)) && (
          <button type="button" className="button primary" onClick={() => setParams((current) => selectId(current, NEW), { preventScrollReset: true })}>{newLabel}</button>
        )}
      </PageHeader>

      <div className="filter-bar" role="search" aria-label={view}>
        {view !== 'projects' && (
          <Select label="project" value={project} onValueChange={(key) => setFilter({ project: key, arc: null, id: null, tab: null })}
            placeholder={view === 'docs' ? 'choose a project' : 'all active projects'} options={view === 'tickets' ? [{ value: '', label: 'all active projects' }, ...projectOptions] : projectOptions} />
        )}
        {view === 'tickets' && <>
          {project && <span className="tasks-arc-filter"><FilterMenu label="arc" value={filters.arc} active={!!filters.arc}
            onChange={(arc) => setFilter({ arc, id: null, tab: null })}
            options={[{ value: '', label: 'all arcs' }, { value: 'none', label: 'unassigned' }, ...arcOptions]} /></span>}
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

      {view === 'projects' && <Projects data={data.list as Page<Project>} path={data.path} q={filters.q}
        onCreated={(project) => created(project.key, `created project ${project.key}.`)} onDeleted={(key) => deleted(`deleted project ${key}.`)} onChanged={() => void revalidate()} />}
      {view === 'tickets' && <Tickets path={data.path} filters={filters} projects={active} arcs={data.arcs} anchor={anchor}
        onCreated={(ticket) => created(ticket.key, `created ${ticket.key}.`)} onDeleted={(key) => deleted(`deleted ${key}.`)} onChanged={() => void revalidate()} />}
      {view === 'docs' && <Docs data={data.list as Page<Doc> | null} path={data.path} filters={filters} project={current} missing={!!missing}
        onCreated={(doc) => created(doc.id, `created ${doc.title}.`)} onDeleted={(title) => deleted(`deleted ${title}.`)} onChanged={() => void revalidate()} />}
    </main>
  )
}

function LabelFilter({ value, onChange }: { value: string; onChange: (label: string) => void }) {
  const [invalid, setInvalid] = useState(!validLabel(value))
  return <>
    <input className="input tasks-label-filter" type="search" aria-label="label" placeholder="label" defaultValue={value}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? 'tasks-label-error' : undefined}
      autoComplete="off" spellCheck={false} onChange={(event) => { if (validLabel(event.currentTarget.value)) setInvalid(false) }}
      onBlur={(event) => {
        const label = event.currentTarget.value
        if (!validLabel(label)) setInvalid(true)
        else if (label !== value) onChange(label)
      }}
      onKeyDown={(event) => event.key === 'Enter' && event.currentTarget.blur()} />
    {invalid && <p className="alert tasks-label-error" id="tasks-label-error" role="alert">
      label must start with a letter or number and use only lowercase letters, numbers, _ or - (32 max)
    </p>}
  </>
}

// A multi-choice filter: a menu of checkboxes; the button names the chosen values.
function Choices({ label, all, value, onChange }: { label: string; all: Option[]; value: string[]; onChange: (value: string[]) => void }) {
  const names = all.filter((option) => value.includes(option.value)).map((option) => option.label)
  return (
    <Menu label={`filter by ${label}`} text={names.length ? `${label}: ${names.join(', ')}` : `any ${label}`}>
      {() => (
        <fieldset className="tasks-choices">
          <legend className="sr-only">{label}</legend>
          {all.map((option) => (
            <label className="menu-row" key={option.value}>
              <input type="checkbox" checked={value.includes(option.value)}
                onChange={(event) => onChange(all.map(({ value }) => value).filter((item) => (item === option.value ? event.target.checked : value.includes(item))))} />
              {option.icon}<span className="menu-label">{option.label}</span>
            </label>
          ))}
        </fieldset>
      )}
    </Menu>
  )
}

type Callbacks<T> = { onCreated: (item: T) => void; onDeleted: (name: string) => void; onChanged: () => void }

function Projects({ data, path, q, onCreated, onDeleted, onChanged }: { data: Page<Project>; path: string; q: string } & Callbacks<Project>) {
  const paging = usePaging(data, path, isProject)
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
      panel={(id, row) => id === NEW
        ? <ProjectForm onSaved={onCreated} />
        : <ProjectPanel key={id} projectKey={id} item={row} onChanged={onChanged} onDeleted={() => onDeleted(id)} />}>
      {rows.length === 0 && <p className="list-note muted">{q ? 'no projects match.' : 'no projects yet. choose new project to start one.'}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}

function Tickets({ path, filters, projects, arcs, anchor, onCreated, onDeleted, onChanged }:
  { path: string; filters: Filters; projects: Project[]; arcs?: Arc[]; anchor: RefObject<{ id: string; top: number } | null> } & Callbacks<Ticket>) {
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
        ? <TicketForm projects={projects} project={filters.project} arcs={arcs} arc={filters.arc} onSaved={onCreated} />
        : <TicketPanel key={id} ticketKey={id} onChanged={onChanged} onDeleted={() => onDeleted(id)} />}>
      <p className="sr-only" aria-live="polite">{plural(rows.length, 'ticket')}{paging.hasMore ? ' shown, more available' : ''}</p>
      {paging.error ? <p className="alert" role="alert">{failure(paging.error)}</p>
        : paging.loading ? <p className="list-note muted" role="status">loading…</p>
        : paging.missing ? <p className="list-note muted">{filters.arc && filters.arc !== 'none' ? <>arc unavailable. <Link to={`/tasks?view=tickets&project=${encodeURIComponent(filters.project)}`}>choose another arc</Link>.</> : <>project {filters.project} does not exist. it was deleted, or the link is wrong. <Link to="/tasks">all tickets</Link></>}</p>
        : rows.length === 0 && (filtered || projects.length
          ? <p className="list-note muted">{filtered ? 'no tickets match these filters.' : 'no tickets yet. choose new ticket to add one.'}</p>
          : <div className="empty-state">
            <p>no projects yet. create a project first, then add tickets to it.</p>
            <span className="empty-actions"><Link className="button" data-panel-opener="empty-tickets" to={`/tasks?view=projects&id=${NEW}`}>new project</Link></span>
          </div>)}
      <More left={paging.hasMore ? null : 0} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  </div>)
}

function Docs({ data, path, filters, project, missing, onCreated, onDeleted, onChanged }:
  { data: Page<Doc> | null; path: string; filters: Filters; project?: Project; missing: boolean } & Callbacks<Doc>) {
  const paging = usePaging(data, path, isDoc)
  return (
    <ListDetail items={paging.items}
      title={(doc) => <><Glyph name="text" /><span className="row-title">{doc.title}</span></>}
      meta={(doc) => <Cell iso={doc.updated_at} />}
      href={() => null}
      panel={(id, row) => id === NEW
        ? project ? <DocForm project={project.key} onSaved={onCreated} /> : <p className="muted">choose a project first.</p>
        : <DocPanel key={id} docId={id} item={row} onChanged={onChanged} onDeleted={(title) => onDeleted(title)} />}>
      {!filters.project ? <p className="list-note muted">docs belong to a project. choose one above or <Link to="/tasks?view=projects">browse projects</Link>.</p>
        : missing ? <p className="list-note muted">project {filters.project} does not exist. it was deleted, or the link is wrong.</p>
        : paging.items.length === 0 && <p className="list-note muted">{filters.q ? 'no docs match.' : `no docs in ${filters.project} yet. choose new doc to write one.`}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}

// A resource the panel shows: the loaded row, else fetched (a direct link, or after a save); 'gone' when it was deleted.
type Loaded<T> = T | 'gone' | { error: string } | undefined

function useResource<T>(path: string, valid: (body: any) => boolean, item?: T) {
  const [value, setValue] = useState<Loaded<T>>(item)
  const reload = async (signal?: AbortSignal) => {
    try {
      const fresh = await get<T>(path, valid, signal)
      setValue(fresh)
      return fresh
    } catch (error) {
      if (signal?.aborted) return
      setValue(error instanceof ApiError && error.status === 404 ? 'gone' : { error: failure(error) })
    }
  }
  useEffect(() => {
    if (item || !path) return
    const controller = new AbortController()
    void reload(controller.signal)
    return () => controller.abort()
  }, [path])
  return [value, setValue, reload] as const
}

function Loading<T>({ value, gone }: { value: Loaded<T>; gone: string }) {
  if (value === undefined) return <p className="muted" role="status">loading…</p>
  if (value === 'gone') return <><p className="event-kind">deleted</p><p className="muted">{gone}</p></>
  return <p className="alert" role="alert">{(value as { error: string }).error}</p>
}
const ready = <T,>(value: Loaded<T>): value is T => value !== undefined && value !== 'gone' && !(typeof value === 'object' && value && 'error' in value)

// A save or delete the API refused because the resource changed after it was read (409 stale_update).
// The draft stays in its form; "reload current" takes the current version as the new base.
function Conflict({ what, editing, reloaded = false, onReload, children }: { what: string; editing: boolean; reloaded?: boolean; onReload: () => void; children?: ReactNode }) {
  return (
    <div className="tasks-conflict" role="alert">
      {reloaded ? <p>loaded the current {what}. save replaces it with your draft; cancel keeps the current one.</p>
        : <p>this {what} changed since you opened it. {editing ? 'your draft is kept.' : 'reload it, then try again.'}</p>}
      {!reloaded && <button type="button" className="button" onClick={onReload}>reload current</button>}
      {reloaded && children}
    </div>
  )
}

// The state of a panel's writes: one pending request at a time, its error, and a stale-version conflict.
function useWrites(what: string, onGone: () => void) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<'changed' | 'reloaded' | null>(null)
  const form = useRef<HTMLFormElement>(null)
  async function run(action: () => Promise<void>) {
    setBusy(true)
    setError('')
    try {
      await action()
      setConflict(null)
    } catch (error) {
      if (error instanceof ApiError && error.code === 'stale_update') setConflict('changed')
      else if (error instanceof ApiError && error.status === 404 && error.code.endsWith('_not_found') && !form.current) onGone()
      else {
        setError(error instanceof ApiError && error.status === 404 ? `this ${what} was deleted. copy your draft if you need it.` : failure(error))
        focusInvalid(form.current, error)
      }
    }
    setBusy(false)
  }
  return { busy, error, setError, conflict, setConflict, form, run, reset: () => { setError(''); setConflict(null) } }
}

function focusInvalid(form: HTMLFormElement | null, error: unknown) {
  const field = invalidField(error)
  const element = field && form?.elements.namedItem(field)
  if (element instanceof HTMLElement) element.focus()
}

// ⌘/ctrl+enter saves a form from any field.
const submitKey = (event: KeyEvent<HTMLFormElement>) => {
  if (event.key !== 'Enter' || !(event.metaKey || event.ctrlKey)) return
  event.preventDefault()
  event.currentTarget.requestSubmit()
}

function Actions({ children }: { children: ReactNode }) {
  return <p className="tasks-actions">{children}</p>
}

function Confirm({ text, busy, label, onConfirm, onCancel }: { text: string; busy: boolean; label: string; onConfirm: () => void; onCancel: () => void }) {
  return (
    <div className="confirm tasks-confirm">
      <span>{text}</span>
      <button type="button" className="button danger" disabled={busy} onClick={onConfirm}>{busy ? 'deleting…' : label}</button>
      {/* Focus on cancel, so enter does not delete. */}
      <button type="button" className="button ghost" autoFocus disabled={busy} onClick={onCancel}>cancel</button>
    </div>
  )
}

function Audit({ value }: { value: { created_at: string; updated_at: string; created_by: Author; updated_by: Author } }) {
  return (
    <p className="meta tasks-audit">
      <span>created by {by(value.created_by)} <Time iso={value.created_at} /></span>
      {value.updated_at !== value.created_at && <span>updated by {by(value.updated_by)} <Ago iso={value.updated_at} /></span>}
    </p>
  )
}

// ---- projects

function ProjectPanel({ projectKey, item, onChanged, onDeleted }: { projectKey: string; item?: Project; onChanged: () => void; onDeleted: () => void }) {
  const [params, setParams] = useSearchParams()
  const nested = arcValue(params.get('arc'), 'projects')
  const [project, setProject, reload] = useResource<Project>(projectPath(projectKey), isProject, item)
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>('view')
  const writes = useWrites('project', () => setProject('gone'))
  if (!ready(project)) return <Loading value={project} gone={`project ${projectKey} was deleted. its key cannot be used again.`} />
  const showProject = (replace = false) => setParams((current) => { const next = new URLSearchParams(current); next.delete('arc'); return next }, { replace, preventScrollReset: true })
  if (nested) return <ArcPanel key={nested} project={project} arcId={nested} onBack={() => showProject()} onMismatch={() => showProject(true)} onChanged={onChanged} />

  const patch = (fields: object) => writes.run(async () => {
    const saved = await request<Project>('PATCH', projectPath(project.key), isProject, { version: project.version, ...fields })
    setProject(saved)
    setMode('view')
    onChanged()
  })
  const tickets = `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`

  return (
    <div className="tasks-panel">
      <p className="event-kind">project <span className="tasks-key">{project.key}</span>{project.archived && <span className="tasks-tag">archived</span>}</p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="project" editing reloaded={writes.conflict === 'reloaded'} onReload={() => void reload().then((fresh) => fresh && writes.setConflict('reloaded'))} />}
        <ProjectForm project={project} busy={writes.busy} error={writes.error} formRef={writes.form}
          onSubmit={(fields) => patch(fields)} onCancel={() => { writes.reset(); setMode('view') }} />
      </> : <>
        <h2>{project.name}</h2>
        <p className="meta tasks-project-summary">
          <Link to={tickets}>{plural(project.ticket_count, 'ticket')}</Link>
          <span>{project.open_ticket_count} open</span>
          <span>{plural(project.arc_count, 'arc')}</span>
          <Link to={`/tasks?view=docs&project=${encodeURIComponent(project.key)}`}>{plural(project.doc_count, 'doc')}</Link>
        </p>
        {project.description ? <Markdown text={project.description} /> : <p className="muted tasks-empty">no description.</p>}
        <ProjectOverview project={project} />
        <Audit value={project} />
        <Actions>
          <Link className="button primary" to={tickets}>open tickets</Link>
          <button type="button" className="button" onClick={() => setMode('edit')}>edit</button>
          <button type="button" className="button" disabled={writes.busy} onClick={() => void patch({ archived: !project.archived })}>{project.archived ? 'unarchive' : 'archive'}</button>
          <button type="button" className="button danger" aria-haspopup="dialog" onClick={(event) => openDialog(event, () => setMode('delete'))}>delete</button>
        </Actions>
        {writes.conflict && <Conflict what="project" editing={false} onReload={() => void reload().then(() => writes.reset())} />}
        <p className="form-error" role="alert">{writes.error}</p>
      </>}
      {mode === 'delete' && <DeleteProject project={project} onClose={() => setMode('view')} onDeleted={onDeleted}
        onChanged={(fresh) => { setProject(fresh); onChanged() }} />}
    </div>
  )
}

function ProjectOverview({ project }: { project: Project }) {
  const [content, setContent] = useState<{ arcs: Page<Arc> } | { error: string }>()
  const tickets = useInfiniteQuery(ticketListQuery(useQueryClient(), `/tickets?${query({ project: project.key, arc: 'none', limit: String(pageSize) })}`))
  const unassigned = tickets.data?.[0]
  const [attempt, setAttempt] = useState(0)
  const [retrying, setRetrying] = useState(false)
  const focusAfterRetry = useRef(false)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    const controller = new AbortController()
    get<Page<Arc>>(`${projectPath(project.key)}/arcs?limit=${pageSize}`, isPage(isArc), controller.signal)
      .then((arcs) => setContent({ arcs })).catch((error) => { if (!controller.signal.aborted) setContent({ error: failure(error) }) })
      .finally(() => { if (!controller.signal.aborted) setRetrying(false) })
    return () => controller.abort()
  }, [attempt, project.key])
  useEffect(() => {
    if (content && !('error' in content) && focusAfterRetry.current) {
      focusAfterRetry.current = false
      heading.current?.focus({ preventScroll: true })
    }
  }, [content])
  const nested = (arc: string) => `/tasks?view=projects&id=${encodeURIComponent(project.key)}&arc=${encodeURIComponent(arc)}`
  if (!content) return <p className="muted tasks-empty" role="status">loading arcs and unassigned tickets…</p>
  if ('error' in content) return <div className="alert tasks-empty tasks-overview-error" role="alert" aria-busy={retrying}>
    <p>{content.error}</p>
    <button type="button" className="button" disabled={retrying} onClick={() => { focusAfterRetry.current = true; setRetrying(true); setAttempt((value) => value + 1) }}>
      {retrying ? 'retrying…' : 'retry'}
    </button>
  </div>
  return <>
    <div className="tasks-section-heading"><h3 ref={heading} tabIndex={-1}>arcs</h3><Link className="button" data-panel-opener="new-arc" to={nested(NEW)}>new arc</Link></div>
    {content.arcs.items.length ? <ul className="tasks-nested-list">
      {content.arcs.items.map((arc) => <li key={arc.id}><Link className="tasks-arc-row" data-panel-opener={`arc-${arc.id}`} to={nested(arc.id)}>
        <ArcStatusGlyph status={arc.status} /><span className="row-title">{arc.title}</span><span className="tasks-arc-meta">{statusName(arc.status)} · <Progress arc={arc} /></span>
      </Link></li>)}
    </ul> : <p className="muted tasks-empty">no arcs yet.</p>}
    {content.arcs.total > content.arcs.items.length && <p className="muted tasks-hint">showing {content.arcs.items.length} of {content.arcs.total} arcs.</p>}
    <div className="tasks-section-heading"><h3>unassigned tickets</h3><Link className="tasks-overview-all" to={`/tasks?view=tickets&project=${encodeURIComponent(project.key)}&arc=none`}>view all</Link></div>
    {unassigned?.items.length ? <ul className="tasks-nested-list">
      {unassigned.items.map((ticket) => <li key={ticket.id}><Link to={`/tasks?view=tickets&project=${encodeURIComponent(project.key)}&arc=none&id=${encodeURIComponent(ticket.key)}`}>
        <StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span><span className="row-title">{ticket.title}</span>
      </Link></li>)}
    </ul> : tickets.isError ? <p className="alert" role="alert">{failure(tickets.error)} <button className="button" onClick={() => void tickets.refetch()}>retry</button></p>
      : <p className="muted tasks-empty">{tickets.isPending ? 'loading tickets…' : 'no unassigned tickets.'}</p>}
  </>
}

function Progress({ arc }: { arc: Arc }) {
  const percent = arc.progress.total ? Math.round(arc.progress.done * 100 / arc.progress.total) : 0
  return <span className="tasks-progress"><span>{arc.progress.done} / {arc.progress.total}</span><span className="tasks-progress-track" aria-hidden="true"><span style={{ width: `${percent}%` }} /></span></span>
}

function ArcPanel({ project, arcId, onBack, onMismatch, onChanged }: { project: Project; arcId: string; onBack: () => void; onMismatch: () => void; onChanged: () => void }) {
  const [, setParams] = useSearchParams()
  const [arc, setArc, reload] = useResource<Arc>(arcId === NEW ? '' : arcPath(arcId), isArc)
  const ticketList = useInfiniteQuery({ ...ticketListQuery(useQueryClient(), `/tickets?${query({ project: project.key, arc: arcId, limit: String(pageSize) })}`), enabled: arcId !== NEW })
  const tickets = ticketList.data?.[0] ?? (ticketList.isError ? { error: failure(ticketList.error) } : undefined)
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>('view')
  const writes = useWrites('arc', () => setArc('gone'))
  const ticketUrl = (id?: string) => `/tasks?${query({ view: 'tickets', project: project.key, arc: arcId, id })}`
  useEffect(() => { if (ready(arc) && arc.project.key !== project.key) onMismatch() }, [arc, project.key])
  if (arcId === NEW) return <div className="tasks-panel"><button type="button" className="button ghost tasks-back" onClick={onBack}>back to project</button>
    <ArcForm project={project} onSaved={(saved) => {
      notice.success(`created arc ${saved.title}.`)
      setParams((current) => { const next = new URLSearchParams(current); next.set('arc', saved.id); return next }, { replace: true, preventScrollReset: true })
      onChanged()
    }} /></div>
  if (!ready(arc)) return <div className="tasks-panel"><button type="button" className="button ghost tasks-back" onClick={onBack}>back to project</button>
    <Loading value={arc} gone="this arc was deleted. its tickets are now unassigned." /></div>

  const patch = (fields: object) => writes.run(async () => {
    const saved = await request<Arc>('PATCH', arcPath(arc.id), isArc, { version: arc.version, ...fields })
    setArc(saved)
    setMode('view')
    onChanged()
  })
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else { writes.reset(); setMode('view') }
  })
  const loaded = tickets && !('error' in tickets) ? tickets : null
  const grouped = statuses.map((status) => [status, loaded ? loaded.items.filter((ticket) => ticket.status === status) : []] as const)
  // The page is in queue order, so only the last loaded group can be partial.
  const partial = loaded?.has_more ? loaded.items.at(-1)?.status : undefined
  const remaining = !loaded ? 'its tickets' : loaded.has_more ? `${loaded.items.length}+ tickets` : plural(loaded.items.length, 'ticket')
  return <div className="tasks-panel">
    <button type="button" className="button ghost tasks-back" onClick={onBack}>back to project</button>
    <p className="event-kind"><ArcStatusGlyph status={arc.status} /> arc <span className="tasks-key">{project.key}</span></p>
    {mode === 'edit' ? <>
      {writes.conflict && <Conflict what="arc" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent} />}
      <ArcForm arc={arc} project={project} busy={writes.busy} error={writes.error} formRef={writes.form}
        onSubmit={(fields) => patch(fields)} onCancel={() => { writes.reset(); setMode('view') }} />
    </> : <>
      <h2>{arc.title}</h2>
      <p className="meta"><span>{statusName(arc.status)}</span><span>{arc.progress.done} of {arc.progress.total} done</span></p>
      {arc.description ? <Markdown text={arc.description} /> : <p className="muted tasks-empty">no description.</p>}
      <Audit value={arc} />
      <div className="tasks-section-heading"><h3>tickets</h3><Link className="button primary" to={ticketUrl(NEW)}>new ticket</Link></div>
      {!tickets ? <p className="muted tasks-empty" role="status">loading tickets…</p>
        : 'error' in tickets ? <p className="alert tasks-empty" role="alert">{tickets.error}</p>
          : tickets.items.length ? <div className="tasks-ticket-groups">{grouped.map(([status, rows]) => rows.length > 0 && <section key={status}>
            <h4>{statusName(status)} <span className="count">{rows.length}{status === partial && '+'}</span></h4>
            <ul className="tasks-nested-list">{rows.map((ticket) => <li key={ticket.id}><Link to={ticketUrl(ticket.key)}>
              <StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span><span className="row-title">{ticket.title}</span>
            </Link></li>)}</ul>
          </section>)}</div> : <p className="muted tasks-empty">no tickets in this arc.</p>}
      {tickets && !('error' in tickets) && tickets.has_more && <Link className="tasks-view-all" to={ticketUrl()}>view all tickets</Link>}
      {mode === 'delete'
        ? <Confirm text={loaded?.items.length === 0 ? `delete ${arc.title}? it has no tickets.` : `delete ${arc.title}? ${remaining} will remain and become unassigned.`} busy={writes.busy} label="delete arc"
          onCancel={() => setMode('view')} onConfirm={() => void writes.run(async () => {
            await request('DELETE', `${arcPath(arc.id)}?version=${arc.version}`, null)
            notice.success(`deleted arc ${arc.title}.`)
            onBack()
            onChanged()
          })} />
        : <Actions><button type="button" className="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</button>
          <button type="button" className="button danger" onClick={() => setMode('delete')}>delete</button></Actions>}
      {writes.conflict && <Conflict what="arc" editing={false} onReload={reloadCurrent} />}
      <p className="form-error" role="alert">{writes.error}</p>
    </>}
  </div>
}

type ArcFields = { title: string; description: string; status: ArcStatus }
function ArcForm({ arc, project, busy, error, formRef, onSubmit, onCancel, onSaved }: {
  arc?: Arc; project: Project; busy?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: ArcFields) => void; onCancel?: () => void; onSaved?: (arc: Arc) => void
}) {
  const writes = useWrites('arc', () => {})
  const [description, setDescription] = useState(arc?.description ?? '')
  const [preview, setPreview] = useState(false)
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const fields = { title: form.get('title') as string, description, status: form.get('status') as ArcStatus }
    if (onSubmit) return onSubmit(fields)
    void writes.run(async () => onSaved?.(await request<Arc>('POST', `${projectPath(project.key)}/arcs`, isArc, fields)))
  }
  const pending = busy ?? writes.busy
  return <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey}>
    {!arc && <h2>new arc in {project.key}</h2>}
    <div className="field"><label className="field-label" htmlFor="arc-title">title</label>
      <input id="arc-title" className="input" name="title" required maxLength={200} defaultValue={arc?.title} autoFocus autoComplete="off" /></div>
    <div className="field"><label className="field-label" htmlFor="arc-status">status</label>
      <select id="arc-status" className="select" name="status" defaultValue={arc?.status ?? 'planned'} autoComplete="off">
        {arcStatuses.map((status) => <option key={status} value={status}>{statusName(status)}</option>)}
      </select></div>
    <div className="field"><div className="field-label"><label htmlFor="arc-description">description <span className="count">markdown</span></label>
      <span className="tasks-toggle"><button type="button" className="button ghost toggle" aria-pressed={!preview} onClick={() => setPreview(false)}>write</button>
        <button type="button" className="button ghost toggle" aria-pressed={preview} onClick={() => setPreview(true)}>preview</button></span></div>
      <textarea id="arc-description" className="input" name="description" rows={10} maxLength={20_000} value={description} hidden={preview} onChange={(event) => setDescription(event.target.value)} />
      {preview && (description ? <div className="tasks-preview"><Markdown text={description} /></div> : <p className="muted tasks-empty">nothing to preview.</p>)}</div>
    <p className="form-error" role="alert">{error ?? writes.error}</p>
    <div className="form-actions"><button type="submit" className="button primary" disabled={pending}>{pending ? 'saving…' : arc ? 'save' : 'create arc'}</button>
      {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={onCancel}>cancel</button>}</div>
  </form>
}

// The permanent delete: a modal that names what goes with the project, from the loaded counts, and sends the
// loaded version. When the project changed meanwhile, the API refuses; the dialog shows the new counts to confirm again.
function DeleteProject({ project, onClose, onDeleted, onChanged }: { project: Project; onClose: () => void; onDeleted: () => void; onChanged: (project: Project) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [changed, setChanged] = useState(false)
  async function remove(deleted: () => void) {
    setBusy(true)
    setError('')
    try {
      await request('DELETE', `${projectPath(project.key)}?version=${project.version}`, null)
      deleted()
      return
    } catch (error) {
      if (error instanceof ApiError && error.code === 'stale_update' && isProject(error.current)) {
        onChanged(error.current as Project)
        setChanged(true)
      } else if (error instanceof ApiError && error.code === 'project_not_found') return deleted()
      else setError(failure(error))
    }
    setBusy(false)
  }
  return <Dialog open title={`delete project ${project.key}?`} intent="danger" onOpenChange={onClose} busy={busy}
    description={<>
      <p><strong>{plural(project.ticket_count, 'ticket')}, {plural(project.arc_count, 'arc')}, and {plural(project.doc_count, 'doc')}</strong> will be permanently deleted, with their comments.</p>
      <p className="muted">this cannot be undone. the key {project.key} cannot be used again. to hide the project but keep its content, archive it.</p>
    </>}>
    {(cancel, complete) => <>
      {changed && <p className="tasks-conflict" role="alert">this project changed since you opened it. check the counts again.</p>}
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="tasks-actions">
        {cancel}
        <button type="button" className="button danger" disabled={busy} onClick={() => void remove(() => complete(onDeleted))}>{busy ? 'deleting…' : `delete ${project.key}`}</button>
      </div>
    </>}
  </Dialog>
}

// Create (no `project`) or edit a project. The key is fixed once created.
function ProjectForm({ project, busy, error, formRef, onSubmit, onCancel, onSaved }: {
  project?: Project; busy?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: { name: string; description: string }) => void; onCancel?: () => void; onSaved?: (project: Project) => void
}) {
  // Create runs its own request; edit hands the fields to the panel, which owns the version.
  const writes = useWrites('project', () => {})
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const fields = { name: form.get('name') as string, description: form.get('description') as string }
    if (onSubmit) return onSubmit(fields)
    void writes.run(async () => onSaved?.(await request<Project>('POST', '/projects', isProject, { key: form.get('key'), ...fields })))
  }
  const pending = busy ?? writes.busy
  return (
    <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey}>
      {!project && <h2>new project</h2>}
      {!project && (
        <div className="field">
          <label className="field-label" htmlFor="project-key">key</label>
          <input id="project-key" className="input" name="key" required pattern="[A-Za-z][A-Za-z0-9]{1,9}" maxLength={10} autoFocus autoComplete="off" spellCheck={false}
            autoCapitalize="characters" aria-describedby="project-key-hint" onInput={(event) => { event.currentTarget.value = event.currentTarget.value.toUpperCase() }} />
          <p id="project-key-hint" className="muted tasks-hint">2–10 letters or digits, starting with a letter. tickets are named with it (NM-12). it cannot change later.</p>
        </div>
      )}
      <div className="field">
        <label className="field-label" htmlFor="project-name">name</label>
        <input id="project-name" className="input" name="name" required maxLength={200} defaultValue={project?.name} autoFocus={!!project} autoComplete="off" />
      </div>
      <div className="field">
        <label className="field-label" htmlFor="project-description">description <span className="count">markdown</span></label>
        <textarea id="project-description" className="input" name="description" rows={5} maxLength={20_000} defaultValue={project?.description} />
      </div>
      <p className="form-error" role="alert">{error ?? writes.error}</p>
      <div className="form-actions">
        <button type="submit" className="button primary" disabled={pending}>{pending ? 'saving…' : project ? 'save' : 'create project'}</button>
        {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={onCancel}>cancel</button>}
      </div>
    </form>
  )
}

// ---- tickets

function useProjectArcs(project: string, initial?: Arc[]) {
  const [loaded, setLoaded] = useState<{ project: string; value: Arc[] | { error: string } }>(() => ({ project, value: initial ?? [] }))
  useEffect(() => {
    if (!project) return
    if (initial !== undefined) { setLoaded({ project, value: initial }); return }
    const controller = new AbortController()
    get<Page<Arc>>(`${projectPath(project)}/arcs?limit=${pageSize}`, isPage(isArc), controller.signal)
      .then((page) => setLoaded({ project, value: page.items })).catch((error) => { if (!controller.signal.aborted) setLoaded({ project, value: { error: failure(error) } }) })
    return () => controller.abort()
  }, [project, initial])
  return loaded.project === project ? loaded.value : []
}

function TicketPanel({ ticketKey, onChanged, onDeleted }: { ticketKey: string; onChanged: () => void; onDeleted: () => void }) {
  const client = useQueryClient()
  const query = useQuery(ticketQuery(client, ticketKey))
  const loaded: Loaded<Ticket> = query.data === null ? 'gone' : query.data ?? (query.isError ? { error: failure(query.error) } : undefined)
  const reload = () => query.refetch().then(({ data }) => data)
  const statusChange = useTicketStatusChange()
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => ticketDrafts.has(ticketKey) ? 'edit' : 'view')
  // A ticket deleted elsewhere while its form is open keeps the form, so the draft is never lost.
  const last = useRef<Ticket>(null)
  if (ready(loaded)) last.current = loaded
  const deleted = loaded === 'gone' && mode === 'edit' && !!last.current
  const ticket = deleted ? last.current! : loaded
  const writes = useWrites('ticket', () => { void reload() })
  const arcs = useProjectArcs(ready(ticket) ? ticket.project.key : '')
  const draft = useTicketDraft(ticketKey, ready(ticket) ? ticket.version : undefined)
  const currentWrite = useRef(0)
  const serverVersion = useServerVersion(ready(ticket) ? ticket.id : '')
  // The version the form shows. A clean form follows the server; a dirty one keeps its base until it is saved or loaded again.
  const [formVersion, setFormVersion] = useState(0)
  // Focus before the form is rebuilt: it stays where it was, or moves to the same field of the new form.
  const focusBefore = useRef<Element>(null)
  if (ready(ticket) && formVersion !== ticket.version && (mode !== 'edit' || !ticketDrafts.has(ticketKey))) {
    focusBefore.current = mode === 'edit' ? document.activeElement : null
    setFormVersion(ticket.version)
  }
  useLayoutEffect(() => {
    const before = focusBefore.current as HTMLInputElement | null
    focusBefore.current = null
    if (!before) return
    if (before === document.body) (document.activeElement as HTMLElement | null)?.blur()
    else if (before.isConnected) before.focus({ preventScroll: true })
    else if (before.name) writes.form.current?.querySelector<HTMLElement>(`[name="${CSS.escape(before.name)}"]`)?.focus()
  }, [formVersion])
  // The feed left the detail alone while the form was open; read it once the form closes.
  const behind = ready(ticket) && mode !== 'edit' && serverVersion > ticket.version
  useEffect(() => { if (behind) void query.refetch() }, [behind])
  if (!ready(ticket)) return <Loading value={ticket} gone={`${ticketKey} was deleted.`} />

  const patch = (fields: TicketFields | { priority: Priority } | { status: Status }) => {
    if (!('status' in fields)) return writes.run(async () => {
      await request<Ticket>('PATCH', ticketPath(ticket.key), isTicket, { version: ticket.version, ...fields })
      await reload()
      onChanged()
    })
    const sequence = ++currentWrite.current
    writes.reset()
    void statusChange.mutateAsync({ ticket: 'title' in fields ? { ...ticket, version: draft.version() ?? ticket.version } : ticket, fields }).then(() => {
      if (sequence !== currentWrite.current) return
      if ('title' in fields) { draft.clear(); setMode('view'); onChanged() }
    }, (error) => {
      if (sequence !== currentWrite.current) return
      if (error instanceof ApiError && error.status === 409) writes.setConflict('changed')
      else if ('title' in fields) writes.setError(failure(error))
      else notice.error(failure(error), { id: `ticket:${ticket.id}:status`, action: { label: 'retry', run: () => {
        void reload().then((fresh) => {
          if (fresh) void statusChange.mutateAsync({ ticket: fresh, fields }).catch((error) => writes.setError(failure(error)))
        })
      } } })
    })
  }
  const loadServer = () => {
    draft.clear()
    void reload()
  }
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') { draft.rebase(fresh.version); writes.setConflict('reloaded') }
    else {
      writes.reset()
      setMode('view')
    }
  })

  return (
    <div className="tasks-panel">
      <p className="event-kind"><StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span>
        <Link to={`/tasks?view=tickets&project=${encodeURIComponent(ticket.project.key)}`}>{ticket.project.name}</Link></p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="ticket" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent}>
          <details className="tasks-current"><summary>show the current ticket</summary><h3>{ticket.title}</h3>
            <p className="meta">{statusName(ticket.status)} · {ticket.priority} priority{ticket.arc && ` · ${ticket.arc.title}`}{ticket.labels.length > 0 && ` · ${ticket.labels.join(', ')}`}</p>
            {ticket.body && <Markdown text={ticket.body} />}</details>
        </Conflict>}
        <TicketForm key={formVersion} ticket={ticket} arcs={Array.isArray(arcs) ? arcs : []} arcError={Array.isArray(arcs) ? '' : arcs.error} busy={statusChange.isPending} gone={deleted} error={writes.error} formRef={writes.form} draft={draft}
          onSubmit={(fields) => patch(fields)} onCancel={() => { draft.clear(); writes.reset(); setMode('view') }} />
        {/* Below the form, kept in view: a notice must not move the field being typed in. */}
        {deleted ? <div className="tasks-conflict tasks-notice" role="status"><p>{ticket.key} was deleted elsewhere, so it cannot be saved. your draft stays in the form: copy it into a new ticket if you still need it.</p></div>
          : !writes.conflict && serverVersion > ticket.version && <div className="tasks-conflict tasks-notice" role="status">
            <p>newer server version available. your draft is kept; loading the server version replaces it.</p>
            <button type="button" className="button" onClick={loadServer}>load server version</button>
          </div>}
      </> : <>
        <h2>{ticket.title}</h2>
        <div className="tasks-controls">
          <FilterMenu label="status" value={ticket.status} options={statusOptions} onChange={(status) => void patch({ status: status as Status })} />
          <FilterMenu label="priority" value={ticket.priority} options={priorityOptions} onChange={(priority) => void patch({ priority: priority as Priority })} />
          {ticket.arc && <Link className="tasks-tag" to={`/tasks?view=projects&id=${encodeURIComponent(ticket.project.key)}&arc=${ticket.arc.id}`}>{ticket.arc.title}</Link>}
          {ticket.labels.map((label) => <Link key={label} className="tasks-tag" to={`/tasks?view=tickets&label=${encodeURIComponent(label)}`}>{label}</Link>)}
        </div>
        {writes.conflict && <Conflict what="ticket" editing={false} onReload={reloadCurrent} />}
        <p className="form-error" role="alert">{writes.error}</p>
        {ticket.body ? <Markdown text={ticket.body} /> : <p className="muted tasks-empty">no description.</p>}
        {ticket.links.length > 0 && (
          <ul className="tasks-links">
            {ticket.links.map(({ url, title }) => <li key={url}><a href={url} target={url.startsWith('/') ? undefined : '_blank'} rel="noreferrer">{title || url}</a></li>)}
          </ul>
        )}
        <Audit value={ticket} />
        {mode === 'delete'
          ? <Confirm text={`delete ${ticket.key}? its comments, labels and links are deleted too. this cannot be undone.`} busy={writes.busy} label="delete"
            onCancel={() => setMode('view')}
            onConfirm={() => void writes.run(async () => {
              await request('DELETE', `${ticketPath(ticket.key)}?version=${ticket.version}`, null)
              onDeleted()
            })} />
          : <Actions>
            <button type="button" className="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</button>
            <button type="button" className="button danger" onClick={() => setMode('delete')}>delete</button>
          </Actions>}
      </>}
      {!deleted && <Comments ticket={ticket} onAdded={() => { void reload() }} />}
    </div>
  )
}

function Comments({ ticket, onAdded }: { ticket: Ticket; onAdded: (version: number) => void }) {
  const [comments, setComments] = useState<Comment[] | { error: string }>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [draft, setDraft] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    // shortcut: the first 500 comments, oldest first; page them when a ticket has more.
    get<Page<Comment>>(`${ticketPath(ticket.key)}/comments?limit=500`, isPage(isComment), controller.signal)
      .then((page) => setComments(page.items), (error) => controller.signal.aborted || setComments({ error: failure(error) }))
    return () => controller.abort()
    // A new version (a save, a comment, "reload current") can come with comments from elsewhere.
  }, [ticket.key, ticket.version])

  async function add(event: FormEvent) {
    event.preventDefault()
    setBusy(true)
    setError('')
    try {
      const added = await request<{ comment: Comment; ticket_version: number }>('POST', `${ticketPath(ticket.key)}/comments`, isCommentAdded, { body: draft })
      setComments((current) => [...(Array.isArray(current) ? current : []), added.comment])
      setDraft('')
      onAdded(added.ticket_version)
    } catch (error) {
      setError(error instanceof ApiError && error.status === 404 ? `${ticket.key} was deleted. copy your comment if you need it.` : failure(error))
    }
    setBusy(false)
  }

  return (
    <section className="tasks-comments" aria-label="comments">
      <h3>comments</h3>
      {comments === undefined ? <p className="muted" role="status">loading…</p>
        : 'error' in comments ? <p className="alert" role="alert">{comments.error}</p>
        : comments.map((comment) => (
          <article key={comment.id} className="comment">
            <p className="meta"><strong>{by(comment.author)}</strong><Ago iso={comment.created_at} /></p>
            <Markdown text={comment.body} />
          </article>
        ))}
      <form className="tasks-comment-form" onSubmit={(event) => void add(event)} onKeyDown={submitKey}>
        <label className="sr-only" htmlFor={`comment-${ticket.id}`}>comment</label>
        <textarea id={`comment-${ticket.id}`} className="input" rows={3} required placeholder="add a comment (markdown)" value={draft} onChange={(event) => setDraft(event.target.value)} />
        <p className="form-error" role="alert">{error}</p>
        <div className="form-actions"><button type="submit" className="button" disabled={busy || !draft.trim()}>{busy ? 'sending…' : 'comment'}</button></div>
      </form>
    </section>
  )
}

// Local form data outlives the route while the ticket is being edited; it is never a query field.
const ticketDrafts = new Map<string, { values: Record<string, string>; version: number }>()
function useTicketDraft(key: string, version: number | undefined) {
  return {
    values: ticketDrafts.get(key)?.values,
    version: () => ticketDrafts.get(key)?.version,
    save: (form: HTMLFormElement) => {
      if (version !== undefined) ticketDrafts.set(key, { version: ticketDrafts.get(key)?.version ?? version,
        values: Object.fromEntries(new FormData(form)) as Record<string, string> })
    },
    rebase: (version: number) => { const draft = ticketDrafts.get(key); if (draft) draft.version = version },
    clear: () => ticketDrafts.delete(key),
  }
}

type TicketFields = { title: string; body: string; status: Status; priority: Priority; arc_id: string | null; labels: string[]; links: { url: string; title: string }[] }

// Create (with a project choice) or edit a ticket. Fields are uncontrolled, so a refused save keeps every value.
function TicketForm({ ticket, projects, project, arcs: initialArcs, arc, arcError, busy, gone, error, formRef, draft, onSubmit, onCancel, onSaved }: {
  ticket?: Ticket; projects?: Project[]; project?: string; arcs?: Arc[]; arc?: string; arcError?: string; busy?: boolean; gone?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  draft?: ReturnType<typeof useTicketDraft>; onSubmit?: (fields: TicketFields) => void; onCancel?: () => void; onSaved?: (ticket: Ticket) => void
}) {
  const writes = useWrites('ticket', () => {})
  const firstProject = projects?.some(({ key }) => key === project) ? project! : projects?.[0]?.key
  const [chosenProject, setChosenProject] = useState(firstProject ?? ticket?.project.key ?? '')
  const initialProject = firstProject ?? ticket?.project.key
  const availableArcs = useProjectArcs(chosenProject, chosenProject === initialProject ? initialArcs : undefined)
  const startingArc = arc && arc !== 'none' && initialArcs?.some(({ id }) => id === arc) ? arc : ticket?.arc?.id ?? ''
  const [chosenArc, setChosenArc] = useState(draft?.values?.arc_id ?? startingArc)
  if (projects && !projects.length) {
    return <>
      <h2>new ticket</h2>
      <p className="muted">tickets belong to a project.</p>
      <div className="empty-actions muted">
        <span><Link className="button" data-panel-opener="ticket-prerequisite" to={`/tasks?view=projects&id=${NEW}`}>create a project</Link> first.</span>
      </div>
    </>
  }
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    // ⌘/ctrl+enter submits past the disabled button.
    if (gone) return
    const form = new FormData(event.currentTarget)
    const fields: TicketFields = {
      title: form.get('title') as string, body: form.get('body') as string, status: form.get('status') as Status, priority: form.get('priority') as Priority,
      arc_id: (form.get('arc_id') as string) || null, labels: parseLabels(form.get('labels') as string), links: parseLinks(form.get('links') as string),
    }
    if (onSubmit) { draft?.save(event.currentTarget); return onSubmit(fields) }
    void writes.run(async () => onSaved?.(await request<Ticket>('POST', `${projectPath(form.get('project') as string)}/tickets`, isTicket, fields)))
  }
  const pending = busy ?? writes.busy
  const listedArcs = Array.isArray(availableArcs) ? availableArcs : []
  return (
    <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey} onChange={(event) => draft?.save(event.currentTarget)}>
      {!ticket && <h2>new ticket</h2>}
      {projects && (
        <div className="field">
          <label className="field-label" htmlFor="ticket-project">project</label>
          <select id="ticket-project" className="select" name="project" value={chosenProject} autoComplete="off" onChange={(event) => { setChosenProject(event.target.value); setChosenArc('') }}>
            {projects.map(({ key, name }) => <option key={key} value={key}>{name} ({key})</option>)}
          </select>
        </div>
      )}
      <div className="field">
        <label className="field-label" htmlFor="ticket-arc">arc</label>
        <select id="ticket-arc" className="select" name="arc_id" value={chosenArc} autoComplete="off" onChange={(event) => setChosenArc(event.target.value)}>
          <option value="">unassigned</option>
          {ticket?.arc && !listedArcs.some(({ id }) => id === ticket.arc?.id) && <option value={ticket.arc.id}>{ticket.arc.title} ({statusName(ticket.arc.status)})</option>}
          {listedArcs.map((item) => <option key={item.id} value={item.id}>{item.title} ({statusName(item.status)})</option>)}
        </select>
        {(arcError || !Array.isArray(availableArcs)) && <p className="form-error" role="alert">{arcError || (availableArcs as { error: string }).error}</p>}
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-title">title</label>
        <input id="ticket-title" className="input" name="title" required maxLength={200} defaultValue={draft?.values?.title ?? (ticket?.title)} autoFocus autoComplete="off" />
      </div>
      <div className="field-row tasks-row">
        <div className="field">
          <label className="field-label" htmlFor="ticket-status">status</label>
          <select id="ticket-status" className="select" name="status" defaultValue={draft?.values?.status ?? ticket?.status ?? 'backlog'}>
            {statuses.map((status) => <option key={status} value={status}>{statusName(status)}</option>)}
          </select>
        </div>
        <div className="field">
          <label className="field-label" htmlFor="ticket-priority">priority</label>
          <select id="ticket-priority" className="select" name="priority" defaultValue={draft?.values?.priority ?? (ticket?.priority ?? 'none')}>
            {priorities.map((priority) => <option key={priority} value={priority}>{priority}</option>)}
          </select>
        </div>
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-body">description <span className="count">markdown</span></label>
        <textarea id="ticket-body" className="input" name="body" rows={8} defaultValue={draft?.values?.body ?? (ticket?.body)} />
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-labels">labels</label>
        <input id="ticket-labels" className="input" name="labels" defaultValue={draft?.values?.labels ?? (ticket?.labels.join(', '))} autoComplete="off" spellCheck={false} aria-describedby="ticket-labels-hint" />
        <p id="ticket-labels-hint" className="muted tasks-hint">comma separated. lowercase letters, digits, - and _. at most 20.</p>
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-links">links</label>
        <textarea id="ticket-links" className="input" name="links" rows={2} defaultValue={draft?.values?.links ?? (ticket && formatLinks(ticket.links))} spellCheck={false} aria-describedby="ticket-links-hint" />
        <p id="ticket-links-hint" className="muted tasks-hint">one per line: an https:// URL or a /path, then an optional title.</p>
      </div>
      <p className="form-error" role="alert">{error ?? writes.error}</p>
      <div className="form-actions">
        <button type="submit" className="button primary" disabled={pending || gone}>{pending ? 'saving…' : ticket ? 'save' : 'create ticket'}</button>
        {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={onCancel}>cancel</button>}
      </div>
    </form>
  )
}

// ---- docs

function DocPanel({ docId, item, onChanged, onDeleted }: { docId: string; item?: Doc; onChanged: () => void; onDeleted: (title: string) => void }) {
  const [doc, setDoc, reload] = useResource<Doc>(docPath(docId), isDoc, item)
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>('view')
  const writes = useWrites('doc', () => setDoc('gone'))
  if (!ready(doc)) return <Loading value={doc} gone="this doc was deleted." />

  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else {
      writes.reset()
      setMode('view')
    }
  })

  return (
    <div className="tasks-panel">
      <p className="event-kind"><Glyph name="text" />doc in <Link to={`/tasks?view=docs&project=${encodeURIComponent(doc.project.key)}`}>{doc.project.name}</Link></p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="doc" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent}>
          <details className="tasks-current"><summary>show the current doc</summary><h3>{doc.title}</h3>{doc.body && <Markdown text={doc.body} />}</details>
        </Conflict>}
        <DocForm doc={doc} busy={writes.busy} error={writes.error} formRef={writes.form} onCancel={() => { writes.reset(); setMode('view') }}
          onSubmit={(fields) => void writes.run(async () => {
            const saved = await request<Doc>('PATCH', docPath(doc.id), isDoc, { updated_at: doc.updated_at, ...fields })
            setDoc(saved)
            setMode('view')
            onChanged()
          })} />
      </> : <>
        <h2>{doc.title}</h2>
        <Audit value={doc} />
        {doc.body ? <Markdown text={doc.body} /> : <p className="muted tasks-empty">this doc is empty.</p>}
        {writes.conflict && <Conflict what="doc" editing={false} onReload={reloadCurrent} />}
        <p className="form-error" role="alert">{writes.error}</p>
        {mode === 'delete'
          ? <Confirm text={`delete ${doc.title}? this cannot be undone.`} busy={writes.busy} label="delete" onCancel={() => setMode('view')}
            onConfirm={() => void writes.run(async () => {
              await request('DELETE', `${docPath(doc.id)}?${new URLSearchParams({ updated_at: doc.updated_at })}`, null)
              onDeleted(doc.title)
            })} />
          : <Actions>
            <button type="button" className="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</button>
            <button type="button" className="button danger" onClick={() => setMode('delete')}>delete</button>
          </Actions>}
      </>}
    </div>
  )
}

// Create (in `project`) or edit a doc: a title and a markdown body with a preview.
function DocForm({ doc, project, busy, error, formRef, onSubmit, onCancel, onSaved }: {
  doc?: Doc; project?: string; busy?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: { title: string; body: string }) => void; onCancel?: () => void; onSaved?: (doc: Doc) => void
}) {
  const writes = useWrites('doc', () => {})
  const [body, setBody] = useState(doc?.body ?? '')
  const [preview, setPreview] = useState(false)
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const fields = { title: new FormData(event.currentTarget).get('title') as string, body }
    if (onSubmit) return onSubmit(fields)
    void writes.run(async () => onSaved?.(await request<Doc>('POST', `${projectPath(project!)}/docs`, isDoc, fields)))
  }
  const pending = busy ?? writes.busy
  return (
    <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey}>
      {!doc && <h2>new doc in {project}</h2>}
      <div className="field">
        <label className="field-label" htmlFor="doc-title">title</label>
        <input id="doc-title" className="input" name="title" required maxLength={200} defaultValue={doc?.title} autoFocus autoComplete="off" />
      </div>
      <div className="field">
        <div className="field-label">
          <label htmlFor="doc-body">body <span className="count">markdown</span></label>
          <span className="tasks-toggle">
            <button type="button" className="button ghost toggle" aria-pressed={!preview} onClick={() => setPreview(false)}>write</button>
            <button type="button" className="button ghost toggle" aria-pressed={preview} onClick={() => setPreview(true)}>preview</button>
          </span>
        </div>
        {/* Hidden, not removed, so the draft and its undo history stay. */}
        <textarea id="doc-body" className="input" name="body" rows={14} value={body} hidden={preview} onChange={(event) => setBody(event.target.value)} />
        {preview && (body ? <div className="tasks-preview"><Markdown text={body} /></div> : <p className="muted tasks-empty">nothing to preview.</p>)}
      </div>
      <p className="form-error" role="alert">{error ?? writes.error}</p>
      <div className="form-actions">
        <button type="submit" className="button primary" disabled={pending}>{pending ? 'saving…' : doc ? 'save' : 'create doc'}</button>
        {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={onCancel}>cancel</button>}
      </div>
    </form>
  )
}
