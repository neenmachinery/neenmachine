import { mutationOptions, type QueryClient, queryOptions, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiError, get, isPage, isSavedView, type Page, request, type SavedView } from './tasksApi'
import type { Filters } from './tasksFilters'

const key = ['task-views'] as const
export const savedViews = queryOptions({
  queryKey: key,
  // The feed owns freshness while mounted, but skips changes made between mounts.
  staleTime: Infinity,
  refetchOnMount: 'always',
  queryFn: async ({ signal }) => {
    const items: SavedView[] = []
    for (;;) {
      const page = await get<Page<SavedView>>(`/views?limit=100&offset=${items.length}`, isPage(isSavedView), signal)
      items.push(...page.items)
      if (!page.items.length || items.length >= page.total) return items
    }
  },
})

export async function refreshViews(client: QueryClient) {
  // Invalidation alone can reuse an initial in-flight read that predates the change.
  await client.cancelQueries({ queryKey: key, exact: true })
  await client.invalidateQueries({ queryKey: key, exact: true }, { cancelRefetch: false })
}

export type ViewWrite = { kind: 'save'; name: string; filters: Filters } |
  { kind: 'rename'; name: string; view: SavedView } | { kind: 'delete'; view: SavedView }

export function staleView(error: unknown) {
  return error instanceof ApiError && error.status === 409 && error.code === 'stale_update' && isSavedView(error.current)
    ? error.current : null
}

export const writeView = (client: QueryClient) => mutationOptions({
  networkMode: 'always', // Do not queue a user-confirmed write while offline.
  mutationFn: (action: ViewWrite) => {
    if (action.kind === 'save') {
      const { name, filters: { project, status, priority, labels, arc, q, view } } = action
      return request<SavedView>('POST', '/views', isSavedView, {
        name, filter: { project: project || null, status, priority, label: labels, arc: arc || null, q,
          view: view === 'active' || view === 'history' ? view : null },
      })
    }
    const { id, version } = action.view
    const path = `/views/${id}`
    return action.kind === 'rename'
      ? request<SavedView>('PATCH', path, isSavedView, { name: action.name, version })
      : request<null>('DELETE', `${path}?version=${version}`, null)
  },
  onSettled: (_data, error) => {
    if (!error || staleView(error)) return refreshViews(client)
  },
})

export const useSavedViews = () => useQuery(savedViews)
export const useViewWrite = () => useMutation(writeView(useQueryClient()))
