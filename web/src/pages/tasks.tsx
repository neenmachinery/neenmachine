import { FilterDisclosure } from '../FilterDisclosure'
import { useQueryClient } from '@tanstack/react-query'
import { feedRunning, isGoneChange, preloadTicketList, refreshTickets, useTaskChangeListener, useTaskChanges } from './tasksQuery'
import { type MouseEvent, type Ref, useCallback, useEffect, useLayoutEffect, useRef } from 'react'
import { data, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useLocation, useNavigation, useNavigationType, useRevalidator } from 'react-router'
import { notice } from '../notice'
import { Button, type ChoiceOption, PageHeader, Glyph, Note } from '../ui'
import { selectRow, setUrlParams, type ParamChanges, useUrlParams, useUrlSearch } from '../urlParams'
import { ApiError, type Arc, type Doc, get, type ChangePage, isArc, isChangePage, isDoc, isPage, isProject, type Page, type Project, projectPath, query, unreachable, type TrashEntry } from './tasksApi'
import { TaskViewSwitcher, TicketFilters, ticketFilterCount, pageSize, NEW, isTicketView, statusName, readFilters, ticketListPath, plural } from './tasksFilters'
import { hasTaskDraft, TaskDraftGuard } from './tasksForms'
import { SessionDraftScope, useDraftScope } from '../sessionDraft'
import { Projects, Tickets, Docs } from './tasksLists'
import { TasksTrash } from './tasksTrash'
import { focusIn, offerUndo } from './tasksTrashQuery'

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
  const filters = readFilters(new URL(args.request.url).searchParams)
  try {
    return await loadTasks(args.request.signal, filters)
  } catch (error) {
    if (args.request.signal.aborted) throw error
    // Keep service outages in the route's data region, not in the app error boundary.
    if (error instanceof TypeError || (error instanceof ApiError && error.status >= 500)) return { filters, unavailable: true as const }
    if (error instanceof ApiError) throw data(error.message, { status: error.status })
    throw data('the tasks service sent a response this page cannot read.', { status: 500 })
  }
}

async function loadTasks(signal: AbortSignal, filters: ReturnType<typeof readFilters>) {
  const { view, project, q } = filters
  if (view === 'trash') return { filters, trash: true as const }
  // The change feed's first cursor, read beside the loader's reads and before any ticket query of this page,
  // once per page mount (a running feed keeps its own). The feed reads it itself if this fails.
  const reading = feedRunning() ? null : get<ChangePage>('/changes', isChangePage, signal).then(({ next_cursor }) => next_cursor, () => null)
  if (view === 'projects') {
    const path = `/projects?${query({ q, archived: filters.archived ? 'all' : undefined, limit: String(pageSize) })}`
    const list = await get<Page<Project>>(path, isPage(isProject), signal)
    return { filters, trash: false as const, path, cursor: await reading, projects: [] as Project[], arcs: undefined as Arc[] | undefined, list }
  }
  const tickets = isTicketView(view)
  const path = tickets
    ? ticketListPath(filters)
    : `${projectPath(project)}/docs?${query({ q, limit: String(pageSize) })}`
  // Start the ticket page as soon as the initial change cursor is established (or at once when a feed
  // already owns the cursor), in parallel with independent project and arc reads.
  let cancelled = false
  let cancelPreload: (() => void) | undefined
  const startTickets = () => {
    if (!cancelled && !signal.aborted) cancelPreload = preloadTicketList(path, signal)?.cancel
  }
  if (tickets) {
    if (reading) void reading.then(startTickets)
    else startTickets()
  }
  // shortcut: the project pickers load the first 500 projects; page them when there are more.
  try {
    const [projects, rows, arcs] = await Promise.all([
      get<Page<Project>>('/projects?archived=all&limit=500', isPage(isProject), signal),
      tickets || !project ? null : orMissing(get<Page<Doc>>(path, isPage(isDoc), signal)),
      tickets && project ? orMissing(get<Page<Arc>>(`${projectPath(project)}/arcs?limit=${pageSize}`, isPage(isArc), signal)) : null,
    ])
    return { filters, trash: false as const, path, cursor: await reading, projects: projects.items, arcs: arcs?.items, list: rows }
  } catch (error) {
    cancelled = true
    cancelPreload?.()
    throw error
  }
}

