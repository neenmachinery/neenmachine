import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { ticketListQuery, ticketQuery, useServerVersion, useTicketChange } from './tasksQuery'
import { openDialog } from '../Dialog'
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { Markdown } from '../Markdown'
import { Ago, Time } from '../Time'
import { notice } from '../notice'
import { FilterMenu, Glyph } from '../ui'
import { ApiError, type Arc, arcPath, type Author, type Comment, type Doc, docPath, failure, get, isArc, isComment, isCommentAdded, isDoc, isPage, isProject, isTicket, type Page, type Priority, type Project, projectPath, query, request, type Status, statuses, type Ticket, ticketPath } from './tasksApi'
import { pageSize, NEW, statusName, arcValue, StatusGlyph, ArcStatusGlyph, statusOptions, priorityOptions, plural } from './tasksFilters'
import { useWrites, submitKey, ArcForm, DeleteProject, ProjectForm, useProjectArcs, hasTaskDraft, requireSaved, useTaskDraft, DraftReview, type TicketFields, TicketForm, DocForm } from './tasksForms'

const by = ({ name, login }: Author) => (login && login !== name ? `${name} (${login})` : name)
// A resource the panel shows: the loaded row, else fetched (a direct link, or after a save); 'gone' when it was deleted.
type Loaded<T> = T | 'gone' | { error: string } | undefined

function useResource<T>(path: string, valid: (body: any) => boolean, item?: T) {
  const [value, setValue] = useState<Loaded<T>>(item)
  const reload = async (signal?: AbortSignal) => {
    try {
      const fresh = await get<T>(path, valid, signal)
      setValue(fresh)
      return fresh
    } catch (error) {
      if (signal?.aborted) return
      setValue(error instanceof ApiError && error.status === 404 ? 'gone' : { error: failure(error) })
    }
  }
  useEffect(() => {
    if (item || !path) return
    const controller = new AbortController()
    void reload(controller.signal)
    return () => controller.abort()
  }, [path])
  return [value, setValue, reload] as const
}

function Loading<T>({ value, gone }: { value: Loaded<T>; gone: string }) {
  if (value === undefined) return <p className="muted" role="status">loading…</p>
  if (value === 'gone') return <><p className="event-kind">deleted</p><p className="muted">{gone}</p></>
  return <p className="alert" role="alert">{(value as { error: string }).error}</p>
}
const ready = <T,>(value: Loaded<T>): value is T => value !== undefined && value !== 'gone' && !(typeof value === 'object' && value && 'error' in value)

// A save or delete the API refused because the resource changed after it was read (409 stale_update).
// The draft stays in its form; "reload current" takes the current version as the new base.
function Conflict({ what, editing, reloaded = false, onReload, children }: { what: string; editing: boolean; reloaded?: boolean; onReload: () => void; children?: ReactNode }) {
  return (
    <div className="tasks-conflict" role="alert">
      {reloaded ? <p>loaded the current {what}. review it before saving your draft.</p>
        : <p>this {what} changed since you opened it. {editing ? 'your draft is kept.' : 'reload it, then try again.'}</p>}
      {!reloaded && <button type="button" className="button" onClick={onReload}>reload current</button>}
      {reloaded && children}
    </div>
  )
}

function Actions({ children }: { children: ReactNode }) {
  return <p className="tasks-actions">{children}</p>
}

function Confirm({ text, busy, label, onConfirm, onCancel }: { text: string; busy: boolean; label: string; onConfirm: () => void; onCancel: () => void }) {
  return (
    <div className="confirm tasks-confirm">
      <span>{text}</span>
      <button type="button" className="button danger" disabled={busy} onClick={onConfirm}>{busy ? 'deleting…' : label}</button>
      {/* Focus on cancel, so enter does not delete. */}
      <button type="button" className="button ghost" autoFocus disabled={busy} onClick={onCancel}>cancel</button>
    </div>
  )
}

function Audit({ value }: { value: { created_at: string; updated_at: string; created_by: Author; updated_by: Author } }) {
  return (
    <p className="meta tasks-audit">
      <span>created by {by(value.created_by)} <Time iso={value.created_at} /></span>
      {value.updated_at !== value.created_at && <span>updated by {by(value.updated_by)} <Ago iso={value.updated_at} /></span>}
    </p>
  )
}

// ---- projects

