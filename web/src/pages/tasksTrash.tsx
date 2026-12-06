import { type ReactNode, useCallback, useLayoutEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router'
import { PageHeader } from '../ui'
import { failure, type TrashEntry } from './tasksApi'
import { type Filters, plural, taskTrashPath, TaskViewSwitcher } from './tasksFilters'
import { type RestoreResult, useTaskTrash } from './tasksTrashQuery'

const deletedTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })

function groupBy(rows: TrashEntry[], key: (row: TrashEntry) => string) {
  const groups = new Map<string, TrashEntry[]>()
  for (const row of rows) {
    const group = key(row)
    const items = groups.get(group)
    if (items) items.push(row)
    else groups.set(group, [row])
  }
  return groups
}

function TrashRow({ batch, result, restore, openProject }: {
  batch: TrashEntry
  result?: RestoreResult
  restore: () => void
  openProject: () => Promise<boolean>
}) {
  const transfer = useRef(false)
  const next = useRef<HTMLElement>(null)
  const keepFocus = useCallback((node: HTMLButtonElement | null) => () => {
    transfer.current = node === document.activeElement
  }, [])
  useLayoutEffect(() => {
    if (transfer.current) next.current?.focus({ preventScroll: true })
    transfer.current = false
  })
  const [opening, setOpening] = useState(false)
  const [projectError, setProjectError] = useState('')
  const open = async () => {
    setOpening(true)
    setProjectError('')
    try {
      if (!await openProject()) setProjectError('the project batch is no longer in Trash. try restoring this item again.')
    } catch (error) {
      setProjectError(failure(error))
    } finally {
      setOpening(false)
    }
  }
  const name = batch.key ? `${batch.key} · ${batch.title}` : batch.title
  const busy = result?.kind === 'busy'
  const path = result?.kind === 'restored' ? result.path : undefined
  return <li className="tasks-trash-row" data-batch={batch.id}>
    <div>
      <h4 tabIndex={-1} data-trash-batch-heading="">{name}</h4>
      <p className="muted">{batch.root_type} · {batch.project.name} ({batch.project.key})</p>
      {batch.root_type === 'project' && <p className="muted">
        {plural(batch.counts.arcs, 'arc')} · {plural(batch.counts.tickets, 'ticket')} · {plural(batch.counts.docs, 'doc')}
      </p>}
      <p className="muted">deleted <time dateTime={batch.deleted_at}>{deletedTime.format(new Date(batch.deleted_at))}</time>
        {batch.deleted_by && <> · by {batch.deleted_by.name}</>}
      </p>
    </div>
    <div className="tasks-trash-actions">
      <div role="status">
        {result?.kind === 'missing' && <span ref={next} tabIndex={-1}>this batch is no longer in Trash.</span>}
        {result?.kind === 'restored' && <span>restored{result.message && ` · ${result.message}`}</span>}
        {(result?.kind === 'blocked' || result?.kind === 'error') && <span>{result.message}</span>}
        {result?.kind === 'blocked' && projectError && <p>{projectError}</p>}
      </div>
      {path ? <Link ref={node => { next.current = node }} className="button" to={path} aria-label={`open restored ${name}`}>open restored {batch.root_type}</Link>
        : result?.kind !== 'missing' && <button ref={keepFocus} type="button" className="button" aria-disabled={busy || undefined}
          aria-label={`${busy ? 'restoring' : result?.kind === 'restored' ? 'find restored' : 'restore'} ${name}`}
          onClick={event => { event.currentTarget.focus(); if (!busy) restore() }}>
          {busy ? 'restoring…' : result?.kind === 'restored' ? 'find restored item' : 'restore'}
        </button>}
      {result?.kind === 'blocked' && <button type="button" className="button" aria-disabled={opening || undefined}
        onClick={event => { event.currentTarget.focus(); if (!opening) void open() }}>
        {opening ? 'opening project batch…' : 'open project batch'}
      </button>}
    </div>
  </li>
}

