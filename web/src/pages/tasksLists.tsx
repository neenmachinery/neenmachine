import { bulkLimit, type BulkEdit, ticketBulkChange, useTicketPages } from './tasksQuery'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Dialog, openDialog } from '../Dialog'
import { type ReactNode, type RefObject, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router'
import { ListDetail, ListMore } from '../ListDetail'
import { Ago } from '../Time'
import { Button, Glyph, Input, Note, Select, StatusBadge, buttonStyle } from '../ui'
import { type Arc, type Doc, failure, get, isArc, isDoc, isPage, isProject, parseLabels, projectPath, type Page, type Priority, type Project, type Status, type Ticket, type TicketSummary, type TrashEntry, writeFailure } from './tasksApi'
import { statusName, plural, statusOptions, priorityOptions } from './tasksFilters'
import { NEW, validLabel, type Filters } from './tasksLoader'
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
  return <span className="cell wrap-anywhere text-end text-(length:--text-2xs) text-muted time [@container(max-width:300px)]:hidden w-[5.5rem] [@media(min-width:701px)]:[@container(max-width:700px)]:[.list-detail.open_&]:block [@media(min-width:701px)]:[@container(max-width:520px)]:[.list-detail.open_&]:hidden"><Ago iso={iso} /></span>
}

function GroupBar({ name, count, controls }: { name: string; count?: number; controls?: ReactNode }) {
  return <div data-task-group="" className="sticky top-0 z-[2] flex min-h-[50px] flex-wrap items-center justify-between gap-x-2 bg-toolbar px-[16px] font-mono max-[700px]:px-[11px]">
    <h2 className="m-0 flex min-h-9 items-center gap-2 font-mono text-sm font-semibold capitalize">
      {name}{count !== undefined && <span className="text-2xs/[15px] font-normal text-muted normal-case tabular-nums">{count} shown</span>}
    </h2>
    {controls && <div className="ml-auto [&_button]:capitalize">{controls}</div>}
  </div>
}

type ListActions<T> = { filterControl: ReactNode; backFocus: RefObject<HTMLButtonElement | null>; onCreated: (item: T) => void; onDeleted: (entry: TrashEntry) => void; onChanged: () => void }

