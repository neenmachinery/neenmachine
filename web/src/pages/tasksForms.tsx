import { Dialog } from '../Dialog'
import { holdFocusForWrite } from '../formWrite'
import { createContext, type FormEvent, type KeyboardEvent as KeyEvent, type ReactNode, type RefObject, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router'
import { draftKey, hasSessionDraft, readSessionDraft, SessionDraftScope, useDraftScope, useDraftUnload, useSessionDraft } from '../sessionDraft'
import { Time } from '../Time'
import { Markdown } from '../Markdown'
import { NameField, Input, Button, Note, buttonStyle, composing } from '../ui'
import { ApiError, type Arc, arcStatuses, type ArcStatus, type Doc, failure, formatLinks, get, invalidField, isArc, isDoc, isPage, isProject, isTicket, type Page, parseLabels, parseLinks, priorities, type Priority, type Project, projectPath, request, type Status, statuses, type Ticket, type TrashEntry, writeFailure } from './tasksApi'
import { moveToTrash } from './tasksTrashQuery'
import { statusName, plural, taskTrashPath } from './tasksFilters'
import { pageSize, NEW } from './tasksLoader'

// Delete moves an item to Trash, so an item the API no longer finds is there: the way back is Trash, searched for `q`.
export function RestoreFromTrash({ q, label = 'restore it from trash' }: { q: string; label?: string }) {
  return <Link to={q ? `${taskTrashPath}&${new URLSearchParams({ q })}` : taskTrashPath}>{label}</Link>
}

// What a key or link that finds nothing says: a typo or a purge also gives 404, so it does not claim the item was trashed.
export function InTrashOrWrongLink({ what, q, keyed = true, restoreLabel }: { what: ReactNode; q: string; keyed?: boolean; restoreLabel?: string }) {
  return <>{what} does not exist. it may be in trash, or the {keyed ? 'key or link' : 'link'} is wrong. <RestoreFromTrash q={q} label={restoreLabel} /></>
}

// The state of a panel's writes: one pending request at a time, its error, and a stale-version conflict.
// `trashQuery` finds the item (or its project) in Trash when a write finds it gone.
export function useWrites(what: string, onGone: () => void, trashQuery: string) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<ReactNode>('')
  const [conflict, setConflict] = useState<'changed' | 'reloaded' | null>(null)
  const form = useRef<HTMLFormElement>(null)
  const refusedField = useRef<unknown>(undefined)
  useLayoutEffect(() => {
    if (busy || !refusedField.current) return
    focusInvalid(form.current, refusedField.current)
    refusedField.current = undefined
  }, [busy])
  // `doing` names the write in its failure message (`writeFailure`).
  async function run(action: () => Promise<void>, doing = `save the ${what}`) {
    holdFocusForWrite(form.current)
    setBusy(true)
    setError('')
    try {
      await action()
      setConflict(null)
    } catch (error) {
      if (error instanceof ApiError && error.code === 'stale_update') setConflict('changed')
      else if (error instanceof ApiError && error.status === 404 && error.code.endsWith('_not_found') && !form.current) onGone()
      else {
        setError(error instanceof ApiError && error.status === 404
          ? <>this {error.code === 'project_not_found' ? 'project' : what} was moved to trash. copy your draft, or <RestoreFromTrash q={trashQuery} /> to save it.</>
          : writeFailure(doing, error))
        refusedField.current = error
      }
    }
    setBusy(false)
  }
  return { busy, error, setError, conflict, setConflict, form, run, reset: () => { setError(''); setConflict(null) } }
}

// After a failed form write, keep focus on the submit button and scroll the inline error and submit row into view together.
function useRevealFormError(error: ReactNode, pending: boolean) {
  const footer = useRef<HTMLDivElement>(null)
  const revealed = useRef<ReactNode>(null)
  useLayoutEffect(() => {
    if (!error) { revealed.current = null; return }
    if (pending || revealed.current === error) return
    revealed.current = error
    const box = footer.current
    if (!box) return
    const active = document.activeElement
    if (!active || active === document.body || box.contains(active)) box.scrollIntoView({ block: 'nearest' })
  }, [error, pending])
  return footer
}

function focusInvalid(form: HTMLFormElement | null, error: unknown) {
  const field = invalidField(error)
  const element = field && form?.elements.namedItem(field)
  if (element instanceof HTMLElement) element.focus()
}

// ⌘/ctrl+enter saves a form from any field.
export const submitKey = (event: KeyEvent<HTMLFormElement>) => {
  if (event.defaultPrevented || composing(event) || event.key !== 'Enter' || !(event.metaKey || event.ctrlKey)) return
  event.preventDefault()
  event.currentTarget.requestSubmit()
}

const draftFields = {
  ticket: ['title', 'body', 'status', 'priority', 'labels', 'links', 'project', 'arc_id'],
  project: ['key', 'name', 'description'],
  arc: ['title', 'description', 'status'],
  doc: ['title', 'body'],
} as const

type DraftKind = keyof typeof draftFields
const taskKey = (route: string, kind: DraftKind, entity: string) => draftKey('task', route, `${kind}:${entity}`)
function readTaskDraft(route: string, kind: DraftKind, entity: string) {
  return readSessionDraft(taskKey(route, kind, entity), (input) => {
    const values = input.values as Record<string, unknown> | undefined
    const names: readonly string[] = draftFields[kind]
    if (!values || typeof values !== 'object' || Array.isArray(values) ||
      Object.keys(values).length !== names.length || names.some(name => typeof values[name] !== 'string')) return
    if (kind === 'ticket' && (!statuses.some(value => value === values.status) || !priorities.some(value => value === values.priority))) return
    if (kind === 'arc' && !arcStatuses.some(value => value === values.status)) return
    return { values: Object.fromEntries(names.map(name => [name, values[name] as string])) }
  })
}