// Moving the selection (`?id=`) keeps the loaded rows and their "more" pages; other changes reload.
export function shouldRevalidate({ currentUrl, nextUrl, defaultShouldRevalidate }: ShouldRevalidateFunctionArgs) {
  if (currentUrl.searchParams.get('view') === 'trash' && nextUrl.searchParams.get('view') === 'trash') return false
  const rest = (url: URL) => {
    const params = new URLSearchParams(url.search)
    params.delete('id')
    return `${url.pathname}?${params}`
  }
  return currentUrl.search !== nextUrl.search && rest(currentUrl) === rest(nextUrl) ? false : defaultShouldRevalidate
}

export function Component() {
  const data = useLoaderData<typeof loader>()
  const trash = 'trash' in data && data.trash
  const previousTrash = useRef(trash)
  const { search } = useLocation()
  const navigationType = useNavigationType()
  useEffect(() => {
    if (previousTrash.current === trash) return
    previousTrash.current = trash
    // Run after the old menu closes and any restored task panel takes focus.
    if (trash || navigationType === 'POP' || !new URLSearchParams(search).has('id')) {
      document.querySelector<HTMLElement>('[data-task-view-trigger]')?.focus({ preventScroll: true })
    }
  }, [trash, navigationType, search])
  if ('unavailable' in data) return <TasksUnavailable filters={data.filters} />
  return data.trash ? <TasksTrash filters={data.filters} /> : <TaskWorkspace data={data} />
}

const workspaceStyle = 'tasks mx-auto box-border flex h-full w-full max-w-data flex-col px-[48px] pt-6 max-[900px]:px-5 max-[700px]:pt-3'

function TasksHeader({ noun, opener, onCreate }: { noun?: string; opener?: Ref<HTMLButtonElement>; onCreate?: () => void }) {
  return <PageHeader title="Tasks" description="Browse and triage tickets." action={noun && (
    <Button ref={opener} className="primary shrink-0 px-[14px] max-[700px]:min-h-target-coarse max-[700px]:px-[10px]"
      disabled={!onCreate} onClick={onCreate} aria-label={`new ${noun}`}><Glyph name="plus" />New {noun}</Button>
  )} />
}

function TasksUnavailable({ filters }: { filters: ReturnType<typeof readFilters> }) {
  const { revalidate, state } = useRevalidator()
  const noun = filters.view === 'projects' ? 'project' : filters.view === 'docs' ? (filters.project ? 'doc' : undefined) : 'ticket'
  return <main className={workspaceStyle}>
    <title>Tasks · neenmachine</title>
    <TasksHeader noun={noun} />
    <div className="mt-[43px]">
      <Note tone="danger" className="mt-0">
        <p role="alert">{unreachable}</p>
        <Button busy={state !== 'idle'} onClick={() => void revalidate()}>retry</Button>
      </Note>
    </div>
  </main>
}