export function ProjectPanel({ projectKey, item, onChanged, onDeleted }: { projectKey: string; item?: Project; onChanged: () => void; onDeleted: () => void }) {
  const [params, setParams] = useSearchParams()
  const nested = arcValue(params.get('arc'), 'projects')
  const [project, setProject, reload] = useResource<Project>(projectPath(projectKey), isProject, item)
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => hasTaskDraft('project', projectKey) ? 'edit' : 'view')
  const writes = useWrites('project', () => setProject('gone'))
  if (!ready(project)) return <Loading value={project} gone={`project ${projectKey} was deleted. its key cannot be used again.`} />
  const showProject = (replace = false) => setParams((current) => { const next = new URLSearchParams(current); next.delete('arc'); return next }, { replace, preventScrollReset: true })
  if (nested) return <ArcPanel key={nested} project={project} arcId={nested} onBack={() => showProject()} onMismatch={() => showProject(true)} onChanged={onChanged} />

  const patch = (fields: object, clear?: () => void) => writes.run(async () => {
    const saved = await request<Project>('PATCH', projectPath(project.key), isProject, { version: project.version, ...fields })
    requireSaved(saved?.id === project.id && saved.key === project.key)
    clear?.()
    setProject(saved)
    setMode('view')
    onChanged()
  })
  const tickets = `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`

  return (
    <div className="tasks-panel">
      <p className="event-kind">project <span className="tasks-key">{project.key}</span>{project.archived && <span className="tasks-tag">archived</span>}</p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="project" editing reloaded={writes.conflict === 'reloaded'} onReload={() => void reload().then((fresh) => fresh && writes.setConflict('reloaded'))} />}
        <ProjectForm project={project} busy={writes.busy} error={writes.error} formRef={writes.form}
          onSubmit={patch} onCancel={() => { writes.reset(); setMode('view') }} />
      </> : <>
        <h2>{project.name}</h2>
        <p className="meta tasks-project-summary">
          <Link to={tickets}>{plural(project.ticket_count, 'ticket')}</Link>
          <span>{project.open_ticket_count} open</span>
          <span>{plural(project.arc_count, 'arc')}</span>
          <Link to={`/tasks?view=docs&project=${encodeURIComponent(project.key)}`}>{plural(project.doc_count, 'doc')}</Link>
        </p>
        {project.description ? <Markdown text={project.description} /> : <p className="muted tasks-empty">no description.</p>}
        <ProjectOverview project={project} />
        <Audit value={project} />
        <Actions>
          <Link className="button primary" to={tickets}>open tickets</Link>
          <button type="button" className="button" onClick={() => setMode('edit')}>edit</button>
          <button type="button" className="button" disabled={writes.busy} onClick={() => void patch({ archived: !project.archived })}>{project.archived ? 'unarchive' : 'archive'}</button>
          <button type="button" className="button danger" aria-haspopup="dialog" onClick={(event) => openDialog(event, () => setMode('delete'))}>delete</button>
        </Actions>
        {writes.conflict && <Conflict what="project" editing={false} onReload={() => void reload().then(() => writes.reset())} />}
        <p className="form-error" role="alert">{writes.error}</p>
      </>}
      {mode === 'delete' && <DeleteProject project={project} onClose={() => setMode('view')} onDeleted={onDeleted}
        onChanged={(fresh) => { setProject(fresh); onChanged() }} />}
    </div>
  )
}