export function hasTaskDraft(kind: DraftKind, entity: string, route = '/tasks') {
  return hasSessionDraft(taskKey(route, kind, entity)) || !!readTaskDraft(route, kind, entity)
}

export type CommentOutboxRegistration = {
  hasPendingSends: () => boolean
  hasEditableDraft: () => boolean
  discardEditable: () => void
}

type SaveRegistry = {
  begin: (slot: () => boolean, token: symbol) => void
  end: (slot: () => boolean, token: symbol) => void
  clear: (slot: () => boolean) => void
  saving: (slot: () => boolean) => boolean
  registerOutbox: (slot: () => boolean, registration: CommentOutboxRegistration) => () => void
  outboxes: ReadonlyMap<() => boolean, CommentOutboxRegistration>
  notify: () => void
}
const taskSaves = createContext<SaveRegistry | null>(null)

export function useTaskDraftScope() {
  const drafts = useDraftScope()
  const [activeSaves] = useState(() => new Map<() => boolean, Set<symbol>>())
  const [outboxes] = useState(() => new Map<() => boolean, CommentOutboxRegistration>())
  const [, bump] = useState(0)
  const [saves] = useState<SaveRegistry>(() => ({
    begin(slot, token) {
      let tokens = activeSaves.get(slot)
      if (!tokens) activeSaves.set(slot, (tokens = new Set()))
      tokens.add(token)
      bump((count) => count + 1)
    },
    end(slot, token) {
      const tokens = activeSaves.get(slot)
      if (!tokens?.delete(token)) return
      if (!tokens.size) activeSaves.delete(slot)
      bump((count) => count + 1)
    },
    clear(slot) {
      if (activeSaves.delete(slot)) bump((count) => count + 1)
    },
    saving: (slot) => (activeSaves.get(slot)?.size ?? 0) > 0,
    registerOutbox(slot, registration) {
      outboxes.set(slot, registration)
      return () => {
        if (outboxes.get(slot) === registration) outboxes.delete(slot)
      }
    },
    outboxes,
    notify: () => bump((count) => count + 1),
  }))
  return { ...drafts, saves }
}

export function TaskDraftScope({ scope, children }: { scope: ReturnType<typeof useTaskDraftScope>; children: ReactNode }) {
  return (
    <SessionDraftScope value={scope.slots}>
      <taskSaves.Provider value={scope.saves}>{children}</taskSaves.Provider>
    </SessionDraftScope>
  )
}

export function useNotifyTaskDraftScope() {
  const saves = useContext(taskSaves)
  return () => saves?.notify()
}

export function useRegisterCommentOutbox(slot: () => boolean, registration: CommentOutboxRegistration) {
  const saves = useContext(taskSaves)
  const latest = useRef(registration)
  latest.current = registration
  useLayoutEffect(() => {
    if (!saves) return
    return saves.registerOutbox(slot, {
      hasPendingSends: () => latest.current.hasPendingSends(),
      hasEditableDraft: () => latest.current.hasEditableDraft(),
      discardEditable: () => latest.current.discardEditable(),
    })
  }, [saves, slot])
}

export function useTaskDraft(kind: DraftKind, entity: string, version: string | number, initial: Record<string, string>) {
  const { pathname } = useLocation()
  const base = String(version)
  const saves = useContext(taskSaves)
  const slot = useSessionDraft(taskKey(pathname, kind, entity), () => readTaskDraft(pathname, kind, entity))
  useLayoutEffect(() => () => { saves?.clear(slot.dirty) }, [saves, slot.dirty])
  const stale = slot.record && slot.record.version !== base ? slot.record : undefined
  const values = stale ? initial : slot.record?.values ?? initial
  useDraftUnload(!!slot.record, slot.flush)
  function change(fields: Record<string, string>) {
    const latest = slot.get()
    if (latest && latest.version !== base) return
    slot.save({ values: { ...(latest?.values ?? initial), ...fields } }, base)
  }
  function input(event: FormEvent<HTMLElement>) {
    const field = event.currentTarget as HTMLInputElement
    if (Object.hasOwn(initial, field.name)) change({ [field.name]: field.value })
  }
  async function save(action: (confirmed: () => void) => Promise<void> | void) {
    if (saves?.saving(slot.dirty)) return
    const confirmed = slot.submitted()
    const token = Symbol()
    saves?.begin(slot.dirty, token)
    try {
      await action(confirmed)
    } finally {
      saves?.end(slot.dirty, token)
    }
  }
  return { record: slot.record, clear: slot.clear, submitted: slot.submitted, save, values, stale, input, change, apply: () => { if (stale) slot.save({ values: stale.values }, base) } }
}

type TaskDraft = ReturnType<typeof useTaskDraft>
export function DraftReview({ draft }: { draft: TaskDraft }) {
  const review = useRef<HTMLDivElement>(null)
  const stale = !!draft.stale
  useLayoutEffect(() => { if (stale) review.current?.focus() }, [stale])
  if (!draft.stale) return null
  return <div ref={review} tabIndex={-1}>
    <Note tone="warn" role="status" className="my-3!">
      <p>draft saved <Time iso={new Date(draft.stale.savedAt).toISOString()} />. its server version differs from the current version.</p>
      <div className="actions flex flex-wrap items-center gap-1.5 gap-[6px] mt-[16px] mb-0 mx-0">
        <Button type="button" onClick={draft.apply}>apply saved draft</Button>
        <Button type="button" className="ghost" onClick={draft.clear}>discard draft</Button>
      </div>
    </Note>
  </div>
}

