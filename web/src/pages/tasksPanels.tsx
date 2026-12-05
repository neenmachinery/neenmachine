import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { ticketListQuery, ticketQuery, useServerVersion, useTaskWrite, useTaskWriteRevision, taskEntity, taskCommentsQuery, pendingTaskComments } from './tasksQuery'
import { openDialog } from '../Dialog'
import { type FormEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import { Markdown } from '../Markdown'
import { Ago, Time } from '../Time'
import { notice } from '../notice'
import { FilterMenu, Glyph } from '../ui'
import { ApiError, type Arc, arcPath, type Author, type Doc, docPath, failure, get, isArc, isDoc, isPage, isProject, type Page, type Priority, type Project, projectPath, query, request, type Status, statuses, taskReadFence, type Ticket, ticketPath } from './tasksApi'
import { pageSize, NEW, statusName, arcValue, StatusGlyph, ArcStatusGlyph, statusOptions, priorityOptions, plural } from './tasksFilters'
import { clearTaskFormDraft, editBase, hasTaskFormDraft, useWrites, submitKey, ArcForm, DeleteProject, ProjectForm, useProjectArcs, ticketDrafts, useTicketDraft, type TicketFields, TicketForm, DocForm } from './tasksForms'

const by = ({ name, login }: Author) => (login && login !== name ? `${name} (${login})` : name)
// A resource the panel shows: the loaded row, else fetched (a direct link, or after a save); 'gone' when it was deleted.
type Loaded<T> = T | 'gone' | { error: string } | undefined

function useResource<T extends Project | Arc | Doc>(path: string, valid: (body: any) => boolean, item?: T) {
  const client = useTaskWriteRevision()
  const [value, setValue] = useState<Loaded<T>>()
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
  const raw = item && ready(value) && taskReadFence(item) > taskReadFence(value) ? item : value ?? item
  return [ready(raw) ? taskEntity(client, raw) : raw, setValue, reload] as const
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
      {reloaded ? <p>loaded the current {what}. save replaces it with your draft; cancel keeps the current one.</p>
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
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => hasTaskFormDraft(`project:${projectKey}`) ? 'edit' : 'view')
  const writes = useWrites('project', () => setProject('gone'))
  const write = useTaskWrite('project')
  if (!ready(project)) return <Loading value={project} gone={`project ${projectKey} was deleted. its key cannot be used again.`} />
  const showProject = (replace = false) => setParams((current) => { const next = new URLSearchParams(current); next.delete('arc'); return next }, { replace, preventScrollReset: true })
  if (nested) return <ArcPanel key={nested} project={project} arcId={nested} onBack={() => showProject()} onMismatch={() => showProject(true)} onChanged={onChanged} />

  const draftKey = `project:${project.key}`
  const base = mode === 'edit' ? editBase(draftKey, project) : project
  const patch = (fields: Partial<Pick<Project, 'name' | 'description' | 'archived'>>) => writes.run(async () => {
    await write.mutateAsync({ kind: 'project', entity: base, fields })
    clearTaskFormDraft(draftKey)
    setMode('view')
    onChanged()
  })
  const tickets = `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`

  return (
    <div className="tasks-panel">
      <p className="event-kind">project <span className="tasks-key">{project.key}</span>{project.archived && <span className="tasks-tag">archived</span>}</p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="project" editing reloaded={writes.conflict === 'reloaded'} onReload={() => void reload().then((fresh) => { if (fresh) { editBase(draftKey, fresh, true); writes.setConflict('reloaded') } })} />}
        <ProjectForm project={project} busy={writes.busy} error={writes.error} formRef={writes.form}
          onSubmit={(fields) => patch(fields)} onCancel={() => { writes.reset(); setMode('view') }} />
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
          <button type="button" className="button" aria-disabled={writes.busy} onClick={() => { if (!writes.busy) void patch({ archived: !project.archived }) }}>{project.archived ? 'unarchive' : 'archive'}</button>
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
  const client = useTaskWriteRevision()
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
      {content.arcs.items.map((item) => taskEntity(client, item)).map((arc) => <li key={arc.id}><Link className="tasks-arc-row" data-panel-opener={`arc-${arc.id}`} to={nested(arc.id)}>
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
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => hasTaskFormDraft(`arc:${arcId}`) ? 'edit' : 'view')
  const writes = useWrites('arc', () => setArc('gone'))
  const write = useTaskWrite('arc')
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

  const draftKey = `arc:${arc.id}`
  const base = mode === 'edit' ? editBase(draftKey, arc) : arc
  const patch = (fields: Partial<Pick<Arc, 'title' | 'description' | 'status'>>) => writes.run(async () => {
    await write.mutateAsync({ kind: 'arc', entity: base, fields })
    clearTaskFormDraft(draftKey)
    setMode('view')
    onChanged()
  })
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') { editBase(draftKey, fresh, true); writes.setConflict('reloaded') }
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
        onSubmit={(fields) => patch(fields)} onCancel={() => { writes.reset(); setMode('view') }} />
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
  const write = useTaskWrite('ticket')
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => ticketDrafts.has(ticketKey) ? 'edit' : 'view')
  // A ticket deleted elsewhere while its form is open keeps the form, so the draft is never lost.
  const last = useRef<Ticket>(null)
  if (ready(loaded)) last.current = loaded
  const deleted = loaded === 'gone' && mode === 'edit' && !!last.current
  const ticket = deleted ? last.current! : loaded
  const writes = useWrites('ticket', () => { void reload() })
  const arcs = useProjectArcs(ready(ticket) ? ticket.project.key : '')
  const draft = useTicketDraft(ticketKey, ready(ticket) ? ticket.version : undefined)
  const currentWrite = useRef(0)
  const serverVersion = useServerVersion(ready(ticket) ? ticket.id : '')
  // The version the form shows. A clean form follows the server; a dirty one keeps its base until it is saved or loaded again.
  const [formVersion, setFormVersion] = useState(0)
  // Focus before the form is rebuilt: it stays where it was, or moves to the same field of the new form.
  const focusBefore = useRef<Element>(null)
  if (ready(ticket) && formVersion !== ticket.version && (mode !== 'edit' || !ticketDrafts.has(ticketKey))) {
    focusBefore.current = mode === 'edit' ? document.activeElement : null
    setFormVersion(ticket.version)
  }
  useLayoutEffect(() => {
    const before = focusBefore.current as HTMLInputElement | null
    focusBefore.current = null
    if (!before) return
    if (before === document.body) (document.activeElement as HTMLElement | null)?.blur()
    else if (before.isConnected) before.focus({ preventScroll: true })
    else if (before.name) writes.form.current?.querySelector<HTMLElement>(`[name="${CSS.escape(before.name)}"]`)?.focus()
  }, [formVersion])
  // The feed left the detail alone while the form was open; read it once the form closes.
  const behind = ready(ticket) && mode !== 'edit' && serverVersion > ticket.version
  useEffect(() => { if (behind) void query.refetch() }, [behind])
  if (!ready(ticket)) return <Loading value={ticket} gone={`${ticketKey} was deleted.`} />

  const patch = (fields: TicketFields | { priority: Priority } | { status: Status }) => {
    const sequence = ++currentWrite.current
    writes.reset()
    void write.mutateAsync({ kind: 'ticket', entity: 'title' in fields ? { ...ticket, version: draft.version() ?? ticket.version } : ticket, fields, arcs: Array.isArray(arcs) ? arcs : undefined }).then(() => {
      if (sequence !== currentWrite.current) return
      if ('title' in fields) { draft.clear(); setMode('view'); onChanged() }
    }, (error) => {
      if (sequence !== currentWrite.current) return
      if (error instanceof ApiError && error.status === 409) writes.setConflict('changed')
      else if ('title' in fields) writes.setError(failure(error))
      else notice.error(failure(error), { id: `ticket:${ticket.id}:field`, action: { label: 'retry', run: () => {
        void reload().then((fresh) => {
          if (fresh) void write.mutateAsync({ kind: 'ticket', entity: fresh, fields }).catch((error) => writes.setError(failure(error)))
        })
      } } })
    })
  }
  const loadServer = () => {
    draft.clear()
    void reload()
  }
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') { draft.rebase(fresh.version); writes.setConflict('reloaded') }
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
        <TicketForm key={formVersion} ticket={ticket} arcs={Array.isArray(arcs) ? arcs : []} arcError={Array.isArray(arcs) ? '' : arcs.error} busy={write.isPending} gone={deleted} error={writes.error} formRef={writes.form} draft={draft}
          onSubmit={(fields) => patch(fields)} onCancel={() => { draft.clear(); writes.reset(); setMode('view') }} />
        {/* After the form actions: a notice must not move or cover the field being typed in. */}
        {deleted ? <div className="tasks-conflict" role="status"><p>{ticket.key} was deleted elsewhere, so it cannot be saved. your draft stays in the form: copy it into a new ticket if you still need it.</p></div>
          : !writes.conflict && serverVersion > ticket.version && <div className="tasks-conflict" role="status">
            <p>newer server version available. your draft is kept; loading the server version replaces it.</p>
            <button type="button" className="button" onClick={loadServer}>load server version</button>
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
      {!deleted && <Comments key={ticket.key} ticket={ticket} />}
    </div>
  )
}

const commentDrafts = new Map<string, string>()
function Comments({ ticket }: { ticket: Ticket }) {
  const client = useTaskWriteRevision()
  const query = useQuery(taskCommentsQuery(ticket.key, ticket.version))
  const pending = pendingTaskComments(client, ticket.key)
  const write = useTaskWrite('comment')
  const [error, setError] = useState('')
  const [draft, setDraft] = useState(() => commentDrafts.get(ticket.key) ?? '')
  const updateDraft = (value: string) => {
    if (value) commentDrafts.set(ticket.key, value)
    else commentDrafts.delete(ticket.key)
    setDraft(value)
  }
  async function add(event: FormEvent) {
    event.preventDefault()
    if (pending.length || write.isPending || !draft.trim()) return
    setError('')
    try {
      await write.mutateAsync({ kind: 'comment', ticket, fields: { body: draft } })
      if (commentDrafts.get(ticket.key) === draft) updateDraft('')
    } catch (error) {
      setError(error instanceof ApiError && error.status === 404 ? `${ticket.key} was deleted. copy your comment if you need it.` : failure(error))
    }
  }

  return (
    <section className="tasks-comments" aria-label="comments">
      <h3>comments</h3>
      {query.isPending ? <p className="muted" role="status">loading…</p>
        : !query.data ? <p className="alert" role="alert">{failure(query.error)}</p>
        : query.data.items.map((comment) => (
          <article key={comment.id} className="comment">
            <p className="meta"><strong>{by(comment.author)}</strong><Ago iso={comment.created_at} /></p>
            <Markdown text={comment.body} />
          </article>
        ))}
      {pending.map(([id, body]) => <article key={id} className="comment">
        <p className="meta" role="status">sending comment…</p><p className="markdown-plain">{body}</p>
      </article>)}
      <form className="tasks-comment-form" onSubmit={(event) => void add(event)} onKeyDown={submitKey}>
        <label className="sr-only" htmlFor={`comment-${ticket.id}`}>comment</label>
        <textarea id={`comment-${ticket.id}`} className="input" rows={3} required placeholder="add a comment (markdown)" value={draft} onChange={(event) => updateDraft(event.target.value)} />
        <p className="form-error" role="alert">{error}</p>
        <div className="form-actions"><button type="submit" className="button" aria-disabled={!!pending.length || !draft.trim()}>{pending.length ? 'sending…' : 'comment'}</button></div>
      </form>
    </section>
  )
}

export function DocPanel({ docId, item, onChanged, onDeleted }: { docId: string; item?: Doc; onChanged: () => void; onDeleted: (title: string) => void }) {
  const [doc, setDoc, reload] = useResource<Doc>(docPath(docId), isDoc, item)
  const [mode, setMode] = useState<'view' | 'edit' | 'delete'>(() => hasTaskFormDraft(`doc:${docId}`) ? 'edit' : 'view')
  const writes = useWrites('doc', () => setDoc('gone'))
  const write = useTaskWrite('doc')
  if (!ready(doc)) return <Loading value={doc} gone="this doc was deleted." />

  const draftKey = `doc:${doc.id}`
  const base = mode === 'edit' ? editBase(draftKey, doc) : doc
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') { editBase(draftKey, fresh, true); writes.setConflict('reloaded') }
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
          onSubmit={(fields) => void writes.run(async () => {
            await write.mutateAsync({ kind: 'doc', entity: base, fields })
            clearTaskFormDraft(draftKey)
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