function ProjectOverview({ project }: { project: Project }) {
  const [content, setContent] = useState<{ arcs: Page<Arc> } | { error: string }>()
  const tickets = useInfiniteQuery(ticketListQuery(useQueryClient(), `/tickets?${query({ project: project.key, arc: 'none', limit: String(pageSize) })}`))
  const unassigned = tickets.data?.[0]
  const [attempt, setAttempt] = useState(0)
  const [retrying, setRetrying] = useState(false)
  const focusAfterRetry = useRef(false)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    const controller = new AbortController()
    get<Page<Arc>>(`${projectPath(project.key)}/arcs?limit=${pageSize}`, isPage(isArc), controller.signal)
      .then((arcs) => setContent({ arcs })).catch((error) => { if (!controller.signal.aborted) setContent({ error: failure(error) }) })
      .finally(() => { if (!controller.signal.aborted) setRetrying(false) })
    return () => controller.abort()
  }, [attempt, project.key])
  useEffect(() => {
    if (content && !('error' in content) && focusAfterRetry.current) {
      focusAfterRetry.current = false
      heading.current?.focus({ preventScroll: true })
    }
  }, [content])
  const nested = (arc: string) => `/tasks?view=projects&id=${encodeURIComponent(project.key)}&arc=${encodeURIComponent(arc)}`
  if (!content) return <p className="muted tasks-empty" role="status">loading arcs and unassigned tickets…</p>
  if ('error' in content) return <div className="alert tasks-empty tasks-overview-error" role="alert" aria-busy={retrying}>
    <p>{content.error}</p>
    <button type="button" className="button" disabled={retrying} onClick={() => { focusAfterRetry.current = true; setRetrying(true); setAttempt((value) => value + 1) }}>
      {retrying ? 'retrying…' : 'retry'}
    </button>
  </div>
  return <>
    <div className="tasks-section-heading"><h3 ref={heading} tabIndex={-1}>arcs</h3><Link className="button" data-panel-opener="new-arc" to={nested(NEW)}>new arc</Link></div>
    {content.arcs.items.length ? <ul className="tasks-nested-list">
      {content.arcs.items.map((arc) => <li key={arc.id}><Link className="tasks-arc-row" data-panel-opener={`arc-${arc.id}`} to={nested(arc.id)}>
        <ArcStatusGlyph status={arc.status} /><span className="row-title">{arc.title}</span><span className="tasks-arc-meta">{statusName(arc.status)} · <Progress arc={arc} /></span>
      </Link></li>)}
    </ul> : <p className="muted tasks-empty">no arcs yet.</p>}
    {content.arcs.total > content.arcs.items.length && <p className="muted tasks-hint">showing {content.arcs.items.length} of {content.arcs.total} arcs.</p>}
    <div className="tasks-section-heading"><h3>unassigned tickets</h3><Link className="tasks-overview-all" to={`/tasks?view=tickets&project=${encodeURIComponent(project.key)}&arc=none`}>view all</Link></div>
    {unassigned?.items.length ? <ul className="tasks-nested-list">
      {unassigned.items.map((ticket) => <li key={ticket.id}><Link to={`/tasks?view=tickets&project=${encodeURIComponent(project.key)}&arc=none&id=${encodeURIComponent(ticket.key)}`}>
        <StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span><span className="row-title">{ticket.title}</span>
      </Link></li>)}
    </ul> : tickets.isError ? <p className="alert" role="alert">{failure(tickets.error)} <button className="button" onClick={() => void tickets.refetch()}>retry</button></p>
      : <p className="muted tasks-empty">{tickets.isPending ? 'loading tickets…' : 'no unassigned tickets.'}</p>}
  </>
}

function Progress({ arc }: { arc: Arc }) {
  const percent = arc.progress.total ? Math.round(arc.progress.done * 100 / arc.progress.total) : 0
  return <span className="tasks-progress"><span>{arc.progress.done} / {arc.progress.total}</span><span className="tasks-progress-track" aria-hidden="true"><span style={{ width: `${percent}%` }} /></span></span>
}