export function requireSaved(expected: boolean) {
  if (!expected) throw new Error('the tasks service sent an answer this page did not expect.')
}

type ArcFields = { title: string; description: string; status: ArcStatus }
export function ArcForm({ arc, project, busy, gone, error, formRef, onSubmit, onCancel, onSaved }: {
  arc?: Arc; project: Project; busy?: boolean; gone?: boolean; error?: ReactNode; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: ArcFields, clear: () => void) => Promise<void> | void; onCancel?: () => void; onSaved?: (arc: Arc) => void
}) {
  const writes = useWrites('arc', () => {}, project.key)
  const draft = useTaskDraft('arc', arc?.id ?? `new:${project.key}`, arc?.version ?? 'new',
    { title: arc?.title ?? '', description: arc?.description ?? '', status: arc?.status ?? 'planned' })
  const { description } = draft.values
  const [preview, setPreview] = useState(false)
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const fields = { title: form.get('title') as string, description, status: form.get('status') as ArcStatus }
    if (gone || pending || draft.stale) return
    void draft.save((confirmed) => onSubmit ? onSubmit(fields, confirmed) : writes.run(async () => {
      const saved = await request<Arc>('POST', `${projectPath(project.key)}/arcs`, isArc, fields)
      requireSaved(saved?.project.key === project.key && !!saved.id)
      confirmed()
      onSaved?.(saved)
    }, fields.title.trim() ? `create arc “${fields.title.trim()}” in ${project.key}` : `create an arc in ${project.key}`))
  }
  const pending = busy ?? writes.busy
  const activeError = error ?? writes.error
  const footer = useRevealFormError(activeError, pending)
  return <form ref={formRef ?? writes.form} className="form gap-[16px] mt-[4px] [&>h2]:m-0 [&_:is(.button,.input,select)]:min-h-(--spacing-target-coarse) [&_:is(.button,.input,select)]:min-w-(--spacing-target-coarse)" onSubmit={submit} onKeyDown={submitKey}>
    {!arc && <h2>new arc in {project.key}</h2>}
    <DraftReview draft={draft} /><fieldset className="grid gap-[16px] min-w-0 border-0 p-0 m-0" disabled={pending || !!draft.stale}>
    <div className="grid min-w-0 gap-1.5"><label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="arc-title">title</label>
      <NameField id="arc-title" name="title" required maxLength={200} value={draft.values.title} onChange={draft.input} autoFocus autoComplete="off" /></div>
    <div className="grid min-w-0 gap-1.5"><label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="arc-status">status</label>
      <select id="arc-status" className="box-border h-(--spacing-target-coarse) w-full max-w-full min-w-(--spacing-target-coarse) appearance-none rounded-control border border-line-control bg-canvas bg-no-repeat bg-position-[right_8px_center] [background-image:url(data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20width='10'%20height='10'%20viewBox='0%200%2010%2010'%3E%3Cpath%20d='M2%203.5%205%206.5%208%203.5'%20fill='none'%20stroke='%23888'%20stroke-width='1.4'%20stroke-linecap='round'%20stroke-linejoin='round'/%3E%3C/svg%3E)] pl-[8px] pr-[26px] cursor-pointer font-mono text-xs text-fg [&>option]:bg-canvas [&>option]:text-fg focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="status" value={draft.values.status} onChange={draft.input} autoComplete="off">
        {arcStatuses.map((status) => <option key={status} value={status}>{statusName(status)}</option>)}
      </select></div>
    <div className="grid min-w-0 gap-1.5"><div className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted"><label htmlFor="arc-description">description <span className="text-muted font-normal">markdown</span></label>
      <span className="flex gap-[2px] [&_.button]:h-(--spacing-target-coarse) [&_.button]:px-[6px] [&_.button]:text-2xs/[15px] pointer-coarse:[&_.button]:px-[12px] pointer-coarse:[&_.button]:text-(length:--text-base)"><Button type="button" className="ghost" aria-pressed={!preview} onClick={() => setPreview(false)}>write</Button>
        <Button type="button" className="ghost" aria-pressed={preview} onClick={() => setPreview(true)}>preview</Button></span></div>
      <textarea id="arc-description" data-primitive="" className="input box-border min-h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="description" rows={10} maxLength={20_000} value={description} onChange={draft.input} hidden={preview} />
      {preview && (description ? <div className="min-h-[8rem] px-[12px] border border-line-control rounded-control"><Markdown text={description} /></div> : <p className="text-muted mt-[1.25rem] mb-0 mx-0">nothing to preview.</p>)}</div>
    </fieldset>
    <div ref={footer} className="grid min-w-0 gap-[16px] scroll-mb-4">
      <p className="form-error m-0 min-w-0 wrap-anywhere text-(length:--text-2xs) text-danger empty:hidden" role="alert">{activeError}</p>
      <div className="flex items-center gap-3"><Button type="submit" className="primary" busy={pending} disabled={gone || !!draft.stale}>{pending ? 'saving…' : arc ? 'save' : 'create arc'}</Button>
        {onCancel && !draft.stale && <Button type="button" className="ghost" disabled={pending} onClick={() => { draft.clear(); onCancel() }}>{draft.record && !draft.stale ? 'discard draft' : 'cancel'}</Button>}</div>
    </div>
  </form>
}

