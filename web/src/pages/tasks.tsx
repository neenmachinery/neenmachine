import { useQueryClient } from '@tanstack/react-query'
import { feedRunning, refreshTickets, useTaskChanges } from './tasksQuery'
import { type MouseEvent, useCallback, useEffect, useLayoutEffect, useRef } from 'react'
import { data, Link, type LoaderFunctionArgs, type ShouldRevalidateFunctionArgs, useLoaderData, useLocation, useNavigation, useNavigationType, useRevalidator } from 'react-router'
import { notice } from '../notice'
import { Button, type ChoiceOption, PageHeader, buttonStyle, SearchField, useDesktop } from '../ui'
import { selectRow, setUrlParams, type ParamChanges, useUrlParams, useUrlSearch } from '../urlParams'
import { ApiError, type Arc, type Doc, get, type ChangePage, isArc, isChangePage, isDoc, isPage, isProject, type Page, type Project, projectPath, query, type TrashEntry } from './tasksApi'
import { type View, TaskViewSwitcher, TicketFilters, pageSize, NEW, isTicketView, statusName, readFilters, ticketListPath, plural } from './tasksFilters'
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
  // shortcut: the project pickers load the first 500 projects; page them when there are more.
  const [projects, rows, arcs] = await Promise.all([
    get<Page<Project>>('/projects?archived=all&limit=500', isPage(isProject), signal),
    tickets || !project ? null : orMissing(get<Page<Doc>>(path, isPage(isDoc), signal)),
    tickets && project ? orMissing(get<Page<Arc>>(`${projectPath(project)}/arcs?limit=${pageSize}`, isPage(isArc), signal)) : null,
  ])
  return { filters, trash: false as const, path, cursor: await reading, projects: projects.items, arcs: arcs?.items, list: rows }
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
  const previousTrash = useRef(data.trash)
  const { search } = useLocation()
  const navigationType = useNavigationType()
  useEffect(() => {
    if (previousTrash.current === data.trash) return
    previousTrash.current = data.trash
    // Run after the old menu closes and any restored task panel takes focus.
    if (data.trash || navigationType === 'POP' || !new URLSearchParams(search).has('id')) {
      document.querySelector<HTMLElement>('[data-task-view-trigger]')?.focus({ preventScroll: true })
    }
  }, [data.trash, navigationType, search])
  return data.trash ? <TasksTrash filters={data.filters} /> : <TaskWorkspace data={data} />
}