function ArcPanel({ project, arcId, onBack, onMismatch, onChanged }: { project: Project; arcId: string; onBack: () => void; onMismatch: () => void; onChanged: () => void }) {
  const [, setParams] = useSearchParams()
  const [arc, setArc, reload] = useResource<Arc>(arcId === NEW ? '' : arcPath(arcId), isArc)
  const ticketList = useInfiniteQuery({ ...ticketListQuery(useQueryClient(), `/tickets?${query({ project: project.key, arc: arcId, limit: String(pageSize) })}`), enabled: arcId !== NEW })
  const tickets = ticketList.data?.[0] ?? (ticketList.isError ? { error: failure(ticketList.error) } : undefined)
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => hasTaskDraft('arc', arcId) ? 'edit' : 'view')
  const writes = useWrites('arc', () => setArc('gone'))
  const ticketUrl = (id?: string) => `/tasks?${query({ view: 'tickets', project: project.key, arc: arcId, id })}`
  useEffect(() => { if (ready(arc) && arc.project.key !== project.key) onMismatch() }, [arc, project.key])
  if (arcId === NEW) return <div className="tasks-panel"><button type="button" className="button ghost tasks-back" onClick={onBack}>back to project</button>
    <ArcForm project={project} onSaved={(saved) => {
      notice.success(`created arc ${saved.title}.`)
      setParams((current) => { const next = new URLSearchParams(current); next.set('arc', saved.id); return next }, { replace: true, preventScrollReset: true })
      onChanged()
    }} /></div>
  if (!ready(arc)) return <div className="tasks-panel"><button type="button" className="button ghost tasks-back" onClick={onBack}>back to project</button>
    <Loading value={arc} gone="this arc was deleted. its tickets are now unassigned." /></div>

  const patch = (fields: object, clear?: () => void) => writes.run(async () => {
    const saved = await request<Arc>('PATCH', arcPath(arc.id), isArc, { version: arc.version, ...fields })
    requireSaved(saved?.id === arc.id)
    clear?.()
    setArc(saved)
    setMode('view')
    onChanged()
  })
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else { writes.reset(); setMode('view') }
  })
  const loaded = tickets && !('error' in tickets) ? tickets : null
  const grouped = statuses.map((status) => [status, loaded ? loaded.items.filter((ticket) => ticket.status === status) : []] as const)
  // The page is in queue order, so only the last loaded group can be partial.
  const partial = loaded?.has_more ? loaded.items.at(-1)?.status : undefined
  const remaining = !loaded ? 'its tickets' : loaded.has_more ? `${loaded.items.length}+ tickets` : plural(loaded.items.length, 'ticket')
  return <div className="tasks-panel">
    <button type="button" className="button ghost tasks-back" onClick={onBack}>back to project</button>
    <p className="event-kind"><ArcStatusGlyph status={arc.status} /> arc <span className="tasks-key">{project.key}</span></p>
    {mode === 'edit' ? <>
      {writes.conflict && <Conflict what="arc" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent} />}
      <ArcForm arc={arc} project={project} busy={writes.busy} error={writes.error} formRef={writes.form}
        onSubmit={patch} onCancel={() => { writes.reset(); setMode('view') }} />
    </> : <>
      <h2>{arc.title}</h2>
      <p className="meta"><span>{statusName(arc.status)}</span><span>{arc.progress.done} of {arc.progress.total} done</span></p>
      {arc.description ? <Markdown text={arc.description} /> : <p className="muted tasks-empty">no description.</p>}
      <Audit value={arc} />
      <div className="tasks-section-heading"><h3>tickets</h3><Link className="button primary" to={ticketUrl(NEW)}>new ticket</Link></div>
      {!tickets ? <p className="muted tasks-empty" role="status">loading tickets…</p>
        : 'error' in tickets ? <p className="alert tasks-empty" role="alert">{tickets.error}</p>
          : tickets.items.length ? <div className="tasks-ticket-groups">{grouped.map(([status, rows]) => rows.length > 0 && <section key={status}>
            <h4>{statusName(status)} <span className="count">{rows.length}{status === partial && '+'}</span></h4>
            <ul className="tasks-nested-list">{rows.map((ticket) => <li key={ticket.id}><Link to={ticketUrl(ticket.key)}>
              <StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span><span className="row-title">{ticket.title}</span>
            </Link></li>)}</ul>
          </section>)}</div> : <p className="muted tasks-empty">no tickets in this arc.</p>}
      {tickets && !('error' in tickets) && tickets.has_more && <Link className="tasks-view-all" to={ticketUrl()}>view all tickets</Link>}
      {mode === 'delete'
        ? <Confirm text={loaded?.items.length === 0 ? `delete ${arc.title}? it has no tickets.` : `delete ${arc.title}? ${remaining} will remain and become unassigned.`} busy={writes.busy} label="delete arc"
          onCancel={() => setMode('view')} onConfirm={() => void writes.run(async () => {
            await request('DELETE', `${arcPath(arc.id)}?version=${arc.version}`, null)
            notice.success(`deleted arc ${arc.title}.`)
            onBack()
            onChanged()
          })} />
        : <Actions><button type="button" className="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</button>
          <button type="button" className="button danger" onClick={() => setMode('delete')}>delete</button></Actions>}
      {writes.conflict && <Conflict what="arc" editing={false} onReload={reloadCurrent} />}
      <p className="form-error" role="alert">{writes.error}</p>
    </>}
  </div>
}