// Delete moves the project to Trash: a modal that names what goes with it, from the loaded counts, and sends the
// loaded version. When the project changed meanwhile, the API refuses; the dialog shows the new counts to confirm again.
export function DeleteProject({ project, onClose, onDeleted, onChanged }: { project: Project; onClose: () => void; onDeleted: (entry: TrashEntry) => void; onChanged: (project: Project) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [changed, setChanged] = useState(false)
  async function remove(complete: (afterClose: () => void) => void) {
    setBusy(true)
    setError('')
    try {
      const entry = await moveToTrash(`${projectPath(project.key)}?version=${project.version}`)
      complete(() => onDeleted(entry))
      return
    } catch (error) {
      if (error instanceof ApiError && error.code === 'stale_update' && isProject(error.current)) {
        onChanged(error.current as Project)
        setChanged(true)
      } else setError(writeFailure(`move project ${project.key} to trash`, error))
    }
    setBusy(false)
  }
  return <Dialog open title={`move project ${project.key} to trash?`} intent="danger" onOpenChange={onClose} busy={busy}
    description={<Note tone="warn" className="my-3!">
      <p><strong>{plural(project.ticket_count, 'ticket')}, {plural(project.arc_count, 'arc')}, and {plural(project.doc_count, 'doc')}</strong>, with their comments, move to trash with it.</p>
      <p className="text-muted">you can undo this, or restore the project from trash. to hide the project but keep it in place, archive it.</p>
    </Note>}>
    {(cancel, complete) => <>
      {changed && <Note tone="warn" className="my-3!" role="alert">this project changed since you opened it. check the counts again.</Note>}
      {error && <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{error}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5 gap-[6px] mt-[16px] mb-0 mx-0 tasks-commands gap-y-[max(6px,calc(var(--spacing-target-pointer)-var(--spacing-control)))] [&_.button]:relative [&_.button]:after:absolute [&_.button]:after:inset-x-0 [&_.button]:after:inset-y-[min(0px,calc((var(--spacing-control)-var(--spacing-target-pointer))/2-1px))] [@media(any-pointer:coarse)]:[&_.button]:min-h-target-coarse">
        {cancel}
        <Button className="danger" busy={busy} onClick={() => void remove(complete)}>{busy ? 'moving…' : `move ${project.key} to trash`}</Button>
      </div>
    </>}
  </Dialog>
}

// Create (no `project`) or edit a project. The key is fixed once created.
export function ProjectForm({ project, busy, gone, error, formRef, onSubmit, onCancel, onSaved }: {
  project?: Project; busy?: boolean; gone?: boolean; error?: ReactNode; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: { name: string; description: string }, clear: () => void) => Promise<void> | void; onCancel?: () => void; onSaved?: (project: Project) => void
}) {
  // Create runs its own request; edit hands the fields to the panel, which owns the version.
  const writes = useWrites('project', () => {}, project?.key ?? '')
  const draft = useTaskDraft('project', project?.key ?? 'new', project?.version ?? 'new',
    { key: project?.key ?? '', name: project?.name ?? '', description: project?.description ?? '' })
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const fields = { name: form.get('name') as string, description: form.get('description') as string }
    if (gone || pending || draft.stale) return
    void draft.save((confirmed) => onSubmit ? onSubmit(fields, confirmed) : writes.run(async () => {
      const key = draft.values.key
      const saved = await request<Project>('POST', '/projects', isProject, { key, ...fields })
      requireSaved(saved?.key === key && !!saved.id)
      confirmed()
      onSaved?.(saved)
    }, draft.values.key ? `create project ${draft.values.key}` : 'create the project'))
  }
  const pending = busy ?? writes.busy
  const activeError = error ?? writes.error
  const footer = useRevealFormError(activeError, pending)
  return (
    <form ref={formRef ?? writes.form} className="form gap-[16px] mt-[4px] [&>h2]:m-0 [&_:is(.button,.input,select)]:min-h-(--spacing-target-coarse) [&_:is(.button,.input,select)]:min-w-(--spacing-target-coarse)" onSubmit={submit} onKeyDown={submitKey}>
      {!project && <h2>new project</h2>}
      <DraftReview draft={draft} /><fieldset className="grid gap-[16px] min-w-0 border-0 p-0 m-0" disabled={pending || !!draft.stale}>
      {!project && (
        <div className="grid min-w-0 gap-1.5">
          <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="project-key">key</label>
          <Input id="project-key" name="key" required pattern="[A-Za-z][A-Za-z0-9]{1,9}" maxLength={10} autoFocus autoComplete="off" spellCheck={false}
            value={draft.values.key} autoCapitalize="characters" aria-describedby="project-key-hint" onChange={event => draft.change({ key: event.currentTarget.value.toUpperCase() })} />
          <p id="project-key-hint" className="text-muted m-0 text-2xs/[15px]">2–10 letters or digits, starting with a letter. tickets are named with it (NM-12). it cannot change later.</p>
        </div>
      )}
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="project-name">name</label>
        <NameField id="project-name" name="name" required maxLength={200} value={draft.values.name} onChange={draft.input} autoFocus={!!project} autoComplete="off" />
      </div>
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="project-description">description <span className="text-muted font-normal">markdown</span></label>
        <textarea id="project-description" data-primitive="" className="input box-border min-h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="description" rows={5} maxLength={20_000} value={draft.values.description} onChange={draft.input} />
      </div>
      </fieldset>
      <div ref={footer} className="grid min-w-0 gap-[16px] scroll-mb-4">
        <p className="form-error m-0 min-w-0 wrap-anywhere text-(length:--text-2xs) text-danger empty:hidden" role="alert">{activeError}</p>
        <div className="flex items-center gap-3">
          <Button type="submit" className="primary" busy={pending} disabled={gone || !!draft.stale}>{pending ? 'saving…' : project ? 'save' : 'create project'}</Button>
          {onCancel && !draft.stale && <Button type="button" className="ghost" disabled={pending} onClick={() => { draft.clear(); onCancel() }}>{draft.record && !draft.stale ? 'discard draft' : 'cancel'}</Button>}
        </div>
      </div>
    </form>
  )
}

