import { infiniteQueryOptions, type QueryClient, queryOptions, useInfiniteQuery } from '@tanstack/react-query'
import { ApiError, type Arc, arcPath, type Doc, docPath, failure, get, isArc, isDoc, isPage, isProject, type Page, type Project, projectPath, query, type TaskChange } from './tasksApi'

// The one cache of every task read except tickets (tasksQuery.ts): projects, arcs and docs, as lists and details.
const root = ['tasks'] as const
const limit = '50'

// A missing resource is a value (null), so the page can say it is gone instead of failing.
const orGone = <T>(load: Promise<T>, code: string) => load.catch((error) => {
  if (error instanceof ApiError && error.code === code) return null
  throw error
})

// Offset pages. A refetch walks the loaded pages again from the first.
function offsetPages<T>(key: readonly unknown[], path: string, valid: (body: any) => boolean) {
  return infiniteQueryOptions({
    queryKey: key,
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => orGone(get<Page<T>>(`${path}&offset=${pageParam}`, isPage(valid), signal), 'project_not_found'),
    getNextPageParam: (last: Page<T> | null) => last && last.offset + last.items.length < last.total ? last.offset + last.items.length : undefined,
    retry: false,
  })
}

export const projectsQuery = (q: string, archived: boolean) =>
  offsetPages<Project>([...root, 'projects', 'list', archived, q], `/projects?${query({ q, archived: archived ? 'all' : undefined, limit })}`, isProject)
export const docsQuery = (project: string, q: string) =>
  offsetPages<Doc>([...root, 'docs', 'list', project, q], `${projectPath(project)}/docs?${query({ q, limit })}`, isDoc)
// The first page only: a project's arcs are few, and the picker narrows them by typing.
export const arcsQuery = (project: string, q = '') => queryOptions({
  queryKey: [...root, 'arcs', 'list', project, q],
  queryFn: ({ signal }) => orGone(get<Page<Arc>>(`${projectPath(project)}/arcs?${query({ q, limit })}`, isPage(isArc), signal), 'project_not_found'),
  retry: false,
})
export const projectQuery = (key: string) => queryOptions({
  queryKey: [...root, 'projects', 'detail', key],
  queryFn: ({ signal }) => orGone(get<Project>(projectPath(key), isProject, signal), 'project_not_found'),
  retry: false,
})
export const arcQuery = (id: string) => queryOptions({
  queryKey: [...root, 'arcs', 'detail', id],
  queryFn: ({ signal }) => orGone(get<Arc>(arcPath(id), isArc, signal), 'arc_not_found'),
  retry: false,
})
export const docQuery = (id: string) => queryOptions({
  queryKey: [...root, 'docs', 'detail', id],
  queryFn: ({ signal }) => orGone(get<Doc>(docPath(id), isDoc, signal), 'doc_not_found'),
  retry: false,
})

// A list of offset pages as rows. `stale`: rows are shown, but the last refresh failed or waits for the network.
export function useOffsetPages<T extends { id: string }>(options: ReturnType<typeof offsetPages<T>>) {
  const list = useInfiniteQuery(options)
  const pages = list.data?.pages ?? []
  return {
    items: [...new Map(pages.flatMap((page) => page?.items ?? []).map((item) => [item.id, item])).values()],
    total: pages.at(-1)?.total ?? 0,
    missing: pages[0] === null, loading: list.isPending,
    error: list.data === undefined ? list.error : null,
    stale: list.data !== undefined && (list.isRefetchError || list.fetchStatus === 'paused'),
    refetch: () => void list.refetch(),
    more: list.isFetchingNextPage ? 'loading' : list.isFetchNextPageError ? failure(list.error) : 'idle',
    loadMore: () => void list.fetchNextPage(),
  }
}

// After a write of this tab: every task read is reread where it is shown.
export const refreshEntities = (client: QueryClient) => client.invalidateQueries({ queryKey: root })

// The change feed's hook: project, arc and doc rows mark the reads of their project stale; the shown ones refetch.
// `null` (the feed lost its place) marks all of them.
export function invalidateEntities(client: QueryClient, changes: TaskChange[] | null) {
  if (!changes) return refreshEntities(client)
  const rows = changes.filter(({ entity_type }) => entity_type === 'project' || entity_type === 'arc' || entity_type === 'doc')
  if (!rows.length) return
  const projects = new Set(rows.map(({ project_id }) => project_id))
  const entities = new Set(rows.map(({ entity_id }) => entity_id))
  // Lists and details are keyed by project key; the cached project reads know which key has which id.
  const keys = new Set<string>()
  for (const { queryKey, state } of client.getQueryCache().findAll({ queryKey: [...root, 'projects'] })) {
    const data = state.data as Project | null | { pages: (Page<Project> | null)[] } | undefined
    const found = !data ? [] : 'pages' in data ? data.pages.flatMap((page) => page?.items ?? []) : [data]
    for (const { id, key } of found) if (projects.has(id)) keys.add(key)
    // A project read as gone may be the one restored.
    if (data === null && rows.some(({ entity_type }) => entity_type === 'project')) keys.add(String(queryKey[3]))
  }
  return client.invalidateQueries({ queryKey: root, predicate: ({ queryKey: [, kind, shape, ref], state }) => {
    // Lists of projects show arc and doc counts.
    if (kind === 'projects') return shape === 'list' || keys.has(String(ref))
    if (shape === 'list') return keys.has(String(ref))
    const owner = (state.data as Arc | Doc | null | undefined)?.project.id
    return entities.has(String(ref)) || (owner !== undefined && projects.has(owner))
  } })
}
