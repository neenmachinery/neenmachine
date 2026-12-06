import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { ApiError, failure, get, isPage, isRestoredTask, isTicket, isTrashEntry, type Page, query, request, type RestoredTask, type Ticket, ticketPath, type TrashEntry } from './tasksApi'
import { refreshTickets } from './tasksQuery'

const trashKey = ['tasks-trash'] as const
const trashPage = (offset: number, signal?: AbortSignal, q?: string) => get<Page<TrashEntry>>(
  `/trash?${query({ q, limit: '100', offset: String(offset) })}`, isPage(isTrashEntry), signal)

async function listTrash(signal?: AbortSignal, q?: string) {
  const rows = new Map<string, TrashEntry>()
  let offset = 0
  while (true) {
    const page = await trashPage(offset, signal, q)
    for (const row of page.items) rows.set(row.id, row)
    offset += page.items.length
    if (!page.items.length || offset >= page.total) return [...rows.values()]
  }
}

const week = 7 * 24 * 60 * 60 * 1000 // storage.ACTIVE_HORIZON
export function restoredTicketView(ticket: Pick<Ticket, 'status' | 'updated_at'>, now = Date.now()) {
  return (ticket.status === 'done' || ticket.status === 'canceled') && Date.parse(ticket.updated_at) < now - week ? 'history' : 'active'
}

async function restoredPath(task: RestoredTask) {
  const project = task.project.key
  switch (task.root_type) {
    case 'ticket': {
      const ticket = await get<Ticket>(ticketPath(task.key), isTicket)
      return `/tasks?${query({ view: restoredTicketView(ticket), project, id: task.key })}`
    }
    case 'project': return `/tasks?${query({ view: 'projects', id: task.key, archived: 'all' })}`
    case 'arc': return `/tasks?${query({ view: 'projects', id: project, arc: task.id, archived: 'all' })}`
    case 'doc': return `/tasks?${query({ view: 'docs', project, id: task.id })}`
  }
}

export type RestoreResult =
  | { kind: 'busy' }
  | { kind: 'missing' }
  | { kind: 'blocked' | 'error'; message: string }
  | { kind: 'restored'; task: RestoredTask; path?: string; message?: string }

// A visit retains the original, server-ordered rows. Only writes and their results are keyed by batch.
export function useTaskTrash() {
  const client = useQueryClient()
  const list = useQuery({ queryKey: trashKey, queryFn: ({ signal }) => listTrash(signal), staleTime: Infinity, gcTime: 0 })
  const [results, setResults] = useState<Record<string, RestoreResult>>({})
  const pending = useRef(new Set<string>())
  const set = (id: string, result: RestoreResult) => setResults(previous => ({ ...previous, [id]: result }))

  async function restore(batch: TrashEntry) {
    const { id } = batch
    const previous = results[id]
    if (pending.current.has(id) || previous?.kind === 'missing' || previous?.kind === 'restored' && previous.path) return
    pending.current.add(id)
    set(id, { kind: 'busy' })
    try {
      const task = previous?.kind === 'restored' ? previous.task : await request<RestoredTask>('POST', `/trash/${id}/restore`, isRestoredTask)
      if (previous?.kind !== 'restored') void refreshTickets(client)
      try {
        set(id, { kind: 'restored', task, path: await restoredPath(task) })
      } catch (error) {
        set(id, { kind: 'restored', task, message: failure(error) })
      }
    } catch (error) {
      set(id, error instanceof ApiError && error.code === 'trash_batch_not_found' ? { kind: 'missing' }
        : { kind: error instanceof ApiError && error.code === 'project_in_trash' ? 'blocked' : 'error', message: failure(error) })
    } finally {
      pending.current.delete(id)
    }
  }

  async function findProjectBatch(project: TrashEntry['project']) {
    const match = (row: TrashEntry) => row.root_type === 'project' && row.project.id === project.id &&
      results[row.id]?.kind !== 'restored' && results[row.id]?.kind !== 'missing'
    const existing = list.data?.find(match)
    if (existing) return existing.id
    const batch = (await listTrash(undefined, project.key)).find(match)
    if (!batch) return null
    client.setQueryData<TrashEntry[]>(trashKey, (rows = []) => {
      if (rows.some(row => row.id === batch.id)) return rows
      const index = rows.findIndex(row => row.project.id === project.id)
      return index < 0 ? [...rows, batch] : [...rows.slice(0, index), batch, ...rows.slice(index)]
    })
    return batch.id
  }

  return { list, results, restore, findProjectBatch }
}