// ---- tickets

export function useProjectArcs(project: string, initial?: Arc[]) {
  const [loaded, setLoaded] = useState<{ project: string; value: Arc[] | { error: string } }>(() => ({ project, value: initial ?? [] }))
  useEffect(() => {
    if (!project) return
    if (initial !== undefined) { setLoaded({ project, value: initial }); return }
    const controller = new AbortController()
    get<Page<Arc>>(`${projectPath(project)}/arcs?limit=${pageSize}`, isPage(isArc), controller.signal)
      .then((page) => setLoaded({ project, value: page.items })).catch((error) => { if (!controller.signal.aborted) setLoaded({ project, value: { error: failure(error) } }) })
    return () => controller.abort()
  }, [project, initial])
  return loaded.project === project ? loaded.value : []
}

export type TicketFields = { title: string; body: string; status: Status; priority: Priority; arc_id: string | null; labels: string[]; links: { url: string; title: string }[] }

// Create (with a project choice) or edit a ticket.
export function TicketForm({ ticket, projects, project, arcs: initialArcs, arc, arcError, busy, gone, error, formRef, onSubmit, onCancel, onSaved }: {
  ticket?: Ticket; projects?: Project[]; project?: string; arcs?: Arc[]; arc?: string; arcError?: string; busy?: boolean; gone?: boolean; error?: ReactNode; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: TicketFields, clear: () => void) => Promise<void> | void; onCancel?: () => void; onSaved?: (ticket: Ticket) => void
}) {
  const writes = useWrites('ticket', () => {}, project ?? '')
  const firstProject = projects?.some(({ key }) => key === project) ? project! : projects?.[0]?.key
  const initialProject = firstProject ?? ticket?.project.key ?? ''
  const startingArc = arc && arc !== 'none' && initialArcs?.some(({ id }) => id === arc) ? arc : ticket?.arc?.id ?? ''
  const draft = useTaskDraft('ticket', ticket?.key ?? `new:${JSON.stringify([project ?? '', arc ?? ''])}`, ticket?.version ?? 'new', {
    title: ticket?.title ?? '', body: ticket?.body ?? '', status: ticket?.status ?? 'backlog', priority: ticket?.priority ?? 'none',
    labels: ticket?.labels.join(', ') ?? '', links: ticket ? formatLinks(ticket.links) : '', project: initialProject, arc_id: startingArc,
  })
  const { project: chosenProject, arc_id: chosenArc } = draft.values
  const availableArcs = useProjectArcs(chosenProject, chosenProject === initialProject ? initialArcs : undefined)
  const pending = busy ?? writes.busy
  const activeError = error ?? writes.error
  const footer = useRevealFormError(activeError, pending)
  if (projects && !projects.length) {
    return <>
      <h2>new ticket</h2>
      <p className="text-muted">tickets belong to a project.</p>
      <div className="empty-actions flex flex-wrap gap-2 text-muted">
        <span><Link data-primitive="" className={`${buttonStyle} button  h-control`} data-panel-opener="ticket-prerequisite" to={`/tasks?view=projects&id=${NEW}`}>create a project</Link> first.</span>
      </div>
    </>
  }
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    // ⌘/ctrl+enter submits past the disabled button.
    if (gone || pending || draft.stale) return
    const form = new FormData(event.currentTarget)
    const fields: TicketFields = {
      title: form.get('title') as string, body: form.get('body') as string, status: form.get('status') as Status, priority: form.get('priority') as Priority,
      arc_id: chosenArc || null, labels: parseLabels(form.get('labels') as string), links: parseLinks(form.get('links') as string),
    }
    void draft.save((confirmed) => onSubmit ? onSubmit(fields, confirmed) : writes.run(async () => {
      const saved = await request<Ticket>('POST', `${projectPath(chosenProject)}/tickets`, isTicket, fields)
      requireSaved(saved?.project.key === chosenProject && !!saved.id)
      confirmed()
      onSaved?.(saved)
    }, chosenProject ? `create a ticket in ${chosenProject}` : 'create the ticket'))
  }
  const listedArcs = Array.isArray(availableArcs) ? availableArcs : []
  return (
    <form ref={formRef ?? writes.form} className="form gap-[16px] mt-[4px] [&>h2]:m-0 [&_:is(.button,.input,select)]:min-h-(--spacing-target-coarse) [&_:is(.button,.input,select)]:min-w-(--spacing-target-coarse)" onSubmit={submit} onKeyDown={submitKey}>
      {!ticket && <h2>new ticket</h2>}
      <DraftReview draft={draft} /><fieldset className="grid gap-[16px] min-w-0 border-0 p-0 m-0" disabled={pending || !!draft.stale}>
      {projects && (
        <div className="grid min-w-0 gap-1.5">
          <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-project">project</label>
          <select id="ticket-project" className="box-border h-(--spacing-target-coarse) w-full max-w-full min-w-(--spacing-target-coarse) appearance-none rounded-control border border-line-control bg-canvas bg-no-repeat bg-position-[right_8px_center] [background-image:url(data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20width='10'%20height='10'%20viewBox='0%200%2010%2010'%3E%3Cpath%20d='M2%203.5%205%206.5%208%203.5'%20fill='none'%20stroke='%23888'%20stroke-width='1.4'%20stroke-linecap='round'%20stroke-linejoin='round'/%3E%3C/svg%3E)] pl-[8px] pr-[26px] cursor-pointer font-mono text-xs text-fg [&>option]:bg-canvas [&>option]:text-fg focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="project" value={chosenProject} autoComplete="off" onChange={(event) => { draft.change({ project: event.target.value, arc_id: '' }) }}>
            {!projects.some(item => item.key === chosenProject) && <option value={chosenProject} disabled>{chosenProject} (unavailable)</option>}
            {projects.map(({ key, name }) => <option key={key} value={key}>{name} ({key})</option>)}
          </select>
        </div>
      )}
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-arc">arc</label>
        <select id="ticket-arc" className="box-border h-(--spacing-target-coarse) w-full max-w-full min-w-(--spacing-target-coarse) appearance-none rounded-control border border-line-control bg-canvas bg-no-repeat bg-position-[right_8px_center] [background-image:url(data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20width='10'%20height='10'%20viewBox='0%200%2010%2010'%3E%3Cpath%20d='M2%203.5%205%206.5%208%203.5'%20fill='none'%20stroke='%23888'%20stroke-width='1.4'%20stroke-linecap='round'%20stroke-linejoin='round'/%3E%3C/svg%3E)] pl-[8px] pr-[26px] cursor-pointer font-mono text-xs text-fg [&>option]:bg-canvas [&>option]:text-fg focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="arc_id" value={chosenArc} onChange={draft.input} autoComplete="off">
          <option value="">unassigned</option>
          {ticket?.arc && !listedArcs.some(({ id }) => id === ticket.arc?.id) && <option value={ticket.arc.id}>{ticket.arc.title} ({statusName(ticket.arc.status)})</option>}
          {chosenArc && chosenArc !== ticket?.arc?.id && !listedArcs.some(item => item.id === chosenArc) && <option value={chosenArc} onChange={draft.input}>saved arc ({chosenArc})</option>}
          {listedArcs.map((item) => <option key={item.id} value={item.id}>{item.title} ({statusName(item.status)})</option>)}
        </select>
        {(arcError || !Array.isArray(availableArcs)) && <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{arcError || (availableArcs as { error: string }).error}</p>}
      </div>
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-title">title</label>
        <NameField id="ticket-title" name="title" required maxLength={200} value={draft.values.title} onChange={draft.input} autoFocus autoComplete="off" />
      </div>
      <div className="grid grid-cols-3 gap-4 [@media(max-width:700px)]:grid-cols-1 grid-cols-2">
        <div className="grid min-w-0 gap-1.5">
          <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-status">status</label>
          <select id="ticket-status" className="box-border h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) appearance-none rounded-control border border-line-control bg-canvas bg-no-repeat bg-position-[right_8px_center] [background-image:url(data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20width='10'%20height='10'%20viewBox='0%200%2010%2010'%3E%3Cpath%20d='M2%203.5%205%206.5%208%203.5'%20fill='none'%20stroke='%23888'%20stroke-width='1.4'%20stroke-linecap='round'%20stroke-linejoin='round'/%3E%3C/svg%3E)] pl-[8px] pr-[26px] cursor-pointer font-mono text-xs text-fg [&>option]:bg-canvas [&>option]:text-fg focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="status" value={draft.values.status} onChange={draft.input}>
            {statuses.map((status) => <option key={status} value={status}>{statusName(status)}</option>)}
          </select>
        </div>
        <div className="grid min-w-0 gap-1.5">
          <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-priority">priority</label>
          <select id="ticket-priority" className="box-border h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) appearance-none rounded-control border border-line-control bg-canvas bg-no-repeat bg-position-[right_8px_center] [background-image:url(data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20width='10'%20height='10'%20viewBox='0%200%2010%2010'%3E%3Cpath%20d='M2%203.5%205%206.5%208%203.5'%20fill='none'%20stroke='%23888'%20stroke-width='1.4'%20stroke-linecap='round'%20stroke-linejoin='round'/%3E%3C/svg%3E)] pl-[8px] pr-[26px] cursor-pointer font-mono text-xs text-fg [&>option]:bg-canvas [&>option]:text-fg focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="priority" value={draft.values.priority} onChange={draft.input}>
            {priorities.map((priority) => <option key={priority} value={priority}>{priority}</option>)}
          </select>
        </div>
      </div>
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-body">description <span className="text-muted font-normal">markdown</span></label>
        <textarea id="ticket-body" data-primitive="" className="input box-border min-h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="body" rows={8} value={draft.values.body} onChange={draft.input} />
      </div>
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-labels">labels</label>
        <Input id="ticket-labels" name="labels" value={draft.values.labels} onChange={draft.input} autoComplete="off" spellCheck={false} aria-describedby="ticket-labels-hint" />
        <p id="ticket-labels-hint" className="text-muted m-0 text-2xs/[15px]">comma separated. lowercase letters, digits, - and _. at most 20.</p>
      </div>
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="ticket-links">links</label>
        <textarea id="ticket-links" data-primitive="" className="input box-border min-h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="links" rows={2} value={draft.values.links} onChange={draft.input} spellCheck={false} aria-describedby="ticket-links-hint" />
        <p id="ticket-links-hint" className="text-muted m-0 text-2xs/[15px]">one per line: an https:// URL or a /path, then an optional title.</p>
      </div>
      </fieldset>
      <div ref={footer} className="grid min-w-0 gap-[16px] scroll-mb-4">
        <p className="form-error m-0 min-w-0 wrap-anywhere text-(length:--text-2xs) text-danger empty:hidden" role="alert">{activeError}</p>
        <div className="flex items-center gap-3">
          <Button type="submit" className="primary" busy={pending} disabled={gone || !!draft.stale || !chosenProject || !!projects && !projects.some(item => item.key === chosenProject)}>{pending ? 'saving…' : ticket ? 'save' : 'create ticket'}</Button>
          {onCancel && !draft.stale && <Button type="button" className="ghost" disabled={pending} onClick={() => { draft.clear(); onCancel() }}>{draft.record && !draft.stale ? 'discard draft' : 'cancel'}</Button>}
        </div>
      </div>
    </form>
  )
}

