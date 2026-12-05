import { useTaskWrite } from './tasksQuery'
import { Dialog } from '../Dialog'
import { type FormEvent, type KeyboardEvent as KeyEvent, type RefObject, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router'
import { Markdown } from '../Markdown'
import { ApiError, type Arc, arcStatuses, type ArcStatus, type Doc, failure, formatLinks, get, invalidField, isArc, isPage, isProject, type Page, parseLabels, parseLinks, priorities, type Priority, type Project, projectPath, request, type Status, statuses, type Ticket } from './tasksApi'
import { pageSize, NEW, statusName, plural } from './tasksFilters'

// The state of a panel's writes: one pending request at a time, its error, and a stale-version conflict.
export function useWrites(what: string, onGone: () => void) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState<'changed' | 'reloaded' | null>(null)
  const form = useRef<HTMLFormElement>(null)
  async function run(action: () => Promise<void>) {
    setBusy(true)
    setError('')
    try {
      await action()
      setConflict(null)
    } catch (error) {
      if (error instanceof ApiError && error.code === 'stale_update') setConflict('changed')
      else if (error instanceof ApiError && error.status === 404 && error.code.endsWith('_not_found') && !form.current) onGone()
      else {
        setError(error instanceof ApiError && error.status === 404 ? `this ${what} was deleted. copy your draft if you need it.` : failure(error))
        focusInvalid(form.current, error)
      }
    }
    setBusy(false)
  }
  return { busy, error, setError, conflict, setConflict, form, run, reset: () => { setError(''); setConflict(null) } }
}

function focusInvalid(form: HTMLFormElement | null, error: unknown) {
  const field = invalidField(error)
  const element = field && form?.elements.namedItem(field)
  if (element instanceof HTMLElement) element.focus()
}

// ⌘/ctrl+enter saves a form from any field.
export const submitKey = (event: KeyEvent<HTMLFormElement>) => {
  if (event.key !== 'Enter' || !(event.metaKey || event.ctrlKey)) return
  event.preventDefault()
  event.currentTarget.requestSubmit()
}

const formDrafts = new Map<string, Record<string, string>>()
export const hasTaskFormDraft = (key: string) => formDrafts.has(key)
const formBases = new Map<string, number | string>()
export function clearTaskFormDraft(key: string) { formDrafts.delete(key); formBases.delete(key) }
export function editBase<T extends Project | Arc | Doc>(key: string, entity: T, rebase = false): T {
  const version = 'version' in entity ? entity.version : entity.updated_at
  if (rebase || !formBases.has(key)) formBases.set(key, version)
  const base = formBases.get(key)!
  return { ...entity, ...(typeof base === 'number' ? { version: base } : { updated_at: base }) }
}

function useFormDraft(key: string) {
  const mounted = useRef(false)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  const save = (form: FormData) => {
    const values = Object.fromEntries(form) as Record<string, string>
    formDrafts.set(key, values)
    return values
  }
  return {
    values: formDrafts.get(key), save,
    change: (event: FormEvent<HTMLFormElement>) => save(new FormData(event.currentTarget)),
    accept: <T,>(snapshot: Record<string, string>, value: T, onSaved?: (value: T) => void) => {
      if (formDrafts.get(key) !== snapshot) return
      clearTaskFormDraft(key)
      if (mounted.current) onSaved?.(value)
    },
    cancel: (onCancel?: () => void) => { clearTaskFormDraft(key); onCancel?.() },
  }
}

