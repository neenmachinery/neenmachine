import { type ReactNode, useCallback, useLayoutEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router'
import { Input, Button, PageHeader, buttonStyle } from '../ui'
import { useUrlSearch } from '../urlParams'
import { failure, type TrashEntry } from './tasksApi'
import { type Filters, plural, TaskViewSwitcher } from './tasksFilters'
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
  return <li className="grid grid-cols-[minmax(0,1fr)_minmax(0,13rem)] gap-x-[16px] min-h-[47px] gap-y-[8px] px-4 py-[10px] odd:bg-stripe [&_:is(h4,p)]:m-0 [&_:is(h4,p)]:mb-[4px] [@media(max-width:550px)]:grid-cols-1" data-batch={batch.id}>
    <div>
      <h4 className="font-sans text-base/[1.35] wrap-anywhere" tabIndex={-1} data-trash-batch-heading="">{name}</h4>
      <p className="text-muted">{batch.root_type} · {batch.project.name} ({batch.project.key})</p>
      {batch.root_type === 'project' && <p className="text-muted">
        {plural(batch.counts.arcs, 'arc')} · {plural(batch.counts.tickets, 'ticket')} · {plural(batch.counts.docs, 'doc')}
      </p>}
      <p className="text-muted">deleted <time dateTime={batch.deleted_at}>{deletedTime.format(new Date(batch.deleted_at))}</time>
        {batch.deleted_by && <> · by {batch.deleted_by.name}</>}
      </p>
    </div>
    <div className="grid justify-items-start content-start gap-[6px] [&_[role=status]:empty]:hidden [&_.button]:whitespace-normal [&_.button]:text-left [&_[aria-disabled=true]]:opacity-65 [&_[aria-disabled=true]]:cursor-wait">
      <div role="status">
        {result?.kind === 'missing' && <span ref={next} tabIndex={-1}>this batch is no longer in Trash.</span>}
        {result?.kind === 'restored' && <span>restored{result.message && ` · ${result.message}`}</span>}
        {(result?.kind === 'blocked' || result?.kind === 'error') && <span>{result.message}</span>}
        {result?.kind === 'blocked' && projectError && <p>{projectError}</p>}
      </div>
      {path ? <Link ref={node => { next.current = node }} data-primitive="" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-target-coarse`} to={path} aria-label={`open restored ${name}`}>open restored {batch.root_type}</Link>
        : result?.kind !== 'missing' && <Button ref={keepFocus} type="button" aria-disabled={busy || undefined}
          aria-label={`${busy ? 'restoring' : result?.kind === 'restored' ? 'find restored' : 'restore'} ${name}`}
          onClick={event => { event.currentTarget.focus(); if (!busy) restore() }}>
          {busy ? 'restoring…' : result?.kind === 'restored' ? 'find restored item' : 'restore'}
        </Button>}
      {result?.kind === 'blocked' && <Button type="button" aria-disabled={opening || undefined}
        onClick={event => { event.currentTarget.focus(); if (!opening) void open() }}>
        {opening ? 'opening project batch…' : 'open project batch'}
      </Button>}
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
  // A search replaces the entry and keeps its state: how Trash was opened, so close Trash still goes back after it.
  const [search, setSearch] = useUrlSearch({ drop: [] })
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
  else if (list.isError) content = <div><p role="alert">{failure(list.error)}</p><Button type="button" onClick={() => { input.current?.focus(); void list.refetch() }}>try again</Button></div>
  else if (!list.data.length) content = <p role="status">Trash is empty.</p>
  else if (!matches.length) content = <p role="status">no matches in Trash.</p>
  else content = [...projects].map(([id, rows]) => <section key={id} aria-labelledby={`trash-${id}`}>
    <h2 className="m-0 mt-6 bg-toolbar px-4 py-3 font-mono text-sm font-semibold" id={`trash-${id}`}>{rows[0].project.name} <span className="text-muted">{rows[0].project.key}</span></h2>
    {[...groupBy(rows, row => row.root_type)].map(([type, batches]) => <section key={type} aria-labelledby={`trash-${id}-${type}`}>
      <h3 className="m-0 px-4 py-2 font-mono text-xs text-muted" id={`trash-${id}-${type}`}>{plural(batches.length, type)}</h3>
      <ul>{batches.map(batch => <TrashRow key={batch.id} batch={batch} result={results[batch.id]}
        restore={() => void restore(batch)} openProject={() => openProject(batch)} />)}</ul>
    </section>)}
  </section>)

  return <main ref={main} className="tasks tasks-trash mx-auto box-border flex h-full w-full max-w-[1040px] flex-col px-[48px] pt-[76px] max-[900px]:px-[20px] max-[700px]:pt-[30px] [@media(max-width:700px)]:[&_:is(button,input)]:min-h-target-coarse">
    <title>trash · tasks · neenmachine</title>
    <PageHeader title="Tasks" description="Browse and triage tickets." action={<Button type="button" className="primary" onClick={() => void (location.state?.fromTaskSwitcher ? navigate(-1) : navigate('/tasks', { replace: true }))}>close Trash</Button>} />
    <div className="tasks-trash-body mt-[43px] min-h-0 overflow-auto pb-8 max-[700px]:mt-[25px]">
      <div className="flex min-h-12 items-center justify-between bg-toolbar px-4 font-mono"><h2 className="m-0 font-mono text-sm font-semibold">Trash</h2><nav aria-label="views"><TaskViewSwitcher filters={filters} /></nav></div>
      <div className="mt-3 flex flex-wrap gap-[8px] max-w-[40rem] [&_.input]:flex-[1_1_14rem] [&_.input]:w-full" role="search" aria-label="Trash">
        <Input ref={input} type="search" aria-label="search Trash" placeholder="key, title, or project"
          value={search} onChange={event => setSearch(event.target.value)} onKeyDown={event => {
            if (event.key === 'Escape' && search) { event.preventDefault(); clear() }
          }} />
        {search && <Button type="button" className="ghost" onClick={clear}>clear search</Button>}
      </div>
      <div className="max-w-5xl wrap-anywhere [&_ul]:list-none [&_ul]:m-0 [&_ul]:p-0">{content}</div>
    </div>
  </main>
}