// ---- docs

// Create (in `project`) or edit a doc: a title and a markdown body with a preview.
export function DocForm({ doc, project, busy, gone, error, formRef, onSubmit, onCancel, onSaved }: {
  doc?: Doc; project?: string; busy?: boolean; gone?: boolean; error?: ReactNode; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: { title: string; body: string }, clear: () => void) => Promise<void> | void; onCancel?: () => void; onSaved?: (doc: Doc) => void
}) {
  const writes = useWrites('doc', () => {}, project ?? '')
  const draft = useTaskDraft('doc', doc?.id ?? `new:${project}`, doc?.updated_at ?? 'new', { title: doc?.title ?? '', body: doc?.body ?? '' })
  const { body } = draft.values
  const [preview, setPreview] = useState(false)
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const fields = { title: new FormData(event.currentTarget).get('title') as string, body }
    if (gone || pending || draft.stale) return
    void draft.save((confirmed) => onSubmit ? onSubmit(fields, confirmed) : writes.run(async () => {
      const saved = await request<Doc>('POST', `${projectPath(project!)}/docs`, isDoc, fields)
      requireSaved(saved?.project.key === project && !!saved.id)
      confirmed()
      onSaved?.(saved)
    }, fields.title.trim() ? `create doc “${fields.title.trim()}” in ${project}` : `create a doc in ${project}`))
  }
  const pending = busy ?? writes.busy
  const activeError = error ?? writes.error
  const footer = useRevealFormError(activeError, pending)
  return (
    <form ref={formRef ?? writes.form} className="form gap-[16px] mt-[4px] [&>h2]:m-0 [&_:is(.button,.input,select)]:min-h-(--spacing-target-coarse) [&_:is(.button,.input,select)]:min-w-(--spacing-target-coarse)" onSubmit={submit} onKeyDown={submitKey}>
      {!doc && <h2>new doc in {project}</h2>}
      <DraftReview draft={draft} /><fieldset className="grid gap-[16px] min-w-0 border-0 p-0 m-0" disabled={pending || !!draft.stale}>
      <div className="grid min-w-0 gap-1.5">
        <label className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted" htmlFor="doc-title">title</label>
        <NameField id="doc-title" name="title" required maxLength={200} value={draft.values.title} onChange={draft.input} autoFocus autoComplete="off" />
      </div>
      <div className="grid min-w-0 gap-1.5">
        <div className="flex justify-between gap-4 font-mono text-2xs font-medium text-muted">
          <label htmlFor="doc-body">body <span className="text-muted font-normal">markdown</span></label>
          <span className="flex gap-[2px] [&_.button]:h-(--spacing-target-coarse) [&_.button]:px-[6px] [&_.button]:text-2xs/[15px] pointer-coarse:[&_.button]:px-[12px] pointer-coarse:[&_.button]:text-(length:--text-base)">
            <Button type="button" className="ghost" aria-pressed={!preview} onClick={() => setPreview(false)}>write</Button>
            <Button type="button" className="ghost" aria-pressed={preview} onClick={() => setPreview(true)}>preview</Button>
          </span>
        </div>
        {/* Hidden, not removed, so the draft and its undo history stay. */}
        <textarea id="doc-body" data-primitive="" className="input box-border min-h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" name="body" rows={14} value={body} onChange={draft.input} hidden={preview} />
        {preview && (body ? <div className="min-h-[8rem] px-[12px] border border-line-control rounded-control"><Markdown text={body} /></div> : <p className="text-muted mt-[1.25rem] mb-0 mx-0">nothing to preview.</p>)}
      </div>
      </fieldset>
      <div ref={footer} className="grid min-w-0 gap-[16px] scroll-mb-4">
        <p className="form-error m-0 min-w-0 wrap-anywhere text-(length:--text-2xs) text-danger empty:hidden" role="alert">{activeError}</p>
        <div className="flex items-center gap-3">
          <Button type="submit" className="primary" busy={pending} disabled={gone || !!draft.stale}>{pending ? 'saving…' : doc ? 'save' : 'create doc'}</Button>
          {onCancel && !draft.stale && <Button type="button" className="ghost" disabled={pending} onClick={() => { draft.clear(); onCancel() }}>{draft.record && !draft.stale ? 'discard draft' : 'cancel'}</Button>}
        </div>
      </div>
    </form>
  )
}

