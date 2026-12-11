import { bulkLimit, type BulkEdit, ticketBulkChange, useTicketPages } from './tasksQuery'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Dialog, openDialog } from '../Dialog'
import { type RefObject, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router'
import { ListDetail, ListMore } from '../ListDetail'
import { Ago } from '../Time'
import { Button, Glyph, Input, Select, buttonStyle } from '../ui'
import { type Arc, type Doc, failure, get, isArc, isDoc, isPage, isProject, parseLabels, projectPath, type Page, type Priority, type Project, type Status, type Ticket, type TicketSummary, type TrashEntry } from './tasksApi'
import { NEW, validLabel, statusName, type Filters, StatusGlyph, plural, statusOptions, priorityOptions } from './tasksFilters'
import { ProjectForm, TicketForm, DocForm, InTrashOrWrongLink } from './tasksForms'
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
function More({ left, more, loadMore }: { left: number | null; more: string; loadMore: () => void }) {
  return <ListMore more={left !== null && left <= 0 ? 'done' : more} label={left === null ? 'show more' : `show more (${left} left)`} onLoad={loadMore} />
}

function Cell({ iso }: { iso: string }) {
  return <span className="cell truncate text-end text-[12px] text-muted time [@container(max-width:300px)]:hidden w-[5.5rem] [.tasks-tickets_&]:w-auto [.tasks-tickets_&]:text-end [.tasks-tickets_&]:tabular-nums [@container(max-width:700px)]:[.tasks-tickets_&]:hidden [@media(min-width:701px)]:[@container(max-width:700px)]:[.list-detail.open_&]:block [@media(min-width:701px)]:[@container(max-width:520px)]:[.list-detail.open_&]:hidden"><Ago iso={iso} /></span>
}

type ListActions<T> = { backFocus: RefObject<HTMLButtonElement | null>; onCreated: (item: T) => void; onDeleted: (entry: TrashEntry) => void; onChanged: () => void }

export function Projects({ data, path, q, backFocus, onCreated, onDeleted, onChanged }: { data: Page<Project>; path: string; q: string } & ListActions<Project>) {
  const paging = usePaging(data, path, isProject)
  // Projects are selected by key, so a link names the project.
  const rows = useMemo(() => paging.items.map((project) => ({ id: project.key, project })), [paging.items])
  return (
    <ListDetail items={rows} backLabel="back to projects" backFocus={backFocus}
      title={({ project }) => <><span className="tasks-key font-mono text-[12px]/[18px] shrink-0 text-muted font-normal">{project.key}</span><span className="row-title truncate">{project.name}</span></>}
      meta={({ project }) => <>
        {project.archived && <span className="cell truncate text-end text-[12px] text-muted inline-block px-[6px] text-[11px]/[18px] font-medium no-underline whitespace-nowrap shrink-0 mr-[8px]">archived</span>}
        <span className="cell truncate text-end text-[12px] text-muted tasks-count w-[4.5rem] [@container(max-width:360px)]:w-auto [@container(max-width:360px)]:pr-(--spacing-gutter) [@container(max-width:360px)]:[&+.time]:hidden">{project.open_ticket_count} open</span>
        <Cell iso={project.updated_at} />
      </>}
      href={({ project }) => `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`}
      panel={(id, row) => id === NEW
        ? <ProjectForm onSaved={onCreated} />
        : <ProjectPanel key={id} projectKey={id} item={row?.project} onChanged={onChanged} onDeleted={onDeleted} />}>
      {rows.length === 0 && <p className="list-note m-0 px-gutter py-3 text-muted">{q ? 'no projects match.' : 'no projects yet. choose new project to start one.'}</p>}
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
  const rows = useMemo(() => paging.items.map((ticket) => ({ id: ticket.key, ticket })), [paging.items])
  const rowAt = (id: string) => box.current?.querySelector<HTMLElement>(`.rows [data-id="${CSS.escape(id)}"]`)
  useLayoutEffect(() => {
    // After `N updates`, the row that was first on screen returns to the same place (after ListDetail's own adjustment).
    const list = box.current?.querySelector<HTMLElement>('.list-column')
    const row = anchor.current && rowAt(anchor.current.id)
    if (list && row) list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.current!.top
  }, [paging.items])
  const filtered = filters.arc || filters.status.length || filters.priority.length || filters.labels.some(validLabel) || filters.q
  return (<div ref={box} className="tasks-tickets contents [&_.list-detail]:grid-rows-[minmax(0,1fr)_auto] [&_.list-column]:[grid-area:1/1] [&_.list-bulk]:static [&_.list-bulk]:[grid-area:2/1] [&_.list-bulk]:border-t [&_.list-bulk]:border-line-soft [&_.list-bulk_.button]:min-w-target-pointer [&_.list-bulk[data-idle]]:[grid-area:1/1] [&_.list-bulk[data-idle]]:self-end [&_.list-bulk[data-idle]]:justify-self-start [&_.list-bulk[data-idle]]:z-[2] [&_.list-bulk[data-idle]]:border-transparent [&_.list-bulk[data-idle]]:bg-transparent [&_.list-bulk[data-idle]]:pointer-events-none [&_.list-bulk[data-idle]_.button]:pointer-events-auto [@media(max-width:700px),(pointer:coarse)]:[&_.list-detail:has(>.list-bulk[data-idle])>.list-column]:scroll-pb-[calc(var(--spacing-target-coarse)+14px)] [@media(max-width:700px),(pointer:coarse)]:[&_.list-column]:[-webkit-touch-callout:none] [@media(max-width:700px),(pointer:coarse)]:[&_.list-column]:[-webkit-tap-highlight-color:transparent] [@media(min-width:1101px)]:[&_.detail-panel]:[grid-row:1/3] [@media(max-width:1100px)]:[&_.list-detail.open>.detail-panel]:[grid-row:1/3] [&_.row]:grid-cols-[minmax(0,3fr)_repeat(2,minmax(0,1fr))_5rem_minmax(0,1fr)_10.5rem] [&_.row]:box-border [&_.row]:gap-x-[8px] [&_.row]:min-h-[36px] [&_.row]:[@container(min-width:861px)]:grid-cols-[minmax(0,3fr)_repeat(2,minmax(0,1fr))_6.5rem_5rem_minmax(0,1fr)_minmax(4rem,10.5rem)] [&_.row]:[@container(max-width:700px)]:[grid:auto_auto/minmax(0,1fr)_auto] [&_.row]:[@container(max-width:700px)]:gap-y-[2px] [&_.row]:[@container(max-width:700px)]:px-(--spacing-gutter) [&_.row]:[@container(max-width:700px)]:pb-[6px] [&_.row]:[@container(max-width:700px)]:min-h-(--spacing-target-coarse) [&_.row>:is(a,.list-select-row)]:min-h-target-pointer [&_.row>:is(a,.list-select-row)]:pr-0 [&_.row>:is(a,.list-select-row)]:[@container(max-width:700px)]:col-span-full [&_.row>:is(a,.list-select-row)]:[@container(max-width:700px)]:p-0 [&_.row>:is(a,.list-select-row)]:[@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row]:[grid:auto/minmax(0,1fr)_5rem_13rem] [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row]:gap-y-0 [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row]:p-0 [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row]:min-h-[36px] [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row>:is(a,.list-select-row)]:col-auto [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row>:is(a,.list-select-row)]:min-h-target-pointer [@media(min-width:701px)_and_(any-pointer:coarse)]:[@container(max-width:700px)]:[&_.list-detail.open_.row>:is(a,.list-select-row)]:min-h-target-coarse [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row>:is(a,.list-select-row)]:p-0 [@media(min-width:701px)]:[@container(max-width:700px)]:[&_.list-detail.open_.row>:is(a,.list-select-row)]:pl-(--spacing-gutter) [@media(min-width:701px)]:[@container(max-width:520px)]:[&_.list-detail.open_.row]:grid-cols-[minmax(0,1fr)_5rem] [@media(min-width:701px)]:[@container(max-width:520px)]:[&_.list-detail.open_.row]:pr-(--spacing-gutter) [@media(min-width:701px)]:[@container(max-width:300px)]:[&_.list-detail.open_.row]:grid-cols-[minmax(0,1fr)] [&_.cell:not(.time)]:text-start">
    <ListDetail items={rows} backLabel="back to tickets" backFocus={backFocus} group={({ ticket }) => statusName(ticket.queueStatus)}
      selectionMode="multiple" openOnClick bulkActions={(keys) => <TicketBulk keys={keys} rows={paging.items} />}
      title={({ ticket }) => <><span className="tasks-key font-mono text-[12px]/[18px] shrink-0 text-muted font-normal w-[6.5rem] tabular-nums [@container(max-width:700px)]:w-auto [@media(min-width:701px)]:[@container(max-width:700px)]:[.list-detail.open_&]:w-[6.5rem] [@media(min-width:701px)]:[@container(max-width:300px)]:[.list-detail.open_&]:w-auto">{ticket.key}</span><span className="row-title truncate">{ticket.title}</span></>}
      meta={({ ticket }) => <>
        <span className="contents [@container(max-width:700px)]:flex [@container(max-width:700px)]:items-center [@container(max-width:700px)]:gap-[4px] [@container(max-width:700px)]:min-w-0 [@media(min-width:701px)]:[@container(max-width:700px)]:[.list-detail.open_&]:hidden">
          <span className="cell truncate text-end text-[12px] text-muted" title={ticket.project.name}>{ticket.project.name}</span>
          {ticket.arc && <span className="hidden [@container(max-width:700px)]:inline-flex [@container(max-width:700px)]:items-center [@container(max-width:700px)]:gap-[4px] [@container(max-width:700px)]:text-muted [@container(max-width:700px)]:text-xs [@media(min-width:701px)]:[@container(max-width:700px)]:[.list-detail.open_&]:hidden" aria-hidden="true">·</span>}
          <span className="cell truncate text-end text-[12px] text-muted" title={ticket.arc?.title}>{ticket.arc?.title}</span>
        </span>
        <span className="contents [@container(max-width:700px)]:flex [@container(max-width:700px)]:items-center [@container(max-width:700px)]:gap-[8px] [@container(max-width:700px)]:min-w-0 [@media(min-width:701px)]:[@container(max-width:700px)]:[.list-detail.open_&]:contents">
          <span className="tasks-ticket-status inline-flex items-center gap-[4px] whitespace-nowrap [@container(max-width:700px)]:text-xs [@container(max-width:700px)]:text-muted [@container(min-width:701px)_and_(max-width:860px)]:hidden [@media(min-width:701px)]:[@container(max-width:700px)]:[.list-detail.open_&]:hidden"><StatusGlyph status={ticket.status} />{statusName(ticket.status)}</span>
          <span className={`cell truncate text-end text-[12px] text-muted tasks-priority [&.urgent]:text-fg [&.urgent]:font-medium [@media(min-width:701px)]:[@container(max-width:300px)]:[.list-detail.open_&]:hidden ${ticket.priority}`}>{ticket.priority === 'none' ? 'no priority' : ticket.priority}</span>
        </span>
        <span className="cell truncate text-end text-[12px] text-muted flex gap-[4px] [@container(max-width:700px)]:hidden" title={ticket.labels.join(', ')}>{ticket.labels.map((label) => <span key={label} className="inline-block px-[6px] text-muted text-[11px]/[18px] font-medium no-underline whitespace-nowrap">{label}</span>)}</span>
        <Cell iso={ticket.updated_at} />
      </>}
      href={() => null}
      panel={(id) => id === NEW
        ? <TicketForm key={JSON.stringify([filters.project, filters.arc])} projects={projects} project={filters.project} arcs={arcs} arc={filters.arc} onSaved={onCreated} />
        : <TicketPanel key={id} ticketKey={id} onChanged={onChanged} onDeleted={onDeleted} />}>
      <p className="sr-only" aria-live="polite">{plural(rows.length, 'ticket')}{paging.hasMore ? ' shown, more available' : ''}</p>
      {paging.error ? <p className="font-medium" role="alert">{failure(paging.error)}</p>
        : paging.loading ? <p className="list-note m-0 px-gutter py-3 text-muted" role="status">loading…</p>
        : paging.missing ? <p className="list-note m-0 px-gutter py-3 text-muted">{filters.arc && filters.arc !== 'none' ? <>arc unavailable. <Link to={`/tasks?${new URLSearchParams({ view: filters.view, ...(filters.project ? { project: filters.project } : {}) })}`}>clear arc filter</Link>.</> : <><InTrashOrWrongLink what={`project ${filters.project}`} q={filters.project ?? ''} />, or see <Link to="/tasks?view=tickets">all tickets</Link>.</>}</p>
        : rows.length === 0 && (filtered || projects.length
          ? <p className="list-note m-0 px-gutter py-3 text-muted">{filtered ? 'no tickets match these filters.' : filters.view === 'history' ? 'no tickets in history yet. done and canceled tickets move here after seven days.' : 'no tickets in this queue. choose new ticket to add one.'}</p>
          : <div className="empty-state px-gutter py-4 text-muted [&_p]:m-0 [&_p]:mb-2.5">
            <p>no projects yet. create a project first, then add tickets to it.</p>
            <span className="empty-actions flex flex-wrap gap-2"><Link data-primitive="" className={`${buttonStyle} button  h-control`} data-panel-opener="empty-tickets" to={`/tasks?view=projects&id=${NEW}`}>new project</Link></span>
          </div>)}
      <More left={paging.hasMore ? null : 0} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  </div>)
}

const bulkActions = ['status', 'priority', 'arc', 'labels'] as const
type BulkAction = typeof bulkActions[number]

// The edit the dialog's fields describe, or undefined while they are incomplete or invalid.
function bulkEdit(action: BulkAction, value: string, remove: boolean, arcs: Arc[] | undefined): BulkEdit | undefined {
  if (action === 'status') return value ? { status: value as Status } : undefined
  if (action === 'priority') return value ? { priority: value as Priority } : undefined
  if (action === 'arc') {
    const arc = arcs?.find(({ id }) => id === value)
    return value === 'none' ? { arc: null } : arc && { arc: { id: arc.id, title: arc.title, status: arc.status } }
  }
  const labels = parseLabels(value)
  if (!labels.length || labels.length > 20 || !labels.every(validLabel)) return undefined
  return remove ? { remove_labels: labels } : { add_labels: labels }
}

// One command for the whole selection: one request, one announcement, and on refusal one retry against fresh versions.
// A phone shows one `edit` action (the dialog asks for the field), so the bar stays one row.
// The selection names rows by ticket key, as the list does.
function TicketBulk({ keys, rows }: { keys: ReadonlySet<string>; rows: TicketSummary[] }) {
  const write = useMutation(ticketBulkChange(useQueryClient()))
  const [action, setAction] = useState<BulkAction | 'edit' | null>(null)
  const [notice, setNotice] = useState({ text: '', sequence: 0 })
  const selected = rows.filter(({ key }) => keys.has(key))
  const allowed = selected.length > 0 && selected.length <= bulkLimit
  const start = (tickets: readonly TicketSummary[], edit: BulkEdit, reload = false) => {
    setNotice(({ sequence }) => ({ sequence: sequence + 1, text: `applying changes to ${plural(tickets.length, 'ticket')}.` }))
    write.mutate({ tickets, edit, reload })
  }
  return <>
    <span className="sr-only" role="status"><span key={notice.sequence}>{notice.text}</span></span>
    {[...bulkActions, 'edit' as const].map((name) => <Button key={name} className={name === 'edit' ? '[@media(min-width:701px)]:hidden' : '[@media(max-width:700px)]:hidden'}
      aria-disabled={!allowed || write.isPending} onClick={(event) => {
        if (allowed && !write.isPending) openDialog(event, () => setAction(name))
      }}>{name}</Button>)}
    {!allowed && <p className="tasks-bulk-message basis-full min-w-0 m-0 wrap-anywhere [&_[role=alert]]:text-danger [&_[role=alert]]:font-medium [&_.button]:ms-[6px]">edit up to {bulkLimit} tickets at once.</p>}
    {write.isError && <BulkFailure error={write.error} failed={write.variables.tickets} rows={rows} keys={keys}
      onRetry={(tickets) => start(tickets, write.variables.edit, true)} />}
    {action && <BulkDialog action={action} tickets={selected} onClose={() => setAction(null)} onApply={(edit) => start(selected, edit)} />}
  </>
}

// The retry is built from the failed request. A refused ticket that has since left this view is named, and the reapply covers the rest.
function BulkFailure({ error, failed, rows, keys, onRetry }:
  { error: Error; failed: readonly TicketSummary[]; rows: TicketSummary[]; keys: ReadonlySet<string>; onRetry: (tickets: readonly TicketSummary[]) => void }) {
  const shown = new Set(rows.map(({ id }) => id))
  const gone = failed.filter(({ id }) => !shown.has(id))
  const rest = failed.filter(({ id }) => shown.has(id))
  // Offered only while the selection is still the failed request's rows in this view.
  const retry = rest.length > 0 && rest.length === keys.size && rest.every(({ key }) => keys.has(key))
  return <div className="tasks-bulk-message basis-full min-w-0 m-0 wrap-anywhere [&_[role=alert]]:text-danger [&_[role=alert]]:font-medium [&_.button]:ms-[6px]">
    <span role="alert">{failure(error)}{gone.length > 0 && ` ${gone.map(({ key }) => key).join(', ')} ${gone.length === 1 ? 'is' : 'are'} no longer in the loaded rows.`}</span>
    {retry && <Button onClick={() => onRetry(rest)}>{gone.length ? `reapply to the other ${plural(rest.length, 'ticket')}` : 'reload and reapply'}</Button>}
  </div>
}

function BulkDialog({ action, tickets, onClose, onApply }: { action: BulkAction | 'edit'; tickets: TicketSummary[]; onClose: () => void; onApply: (edit: BulkEdit) => void }) {
  const [field, setField] = useState(action === 'edit' ? undefined : action)
  const [value, setValue] = useState('')
  const [remove, setRemove] = useState(false)
  // Arcs belong to one project, so an arc applies only to tickets from one project.
  const project = tickets.every(({ project }) => project.id === tickets[0]?.project.id) ? tickets[0]?.project.key ?? '' : ''
  const arcs = useQuery({
    queryKey: ['task-bulk-arcs', project], enabled: field === 'arc' && !!project,
    queryFn: ({ signal }) => get<Page<Arc>>(`${projectPath(project)}/arcs?limit=200`, isPage(isArc), signal),
  })
  const edit = field && bulkEdit(field, value, remove, arcs.data?.items)
  const options = field === 'status' ? statusOptions.map(({ value, label, icon }) => ({ value, label, icon }))
    : field === 'priority' ? priorityOptions.map(({ value, label }) => ({ value, label }))
    : [{ value: 'none', label: 'unassigned' }, ...(arcs.data?.items.map((arc) => ({ value: arc.id, label: arc.title })) ?? [])]
  const count = plural(tickets.length, 'ticket')
  return <Dialog open onOpenChange={(open) => { if (!open) onClose() }} title={action === 'edit' ? `edit ${count}` : `edit ${action} for ${count}`} className="tasks-bulk-dialog grid gap-[10px] [&_label]:grid [&_label]:gap-[4px] [@media(max-width:700px),(pointer:coarse)]:[&_:is(.button,.choice-trigger)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(pointer:coarse)]:[&_:is(.button,.choice-trigger)]:min-w-(--spacing-target-coarse)">
    {(cancel, complete) => <>
      {action === 'edit' && <Select label="field" value={field ?? ''} options={bulkActions.map((name) => ({ value: name, label: name }))}
        onValueChange={(next) => { setField(next as BulkAction); setValue('') }} />}
      {field === 'labels' ? <>
        <Select label="label action" options={[{ value: 'add', label: 'add' }, { value: 'remove', label: 'remove' }]} value={remove ? 'remove' : 'add'} onValueChange={(next) => setRemove(next === 'remove')} />
        <label>labels <Input value={value} onChange={(event) => setValue(event.target.value)} placeholder="comma- or space-separated" /></label>
        {value && !edit && <p className="text-muted">use 1–20 labels, each up to 32 letters, numbers, underscores or hyphens.</p>}
      </> : field && <Select label={field} value={value} onValueChange={setValue} options={options} />}
      {field === 'arc' && (!project ? <p className="text-muted">select tickets from one project to assign an arc.</p>
        : arcs.isError && <p role="alert">{failure(arcs.error)} <Button onClick={() => void arcs.refetch()}>retry</Button></p>)}
      <div className="dialog-actions mt-2.5 flex items-center gap-1.5">{cancel}<Button className="primary" disabled={!edit} onClick={() => {
        // Applied before the dialog closes, so the rows show the change at once.
        if (edit) { onApply(edit); complete() }
      }}>apply</Button></div>
    </>}
  </Dialog>
}

export function Docs({ data, path, filters, project, missing, backFocus, onCreated, onDeleted, onChanged }:
  { data: Page<Doc> | null; path: string; filters: Filters; project?: Project; missing: boolean } & ListActions<Doc>) {
  const paging = usePaging(data, path, isDoc)
  return (
    <ListDetail items={paging.items} backLabel="back to docs" backFocus={backFocus}
      title={(doc) => <><Glyph name="text" /><span className="row-title truncate">{doc.title}</span></>}
      meta={(doc) => <Cell iso={doc.updated_at} />}
      href={() => null}
      panel={(id, row) => id === NEW
        ? project ? <DocForm key={project.key} project={project.key} onSaved={onCreated} /> : <p className="text-muted">choose a project first.</p>
        : <DocPanel key={id} docId={id} item={row} onChanged={onChanged} onDeleted={onDeleted} />}>
      {!filters.project ? <p className="list-note m-0 px-gutter py-3 text-muted">docs belong to a project. choose one above or <Link to="/tasks?view=projects">browse projects</Link>.</p>
        : missing ? <p className="list-note m-0 px-gutter py-3 text-muted"><InTrashOrWrongLink what={`project ${filters.project}`} q={filters.project} />.</p>
        : paging.items.length === 0 && <p className="list-note m-0 px-gutter py-3 text-muted">{filters.q ? 'no docs match.' : `no docs in ${filters.project} yet. choose new doc to write one.`}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}