export function TasksTrash({ filters }: { filters: Filters }) {
  const { list, results, restore, findProjectBatch } = useTaskTrash()
  const input = useRef<HTMLInputElement>(null)
  const main = useRef<HTMLElement>(null)
  const jump = useRef<string>(null)
  const navigate = useNavigate()
  const location = useLocation()
  const search = new URLSearchParams(location.search).get('q') ?? ''
  const setSearch = (q: string) => {
    const to = q ? `${taskTrashPath}&${new URLSearchParams({ q })}` : taskTrashPath
    void navigate(to, { replace: true, state: location.state, preventScrollReset: true, flushSync: true })
  }
  const term = search.trim().toLowerCase()
  const matches = list.data?.filter(row => [row.key, row.title, row.project.key, row.project.name].some(value => value?.toLowerCase().includes(term))) ?? []
  const projects = groupBy(matches, row => row.project.id)
  useLayoutEffect(() => {
    if (!jump.current) return
    const heading = main.current?.querySelector<HTMLElement>(`[data-batch="${CSS.escape(jump.current)}"] [data-trash-batch-heading]`)
    if (heading) {
      heading.focus()
      jump.current = null
    }
  })
  const openProject = async (batch: TrashEntry) => {
    const id = await findProjectBatch(batch.project)
    if (!id) return false
    const heading = main.current?.querySelector<HTMLElement>(`[data-batch="${CSS.escape(id)}"] [data-trash-batch-heading]`)
    if (heading) heading.focus()
    else {
      jump.current = id
      input.current?.focus()
      setSearch('')
    }
    return true
  }
  const clear = () => { input.current?.focus(); setSearch('') }
  let content: ReactNode
  if (list.isPending) content = <p role="status">loading Trash…</p>
  else if (list.isError) content = <div><p role="alert">{failure(list.error)}</p><button className="button" type="button" onClick={() => { input.current?.focus(); void list.refetch() }}>try again</button></div>
  else if (!list.data.length) content = <p role="status">Trash is empty.</p>
  else if (!matches.length) content = <p role="status">no matches in Trash.</p>
  else content = [...projects].map(([id, rows]) => <section key={id} aria-labelledby={`trash-${id}`}>
    <h2 id={`trash-${id}`}>{rows[0].project.name} <span className="muted">{rows[0].project.key}</span></h2>
    {[...groupBy(rows, row => row.root_type)].map(([type, batches]) => <section key={type} aria-labelledby={`trash-${id}-${type}`}>
      <h3 id={`trash-${id}-${type}`}>{plural(batches.length, type)}</h3>
      <ul>{batches.map(batch => <TrashRow key={batch.id} batch={batch} result={results[batch.id]}
        restore={() => void restore(batch)} openProject={() => openProject(batch)} />)}</ul>
    </section>)}
  </section>)

  return <main ref={main} className="tasks tasks-trash">
    <title>trash · tasks · neenmachine</title>
    <PageHeader title="task Trash">
      <nav className="tasks-views" aria-label="views"><TaskViewSwitcher filters={filters} /></nav>
      <button type="button" className="button ghost" onClick={() => void (location.state?.fromTaskSwitcher ? navigate(-1) : navigate('/tasks', { replace: true }))}>close Trash</button>
    </PageHeader>
    <div className="tasks-trash-body">
      <div className="tasks-trash-search" role="search" aria-label="Trash">
        <input ref={input} type="search" className="input" aria-label="search Trash" placeholder="key, title, or project"
          value={search} onChange={event => setSearch(event.target.value)} onKeyDown={event => {
            if (event.key === 'Escape' && search) { event.preventDefault(); clear() }
          }} />
        {search && <button type="button" className="button ghost" onClick={clear}>clear search</button>}
      </div>
      <div className="tasks-trash-results">{content}</div>
    </div>
  </main>
}