type DraftGuard = ReturnType<typeof useTaskDraftScope>
type DraftSlot = { dirty: () => boolean }

export type TaskDraftGuardAttempt<S extends DraftSlot = DraftSlot> =
  | { kind: 'idle' }
  | { kind: 'held'; owners: readonly S[] }
  | { kind: 'dialog' }
  | { kind: 'closing' }
  | { kind: 'settle'; action: 'proceed' | 'cancel' }

export function nextTaskDraftGuardAttempt<S extends DraftSlot>(
  previous: TaskDraftGuardAttempt<S>,
  blocked: boolean,
  slots: ReadonlySet<S>,
  saving: (dirty: () => boolean) => boolean,
): TaskDraftGuardAttempt<S> {
  if (!blocked) return { kind: 'idle' }
  if (previous.kind === 'closing' || previous.kind === 'settle') return previous

  const dirty = [...slots].filter((slot) => slot.dirty())
  if (previous.kind === 'idle') {
    if (!dirty.length) return { kind: 'settle', action: 'proceed' }
    const savingDirty = dirty.filter((slot) => saving(slot.dirty))
    return savingDirty.length === dirty.length ? { kind: 'held', owners: savingDirty } : { kind: 'dialog' }
  }
  if (previous.kind === 'held') {
    if (previous.owners.some((owner) => slots.has(owner) && saving(owner.dirty))) return previous
    if (!dirty.length) return { kind: 'settle', action: 'proceed' }
    return previous.owners.some((owner) => slots.has(owner) && owner.dirty())
      ? { kind: 'settle', action: 'cancel' }
      : { kind: 'dialog' }
  }
  return dirty.length ? previous : { kind: 'settle', action: 'proceed' }
}