function TaskWorkspace({ data }: { data: Extract<Awaited<ReturnType<typeof loader>>, { trash: false }> }) {
  const drafts = useDraftScope()
  const desktop = useDesktop()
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
    ;(ticketList() ?? main.current?.querySelector<HTMLElement>('.tasks-views a[aria-current], [data-task-view-trigger]'))?.focus({ preventScroll: true })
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
  const active = data.projects.filter(({ archived }) => !archived)
  // Active projects, and the chosen one when it is archived (a direct link).
  const pickable = current?.archived ? [...active, current] : active
  const projectOptions = pickable.map(({ key, name, archived }) => ({ value: key, label: archived ? `${name} (archived)` : name, hint: key }))
  const viewUrl = (name: View) => `/tasks?${query({ view: name, project: name === 'projects' ? undefined : project })}`
  const arcOptions: ChoiceOption[] = (data.arcs ?? []).map(({ id, title, status }) => ({ value: id, label: title, hint: statusName(status) }))
  const noun = { projects: 'project', tickets: 'ticket', docs: 'doc' }[listName]
  const pending = navigation.state === 'loading' && navigation.location.pathname === '/tasks'
  const missing = view === 'docs' && project && !data.list
  // The pending URL's filters while a same-view load runs, so a second pick adds to the first instead of replacing it.
  const next = pending ? readFilters(new URLSearchParams(navigation.location.search)) : filters
  const shown = next.view === view ? next : filters

  return (
    <SessionDraftScope value={drafts.slots}>
    <main ref={main} className="tasks [.content>&]:flex [.content>&]:h-full [.content>&]:max-w-none [.content>&]:flex-col [.content>&]:p-0 [&_.list-detail]:min-h-0 [@container(max-width:360px)]:[&_.row:has(>.tasks-count)]:grid-cols-[minmax(0,1fr)] [&_.list-detail]:flex-1 [&_.list-column]:h-full [&_.list-column]:overflow-auto [&_:is(.list-column,.detail-panel)]:box-border [&_:is(.list-column,.detail-panel)]:pb-[calc(var(--spacing-notice-action)+42px+env(safe-area-inset-bottom))] [&_.panel-bar]:justify-start [&_.panel-bar_.button]:min-h-(--spacing-target-coarse) [&_.panel-bar_.button]:min-w-(--spacing-target-coarse) [@media(max-width:700px)]:[&_.page-header]:flex-nowrap [@media(max-width:700px)]:[&_.page-header]:h-auto [@media(max-width:700px)]:[&_.page-header]:py-[6px] [@media(max-width:700px)]:[&_.page-header]:gap-[6px] [@media(max-width:700px)]:[&_.page-actions]:contents [@media(max-width:700px)]:[&_.page-header_h1]:shrink-0" aria-busy={pending || undefined} onClickCapture={rememberPanelOpener}>
      <title>{`${view}${current ? ` · ${current.key}` : ''} · tasks · neenmachine`}</title>
      <PageHeader title="tasks">
        <span className="inline-flex min-w-0 items-center gap-[4px] text-xs [&>.button]:flex-none [@media(max-width:700px)]:flex-1 [@media(max-width:700px)]:justify-end" role="status">
          {changes.paused && <span className="min-w-0 truncate text-muted">updates paused</span>}
          {changes.paused === 'failed' && <Button ref={keepFocus} type="button" className="ghost" onClick={() => void changes.retry()}>retry</Button>}
          {tickets && changes.updates > 0 && <Button ref={keepFocus} type="button" onClick={showUpdates}>{plural(changes.updates, 'update')}</Button>}
        </span>
        <nav className="tasks-views flex gap-[2px] [--tasks-target:var(--spacing-target-pointer)] [@media(max-width:700px),(any-pointer:coarse)]:[--tasks-target:var(--spacing-target-coarse)]" aria-label="views">
          {desktop && <TaskViewSwitcher filters={filters} />}
          {(['projects', 'docs'] as const).map(name => <Link key={name} data-primitive="" className={`${buttonStyle} button ghost min-h-(--tasks-target) min-w-(--tasks-target) aria-current:bg-selected aria-current:text-fg [@media(max-width:700px)]:px-[4px]`} to={viewUrl(name)} aria-current={name === view ? 'page' : undefined}>{name}</Link>)}
        </nav>
        {(view !== 'docs' || (current && !missing)) && (
          <Button ref={createOpener} type="button" className="primary" onClick={() => void setUrlParams(selectRow(params, NEW), { push: true })}
            aria-label={`new ${noun}`}>{desktop ? `new ${noun}` : 'new'}</Button>
        )}
      </PageHeader>

      <div className="filter-bar relative flex flex-wrap items-center gap-1.5 px-gutter py-2 border-b border-solid border-line-soft [--tasks-target:var(--spacing-target-pointer)] [@media(max-width:700px),(any-pointer:coarse)]:[--tasks-target:var(--spacing-target-coarse)] [@media(max-width:700px)]:[&_.search-field]:flex-[1_1_7rem] [@media(max-width:700px)]:[&_.search-field]:order-0" role="search" aria-label={listName}>
        {!desktop && <TaskViewSwitcher filters={filters} />}
        <TicketFilters filters={shown} listName={listName} projectOptions={projectOptions} arcOptions={arcOptions} setFilter={setFilter} />
        {view === 'projects' && (
          <Button type="button" className="ghost" aria-pressed={filters.archived} onClick={() => setFilter({ archived: filters.archived ? null : 'all' })}>include archived</Button>
        )}
        {(view !== 'docs' || project) && (
          <SearchField label={`search ${listName}`} placeholder={`search ${listName}`} value={search} onChange={setSearch} />
        )}
      </div>

      {view === 'projects' && <Projects backFocus={createOpener} data={data.list as Page<Project>} path={data.path} q={filters.q}
        onCreated={(project) => created(project.key, `created project ${project.key}.`)} onDeleted={deleted} onChanged={() => void revalidate()} />}
      {tickets && <Tickets backFocus={createOpener} path={data.path} filters={filters} projects={active} arcs={data.arcs} anchor={anchor}
        onCreated={(ticket) => created(ticket.key, `created ${ticket.key}.`)} onDeleted={deleted} onChanged={() => void revalidate()} />}
      {view === 'docs' && <Docs backFocus={createOpener} data={data.list as Page<Doc> | null} path={data.path} filters={filters} project={current} missing={!!missing}
        onCreated={(doc) => created(doc.id, `created ${doc.title}.`)} onDeleted={deleted} onChanged={() => void revalidate()} />}
    </main>
    <TaskDraftGuard {...drafts} />
    </SessionDraftScope>
  )
}