export function TicketPanel({ ticketKey, onChanged, onDeleted }: { ticketKey: string; onChanged: () => void; onDeleted: () => void }) {
  const client = useQueryClient()
  const query = useQuery(ticketQuery(client, ticketKey))
  const loaded: Loaded<Ticket> = query.data === null ? 'gone' : query.data ?? (query.isError ? { error: failure(query.error) } : undefined)
  const reload = () => query.refetch().then(({ data }) => data)
  const ticketChange = useTicketChange()
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => hasTaskDraft('ticket', ticketKey) ? 'edit' : 'view')
  // A ticket deleted elsewhere while its form is open keeps the form, so the draft is never lost.
  const last = useRef<Ticket>(null)
  if (ready(loaded)) last.current = loaded
  const deleted = loaded === 'gone' && mode === 'edit' && !!last.current
  const ticket = deleted ? last.current! : loaded
  const writes = useWrites('ticket', () => { void reload() })
  const arcs = useProjectArcs(ready(ticket) ? ticket.project.key : '')
  const currentWrite = useRef<Record<string, number>>({})
  const serverVersion = useServerVersion(ready(ticket) ? ticket.id : '')
  // The feed left the detail alone while the form was open; read it once the form closes.
  const behind = ready(ticket) && mode !== 'edit' && serverVersion > ticket.version
  useEffect(() => { if (behind) void query.refetch() }, [behind])
  if (!ready(ticket)) return <Loading value={ticket} gone={`${ticketKey} was deleted.`} />

  const patch = (fields: TicketFields | { priority: Priority } | { status: Status }, clear?: () => void) => {
    // A newer write of the same fields owns the outcome; an older one settling late stays silent.
    const owner = Object.keys(fields).join()
    const sequence = (currentWrite.current[owner] ?? 0) + 1
    currentWrite.current[owner] = sequence
    writes.reset()
    void ticketChange.mutateAsync({ ticket, fields }).then(() => {
      if (sequence !== currentWrite.current[owner]) return
      if ('title' in fields) { clear?.(); setMode('view'); onChanged() }
    }, (error) => {
      if (sequence !== currentWrite.current[owner]) return
      if (error instanceof ApiError && error.status === 409) {
        const current = isTicket(error.current) ? error.current as Ticket : undefined
        // The query already installed this authoritative conflict response; the form can review it directly.
        if (!('title' in fields) || current?.id !== ticket.id || current.version <= ticket.version) writes.setConflict('changed')
      }
      else if ('title' in fields) writes.setError(failure(error))
      else notice.error(failure(error), { id: `ticket:${ticket.id}:${owner}`, action: { label: 'retry', run: () => {
        void reload().then((fresh) => {
          if (fresh) void ticketChange.mutateAsync({ ticket: fresh, fields }).catch((error) => writes.setError(failure(error)))
        })
      } } })
    })
  }
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else {
      writes.reset()
      setMode('view')
    }
  })

  return (
    <div className="tasks-panel">
      <p className="event-kind"><StatusGlyph status={ticket.status} /><span className="tasks-key">{ticket.key}</span>
        <Link to={`/tasks?view=tickets&project=${encodeURIComponent(ticket.project.key)}`}>{ticket.project.name}</Link></p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="ticket" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent}>
          <details className="tasks-current"><summary>show the current ticket</summary><h3>{ticket.title}</h3>
            <p className="meta">{statusName(ticket.status)} · {ticket.priority} priority{ticket.arc && ` · ${ticket.arc.title}`}{ticket.labels.length > 0 && ` · ${ticket.labels.join(', ')}`}</p>
            {ticket.body && <Markdown text={ticket.body} />}</details>
        </Conflict>}
        <TicketForm ticket={ticket} arcs={Array.isArray(arcs) ? arcs : []} arcError={Array.isArray(arcs) ? '' : arcs.error} busy={ticketChange.isPending} gone={deleted} error={writes.error} formRef={writes.form}
          onSubmit={patch} onCancel={() => { writes.reset(); setMode('view') }} />
        {/* After the form actions: a notice must not move or cover the field being typed in. */}
        {deleted ? <div className="tasks-conflict" role="status"><p>{ticket.key} was deleted elsewhere, so it cannot be saved. your draft stays in the form: copy it into a new ticket if you still need it.</p></div>
          : !writes.conflict && serverVersion > ticket.version && <div className="tasks-conflict" role="status">
            <p>newer server version available. your draft is kept; reload the server version to review the difference.</p>
            <button type="button" className="button" onClick={reloadCurrent}>reload current</button>
          </div>}
      </> : <>
        <h2>{ticket.title}</h2>
        <div className="tasks-controls">
          <FilterMenu label="status" value={ticket.status} options={statusOptions} onChange={(status) => void patch({ status: status as Status })} />
          <FilterMenu label="priority" value={ticket.priority} options={priorityOptions} onChange={(priority) => void patch({ priority: priority as Priority })} />
          {ticket.arc && <Link className="tasks-tag" to={`/tasks?view=projects&id=${encodeURIComponent(ticket.project.key)}&arc=${ticket.arc.id}`}>{ticket.arc.title}</Link>}
          {ticket.labels.map((label) => <Link key={label} className="tasks-tag" to={`/tasks?view=tickets&label=${encodeURIComponent(label)}`}>{label}</Link>)}
        </div>
        {writes.conflict && <Conflict what="ticket" editing={false} onReload={reloadCurrent} />}
        <p className="form-error" role="alert">{writes.error}</p>
        {ticket.body ? <Markdown text={ticket.body} /> : <p className="muted tasks-empty">no description.</p>}
        {ticket.links.length > 0 && (
          <ul className="tasks-links">
            {ticket.links.map(({ url, title }) => <li key={url}><a href={url} target={url.startsWith('/') ? undefined : '_blank'} rel="noreferrer">{title || url}</a></li>)}
          </ul>
        )}
        <Audit value={ticket} />
        {mode === 'delete'
          ? <Confirm text={`delete ${ticket.key}? its comments, labels and links are deleted too. this cannot be undone.`} busy={writes.busy} label="delete"
            onCancel={() => setMode('view')}
            onConfirm={() => void writes.run(async () => {
              await request('DELETE', `${ticketPath(ticket.key)}?version=${ticket.version}`, null)
              onDeleted()
            })} />
          : <Actions>
            <button type="button" className="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</button>
            <button type="button" className="button danger" onClick={() => setMode('delete')}>delete</button>
          </Actions>}
      </>}
      {!deleted && <Comments ticket={ticket} onAdded={() => { void reload() }} />}
    </div>
  )
}

