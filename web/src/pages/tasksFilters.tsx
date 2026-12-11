import { Menu as ViewMenu } from '@base-ui/react/menu'
import { type ReactNode, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { Dialog, focusInModal, openDialog } from '../Dialog'
import { Input, Button, CheckGroup, CheckMenu, type ChoiceOption, DismissLayer, Select, useClosable, useDesktop } from '../ui'
import { type ParamChanges } from '../urlParams'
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
  done: ['indigo', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M5.5 8.25 7.25 10l3.25-3.5" {...stroke} stroke="var(--color-canvas)" /></>],
  canceled: ['grey', <><circle cx="8" cy="8" r="6.25" fill="currentColor" /><path d="M6 6l4 4M10 6l-4 4" {...stroke} stroke="var(--color-canvas)" /></>],
}
export function StatusGlyph({ status }: { status: Status }) {
  const [tone, shape] = statusGlyphs[status]
  return <svg className={`glyph ${tone}`} viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">{shape}</svg>
}
export function ArcStatusGlyph({ status }: { status: ArcStatus }) {
  const mapped: Record<ArcStatus, Status> = { planned: 'todo', active: 'in_progress', done: 'done', canceled: 'canceled' }
  return <StatusGlyph status={mapped[status]} />
}

export const statusOptions: ChoiceOption[] = statuses.map((value) => ({ value, label: statusName(value), icon: <StatusGlyph status={value} /> }))
export const priorityOptions: ChoiceOption[] = priorities.map((value) => ({ value, label: value === 'none' ? 'no priority' : value }))
export const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`
const parseLabels = (value: string) => value ? value.split(',').map((label) => label.trim()) : []
const validLabels = (labels: string[]) => labels.length <= 20 && labels.every((label) => label && validLabel(label))
export function LabelFilter({ value, onChange }: { value: string[]; onChange: (labels: string[]) => void }) {
  const text = value.join(', ')
  const [invalid, setInvalid] = useState(!validLabels(value))
  return <>
    <Input className="w-[128px] [@media(max-width:700px)]:w-auto [@media(max-width:700px)]:flex-[1_1_6rem]" type="search" aria-label="label" placeholder="label" defaultValue={text}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? 'tasks-label-error' : undefined}
      autoComplete="off" spellCheck={false} onChange={(event) => { if (validLabels(parseLabels(event.currentTarget.value))) setInvalid(false) }}
      onBlur={(event) => {
        const labels = parseLabels(event.currentTarget.value)
        if (!validLabels(labels)) setInvalid(true)
        else if (labels.join(', ') !== text) onChange(labels)
      }}
      onKeyDown={(event) => event.key === 'Enter' && event.currentTarget.blur()} />
    {invalid && <p className="font-medium order-1 basis-full m-0" id="tasks-label-error" role="alert">
      labels must start with a letter or number and use only lowercase letters, numbers, _ or - (32 max each). separate up to 20 labels with commas.
    </p>}
  </>
}

// A multi-choice filter: a menu of checkboxes whose button names the chosen values; in the phone filters sheet, the
// checkboxes themselves (the menu would cover the sheet).
export function Choices({ label, all, value, onChange }: { label: string; all: ChoiceOption[]; value: string[]; onChange: (value: string[]) => void }) {
  if (!useDesktop()) return <CheckGroup label={label} options={all} values={value} onValuesChange={onChange} />
  const names = all.filter((option) => value.includes(option.value)).map((option) => option.label)
  return <CheckMenu label={`filter by ${label}`} options={all} values={value} onValuesChange={onChange}
    trigger={<Button type="button" title={`filter by ${label}`}>
      <span className="label">{names.length ? `${label}: ${names.join(', ')}` : `any ${label}`}</span></Button>} />
}

type SetFilter = (changes: ParamChanges) => void
// The project, status, priority, arc and label filters: inline in the filter bar, and on a phone ticket list
// behind one `filters` button and sheet, so the list starts near the top.
export function TicketFilters({ filters, listName, projectOptions, arcOptions, setFilter }: {
  filters: Filters; listName: string; projectOptions: ChoiceOption[]; arcOptions: ChoiceOption[]; setFilter: SetFilter
}) {
  const desktop = useDesktop()
  const [filtering, setFiltering] = useState(false)
  // A sheet left open on a phone must not come back after a trip through desktop width.
  if (desktop && filtering) setFiltering(false)
  const { view, project } = filters
  const tickets = isTicketView(view)
  const count = [project, filters.arc, filters.status.length, filters.priority.length, filters.labels.length].filter(Boolean).length
  const controls = <div className="tasks-filters contents [--tasks-target:var(--spacing-target-pointer)] [@media(max-width:700px),(any-pointer:coarse)]:[--tasks-target:var(--spacing-target-coarse)] [.dialog_&]:flex [.dialog_&]:flex-wrap [.dialog_&]:gap-[6px]">
    {view !== 'projects' && (
      <div className="min-w-0 max-w-full [&_:is(.choice-trigger,.choice-input-group)]:max-w-full [@media(max-width:700px)]:[&_:is(.choice-trigger,.choice-input-group)]:w-full [@media(max-width:700px)]:basis-full [@media(max-width:700px)]:[&_.choice-value]:whitespace-normal [@media(max-width:700px)]:[&_.choice-value]:wrap-anywhere [@media(max-width:700px)]:[&_.choice-value]:text-start"><Select label="project" value={project} onValueChange={(key) => setFilter({ project: key, arc: null, id: null, tab: null })}
        placeholder={view === 'docs' ? 'choose a project' : 'all active projects'} options={tickets ? [{ value: '', label: 'all active projects' }, ...projectOptions] : projectOptions} /></div>
    )}
    {tickets && <>
      <div className="tasks-ticket-choices contents [@media(max-width:700px)]:grid [@media(max-width:700px)]:grid-cols-[max-content_minmax(0,1fr)] [@media(max-width:700px)]:gap-x-[16px] [@media(max-width:700px)]:gap-y-[6px] [@media(max-width:700px)]:basis-full">
        <Choices label="status" all={statusOptions} value={filters.status} onChange={(value) => setFilter({ status: value.join(',') })} />
        <Choices label="priority" all={priorityOptions} value={filters.priority} onChange={(value) => setFilter({ priority: value.join(',') })} />
      </div>
      {project && <span className="contents [@media(max-width:700px)]:block [@media(max-width:700px)]:basis-full [@media(max-width:700px)]:[&_.choice-trigger]:w-full"><Select label="arc" value={filters.arc} active={!!filters.arc} fit
        onValueChange={(arc) => setFilter({ arc, id: null, tab: null })}
        options={[{ value: '', label: 'all arcs' }, { value: 'none', label: 'unassigned' }, ...arcOptions]} /></span>}
      <LabelFilter key={filters.labels.join(',')} value={filters.labels} onChange={(labels) => setFilter({ label: labels })} />
      {count > 0 && (
        <Button type="button" className="ghost filter-clear" onClick={(event) => {
          event.currentTarget.parentElement?.querySelector('button')?.focus()
          setFilter({ project: null, arc: null, status: null, priority: null, label: null, id: null, tab: null })
        }}>clear</Button>
      )}
    </>}
  </div>
  if (desktop || !tickets) return controls
  return <>
    <Button type="button" aria-haspopup="dialog" aria-label={count ? `filters, ${count} active` : undefined}
      onClick={(event) => openDialog(event, () => setFiltering(true))}>
      filters{count > 0 && <span className="inline-block min-w-4 ml-[6px] px-[4px] rounded-control box-border bg-fg text-canvas text-[11px]/[16px] font-medium text-center tabular-nums" aria-hidden="true">{count}</span>}
    </Button>
    <Dialog open={filtering} onOpenChange={setFiltering} title={`filter ${listName}`} closeLabel="done">
      {(done) => <>{controls}<div className="dialog-actions mt-2.5 flex items-center gap-1.5">{done}</div></>}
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
      <ViewMenu.Trigger data-primitive="" ref={trigger} className="choice-trigger relative flex items-center justify-between gap-[6px] box-border min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[9px] py-[6px] border-0 rounded-control text-inherit bg-transparent font-mono text-[13px]/[20px] cursor-default touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) data-disabled:text-muted data-disabled:cursor-not-allowed not-data-disabled:active:underline [@media(max-width:700px)]:flex-none" data-task-view-trigger="">
        <span>{label ? <><span data-primitive="" className="choice-trigger-label text-muted [@media(max-width:700px)]:sr-only">view:</span> {label}</> : <span data-primitive="" className="choice-trigger-label text-muted">ticket views</span>}</span>
        <svg data-primitive="" className="choice-caret flex shrink-0 text-muted fill-current" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="m5 6 3 3 3-3" /></svg>
      </ViewMenu.Trigger>
      <ViewMenu.Portal>
        <DismissLayer of={ViewMenu.Backdrop} />
        <ViewMenu.Positioner data-primitive="" className="choice-positioner z-(--layer-popup) outline-none" align="start" sideOffset={4}>
          <ViewMenu.Popup data-primitive="" className="choice-popup choice-menu box-border w-[min(15rem,calc(100vw-16px))] max-h-[min(22.5rem,var(--available-height))] overflow-auto overscroll-contain p-[4px] border-0 rounded-control outline-none text-fg [box-shadow:var(--shadow-pop)] [background:linear-gradient(var(--color-canvas),var(--color-canvas))_bottom/100%_16px_no-repeat_local,linear-gradient(transparent,color-mix(in_srgb,var(--color-fg)_14%,transparent))_bottom/100%_16px_no-repeat_scroll,var(--color-canvas)]" aria-label="ticket views"
            // Back to the trigger, unless a dialog took focus while the menu closed (the palette, opened over it with ⌘K).
            finalFocus={() => !focusInModal() && trigger.current}>
            {queues.map(({ name, search }) => <ViewMenu.Item data-primitive="" key={name} className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed"
              onClick={() => void navigate(`/tasks?${search}`)}>{name}</ViewMenu.Item>)}
            <ViewMenu.Item data-primitive="" className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed" disabled={filters.view === 'trash'}
              onClick={() => void navigate(taskTrashPath, { state: { fromTaskSwitcher: true } })}>trash</ViewMenu.Item>
            <ViewMenu.Separator data-primitive="" className="m-[4px] border-0 border-t border-line-soft" />
            {isTicketView(filters.view) && <ViewMenu.Item data-primitive="" className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed"
              onClick={() => { nextAction.current = { kind: 'save', filters } }}>save current filters</ViewMenu.Item>}
            {data?.map(view => <ViewMenu.SubmenuRoot key={view.id}>
              <ViewMenu.SubmenuTrigger data-primitive="" className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed" openOnHover={false}>
                <span data-primitive="" className="choice-value min-w-0 truncate">{view.name}</span><span data-primitive="" className="choice-caret flex shrink-0 text-muted fill-current" aria-hidden="true">›</span>
              </ViewMenu.SubmenuTrigger>
              <ViewMenu.Portal>
                <ViewMenu.Positioner data-primitive="" className="choice-positioner z-(--layer-popup) outline-none" align="start" sideOffset={4}>
                  <ViewMenu.Popup data-primitive="" className="choice-popup choice-menu box-border w-[min(15rem,calc(100vw-16px))] max-h-[min(22.5rem,var(--available-height))] overflow-auto overscroll-contain p-[4px] border-0 rounded-control outline-none text-fg [box-shadow:var(--shadow-pop)] [background:linear-gradient(var(--color-canvas),var(--color-canvas))_bottom/100%_16px_no-repeat_local,linear-gradient(transparent,color-mix(in_srgb,var(--color-fg)_14%,transparent))_bottom/100%_16px_no-repeat_scroll,var(--color-canvas)]" aria-label={view.name}>
                    <div data-primitive="" className="tasks-view-full-name px-[8px] py-[6px] text-muted wrap-anywhere">{view.name}</div>
                    <ViewMenu.Item data-primitive="" className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed" onClick={() => void navigate(view.url)}>open view</ViewMenu.Item>
                    <ViewMenu.Item data-primitive="" className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed" onClick={() => { nextAction.current = { kind: 'rename', view } }}>rename view</ViewMenu.Item>
                    <ViewMenu.Item data-primitive="" className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed" onClick={() => { nextAction.current = { kind: 'delete', view } }}>delete view</ViewMenu.Item>
                  </ViewMenu.Popup>
                </ViewMenu.Positioner>
              </ViewMenu.Portal>
            </ViewMenu.SubmenuRoot>)}
            {isError ? <ViewMenu.Item data-primitive="" className="choice-option choice-menu-item box-border flex items-center justify-between gap-[7px] min-h-target-pointer min-w-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:min-h-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:min-w-(--spacing-target-coarse) px-[8px] py-[6px] cursor-default select-none touch-manipulation focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset) not-data-disabled:data-highlighted:bg-selected not-data-disabled:data-popup-open:bg-selected not-data-disabled:active:underline data-disabled:text-muted data-disabled:cursor-not-allowed" closeOnClick={false} onClick={() => void refetch()}>
              retry loading saved views
            </ViewMenu.Item> : isPending || data?.length === 0 ? <div className="px-[8px] py-[6px] text-muted wrap-anywhere" role="status">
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
  const canSubmit = !current && (deleting || !!name.trim())
  const title = { save: 'save view', rename: 'rename view', delete: 'delete saved view' }[action.kind]
  return <Dialog open onOpenChange={close} title={title} intent={deleting ? 'danger' : 'default'} busy={write.isPending}
    className="[&_.button]:min-w-target-pointer [&_.button]:min-h-target-pointer [@media(max-width:700px),(any-pointer:coarse)]:[&_.button]:min-w-(--spacing-target-coarse) [@media(max-width:700px),(any-pointer:coarse)]:[&_.button]:min-h-(--spacing-target-coarse)" description={deleting ? <p>permanently delete “{action.view.name}”? this removes only the saved view. tickets are unchanged.</p>
      : action.kind === 'save' ? 'save the current ticket filters.' : undefined}>
    {(cancel, complete) => <form onSubmit={event => {
      event.preventDefault()
      if (canSubmit) write.mutate(payload, { onSuccess: () => complete() })
    }}>
      {!deleting && <label className="grid gap-[4px] mt-[10px] [&_.input]:w-full">name
        <Input value={name} required readOnly={write.isPending} autoComplete="off"
          aria-invalid={write.error && !current ? true : undefined} aria-describedby={write.error ? 'tasks-view-error' : undefined}
          onChange={event => { setName(event.target.value); if (write.error && !current) write.reset() }} />
      </label>}
      {write.error && <p className="form-error m-0 text-[12px] text-danger empty:hidden" id="tasks-view-error" role="alert">{failure(write.error)}
        {current && <> current name: “{current.name}” (version {current.version}). reopen the action to use the current version.</>}
      </p>}
      <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">
        {cancel}<Button className={deleting ? 'danger' : 'primary'} type="submit" busy={write.isPending} failed={write.isError}
          disabled={!canSubmit}>{write.isPending ? 'working…' : title}</Button>
      </div>
    </form>}
  </Dialog>
}