type ArcFields = { title: string; description: string; status: ArcStatus }
export function ArcForm({ arc, project, busy, error, formRef, onSubmit, onCancel, onSaved }: {
  arc?: Arc; project: Project; busy?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: ArcFields) => void; onCancel?: () => void; onSaved?: (arc: Arc) => void
}) {
  const writes = useWrites('arc', () => {})
  const create = useTaskWrite('arc')
  const draft = useFormDraft(arc ? `arc:${arc.id}` : `new-arc:${project.key}`)
  const [description, setDescription] = useState(draft.values?.description ?? arc?.description ?? '')
  const [preview, setPreview] = useState(false)
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (busy || writes.busy || create.isPending) return
    const form = new FormData(event.currentTarget)
    const fields = { title: form.get('title') as string, description, status: form.get('status') as ArcStatus }
    if (onSubmit) return onSubmit(fields)
    const snapshot = draft.save(form)
    void writes.run(async () => draft.accept(snapshot, await create.mutateAsync({ kind: 'arc', project: project.key, fields }), onSaved))
  }
  const pending = busy ?? writes.busy
  return <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey} onChange={draft.change}>
    {!arc && <h2>new arc in {project.key}</h2>}
    {create.isPending && <p className="muted" role="status">creating {create.variables?.fields.title}…</p>}
    <div className="field"><label className="field-label" htmlFor="arc-title">title</label>
      <input id="arc-title" className="input" name="title" required maxLength={200} defaultValue={draft.values?.title ?? arc?.title} autoFocus autoComplete="off" /></div>
    <div className="field"><label className="field-label" htmlFor="arc-status">status</label>
      <select id="arc-status" className="select" name="status" defaultValue={draft.values?.status ?? arc?.status ?? 'planned'} autoComplete="off">
        {arcStatuses.map((status) => <option key={status} value={status}>{statusName(status)}</option>)}
      </select></div>
    <div className="field"><div className="field-label"><label htmlFor="arc-description">description <span className="count">markdown</span></label>
      <span className="tasks-toggle"><button type="button" className="button ghost toggle" aria-pressed={!preview} onClick={() => setPreview(false)}>write</button>
        <button type="button" className="button ghost toggle" aria-pressed={preview} onClick={() => setPreview(true)}>preview</button></span></div>
      <textarea id="arc-description" className="input" name="description" rows={10} maxLength={20_000} value={description} hidden={preview} onChange={(event) => setDescription(event.target.value)} />
      {preview && (description ? <div className="tasks-preview"><Markdown text={description} /></div> : <p className="muted tasks-empty">nothing to preview.</p>)}</div>
    <p className="form-error" role="alert">{error ?? writes.error}</p>
    <div className="form-actions"><button type="submit" className="button primary" aria-disabled={pending}>{pending ? 'saving…' : arc ? 'save' : 'create arc'}</button>
      {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={() => draft.cancel(onCancel)}>cancel</button>}</div>
  </form>
}