function Comments({ ticket, onAdded }: { ticket: Ticket; onAdded: (version: number) => void }) {
  const [comments, setComments] = useState<Comment[] | { error: string }>()
  // Sent comments show at once, marked as sending, until the server confirms them.
  const [sending, setSending] = useState<{ id: number; body: string; listed: Set<string> }[]>([])
  const nextSend = useRef(0)
  // Failed sends come back to the box together, in send order, once no send is in flight.
  const inFlight = useRef(0)
  const failed = useRef<{ id: number; body: string }[]>([])
  const textarea = useRef<HTMLTextAreaElement>(null)
  const [error, setError] = useState('')
  // Comments only append, so a comment draft never conflicts with a newer ticket version.
  const draft = useTaskDraft('comment', ticket.key, 'comment', { body: '' })
  useEffect(() => {
    const controller = new AbortController()
    // shortcut: the first 500 comments, oldest first; page them when a ticket has more.
    get<Page<Comment>>(`${ticketPath(ticket.key)}/comments?limit=500`, isPage(isComment), controller.signal)
      .then((page) => setComments(page.items), (error) => controller.signal.aborted || setComments({ error: failure(error) }))
    return () => controller.abort()
    // A new version (a save, a comment, "reload current") can come with comments from elsewhere.
  }, [ticket.key, ticket.version])

  async function add(event: FormEvent) {
    event.preventDefault()
    const body = draft.values.body
    if (draft.stale || !body.trim()) return
    // The comments listed at send time; a reload that lists this comment before its own reply arrives shows it once.
    const sent = { id: ++nextSend.current, body, listed: new Set(Array.isArray(comments) ? comments.map(({ id }) => id) : []) }
    inFlight.current++
    setSending((current) => [...current, sent])
    draft.clear()
    setError('')
    // The textarea keeps focus, ready for the next comment, also when the button was clicked.
    textarea.current?.focus()
    try {
      const added = await request<{ comment: Comment; ticket_version: number }>('POST', `${ticketPath(ticket.key)}/comments`, isCommentAdded, { body })
      requireSaved(!!added?.comment.id && added.ticket_version > ticket.version)
      // A reload for an earlier comment may already list this one.
      setComments((current) => Array.isArray(current) && current.some(({ id }) => id === added.comment.id) ? current : [...(Array.isArray(current) ? current : []), added.comment])
      onAdded(added.ticket_version)
    } catch (error) {
      failed.current.push(sent)
      setError(error instanceof ApiError && error.status === 404 ? `${ticket.key} was deleted. copy your comment if you need it.` : failure(error))
    } finally {
      setSending((current) => current.filter((item) => item !== sent))
      if (--inFlight.current === 0 && failed.current.length) {
        // Put the text back without erasing anything typed since.
        const restored = failed.current.sort((a, b) => a.id - b.id).map((item) => item.body)
        failed.current = []
        draft.change({ body: [...restored, textarea.current?.value.trim()].filter(Boolean).join('\n\n') })
      }
    }
  }

  return (
    <section className="tasks-comments" aria-label="comments">
      <h3>comments</h3>
      {comments === undefined ? <p className="muted" role="status">loading…</p>
        : 'error' in comments ? <p className="alert" role="alert">{comments.error}</p>
        : comments.map((comment) => (
          <article key={comment.id} className="comment">
            <p className="meta"><strong>{by(comment.author)}</strong><Ago iso={comment.created_at} /></p>
            <Markdown text={comment.body} />
          </article>
        ))}
      {sending.filter((item) => !(Array.isArray(comments) && comments.some(({ id, body }) => body === item.body && !item.listed.has(id)))).map((comment) => (
        <article key={comment.id} className="comment sending">
          <p className="meta" role="status">sending…</p>
          <Markdown text={comment.body} />
        </article>
      ))}
      <form className="tasks-comment-form" onSubmit={(event) => void add(event)} onKeyDown={submitKey}>
        <DraftReview draft={draft} />
        <label className="sr-only" htmlFor={`comment-${ticket.id}`}>comment</label>
        <textarea ref={textarea} id={`comment-${ticket.id}`} className="input" rows={3} required placeholder="add a comment (markdown)" disabled={!!draft.stale} value={draft.values.body} onChange={(event) => draft.change({ body: event.target.value })} />
        <p className="form-error" role="alert">{error}</p>
        <div className="form-actions"><button type="submit" className="button" disabled={!!draft.stale || !draft.values.body.trim()}>comment</button>
          {draft.record && !draft.stale && <button type="button" className="button ghost" onClick={draft.clear}>discard draft</button>}</div>
      </form>
    </section>
  )
}

