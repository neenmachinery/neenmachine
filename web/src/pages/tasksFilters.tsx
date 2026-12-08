import { Menu as ViewMenu } from '@base-ui/react/menu'
import { type ReactNode, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { Dialog, openDialog } from '../Dialog'
import { type ChoiceOption, DismissLayer, FilterMenu, LegacyMenu as Menu, type Option, Select, useClosable, useDesktop } from '../ui'
import { type ArcStatus, failure, priorities, query, type Priority, type SavedView, type Status, statuses } from './tasksApi'
import { staleView, useSavedViews, useViewWrite, type ViewWrite } from './tasksViews'

export const taskTrashPath = '/tasks?view=trash'
const views = ['active', 'history', 'tickets', 'projects', 'docs', 'trash'] as const
export type View = (typeof views)[number]
export const isTicketView = (view: View) => view === 'active' || view === 'history' || view === 'tickets'
export const pageSize = 50
// The panel of `?id=new` is the create form of the current view; no project key, ticket key or doc id is "new".
export const NEW = 'new'

export const validLabel = (value: string) => value === '' || /^[a-z0-9][a-z0-9_-]{0,31}$/.test(value)

export const statusName = (status: string) => status.replace('_', ' ')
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

// Status glyphs in the Linear shapes; the group heading and the panel say the status in words.
const stroke = { fill: 'none', stroke: 'currentColor', strokeWidth: 1.5, strokeLinecap: 'round', strokeLinejoin: 'round' } as const
const statusGlyphs: Record<Status, [string, ReactNode]> = {
  backlog: ['grey', <circle cx="8" cy="8" r="5.5" {...stroke} strokeDasharray="2 2.3" />],
  todo: ['grey', <circle cx="8" cy="8" r="5.5" {...stroke} />],
  in_progress: ['yellow', <><circle cx="8" cy="8" r="5.5" {...stroke} /><path d="M8 4.5a3.5 3.5 0 0 1 0 7Z" fill="currentColor" /></>],
  done: ['indigo', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M5.5 8.25 7.25 10l3.25-3.5" {...stroke} stroke="var(--bg)" /></>],
  canceled: ['grey', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" {...stroke} stroke="var(--bg)" /></>],
}
export function StatusGlyph({ status }: { status: Status }) {
  const [tone, shape] = statusGlyphs[status]
  return <svg className={`glyph ${tone}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">{shape}</svg>
}
export function ArcStatusGlyph({ status }: { status: ArcStatus }) {
  const mapped: Record<ArcStatus, Status> = { planned: 'todo', active: 'in_progress', done: 'done', canceled: 'canceled' }
  return <StatusGlyph status={mapped[status]} />
}

export const statusOptions: Option[] = statuses.map((value) => ({ value, label: statusName(value), icon: <StatusGlyph status={value} /> }))
export const priorityOptions: Option[] = priorities.map((value) => ({ value, label: value === 'none' ? 'no priority' : value }))
export const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`
const parseLabels = (value: string) => value ? value.split(',').map((label) => label.trim()) : []
const validLabels = (labels: string[]) => labels.length <= 20 && labels.every((label) => label && validLabel(label))
export function LabelFilter({ value, onChange }: { value: string[]; onChange: (labels: string[]) => void }) {
  const text = value.join(', ')
  const [invalid, setInvalid] = useState(!validLabels(value))
  return <>
    <input className="input tasks-label-filter" type="search" aria-label="label" placeholder="label" defaultValue={text}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? 'tasks-label-error' : undefined}
      autoComplete="off" spellCheck={false} onChange={(event) => { if (validLabels(parseLabels(event.currentTarget.value))) setInvalid(false) }}
      onBlur={(event) => {
        const labels = parseLabels(event.currentTarget.value)
        if (!validLabels(labels)) setInvalid(true)
        else if (labels.join(', ') !== text) onChange(labels)
      }}
      onKeyDown={(event) => event.key === 'Enter' && event.currentTarget.blur()} />
    {invalid && <p className="alert tasks-label-error" id="tasks-label-error" role="alert">
      labels must start with a letter or number and use only lowercase letters, numbers, _ or - (32 max each). separate up to 20 labels with commas.
    </p>}
  </>
}

// A multi-choice filter: a menu of checkboxes; the button names the chosen values.
export function Choices({ label, all, value, onChange }: { label: string; all: Option[]; value: string[]; onChange: (value: string[]) => void }) {
  const names = all.filter((option) => value.includes(option.value)).map((option) => option.label)
  return (
    <Menu label={`filter by ${label}`} text={names.length ? `${label}: ${names.join(', ')}` : `any ${label}`}>
      {() => (
        <fieldset className="tasks-choices">
          <legend className="sr-only">{label}</legend>
          {all.map((option) => (
            <label className="menu-row" key={option.value}>
              <input type="checkbox" checked={value.includes(option.value)}
                onChange={(event) => onChange(all.map(({ value }) => value).filter((item) => (item === option.value ? event.target.checked : value.includes(item))))} />
              {option.icon}<span className="menu-label">{option.label}</span>
            </label>
          ))}
        </fieldset>
      )}
    </Menu>
  )
}

type SetFilter = (changes: Record<string, string | string[] | null>) => void
// The project, status, priority, arc and label filters: inline in the filter bar, and on a phone ticket list
// behind one `filters` button and sheet, so the list starts near the top.
export function TicketFilters({ filters, listName, projectOptions, arcOptions, setFilter }: {
  filters: Filters; listName: string; projectOptions: ChoiceOption[]; arcOptions: Option[]; setFilter: SetFilter
}) {
  const desktop = useDesktop()
  const [filtering, setFiltering] = useState(false)
  // A sheet left open on a phone must not come back after a trip through desktop width.
  if (desktop && filtering) setFiltering(false)
  const { view, project } = filters
  const tickets = isTicketView(view)
  const count = [project, filters.arc, filters.status.length, filters.priority.length, filters.labels.length].filter(Boolean).length
  const controls = <div className="tasks-filters">
    {view !== 'projects' && (
      <div className="tasks-project-filter"><Select label="project" value={project} onValueChange={(key) => setFilter({ project: key, arc: null, id: null, tab: null })}
        placeholder={view === 'docs' ? 'choose a project' : 'all active projects'} options={tickets ? [{ value: '', label: 'all active projects' }, ...projectOptions] : projectOptions} /></div>
    )}
    {tickets && <>
      <div className="tasks-ticket-choices">
        <Choices label="status" all={statusOptions} value={filters.status} onChange={(value) => setFilter({ status: value.join(',') })} />
        <Choices label="priority" all={priorityOptions} value={filters.priority} onChange={(value) => setFilter({ priority: value.join(',') })} />
      </div>
      {project && <span className="tasks-arc-filter"><FilterMenu label="arc" value={filters.arc} active={!!filters.arc}
        onChange={(arc) => setFilter({ arc, id: null, tab: null })}
        options={[{ value: '', label: 'all arcs' }, { value: 'none', label: 'unassigned' }, ...arcOptions]} /></span>}
      <LabelFilter key={filters.labels.join(',')} value={filters.labels} onChange={(labels) => setFilter({ label: labels })} />
      {count > 0 && (
        <button type="button" className="button ghost filter-clear" onClick={(event) => {
          event.currentTarget.parentElement?.querySelector('button')?.focus()
          setFilter({ project: null, arc: null, status: null, priority: null, label: null, id: null, tab: null })
        }}>clear</button>
      )}
    </>}
  </div>
  if (desktop || !tickets) return controls
  return <>
    <button type="button" className="button" aria-haspopup="dialog" aria-label={count ? `filters, ${count} active` : undefined}
      onClick={(event) => openDialog(event, () => setFiltering(true))}>
      filters{count > 0 && <span className="tasks-filter-count" aria-hidden="true">{count}</span>}
    </button>
    <Dialog open={filtering} onOpenChange={setFiltering} title={`filter ${listName}`} closeLabel="done">
      {(done) => <>{controls}<div className="dialog-actions">{done}</div></>}
    </Dialog>
  </>
}

const finished = ['done', 'canceled'].join(',')
const queueName = { active: 'active', history: 'history', tickets: 'all', projects: '', docs: '', trash: 'trash' }
const queueLabel = (filters: Filters) => filters.view === 'tickets' && filters.arc === 'none' ? 'unassigned arc'
  : filters.view === 'active' && filters.status.join(',') === finished ? 'recently done' : queueName[filters.view]
type ViewAction = { kind: 'save'; filters: Filters } | { kind: 'rename'; view: SavedView } | { kind: 'delete'; view: SavedView }

export function TaskViewSwitcher({ filters }: { filters: Filters }) {
  const { data, isPending, isError, refetch } = useSavedViews()
  const navigate = useNavigate()
  const trigger = useRef<HTMLButtonElement>(null)
  const closable = useClosable()
  const nextAction = useRef<ViewAction>(null)
  const [action, setAction] = useState<ViewAction | null>(null)
  const label = queueLabel(filters)
  const queues = [
    ...(['active', 'history', 'tickets'] as const).map(view => ({ name: queueName[view], search: query({ view, project: filters.project }) })),
    { name: 'unassigned arc', search: query({ view: 'tickets', arc: 'none' }) },
    { name: 'recently done', search: query({ view: 'active', status: finished }) },
  ]
  return <>
    <ViewMenu.Root {...closable} onOpenChangeComplete={open => {
      if (!open && nextAction.current) {
        trigger.current?.focus({ preventScroll: true })
        setAction(nextAction.current)
        nextAction.current = null
      }
    }}>
      <ViewMenu.Trigger ref={trigger} className="choice-trigger tasks-view-trigger" data-task-view-trigger="">
        <span>{label ? <><span className="choice-trigger-label tasks-view-prefix">view:</span> {label}</> : <span className="choice-trigger-label">ticket views</span>}</span>
        <svg className="choice-caret" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="m5 6 3 3 3-3" /></svg>
      </ViewMenu.Trigger>
      <ViewMenu.Portal>
        <DismissLayer of={ViewMenu.Backdrop} />
        <ViewMenu.Positioner className="choice-positioner" align="start" sideOffset={4}>
          <ViewMenu.Popup className="choice-popup choice-menu tasks-view-menu" aria-label="ticket views"
            // Back to the trigger, unless a dialog took focus while the menu closed (the palette, opened over it with ⌘K).
            finalFocus={() => !document.activeElement?.closest('[role="dialog"]') && trigger.current}>
            {queues.map(({ name, search }) => <ViewMenu.Item key={name} className="choice-option choice-menu-item"
              onClick={() => void navigate(`/tasks?${search}`)}>{name}</ViewMenu.Item>)}
            <ViewMenu.Item className="choice-option choice-menu-item" disabled={filters.view === 'trash'}
              onClick={() => void navigate(taskTrashPath, { state: { fromTaskSwitcher: true } })}>trash</ViewMenu.Item>
            <ViewMenu.Separator className="tasks-view-separator" />
            {isTicketView(filters.view) && <ViewMenu.Item className="choice-option choice-menu-item"
              onClick={() => { nextAction.current = { kind: 'save', filters } }}>save current filters</ViewMenu.Item>}
            {data?.map(view => <ViewMenu.SubmenuRoot key={view.id}>
              <ViewMenu.SubmenuTrigger className="choice-option choice-menu-item" openOnHover={false}>
                <span className="choice-value">{view.name}</span><span className="choice-caret" aria-hidden="true">›</span>
              </ViewMenu.SubmenuTrigger>
              <ViewMenu.Portal>
                <ViewMenu.Positioner className="choice-positioner" align="start" sideOffset={4}>
                  <ViewMenu.Popup className="choice-popup choice-menu tasks-view-menu" aria-label={view.name}>
                    <div className="tasks-view-full-name">{view.name}</div>
                    <ViewMenu.Item className="choice-option choice-menu-item" onClick={() => void navigate(view.url)}>open view</ViewMenu.Item>
                    <ViewMenu.Item className="choice-option choice-menu-item" onClick={() => { nextAction.current = { kind: 'rename', view } }}>rename view</ViewMenu.Item>
                    <ViewMenu.Item className="choice-option choice-menu-item" onClick={() => { nextAction.current = { kind: 'delete', view } }}>delete view</ViewMenu.Item>
                  </ViewMenu.Popup>
                </ViewMenu.Positioner>
              </ViewMenu.Portal>
            </ViewMenu.SubmenuRoot>)}
            {isError ? <ViewMenu.Item className="choice-option choice-menu-item" closeOnClick={false} onClick={() => void refetch()}>
              retry loading saved views
            </ViewMenu.Item> : isPending || data?.length === 0 ? <div className="choice-empty" role="status">
              {isPending ? 'loading saved views…' : 'no saved views'}
            </div> : null}
          </ViewMenu.Popup>
        </ViewMenu.Positioner>
      </ViewMenu.Portal>
    </ViewMenu.Root>
    {action && <ViewDialog action={action} close={() => setAction(null)} />}
  </>
}

function ViewDialog({ action, close }: { action: ViewAction; close: () => void }) {
  const [name, setName] = useState(action.kind === 'rename' ? action.view.name : '')
  const write = useViewWrite()
  const current = staleView(write.error)
  const deleting = action.kind === 'delete'
  const payload: ViewWrite = deleting ? action : { ...action, name }
  const canSubmit = !write.isPending && !current && (deleting || !!name.trim())
  const title = { save: 'save view', rename: 'rename view', delete: 'delete saved view' }[action.kind]
  return <Dialog open onOpenChange={close} title={title} intent={deleting ? 'danger' : 'default'} busy={write.isPending}
    className="tasks-view-dialog" description={deleting ? <p>permanently delete “{action.view.name}”? this removes only the saved view. tickets are unchanged.</p>
      : action.kind === 'save' ? 'save the current ticket filters.' : undefined}>
    {(cancel, complete) => <form onSubmit={event => {
      event.preventDefault()
      if (canSubmit) write.mutate(payload, { onSuccess: () => complete() })
    }}>
      {!deleting && <label className="tasks-view-name">name
        <input className="input" value={name} required readOnly={write.isPending} autoComplete="off"
          aria-invalid={write.error && !current ? true : undefined} aria-describedby={write.error ? 'tasks-view-error' : undefined}
          onChange={event => { setName(event.target.value); if (write.error && !current) write.reset() }} />
      </label>}
      {write.error && <p className="alert" id="tasks-view-error" role="alert">{failure(write.error)}
        {current && <> current name: “{current.name}” (version {current.version}). reopen the action to use the current version.</>}
      </p>}
      <div className="dialog-actions">
        {cancel}<button className={`button ${deleting ? 'danger' : 'primary'}`} type="submit"
          disabled={!canSubmit}>{write.isPending ? 'working…' : title}</button>
      </div>
    </form>}
  </Dialog>
}
