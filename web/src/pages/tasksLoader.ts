import { data, type LoaderFunctionArgs } from 'react-router'
import { ApiError, type Arc, type ChangePage, type Doc, get, isArc, isChangePage, isDoc, isPage, isProject, isTicketPage, type Page, type Priority, priorities, type Project, projectPath, query, type Status, statuses, type TicketPage } from './tasksApi'

// The /tasks route's reads: the URL's filters, the loader, and the first ticket page it starts for the list query.
// No page code: main.tsx loads this module beside the page chunk, so its reads start before the page arrives.

const views = ['active', 'history', 'tickets', 'projects', 'docs', 'trash'] as const
export type View = (typeof views)[number]
export const isTicketView = (view: View) => view === 'active' || view === 'history' || view === 'tickets'
export const pageSize = 50
// The panel of `?id=new` is the create form of the current view; no project key, ticket key or doc id is "new".
export const NEW = 'new'

export const validLabel = (value: string) => value === '' || /^[a-z0-9][a-z0-9_-]{0,31}$/.test(value)

const list = (value: string | null, allowed: readonly string[]) => (value ?? '').split(',').filter((part) => allowed.includes(part))
export const arcValue = (value: string | null, view: View) => {
  if (value === 'none' && isTicketView(view) || value === NEW && view === 'projects') return value
  return /^[0-9a-f]{32}$/.test(value ?? '') ? value! : ''
}

// The URL is the source of truth for the queue and its filters.
export function readFilters(params: URLSearchParams) {
  const view = views.find((name) => name === params.get('view')) ?? 'active'
  const project = (params.get('project') ?? '').trim().toUpperCase()
  return {
    view,
    project,
    status: list(params.get('status'), statuses) as Status[],
    priority: list(params.get('priority'), priorities) as Priority[],
    labels: params.getAll('label').filter(Boolean),
    arc: arcValue(params.get('arc'), view),
    q: params.get('q') ?? '',
    archived: params.get('archived') === 'all',
  }
}
export type Filters = ReturnType<typeof readFilters>

// Match ViewFilter.list_query(): repeated labels, comma lists, and no view parameter for all tickets.
export function ticketListPath({ project, status, priority, labels, arc, q, view }: Filters) {
  const params = new URLSearchParams(query({ project, status: status.join(','), priority: priority.join(',') }))
  for (const label of labels.filter(validLabel)) params.append('label', label)
  for (const [name, value] of Object.entries({ arc, q, view: view === 'active' || view === 'history' ? view : '' })) {
    if (value) params.set(name, value)
  }
  params.set('limit', String(pageSize))
  return `/tickets?${params}`
}

type PreloadedList = {
  path: string
  fence: number
  abort: AbortController
  promise: Promise<TicketPage | null>
  detachLoader: () => void
}
let preloadedList: PreloadedList | null = null
const inFlightLists = new Map<string, number>()

export function trackInFlight(path: string) {
  inFlightLists.set(path, (inFlightLists.get(path) ?? 0) + 1)
  return () => {
    const next = (inFlightLists.get(path) ?? 1) - 1
    if (next <= 0) inFlightLists.delete(path)
    else inFlightLists.set(path, next)
  }
}

export function fetchTicketPage(path: string, signal?: AbortSignal): Promise<TicketPage | null> {
  return get<TicketPage>(path, isTicketPage, signal).catch((error) => {
    if (error instanceof ApiError && ['project_not_found', 'arc_not_found'].includes(error.code)) return null
    throw error
  })
}

// Start the first ticket page alongside independent loader reads so ticketListQuery can claim it
// on commit without a duplicate fetch. Preserves loader abort and query cancellation semantics.
function preloadTicketList(path: string, signal: AbortSignal): { cancel: () => void } | null {
  if (signal.aborted || inFlightLists.has(path)) return null
  if (preloadedList) {
    preloadedList.detachLoader()
    preloadedList.abort.abort()
    preloadedList = null
  }
  const abort = new AbortController()
  const fence = performance.now()
  const onLoaderAbort = () => {
    if (preloadedList === entry) preloadedList = null
    abort.abort(signal.reason)
  }
  signal.addEventListener('abort', onLoaderAbort, { once: true })
  const detachLoader = () => signal.removeEventListener('abort', onLoaderAbort)
  const promise = fetchTicketPage(path, abort.signal)
  void promise.catch(() => {})
  const entry: PreloadedList = { path, fence, abort, promise, detachLoader }
  preloadedList = entry
  return {
    cancel() {
      detachLoader()
      if (preloadedList === entry) {
        preloadedList = null
        abort.abort()
      }
    },
  }
}

export function dropPreloadedTicketList(path: string) {
  if (preloadedList?.path !== path) return
  preloadedList.detachLoader()
  preloadedList.abort.abort()
  preloadedList = null
}

// The loader's first ticket page for `path`, once: the list query takes it over (and its abort) instead of fetching.
export function claimPreloadedList(path: string) {
  if (preloadedList?.path !== path) return null
  const hit = preloadedList
  preloadedList = null
  hit.detachLoader()
  return hit
}

// Running change feeds. One owns the change cursor, so a loader does not read it again.
let feeds = 0
export function holdFeed() {
  feeds++
  return () => { feeds-- }
}
const feedRunning = () => feeds > 0

// A list that cannot exist (docs without a project) or whose project is gone is null.
async function orMissing<T>(load: Promise<T>, codes = ['project_not_found']): Promise<T | null> {
  try {
    return await load
  } catch (error) {
    if (error instanceof ApiError && codes.includes(error.code)) return null
    throw error
  }
}

// The /tasks route loader. main.tsx runs it beside the page chunk.
export async function loadTasks(args: LoaderFunctionArgs) {
  const filters = readFilters(new URL(args.request.url).searchParams)
  try {
    return await readTasks(args.request.signal, filters)
  } catch (error) {
    if (args.request.signal.aborted) throw error
    // Keep service outages in the route's data region, not in the app error boundary.
    if (error instanceof TypeError || (error instanceof ApiError && error.status >= 500)) return { filters, unavailable: true as const }
    if (error instanceof ApiError) throw data(error.message, { status: error.status })
    throw data('the tasks service sent a response this page cannot read.', { status: 500 })
  }
}

async function readTasks(signal: AbortSignal, filters: ReturnType<typeof readFilters>) {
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