// The permanent delete: a modal that names what goes with the project, from the loaded counts, and sends the
// loaded version. When the project changed meanwhile, the API refuses; the dialog shows the new counts to confirm again.
export function DeleteProject({ project, onClose, onDeleted, onChanged }: { project: Project; onClose: () => void; onDeleted: () => void; onChanged: (project: Project) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [changed, setChanged] = useState(false)
  async function remove(deleted: () => void) {
    setBusy(true)
    setError('')
    try {
      await request('DELETE', `${projectPath(project.key)}?version=${project.version}`, null)
      deleted()
      return
    } catch (error) {
      if (error instanceof ApiError && error.code === 'stale_update' && isProject(error.current)) {
        onChanged(error.current as Project)
        setChanged(true)
      } else if (error instanceof ApiError && error.code === 'project_not_found') return deleted()
      else setError(failure(error))
    }
    setBusy(false)
  }
  return <Dialog open title={`delete project ${project.key}?`} intent="danger" onOpenChange={onClose} busy={busy}
    description={<>
      <p><strong>{plural(project.ticket_count, 'ticket')}, {plural(project.arc_count, 'arc')}, and {plural(project.doc_count, 'doc')}</strong> will be permanently deleted, with their comments.</p>
      <p className="muted">this cannot be undone. the key {project.key} cannot be used again. to hide the project but keep its content, archive it.</p>
    </>}>
    {(cancel, complete) => <>
      {changed && <p className="tasks-conflict" role="alert">this project changed since you opened it. check the counts again.</p>}
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="tasks-actions">
        {cancel}
        <button type="button" className="button danger" disabled={busy} onClick={() => void remove(() => complete(onDeleted))}>{busy ? 'deleting…' : `delete ${project.key}`}</button>
      </div>
    </>}
  </Dialog>
}

// Create (no `project`) or edit a project. The key is fixed once created.
export function ProjectForm({ project, busy, error, formRef, onSubmit, onCancel, onSaved }: {
  project?: Project; busy?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: { name: string; description: string }) => void; onCancel?: () => void; onSaved?: (project: Project) => void
}) {
  // The panel holds the edit base until the user reloads it.
  const writes = useWrites('project', () => {})
  const create = useTaskWrite('project')
  const draft = useFormDraft(project ? `project:${project.key}` : 'new-project')
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (busy || writes.busy || create.isPending) return
    const form = new FormData(event.currentTarget)
    const fields = { name: form.get('name') as string, description: form.get('description') as string }
    if (onSubmit) return onSubmit(fields)
    const snapshot = draft.save(form)
    void writes.run(async () => draft.accept(snapshot, await create.mutateAsync({ kind: 'project', project: '', fields: { key: String(form.get('key')).trim().toUpperCase(), ...fields } }), onSaved))
  }
  const pending = busy ?? writes.busy
  return (
    <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey} onChange={draft.change}>
      {!project && <h2>new project</h2>}
      {!project && (
        <div className="field">
          <label className="field-label" htmlFor="project-key">key</label>
          <input id="project-key" className="input" name="key" required pattern="[A-Za-z][A-Za-z0-9]{1,9}" maxLength={10} autoFocus autoComplete="off" spellCheck={false}
            defaultValue={draft.values?.key} autoCapitalize="characters" aria-describedby="project-key-hint" onInput={(event) => { event.currentTarget.value = event.currentTarget.value.toUpperCase() }} />
          <p id="project-key-hint" className="muted tasks-hint">2–10 letters or digits, starting with a letter. tickets are named with it (NM-12). it cannot change later.</p>
        </div>
      )}
      <div className="field">
        <label className="field-label" htmlFor="project-name">name</label>
        <input id="project-name" className="input" name="name" required maxLength={200} defaultValue={draft.values?.name ?? project?.name} autoFocus={!!project} autoComplete="off" />
      </div>
      <div className="field">
        <label className="field-label" htmlFor="project-description">description <span className="count">markdown</span></label>
        <textarea id="project-description" className="input" name="description" rows={5} maxLength={20_000} defaultValue={draft.values?.description ?? project?.description} />
      </div>
      <p className="form-error" role="alert">{error ?? writes.error}</p>
      <div className="form-actions">
        <button type="submit" className="button primary" aria-disabled={pending}>{pending ? 'saving…' : project ? 'save' : 'create project'}</button>
        {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={() => draft.cancel(onCancel)}>cancel</button>}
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

// Local form data outlives the route while the ticket is being edited; it is never a query field.
export const ticketDrafts = new Map<string, { values: Record<string, string>; version: number }>()
export function useTicketDraft(key: string, version: number | undefined) {
  return {
    values: ticketDrafts.get(key)?.values,
    version: () => ticketDrafts.get(key)?.version,
    save: (form: HTMLFormElement) => {
      if (version !== undefined) ticketDrafts.set(key, { version: ticketDrafts.get(key)?.version ?? version,
        values: Object.fromEntries(new FormData(form)) as Record<string, string> })
    },
    rebase: (version: number) => { const draft = ticketDrafts.get(key); if (draft) draft.version = version },
    clear: () => ticketDrafts.delete(key),
  }
}

export type TicketFields = { title: string; body: string; status: Status; priority: Priority; arc_id: string | null; labels: string[]; links: { url: string; title: string }[] }