export function DocPanel({ docId, item, onChanged, onDeleted }: { docId: string; item?: Doc; onChanged: () => void; onDeleted: (title: string) => void }) {
  const [doc, setDoc, reload] = useResource<Doc>(docPath(docId), isDoc, item)
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => hasTaskDraft('doc', docId) ? 'edit' : 'view')
  const writes = useWrites('doc', () => setDoc('gone'))
  if (!ready(doc)) return <Loading value={doc} gone="this doc was deleted." />

  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else {
      writes.reset()
      setMode('view')
    }
  })

  return (
    <div className="tasks-panel">
      <p className="event-kind"><Glyph name="text" />doc in <Link to={`/tasks?view=docs&project=${encodeURIComponent(doc.project.key)}`}>{doc.project.name}</Link></p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="doc" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent}>
          <details className="tasks-current"><summary>show the current doc</summary><h3>{doc.title}</h3>{doc.body && <Markdown text={doc.body} />}</details>
        </Conflict>}
        <DocForm doc={doc} busy={writes.busy} error={writes.error} formRef={writes.form} onCancel={() => { writes.reset(); setMode('view') }}
          onSubmit={(fields, clear) => void writes.run(async () => {
            const saved = await request<Doc>('PATCH', docPath(doc.id), isDoc, { updated_at: doc.updated_at, ...fields })
            requireSaved(saved?.id === doc.id)
            clear()
            setDoc(saved)
            setMode('view')
            onChanged()
          })} />
      </> : <>
        <h2>{doc.title}</h2>
        <Audit value={doc} />
        {doc.body ? <Markdown text={doc.body} /> : <p className="muted tasks-empty">this doc is empty.</p>}
        {writes.conflict && <Conflict what="doc" editing={false} onReload={reloadCurrent} />}
        <p className="form-error" role="alert">{writes.error}</p>
        {mode === 'delete'
          ? <Confirm text={`delete ${doc.title}? this cannot be undone.`} busy={writes.busy} label="delete" onCancel={() => setMode('view')}
            onConfirm={() => void writes.run(async () => {
              await request('DELETE', `${docPath(doc.id)}?${new URLSearchParams({ updated_at: doc.updated_at })}`, null)
              onDeleted(doc.title)
            })} />
          : <Actions>
            <button type="button" className="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</button>
            <button type="button" className="button danger" onClick={() => setMode('delete')}>delete</button>
          </Actions>}
      </>}
    </div>
  )
}