export function Projects({ data, path, q, filterControl, backFocus, onCreated, onDeleted, onChanged }: { data: Page<Project>; path: string; q: string } & ListActions<Project>) {
  const paging = usePaging(data, path, isProject)
  // Projects are selected by key, so a link names the project.
  const rows = useMemo(() => paging.items.map((project) => ({ id: project.key, project })), [paging.items])
  return (
    <ListDetail items={rows} backLabel="back to projects" backFocus={backFocus}
      renderGroupHeader={(_, rows) => <GroupBar name="Projects" count={q ? rows.length : undefined} controls={filterControl} />}
      title={({ project }) => <><span className="tasks-key font-mono text-2xs shrink-0 text-muted font-normal">{project.key}</span><span className="row-title min-w-0 py-2 font-mono text-sm/[1.45] whitespace-normal wrap-anywhere">{project.name}</span></>}
      meta={({ project }) => <>
        {project.archived && <span className="cell mr-2"><StatusBadge>archived</StatusBadge></span>}
        <span className="cell wrap-anywhere text-end text-(length:--text-2xs) text-muted tasks-count w-[4.5rem] [@container(max-width:360px)]:w-auto [@container(max-width:360px)]:pr-(--spacing-gutter) [@container(max-width:360px)]:[&+.time]:hidden">{project.open_ticket_count} open</span>
        <Cell iso={project.updated_at} />
      </>}
      href={({ project }) => `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`}
      panel={(id, row) => id === NEW
        ? <ProjectForm onSaved={onCreated} />
        : <ProjectPanel key={id} projectKey={id} item={row?.project} onChanged={onChanged} onDeleted={onDeleted} />}>
      {rows.length === 0 && <p className="list-note m-0 max-w-reading px-gutter py-3 text-sm text-muted">{q ? 'no projects match.' : 'no projects yet. choose new project to start one.'}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}

export function Tickets({ path, filters, projects, arcs, anchor, filterControl, backFocus, onCreated, onDeleted, onChanged }:
  { path: string; filters: Filters; projects: Project[]; arcs?: Arc[]; anchor: RefObject<{ id: string; top: number } | null> } & ListActions<Ticket>) {
  const paging = useTicketPages(path)
  const box = useRef<HTMLDivElement>(null)
  // Tickets are selected by their human key, so `?id=NM-12` opens even when NM-12 is not loaded.
  // Pages arrive in queue order (status group, most urgent, newest), so new rows append below the reader.
  const rows = useMemo(() => paging.items.map((ticket) => ({ id: ticket.key, ticket })), [paging.items])
  const unresolved = paging.loading || (paging.stale && rows.length === 0)
  const hideCount = unresolved || !!paging.error
  const rowAt = (id: string) => box.current?.querySelector<HTMLElement>(`.rows [data-id="${CSS.escape(id)}"]`)
  useLayoutEffect(() => {
    // After `N updates`, the row that was first on screen returns to the same place (after ListDetail's own adjustment).
    const list = box.current?.querySelector<HTMLElement>('.list-column')
    const row = anchor.current && rowAt(anchor.current.id)
    if (list && row) list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.current!.top
  }, [paging.items])
  const filtered = filters.arc || filters.status.length || filters.priority.length || filters.labels.some(validLabel) || filters.q
  // Keep each ticket one hit target; the title moves below the key on narrow lists.
  return (<div ref={box} className={`tasks-tickets contents [&_.list-detail]:grid-rows-[minmax(0,1fr)_auto] [&_.list-column]:[grid-area:1/1] [&_.list-bulk]:static [&_.list-bulk]:[grid-area:2/1] [&_.list-bulk_.button]:min-w-target-pointer [&_.list-detail]:border [&_.list-detail]:border-line-strong [&_.list-bulk]:border-t [&_.list-bulk]:border-line-strong [&_.list-bulk]:bg-toolbar [&_.list-bulk]:pb-[max(6px,env(safe-area-inset-bottom))] [&_.list-select-mode]:border [&_.list-select-mode]:border-line-control max-[350px]:[&_.list-bulk:not([data-idle])]:gap-1 max-[350px]:[&_.list-bulk:not([data-idle])]:px-1.5 max-[350px]:[&_.list-bulk:not([data-idle])]:text-2xs/[15px] max-[350px]:[&_.list-bulk:not([data-idle])_.button]:px-[5px] [@media(max-width:700px),(pointer:coarse)]:[&_.list-column]:[-webkit-touch-callout:none] [@media(max-width:700px),(pointer:coarse)]:[&_.list-column]:[-webkit-tap-highlight-color:transparent] [@media(min-width:1101px)]:[&_.detail-panel]:[grid-row:1/3] [@media(max-width:1100px)]:[&_.list-detail.open>.detail-panel]:[grid-row:1/3]
    [&_.row]:grid-cols-[minmax(0,1fr)_124px]! [&_.row>[data-id]]:box-border [&_.row>[data-id]]:grid [&_.row>[data-id]]:grid-cols-[104px_minmax(0,1fr)] [&_.row>[data-id]]:gap-x-[16px] [&_.row>[data-id]]:py-[12.5px]
    [@container(max-width:600px)]:[&_.row]:grid-cols-[minmax(0,1fr)_auto]! [@container(max-width:600px)]:[&_.tasks-priority-cell]:self-start [@container(max-width:600px)]:[&_.tasks-priority-cell]:pt-[12px]
    [@container(max-width:600px)]:[&_.row>[data-id]]:grid-cols-[auto_minmax(0,1fr)] [@container(max-width:600px)]:[&_.row>[data-id]]:gap-y-1 [@container(max-width:600px)]:[&_.row>[data-id]]:px-[11px] [@container(max-width:600px)]:[&_.row>[data-id]>span[aria-hidden=true]:first-child]:w-[11px]`}>
    <ListDetail items={rows} busy={paging.stale} backLabel="back to tickets" backFocus={backFocus} group={({ ticket }) => statusName(ticket.queueStatus)}
      renderGroupHeader={(name, rows, first) => <>
        <GroupBar name={name || (filters.view === 'history' ? 'History' : filters.view === 'active' ? 'Active' : 'Tickets')} count={hideCount || !filtered ? undefined : rows.length} controls={first && filterControl} />
        {first && rows.length > 0 && <div aria-hidden="true" className="grid h-[41px] grid-cols-[104px_minmax(0,1fr)_108px] items-center gap-x-[16px] border-b border-line-strong px-[16px] font-mono text-2xs/[15px] text-muted [@container(max-width:600px)]:hidden">
          <span>Key</span><span>Title</span><span>Priority</span>
        </div>}
      </>}
      selectionMode="multiple" openOnClick bulkActions={(keys) => <TicketBulk keys={keys} rows={paging.items} />}
      title={({ ticket }) => <>
        <span className="tasks-key font-mono text-(length:--text-2xs) text-muted tabular-nums">{ticket.key}</span>
        <span className="row-title min-w-0 font-mono text-sm/[1.45] whitespace-normal wrap-anywhere [@container(max-width:600px)]:col-span-full [@container(max-width:600px)]:row-start-2">{ticket.title}{ticket.status !== ticket.queueStatus && <span className="ml-2 font-mono text-2xs/[15px] text-muted"><StatusBadge>{statusName(ticket.status)}</StatusBadge></span>}</span>
      </>}
      // One priority label: row metadata beside the hit target, so it is not part of the link name. Screen readers hear "high priority".
      meta={({ ticket }) => <span className="tasks-priority-cell flex items-center">
        <StatusBadge tone={ticket.priority === 'urgent' ? 'bad' : ticket.priority === 'high' ? 'warn' : 'neutral'}>
          <span className="tasks-priority">{ticket.priority === 'none' ? 'no priority' : ticket.priority}</span>{ticket.priority !== 'none' && <span className="sr-only"> priority</span>}
        </StatusBadge>
      </span>}
      href={() => null}
      panel={(id) => id === NEW
        ? <TicketForm key={JSON.stringify([filters.project, filters.arc])} projects={projects} project={filters.project} arcs={arcs} arc={filters.arc} onSaved={onCreated} />
        : <TicketPanel key={id} ticketKey={id} onChanged={onChanged} onDeleted={onDeleted} />}>
      <p className="sr-only" aria-live="polite">{hideCount ? '' : `${plural(rows.length, 'ticket')}${paging.hasMore ? ' shown, more available' : ''}`}</p>
      {paging.error ? <Note tone="danger" role="alert" className="mx-gutter">{failure(paging.error)}</Note>
        : unresolved ? <p className="list-note m-0 max-w-reading px-gutter py-3 text-sm text-muted" role="status">loading…</p>
        : paging.missing ? <p className="list-note m-0 max-w-reading px-gutter py-3 text-sm text-muted">{filters.arc && filters.arc !== 'none' ? <>arc unavailable. <Link to={`/tasks?${new URLSearchParams({ view: filters.view, ...(filters.project ? { project: filters.project } : {}) })}`}>clear arc filter</Link>.</> : <><InTrashOrWrongLink what={`project ${filters.project}`} q={filters.project ?? ''} />, or see <Link to="/tasks?view=tickets">all tickets</Link>.</>}</p>
        : rows.length === 0 && (filtered || projects.length
          ? <p className="list-note m-0 max-w-reading px-gutter py-3 text-sm text-muted">{filtered ? 'no tickets match these filters.' : filters.view === 'history' ? 'no tickets in history yet. done and canceled tickets move here after seven days.' : 'no tickets in this queue. choose new ticket to add one.'}</p>
          : <div className="empty-state max-w-reading px-gutter py-4 text-sm text-muted [&_p]:m-0 [&_p]:mb-2.5">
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
  const target = failed.length === 1 ? failed[0].key : plural(failed.length, 'ticket')
  return <div className="tasks-bulk-message basis-full min-w-0 m-0 wrap-anywhere [&_[role=alert]]:text-danger [&_[role=alert]]:font-medium [&_.button]:ms-[6px]">
    <span role="alert">{writeFailure(`update ${target}`, error)}{gone.length > 0 && ` ${gone.map(({ key }) => key).join(', ')} ${gone.length === 1 ? 'is' : 'are'} no longer in the loaded rows.`}</span>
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

export function Docs({ data, path, filters, project, missing, filterControl, backFocus, onCreated, onDeleted, onChanged }:
  { data: Page<Doc> | null; path: string; filters: Filters; project?: Project; missing: boolean } & ListActions<Doc>) {
  const paging = usePaging(data, path, isDoc)
  return (
    <ListDetail items={paging.items} backLabel="back to docs" backFocus={backFocus}
      renderGroupHeader={(_, rows) => <GroupBar name="Docs" count={filters.q ? rows.length : undefined} controls={filterControl} />}
      title={(doc) => <><Glyph name="text" /><span className="row-title min-w-0 py-2 font-mono text-sm/[1.45] whitespace-normal wrap-anywhere">{doc.title}</span></>}
      meta={(doc) => <Cell iso={doc.updated_at} />}
      href={() => null}
      panel={(id, row) => id === NEW
        ? project ? <DocForm key={project.key} project={project.key} onSaved={onCreated} /> : <p className="text-muted">choose a project first.</p>
        : <DocPanel key={id} docId={id} item={row} onChanged={onChanged} onDeleted={onDeleted} />}>
      {!filters.project ? <p className="list-note m-0 max-w-reading px-gutter py-3 text-sm text-muted">docs belong to a project. choose one above or <Link to="/tasks?view=projects">browse projects</Link>.</p>
        : missing ? <p className="list-note m-0 max-w-reading px-gutter py-3 text-sm text-muted"><InTrashOrWrongLink what={`project ${filters.project}`} q={filters.project} />.</p>
        : paging.items.length === 0 && <p className="list-note m-0 max-w-reading px-gutter py-3 text-sm text-muted">{filters.q ? 'no docs match.' : `no docs in ${filters.project} yet. choose new doc to write one.`}</p>}
      <More left={paging.total - paging.items.length} more={paging.more} loadMore={() => void paging.loadMore()} />
    </ListDetail>
  )
}