export type TaskDraftGuardMode = 'draft' | 'sending' | 'mixed'

export function taskDraftGuardMode<S extends DraftSlot>(
  slots: ReadonlySet<S>,
  outboxes: ReadonlyMap<() => boolean, Pick<CommentOutboxRegistration, 'hasPendingSends' | 'hasEditableDraft'>>,
): TaskDraftGuardMode {
  let hasPendingSends = false
  let hasEditableDraft = false
  for (const slot of slots) {
    if (!slot.dirty()) continue
    const outbox = outboxes.get(slot.dirty)
    if (outbox) {
      if (outbox.hasPendingSends()) hasPendingSends = true
      if (outbox.hasEditableDraft()) hasEditableDraft = true
    } else {
      hasEditableDraft = true
    }
  }
  if (hasPendingSends && hasEditableDraft) return 'mixed'
  if (hasPendingSends) return 'sending'
  return 'draft'
}

export function TaskDraftGuard({ slots, saves, navigation, clear, flush }: DraftGuard) {
  type Slot = DraftGuard['slots'] extends Set<infer Entry> ? Entry : never
  const attempt = useRef<TaskDraftGuardAttempt<Slot>>({ kind: 'idle' })
  const state = nextTaskDraftGuardAttempt(attempt.current, navigation.state === 'blocked', slots, saves.saving)
  attempt.current = state
  const action = state.kind === 'settle' ? state.action : null

  useLayoutEffect(() => {
    if (action === 'proceed') navigation.proceed(() => {})?.()
    else if (action === 'cancel') navigation.cancel()
  }, [action, navigation])

  if (state.kind !== 'dialog' && state.kind !== 'closing') return null
  const mode = taskDraftGuardMode(slots, saves.outboxes)
  const discardEditable = () => {
    for (const slot of slots) {
      const outbox = saves.outboxes.get(slot.dirty)
      if (outbox) outbox.discardEditable()
      else slot.clear()
    }
  }
  const title = mode === 'sending' ? 'leave while sending?' : 'leave this draft?'
  const description = mode === 'sending'
    ? 'a comment is still sending and will not be canceled if you leave. stay here to wait for it, or leave and let it finish in this tab.'
    : mode === 'mixed'
      ? 'keep editing here, discard unsaved draft text, or keep it in this tab for later. comments already sending will keep finishing and cannot be discarded.'
      : 'keep editing here, discard unsaved changes, or keep them in this tab for later.'
  const closeLabel = mode === 'sending' ? 'stay here' : 'keep editing'
  return <Dialog open title={title} className="[&_:is(.button,.input,select)]:min-h-(--spacing-target-coarse) [&_:is(.button,.input,select)]:min-w-(--spacing-target-coarse)" description={description} closeLabel={closeLabel}
    initialFocus="cancel" onOpenChange={navigation.cancel} finalFocus={navigation.finalFocus}>
    {(cancel, complete) => <div className="actions flex flex-wrap items-center gap-1.5 gap-[6px] mt-[16px] mb-0 mx-0"
      onClickCapture={(event) => { if ((event.target as Element).closest('button')) attempt.current = { kind: 'closing' } }}>
      {cancel}
      {mode === 'draft' && <Button type="button" className="ghost" onClick={() => complete(navigation.proceed(clear))}>discard</Button>}
      {mode === 'mixed' && <Button type="button" className="ghost" onClick={() => complete(navigation.proceed(discardEditable))}>discard unsaved draft</Button>}
      <Button type="button" className="primary" onClick={() => complete(navigation.proceed(flush))}>{mode === 'sending' ? 'leave anyway' : 'leave and keep draft'}</Button>
    </div>}
  </Dialog>
}