function TaskWorkspace({ data }: { data: Extract<Awaited<ReturnType<typeof loader>>, { trash: false }> }) {
  const drafts = useDraftScope()
  const { filters } = data
  const params = useUrlParams()
  const navigation = useNavigation()
  const { key } = useLocation()
  const navigationType = useNavigationType()
  const main = useRef<HTMLElement>(null)
  const createOpener = useRef<HTMLButtonElement>(null)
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
  const changes = useTaskChanges(data.cursor, (key) => hasTaskDraft('ticket', key), () => !ticketList()?.scrollTop)
  const anchor = useRef<{ id: string; top: number }>(null)
  // The feed's controls go away once they have done their job. When one had focus, focus moves on to the list
  // (or the current view), not to the page.
  const dropped = useRef(false)
  // Stable, so React runs its cleanup only when the control unmounts (before it leaves the document).
  const keepFocus = useCallback((node: HTMLElement | null) => () => { if (node === document.activeElement) dropped.current = true }, [])
  useLayoutEffect(() => {
    if (!dropped.current) return
    dropped.current = false
    ;(ticketList() ?? main.current?.querySelector<HTMLElement>('[data-task-view-trigger]'))?.focus({ preventScroll: true })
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

  const setFilter = (changes: ParamChanges) => void setUrlParams(changes)
  const select = (id: string | null) => void setUrlParams(selectRow(params, id))
  const created = (id: string, text: string) => {
    notice.success(text)
    select(id)
    void revalidate()
  }
  const afterClose = useRef<(() => void) | null>(null)
  const selected = new URLSearchParams(useLocation().search).has('id')
  useEffect(() => {
    if (selected || !afterClose.current) return
    const run = afterClose.current
    afterClose.current = null
    run()
  }, [selected])
  // A delete moves the item to Trash: its row leaves the list, focus goes to the row that takes its place (or the list),
  // and undo brings the row back and focus to it.
  const settle = () => Promise.all([refreshTickets(client), refreshRoute()])
  const deleted = (entry: TrashEntry) => {
    const id = entry.key ?? entry.root_id
    // The refresh waits for the panel to close, so it does not read (or cancel a read of) the item it just moved.
    // Closing focuses the row; when the refresh removes it, ListDetail hands focus to the row that takes its place.
    afterClose.current = () => void settle()
    select(null)
    offerUndo(entry, () => void settle().then(() => focusIn('.list-column', `.rows [data-id="${CSS.escape(id)}"]`)))
  }

  const { view, project } = filters
  const tickets = isTicketView(view)
  const listName = view === 'projects' || view === 'docs' ? view : 'tickets'
  const current = data.projects.find(({ key }) => key === project)
  useTaskChangeListener((event) => {
    if (view !== 'docs' && view !== 'projects') return
    if (event.kind === 'reset') { void refreshRoute(); return }
    if (view === 'docs') {
      const items = (data.list as Page<Doc> | null)?.items ?? []
      const relevant = event.changes.some((change) =>
        (change.entity_type === 'project' && current && change.entity_id === current.id) ||
        (change.entity_type === 'doc' && (!current || change.project_id === current.id) &&
          (!isGoneChange(change) || items.some((doc) => doc.id === change.entity_id))))
      if (relevant) void refreshRoute()
    } else {
      const items = (data.list as Page<Project>).items
      const relevant = event.changes.some((change) =>
        change.entity_type === 'project' && (!isGoneChange(change) || items.some((item) => item.id === change.entity_id)))
      if (relevant) void refreshRoute()
    }
  })
  const active = data.projects.filter(({ archived }) => !archived)
  // Active projects, and the chosen one when it is archived (a direct link).
  const pickable = current?.archived ? [...active, current] : active
  const projectOptions = pickable.map(({ key, name, archived }) => ({ value: key, label: archived ? `${name} (archived)` : name, hint: key }))
  const arcOptions: ChoiceOption[] = (data.arcs ?? []).map(({ id, title, status }) => ({ value: id, label: title, hint: statusName(status) }))
  const noun = { projects: 'project', tickets: 'ticket', docs: 'doc' }[listName]
  const pending = navigation.state === 'loading' && navigation.location.pathname === '/tasks'
  const missing = view === 'docs' && project && !data.list
  // The pending URL's filters while a same-view load runs, so a second pick adds to the first instead of replacing it.
  const next = pending ? readFilters(new URLSearchParams(navigation.location.search)) : filters
  const shown = next.view === view ? next : filters

  const filterControl = (
    <FilterDisclosure label={`filter ${listName}`} activeCount={ticketFilterCount(shown)}
      resultTarget={() => main.current?.querySelector<HTMLElement>('.list-column [tabindex="0"]')}
      search={view !== 'docs' || project ? { label: `search ${listName}`, placeholder: `search ${listName}`, value: search, onChange: setSearch } : undefined}>
      <TicketFilters filters={shown} projectOptions={projectOptions} arcOptions={arcOptions} setFilter={setFilter} />
      {view === 'projects' && <Button type="button" className="ghost" aria-pressed={shown.archived} onClick={() => setFilter({ archived: shown.archived ? null : 'all' })}>include archived</Button>}
    </FilterDisclosure>
  )
  return (
    <SessionDraftScope value={drafts.slots}>
    <main ref={main} className={`${workspaceStyle} [&_.list-detail]:min-h-0 [&_.list-detail]:flex-1 [&_.list-column]:h-full [&_.list-column]:overflow-auto [&_.list-column]:overscroll-auto [&_:is(.list-column,.detail-panel)]:box-border [&_:is(.list-column,.detail-panel)]:pb-[calc(var(--spacing-notice-action)+42px+env(safe-area-inset-bottom))] [&_.panel-bar]:justify-start [@media(min-width:701px)]:[&_.panel-bar]:h-auto [@media(min-width:701px)]:[&_.panel-bar]:min-h-(--spacing-target-coarse) [@media(min-width:701px)]:[&_.panel-bar]:py-1 [&_.panel-bar_.button]:min-h-(--spacing-target-coarse) [&_.panel-bar_.button]:min-w-(--spacing-target-coarse)
      [&_.list-column]:[--group-label-height:50px] [&_.rows>.row]:min-h-[47px] [&_.rows>.row]:grid-cols-[minmax(0,1fr)] [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current],[data-picked]):hover]:bg-hover [&_.rows>.row>[data-id]]:min-h-[47px] [&_.rows>.row>[data-id]]:min-w-0 [&_.rows>.row>[data-id]]:px-[16px]`} aria-busy={pending || undefined} onClickCapture={rememberPanelOpener}>
      <title>{`${view}${current ? ` · ${current.key}` : ''} · tasks · neenmachine`}</title>
      <TasksHeader noun={view !== 'docs' || (current && !missing) ? noun : undefined} opener={createOpener}
        onCreate={() => void setUrlParams(selectRow(params, NEW), { push: true })} />
      <div className="flex min-h-[43px] shrink-0 items-center justify-end">
        <span className="inline-flex min-w-0 items-center gap-[4px] text-2xs/[15px] [&>.button]:flex-none [@media(max-width:700px)]:flex-1 [@media(max-width:700px)]:justify-end" role="status">
          {changes.paused && <span className="min-w-0 truncate text-muted">updates paused</span>}
          {changes.paused === 'failed' && <Button ref={keepFocus} type="button" className="ghost" onClick={() => void changes.retry()}>retry</Button>}
          {tickets && changes.updates > 0 && <Button ref={keepFocus} type="button" onClick={showUpdates}>{plural(changes.updates, 'update')}</Button>}
        </span>
        <nav aria-label="views"><TaskViewSwitcher filters={filters} /></nav>
      </div>

      {view === 'projects' && <Projects filterControl={filterControl} backFocus={createOpener} data={data.list as Page<Project>} path={data.path} q={filters.q}
        onCreated={(project) => created(project.key, `created project ${project.key}.`)} onDeleted={deleted} onChanged={() => void revalidate()} />}
      {tickets && <Tickets filterControl={filterControl} backFocus={createOpener} path={data.path} filters={filters} projects={active} arcs={data.arcs} anchor={anchor}
        onCreated={(ticket) => created(ticket.key, `created ${ticket.key}.`)} onDeleted={deleted} onChanged={() => void revalidate()} />}
      {view === 'docs' && <Docs filterControl={filterControl} backFocus={createOpener} data={data.list as Page<Doc> | null} path={data.path} filters={filters} project={current} missing={!!missing}
        onCreated={(doc) => created(doc.id, `created ${doc.title}.`)} onDeleted={deleted} onChanged={() => void revalidate()} />}
    </main>
    <TaskDraftGuard {...drafts} />
    </SessionDraftScope>
  )
}