// Create (with a project choice) or edit a ticket. Fields are uncontrolled, so a refused save keeps every value.
export function TicketForm({ ticket, projects, project, arcs: initialArcs, arc, arcError, busy, gone, error, formRef, draft, onSubmit, onCancel, onSaved }: {
  ticket?: Ticket; projects?: Project[]; project?: string; arcs?: Arc[]; arc?: string; arcError?: string; busy?: boolean; gone?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  draft?: ReturnType<typeof useTicketDraft>; onSubmit?: (fields: TicketFields) => void; onCancel?: () => void; onSaved?: (ticket: Ticket) => void
}) {
  const writes = useWrites('ticket', () => {})
  const create = useTaskWrite('ticket')
  const newDraft = useFormDraft('new-ticket')
  const values = ticket ? draft?.values : newDraft.values
  const firstProject = projects?.some(({ key }) => key === project) ? project! : projects?.[0]?.key
  const [chosenProject, setChosenProject] = useState(projects?.some(({ key }) => key === values?.project) ? values!.project : firstProject ?? ticket?.project.key ?? '')
  const initialProject = firstProject ?? ticket?.project.key
  const availableArcs = useProjectArcs(chosenProject, chosenProject === initialProject ? initialArcs : undefined)
  const startingArc = arc && arc !== 'none' && initialArcs?.some(({ id }) => id === arc) ? arc : ticket?.arc?.id ?? ''
  const [chosenArc, setChosenArc] = useState(values?.arc_id ?? startingArc)
  if (projects && !projects.length) {
    return <>
      <h2>new ticket</h2>
      <p className="muted">tickets belong to a project.</p>
      <div className="empty-actions muted">
        <span><Link className="button" data-panel-opener="ticket-prerequisite" to={`/tasks?view=projects&id=${NEW}`}>create a project</Link> first.</span>
      </div>
    </>
  }
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    // ⌘/ctrl+enter submits past the disabled button.
    if (gone || busy || writes.busy || create.isPending) return
    const form = new FormData(event.currentTarget)
    const fields: TicketFields = {
      title: form.get('title') as string, body: form.get('body') as string, status: form.get('status') as Status, priority: form.get('priority') as Priority,
      arc_id: (form.get('arc_id') as string) || null, labels: parseLabels(form.get('labels') as string), links: parseLinks(form.get('links') as string),
    }
    if (onSubmit) { draft?.save(event.currentTarget); return onSubmit(fields) }
    const snapshot = newDraft.save(form)
    void writes.run(async () => newDraft.accept(snapshot, await create.mutateAsync({ kind: 'ticket', project: String(form.get('project')), fields }), onSaved))
  }
  const pending = busy ?? writes.busy
  const listedArcs = Array.isArray(availableArcs) ? availableArcs : []
  return (
    <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey} onChange={(event) => { if (ticket) draft?.save(event.currentTarget); else newDraft.change(event) }}>
      {!ticket && <h2>new ticket</h2>}
      {projects && (
        <div className="field">
          <label className="field-label" htmlFor="ticket-project">project</label>
          <select id="ticket-project" className="select" name="project" value={chosenProject} autoComplete="off" onChange={(event) => { setChosenProject(event.target.value); setChosenArc('') }}>
            {projects.map(({ key, name }) => <option key={key} value={key}>{name} ({key})</option>)}
          </select>
        </div>
      )}
      <div className="field">
        <label className="field-label" htmlFor="ticket-arc">arc</label>
        <select id="ticket-arc" className="select" name="arc_id" value={chosenArc} autoComplete="off" onChange={(event) => setChosenArc(event.target.value)}>
          <option value="">unassigned</option>
          {ticket?.arc && !listedArcs.some(({ id }) => id === ticket.arc?.id) && <option value={ticket.arc.id}>{ticket.arc.title} ({statusName(ticket.arc.status)})</option>}
          {listedArcs.map((item) => <option key={item.id} value={item.id}>{item.title} ({statusName(item.status)})</option>)}
        </select>
        {(arcError || !Array.isArray(availableArcs)) && <p className="form-error" role="alert">{arcError || (availableArcs as { error: string }).error}</p>}
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-title">title</label>
        <input id="ticket-title" className="input" name="title" required maxLength={200} defaultValue={values?.title ?? (ticket?.title)} autoFocus autoComplete="off" />
      </div>
      <div className="field-row tasks-row">
        <div className="field">
          <label className="field-label" htmlFor="ticket-status">status</label>
          <select id="ticket-status" className="select" name="status" defaultValue={values?.status ?? ticket?.status ?? 'backlog'}>
            {statuses.map((status) => <option key={status} value={status}>{statusName(status)}</option>)}
          </select>
        </div>
        <div className="field">
          <label className="field-label" htmlFor="ticket-priority">priority</label>
          <select id="ticket-priority" className="select" name="priority" defaultValue={values?.priority ?? (ticket?.priority ?? 'none')}>
            {priorities.map((priority) => <option key={priority} value={priority}>{priority}</option>)}
          </select>
        </div>
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-body">description <span className="count">markdown</span></label>
        <textarea id="ticket-body" className="input" name="body" rows={8} defaultValue={values?.body ?? (ticket?.body)} />
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-labels">labels</label>
        <input id="ticket-labels" className="input" name="labels" defaultValue={values?.labels ?? (ticket?.labels.join(', '))} autoComplete="off" spellCheck={false} aria-describedby="ticket-labels-hint" />
        <p id="ticket-labels-hint" className="muted tasks-hint">comma separated. lowercase letters, digits, - and _. at most 20.</p>
      </div>
      <div className="field">
        <label className="field-label" htmlFor="ticket-links">links</label>
        <textarea id="ticket-links" className="input" name="links" rows={2} defaultValue={values?.links ?? (ticket && formatLinks(ticket.links))} spellCheck={false} aria-describedby="ticket-links-hint" />
        <p id="ticket-links-hint" className="muted tasks-hint">one per line: an https:// URL or a /path, then an optional title.</p>
      </div>
      <p className="form-error" role="alert">{error ?? writes.error}</p>
      <div className="form-actions">
        <button type="submit" className="button primary" aria-disabled={pending || gone}>{pending ? 'saving…' : ticket ? 'save' : 'create ticket'}</button>
        {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={onCancel}>cancel</button>}
      </div>
    </form>
  )
}

// ---- docs

// Create (in `project`) or edit a doc: a title and a markdown body with a preview.
export function DocForm({ doc, project, busy, error, formRef, onSubmit, onCancel, onSaved }: {
  doc?: Doc; project?: string; busy?: boolean; error?: string; formRef?: RefObject<HTMLFormElement | null>
  onSubmit?: (fields: { title: string; body: string }) => void; onCancel?: () => void; onSaved?: (doc: Doc) => void
}) {
  const writes = useWrites('doc', () => {})
  const create = useTaskWrite('doc')
  const draft = useFormDraft(doc ? `doc:${doc.id}` : `new-doc:${project}`)
  const [body, setBody] = useState(draft.values?.body ?? doc?.body ?? '')
  const [preview, setPreview] = useState(false)
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (busy || writes.busy || create.isPending) return
    const form = new FormData(event.currentTarget)
    const fields = { title: form.get('title') as string, body }
    if (onSubmit) return onSubmit(fields)
    const snapshot = draft.save(form)
    void writes.run(async () => draft.accept(snapshot, await create.mutateAsync({ kind: 'doc', project: project!, fields }), onSaved))
  }
  const pending = busy ?? writes.busy
  return (
    <form ref={formRef ?? writes.form} className="form tasks-form" onSubmit={submit} onKeyDown={submitKey} onChange={draft.change}>
      {!doc && <h2>new doc in {project}</h2>}
      <div className="field">
        <label className="field-label" htmlFor="doc-title">title</label>
        <input id="doc-title" className="input" name="title" required maxLength={200} defaultValue={draft.values?.title ?? doc?.title} autoFocus autoComplete="off" />
      </div>
      <div className="field">
        <div className="field-label">
          <label htmlFor="doc-body">body <span className="count">markdown</span></label>
          <span className="tasks-toggle">
            <button type="button" className="button ghost toggle" aria-pressed={!preview} onClick={() => setPreview(false)}>write</button>
            <button type="button" className="button ghost toggle" aria-pressed={preview} onClick={() => setPreview(true)}>preview</button>
          </span>
        </div>
        {/* Hidden, not removed, so the draft and its undo history stay. */}
        <textarea id="doc-body" className="input" name="body" rows={14} value={body} hidden={preview} onChange={(event) => setBody(event.target.value)} />
        {preview && (body ? <div className="tasks-preview"><Markdown text={body} /></div> : <p className="muted tasks-empty">nothing to preview.</p>)}
      </div>
      <p className="form-error" role="alert">{error ?? writes.error}</p>
      <div className="form-actions">
        <button type="submit" className="button primary" aria-disabled={pending}>{pending ? 'saving…' : doc ? 'save' : 'create doc'}</button>
        {onCancel && <button type="button" className="button ghost" disabled={pending} onClick={() => draft.cancel(onCancel)}>cancel</button>}
      </div>
    </form>
  )
}
