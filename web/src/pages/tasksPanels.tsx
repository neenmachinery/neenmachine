import { useAgentContextRef } from '../AgentContextRef'
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { isGoneChange, ticketListQuery, ticketQuery, useServerVersion, useTaskChangeListener, useTicketChange } from './tasksQuery'
import { isWriteRefusal } from '../api'
import { openDialog } from '../Dialog'
import { holdFocusForWrite } from '../formWrite'
import { type FormEvent, type ReactNode, type RefObject, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router'
import { setUrlParams, useUrlParams } from '../urlParams'
import { Markdown } from '../Markdown'
import { Ago, Time } from '../Time'
import { notice } from '../notice'
import { Button, focusLanding, Glyph, Meter, Note, Select, StatusBadge, metaStyle, buttonStyle } from '../ui'
import { ApiError, type Arc, arcPath, type Author, type Comment, type Doc, docPath, failure, get, isArc, isComment, isCommentAdded, isDoc, isPage, isProject, isTicket, type Page, type Priority, type Project, projectPath, query, request, type Status, statuses, type Ticket, ticketPath, type TrashEntry, writeFailure } from './tasksApi'
import { focusIn, moveToTrash, offerUndo } from './tasksTrashQuery'
import { statusName, StatusGlyph, ArcStatusGlyph, statusOptions, priorityOptions, plural } from './tasksFilters'
import { pageSize, NEW, arcValue } from './tasksLoader'
import { isOrphanSend, pageLeaving, sendStatus, type Sent, type SentHandle, unconfirmed, useCommentDraft } from './commentDraft'
import { useWrites, RestoreFromTrash, InTrashOrWrongLink, submitKey, ArcForm, DeleteProject, ProjectForm, useProjectArcs, hasTaskDraft, requireSaved, type TicketFields, TicketForm, DocForm, useNotifyTaskDraftScope, useRegisterCommentOutbox } from './tasksForms'

import { by, TicketComment, TicketDescription, TicketIdentity } from './ticketContext'
const panelStyle = 'tasks-panel min-w-0 [&_h2]:wrap-anywhere [&_h3]:wrap-anywhere [&_.event-kind]:flex-wrap [&_.event-kind_a]:min-w-0 [&_.event-kind_a]:wrap-anywhere [&_.event-kind_a]:text-inherit [&_h3]:mt-[28px] [&_h3]:mb-[8px] [&_h3]:text-(length:--text-xs) pointer-coarse:[&_.event-kind_a]:inline-flex pointer-coarse:[&_.event-kind_a]:min-w-(--spacing-target-coarse) pointer-coarse:[&_.event-kind_a]:min-h-(--spacing-target-coarse) pointer-coarse:[&_.event-kind_a]:items-center pointer-coarse:[&_.event-kind_a]:focus-visible:outline-offset-[-2px]'
const conflictStyle = 'my-3! [&_p+p]:mt-2 [&_.button]:min-h-target-pointer [&_.button]:min-w-target-pointer pointer-coarse:[&_.button]:min-h-target-coarse pointer-coarse:[&_.button]:min-w-target-coarse'

// A resource the panel shows: the loaded row, else fetched (a direct link, or after a save); 'gone' when it is in Trash.
type Loaded<T> = T | 'gone' | { error: string } | undefined

function useResource<T>(path: string, valid: (body: any) => boolean, item?: T) {
  const [value, setRaw] = useState<Loaded<T>>(item)
  const seen = useRef(false)
  const generation = useRef(0)
  if (ready(value)) seen.current = true
  const setValue = (next: Loaded<T> | ((current: Loaded<T>) => Loaded<T>)) => {
    generation.current++
    setRaw(next)
  }
  const reload = async (signal?: AbortSignal) => {
    if (!path) return
    const token = ++generation.current
    try {
      const fresh = await get<T>(path, valid, signal)
      if (generation.current !== token || signal?.aborted) return
      setRaw(fresh)
      return fresh
    } catch (error) {
      if (generation.current !== token || signal?.aborted) return
      setRaw(error instanceof ApiError && error.status === 404 ? 'gone' : { error: failure(error) })
    }
  }
  const checkGone = async () => {
    if (!path) return
    const token = generation.current
    try {
      await get<T>(path, valid)
    } catch (error) {
      if (generation.current !== token) return
      if (error instanceof ApiError && error.status === 404) setRaw('gone')
    }
  }
  useEffect(() => {
    if (item || !path) return
    const controller = new AbortController()
    void reload(controller.signal)
    return () => controller.abort()
  }, [path])
  useEffect(() => () => { generation.current++ }, [])
  return [value, setValue, reload, seen.current, setRaw, checkGone] as const
}

// `seen`: the panel showed the item, so it went to Trash (a write or the change feed found it gone); a link that never
// loaded can also be a typo or a purged item.
function Loading<T>({ value, what, q, seen, keyed = true, restoreLabel }: { value: Loaded<T>; what: ReactNode; q: string; seen: boolean; keyed?: boolean; restoreLabel?: string }) {
  if (value === undefined) return <p className="text-muted" role="status">loading…</p>
  // In a .tasks-panel like every loaded panel: the kind line stays under the panel bar's back button.
  if (value === 'gone') return <div className={panelStyle}>{seen
    ? <><p className="event-kind mb-2 mt-0 flex items-center gap-2 font-mono text-2xs font-medium text-muted">in trash</p><p className="text-muted">{what} was moved to trash. <RestoreFromTrash q={q} label={restoreLabel} />.</p></>
    : <><p className="event-kind mb-2 mt-0 flex items-center gap-2 font-mono text-2xs font-medium text-muted">not found</p><p className="text-muted"><InTrashOrWrongLink what={what} q={q} keyed={keyed} restoreLabel={restoreLabel} />.</p></>}</div>
  return <Note tone="danger" role="alert">{(value as { error: string }).error}</Note>
}
const ready = <T,>(value: Loaded<T>): value is T => value !== undefined && value !== 'gone' && !(typeof value === 'object' && value && 'error' in value)

// A save or delete the API refused because the resource changed after it was read (409 stale_update).
// The draft stays in its form; "reload current" takes the current version as the new base.
function Conflict({ what, editing, reloaded = false, onReload, children }: { what: string; editing: boolean; reloaded?: boolean; onReload: () => void; children?: ReactNode }) {
  return (
    <Note tone="warn" className={conflictStyle} role="alert">
      {reloaded ? <p>loaded the current {what}. review it before saving your draft.</p>
        : <p>this {what} changed since you opened it. {editing ? 'your draft is kept.' : 'reload it, then try again.'}</p>}
      {!reloaded && <Button type="button" onClick={onReload}>reload current</Button>}
      {reloaded && children}
    </Note>
  )
}

// The server's current version beside the kept draft in the form below; a long body scrolls in its own box.
function CurrentVersion({ title, meta, body }: { title: string; meta?: string; body: string }) {
  return (
    <section aria-label="current version" className="mt-[8px] [&>h3]:mt-[4px]! [&>h3]:mb-[4px]!">
      <p className={`${metaStyle} m-0 font-mono text-2xs`}>current version</p>
      <h3>{title}</h3>
      {meta && <p className={`${metaStyle} m-0 text-[.9em]`}>{meta}</p>}
      {body && <div tabIndex={0} aria-label="current text" className="max-h-[20rem] overflow-auto focus-visible:focus-indicator">
        <Markdown text={body} />
      </div>}
    </section>
  )
}

function Actions({ children }: { children: ReactNode }) {
  return <p className="actions flex flex-wrap items-center gap-1.5 gap-[6px] -ml-[10px] mt-[16px] mb-0 mr-0 tasks-commands gap-y-[max(6px,calc(var(--spacing-target-pointer)-var(--spacing-control)))] [&_.button]:relative [&_.button]:after:absolute [&_.button]:after:inset-x-0 [&_.button]:after:inset-y-[min(0px,calc((var(--spacing-control)-var(--spacing-target-pointer))/2-1px))] [@media(any-pointer:coarse)]:[&_.button]:min-h-target-coarse">{children}</p>
}

function Audit({ value }: { value: { created_at: string; updated_at: string; created_by: Author; updated_by: Author } }) {
  return (
    <p className={`${metaStyle} mt-4 mb-0 mx-0 font-mono text-2xs`}>
      <span>created by {by(value.created_by)} · <Time iso={value.created_at} /></span>
      {value.updated_at !== value.created_at && <span>updated by {by(value.updated_by)} · <Ago iso={value.updated_at} /></span>}
    </p>
  )
}

function useMounted() {
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  return mounted
}

// A panel's mode. Closing its edit form (save or cancel) unmounts the field that had focus, and `reload current` in
// view mode unmounts its own button: focus lands on the edit button that the returned ref marks, not on the page body.
function useEditMode<M extends string>(initial: () => M) {
  const [mode, setMode] = useState(initial)
  const [landings, setLandings] = useState(0)
  const editButton = useRef<HTMLButtonElement>(null)
  useEffect(() => { if (landings && editButton.current) focusLanding(editButton.current) }, [landings])
  const land = () => setLandings((count) => count + 1)
  const set = (next: M) => {
    if (mode === 'edit' && next === 'view') land()
    setMode(next)
  }
  return [mode, set, editButton, land] as const
}

// ---- projects

export function ProjectPanel({ projectKey, item, onChanged, onDeleted }: { projectKey: string; item?: Project; onChanged: () => void; onDeleted: (entry: TrashEntry) => void }) {
  const params = useUrlParams()
  const nested = arcValue(params.get('arc'), 'projects')
  const [loadedProject, setProject, reload, seen, setRawProject, checkGone] = useResource<Project>(projectPath(projectKey), isProject, item)
  const [mode, setMode, editButton, landOnEdit] = useEditMode<'view' | 'edit' | 'delete'>(() => hasTaskDraft('project', projectKey) ? 'edit' : 'view')
  const last = useRef<Project>(null)
  if (ready(loadedProject)) last.current = loadedProject
  const deleted = loadedProject === 'gone' && mode === 'edit' && !!last.current
  const project = deleted ? last.current! : loadedProject
  const writes = useWrites('project', () => setProject('gone'), projectKey)
  // The overview reads the arcs again on `arcsRead` (an arc's undo or external change); `focusAfterLoad` is where focus goes once, when they show.
  const [arcsRead, setArcsRead] = useState(0)
  const focusAfterLoad = useRef('')
  const needsReload = useRef(false)
  useEffect(() => {
    if (mode === 'edit' || !needsReload.current) return
    needsReload.current = false
    void reload()
  }, [mode])
  useTaskChangeListener((event) => {
    const projectId = last.current?.id
    if (event.kind === 'reset') {
      if (mode === 'edit' && loadedProject !== 'gone') void checkGone()
      else {
        void reload()
        if (!nested) setArcsRead((value) => value + 1)
      }
      return
    }
    if (!projectId) return
    const projectChange = event.changes.find((change) => change.entity_type === 'project' && change.entity_id === projectId)
    if (projectChange) {
      if (isGoneChange(projectChange)) {
        setProject('gone')
        if (mode === 'delete') setMode('view')
        return
      }
      if (projectChange.op === 'restore') {
        void reload()
        if (!nested) setArcsRead((value) => value + 1)
        return
      }
      if (projectChange.op === 'update') {
        if (mode === 'edit') needsReload.current = true
        else void reload()
      }
    }
    if (event.changes.some((change) => change.entity_type === 'arc' && change.project_id === projectId)) {
      if (mode === 'edit') needsReload.current = true
      else {
        void reload()
        if (!nested) setArcsRead((value) => value + 1)
      }
    } else if (!nested && event.changes.some((change) => (change.entity_type === 'doc' || change.entity_type === 'ticket') && change.project_id === projectId)) {
      if (mode === 'edit') needsReload.current = true
      else void reload()
    }
  })

  if (!ready(project)) return <Loading value={project} what={`project ${projectKey}`} q={projectKey} seen={seen} />
  const showProject = (replace = false) => void setUrlParams({ arc: null }, { push: !replace })
  const arcTrashed = (entry: TrashEntry) => {
    // The project view that opens reads its arcs and unassigned tickets afresh; showProject() revalidates the list.
    focusAfterLoad.current = 'arcs'
    showProject()
    void reload()
    offerUndo(entry, () => {
      onChanged()
      void reload()
      focusAfterLoad.current = entry.root_id
      setArcsRead((value) => value + 1)
    })
  }
  const syncArcCount = (total: number) => setRawProject((current) => ready(current) && current.arc_count !== total ? { ...current, arc_count: total } : current)
  if (nested) return <ArcPanel key={nested} project={project} arcId={nested} onBack={() => showProject()} onMismatch={() => showProject(true)} onChanged={() => { void reload(); onChanged() }} onTrashed={arcTrashed} />

  const patch = (fields: object, clear?: () => void, doing = `save project ${project.key}`) => writes.run(async () => {
    const saved = await request<Project>('PATCH', projectPath(project.key), isProject, { version: project.version, ...fields })
    requireSaved(saved?.id === project.id && saved.key === project.key)
    clear?.()
    setProject(saved)
    setMode('view')
    onChanged()
  }, doing)
  const tickets = `/tasks?view=tickets&project=${encodeURIComponent(project.key)}`

  return (
    <div className={panelStyle}>
      <p className="event-kind mb-2 mt-0 flex items-center gap-2 font-mono text-2xs font-medium text-muted">project <span className="font-code text-2xs shrink-0 text-muted font-normal">{project.key}</span>{project.archived && <span className="inline-block px-[6px] text-muted text-2xs font-medium no-underline whitespace-nowrap">archived</span>}</p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="project" editing reloaded={writes.conflict === 'reloaded'} onReload={() => void reload().then((fresh) => fresh && writes.setConflict('reloaded'))} />}
        <ProjectForm project={project} busy={writes.busy} gone={deleted} error={writes.error} formRef={writes.form}
          onSubmit={patch} onCancel={() => { writes.reset(); setMode('view') }} />
        {deleted && <Note tone="warn" className={conflictStyle} role="status"><p>project {project.key} was moved to trash elsewhere, so it cannot be saved. your draft stays in the form: <RestoreFromTrash q={project.key} /> to save it, or copy it into a new project.</p></Note>}
      </> : <>
        <h2>{project.name}</h2>
        <p className={`${metaStyle} m-0 text-[.9em] pointer-coarse:items-center pointer-coarse:[&>a]:inline-flex pointer-coarse:[&>a]:box-border pointer-coarse:[&>a]:min-w-(--spacing-target-coarse) pointer-coarse:[&>a]:min-h-(--spacing-target-coarse) pointer-coarse:[&>a]:items-center pointer-coarse:[&>a]:justify-center`}>
          <Link to={tickets}>{plural(project.ticket_count, 'ticket')}</Link>
          <span>{project.open_ticket_count} open</span>
          <span>{plural(project.arc_count, 'arc')}</span>
          <Link to={`/tasks?view=docs&project=${encodeURIComponent(project.key)}`}>{plural(project.doc_count, 'doc')}</Link>
        </p>
        {project.description && <Markdown text={project.description} />}
        <ProjectOverview project={project} reload={arcsRead} focus={focusAfterLoad} onArcCount={syncArcCount} />
        <Audit value={project} />
        <Actions>
          <Link data-primitive="" className={`${buttonStyle} button primary h-control`} to={tickets}>open tickets</Link>
          <Button ref={editButton} type="button" onClick={() => setMode('edit')}>edit</Button>
          <Button busy={writes.busy} onClick={() => void patch({ archived: !project.archived }, undefined, `${project.archived ? 'unarchive' : 'archive'} project ${project.key}`)}>{writes.busy ? project.archived ? 'unarchiving…' : 'archiving…' : project.archived ? 'unarchive' : 'archive'}</Button>
          <Button type="button" className="danger" aria-haspopup="dialog" onClick={(event) => openDialog(event, () => setMode('delete'))}>move to trash</Button>
        </Actions>
        {writes.conflict && <Conflict what="project" editing={false} onReload={() => void reload().then(() => { writes.reset(); landOnEdit() })} />}
        <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{writes.error}</p>
      </>}
      {mode === 'delete' && <DeleteProject project={project} onClose={() => setMode('view')} onDeleted={onDeleted}
        onChanged={(fresh) => { setProject(fresh); onChanged() }} />}
    </div>
  )
}

function ProjectOverview({ project, reload, focus, onArcCount }: { project: Project; reload: number; focus: RefObject<string>; onArcCount?: (total: number) => void }) {
  const [content, setContent] = useState<{ arcs: Page<Arc> } | { error: string }>()
  const tickets = useInfiniteQuery(ticketListQuery(useQueryClient(), `/tickets?${query({ project: project.key, arc: 'none', limit: String(pageSize) })}`))
  const unassigned = tickets.data?.[0]
  const [attempt, setAttempt] = useState(0)
  const [retrying, setRetrying] = useState(false)
  const focusAfterRetry = useRef(false)
  const heading = useRef<HTMLHeadingElement>(null)
  const reportArcCount = useRef(onArcCount)
  reportArcCount.current = onArcCount
  useEffect(() => {
    const controller = new AbortController()
    get<Page<Arc>>(`${projectPath(project.key)}/arcs?limit=${pageSize}`, isPage(isArc), controller.signal)
      .then((arcs) => { reportArcCount.current?.(arcs.total); setContent({ arcs }) })
      .catch((error) => { if (!controller.signal.aborted) setContent({ error: failure(error) }) })
      .finally(() => { if (!controller.signal.aborted) setRetrying(false) })
    return () => controller.abort()
  }, [attempt, project.key, reload])
  useEffect(() => {
    if (content && !('error' in content) && focusAfterRetry.current) {
      focusAfterRetry.current = false
      heading.current?.focus({ preventScroll: true })
    } else if (content && focus.current) {
      focusIn('.tasks-panel', `a[data-panel-opener="arc-${CSS.escape(focus.current)}"]`, '.tasks-section-heading h3')
      focus.current = ''
    }
  }, [content])
  const nested = (arc: string) => `/tasks?view=projects&id=${encodeURIComponent(project.key)}&arc=${encodeURIComponent(arc)}`
  if (!content) return <p className="text-muted mt-[1.25rem] mb-0 mx-0" role="status">loading arcs and unassigned tickets…</p>
  if ('error' in content) return <div className="font-medium mt-[1.25rem] mb-0 mx-0 [&>p]:mt-0 [&>p]:mb-[8px]" role="alert" aria-busy={retrying}>
    <p>{content.error}</p>
    <Button busy={retrying} onClick={() => { focusAfterRetry.current = true; setRetrying(true); setAttempt((value) => value + 1) }}>
      {retrying ? 'retrying…' : 'retry'}
    </Button>
  </div>
  return <>
    <div className="tasks-section-heading mt-[1.75rem] flex items-center justify-between gap-[12px] border-b border-line-soft [&>h3]:my-0!"><h3 ref={heading} tabIndex={-1}>arcs</h3><Link data-primitive="" className={`${buttonStyle} button h-control`} data-panel-opener="new-arc" to={nested(NEW)}>new arc</Link></div>
    {content.arcs.items.length ? <ul className="tasks-nested-list m-0 list-none p-0 [&>li+li]:border-t [&>li+li]:border-line-soft [&_a]:flex [&_a]:items-center [&_a]:min-w-0 [&_a]:min-h-[36px] [&_a]:gap-[8px] [&_a]:px-[2px] [&_a]:py-[4px] [&_a]:text-inherit [&_a]:no-underline [&_a]:hover:bg-hover [&_a]:focus-visible:outline-offset-[-2px] [&_.row-title]:min-w-0 [&_.row-title]:wrap-anywhere pointer-coarse:[&_a]:min-h-(--spacing-target-coarse)">
      {content.arcs.items.map((arc) => <li key={arc.id}><Link className="[&_.row-title]:flex-1 [@media(max-width:700px)]:flex-wrap [@media(max-width:700px)]:gap-y-[2px] [@media(max-width:700px)]:[&_.row-title]:basis-[calc(100%-24px)] [@media(max-width:700px)]:[&_.row-title]:max-w-[calc(100%-24px)] [@media(max-width:700px)]:[&_.row-title]:whitespace-normal" data-panel-opener={`arc-${arc.id}`} to={nested(arc.id)}>
        <ArcStatusGlyph status={arc.status} /><span className="row-title wrap-anywhere">{arc.title}</span><span className="flex shrink-0 items-center gap-[8px] text-muted text-2xs/[15px] [@media(max-width:700px)]:ms-auto"><StatusBadge tone={arc.status === 'done' ? 'good' : 'neutral'}>{statusName(arc.status)}</StatusBadge><Progress arc={arc} /></span>
      </Link></li>)}
    </ul> : <p className="text-muted mt-[1.25rem] mb-0 mx-0">no arcs yet.</p>}
    {content.arcs.total > content.arcs.items.length && <p className="text-muted m-0 text-2xs/[15px]">showing {content.arcs.items.length} of {content.arcs.total} arcs.</p>}
    <div className="tasks-section-heading mt-[1.75rem] flex items-center justify-between gap-[12px] border-b border-line-soft [&>h3]:my-0!"><h3>unassigned tickets</h3>{!!unassigned?.items.length && <Link className="pointer-coarse:inline-flex pointer-coarse:box-border pointer-coarse:min-w-(--spacing-target-coarse) pointer-coarse:min-h-(--spacing-target-coarse) pointer-coarse:items-center pointer-coarse:justify-center" to={`/tasks?view=tickets&project=${encodeURIComponent(project.key)}&arc=none`}>view all</Link>}</div>
    {unassigned?.items.length ? <ul className="tasks-nested-list m-0 list-none p-0 [&>li+li]:border-t [&>li+li]:border-line-soft [&_a]:flex [&_a]:items-center [&_a]:min-w-0 [&_a]:min-h-[36px] [&_a]:gap-[8px] [&_a]:px-[2px] [&_a]:py-[4px] [&_a]:text-inherit [&_a]:no-underline [&_a]:hover:bg-hover [&_a]:focus-visible:outline-offset-[-2px] [&_.row-title]:min-w-0 [&_.row-title]:wrap-anywhere pointer-coarse:[&_a]:min-h-(--spacing-target-coarse)">
      {unassigned.items.map((ticket) => <li key={ticket.id}><Link to={`/tasks?view=tickets&project=${encodeURIComponent(project.key)}&arc=none&id=${encodeURIComponent(ticket.key)}`}>
        <StatusGlyph status={ticket.status} /><span className="font-code text-2xs shrink-0 text-muted font-normal">{ticket.key}</span><span className="row-title wrap-anywhere">{ticket.title}</span>
      </Link></li>)}
    </ul> : tickets.isError ? <p className="font-medium" role="alert">{failure(tickets.error)} <Button onClick={() => void tickets.refetch()}>retry</Button></p>
      : <p className="text-muted mt-[1.25rem] mb-0 mx-0">{tickets.isPending ? 'loading tickets…' : 'no unassigned tickets.'}</p>}
  </>
}

function Progress({ arc }: { arc: Arc }) {
  const { done, total } = arc.progress
  return <span className="inline-flex flex-wrap items-center gap-2 tabular-nums">
    <span>{done} / {total}</span>
    <span className="block w-12 dark:border dark:border-[color-mix(in_srgb,var(--color-muted)_55%,transparent)] dark:[&>[role=meter]]:bg-picked forced-colors:border-0">
      {total > 0
        ? <Meter label="tickets complete" value={done} max={total} warn={total + 1} danger={total + 1} />
        : <span aria-hidden="true" className="block h-[.6rem] w-full min-w-0 bg-selected dark:bg-picked forced-colors:border" />}
    </span>
  </span>
}

function ArcPanel({ project, arcId, onBack, onMismatch, onChanged, onTrashed }: { project: Project; arcId: string; onBack: () => void; onMismatch: () => void; onChanged: () => void; onTrashed: (entry: TrashEntry) => void }) {
  const [loadedArc, setArc, reload, seen, , checkGone] = useResource<Arc>(arcId === NEW ? '' : arcPath(arcId), isArc)
  const ticketList = useInfiniteQuery({ ...ticketListQuery(useQueryClient(), `/tickets?${query({ project: project.key, arc: arcId, limit: String(pageSize) })}`), enabled: arcId !== NEW && loadedArc !== 'gone' })
  const tickets = ticketList.data?.[0] ?? (ticketList.isError ? { error: failure(ticketList.error) } : undefined)
  const [mode, setMode, editButton, landOnEdit] = useEditMode<'view' | 'edit'>(() => hasTaskDraft('arc', arcId) ? 'edit' : 'view')
  const last = useRef<Arc>(null)
  if (ready(loadedArc)) last.current = loadedArc
  const deleted = loadedArc === 'gone' && mode === 'edit' && !!last.current
  const arc = deleted ? last.current! : loadedArc
  const title = useRef<string>(undefined)
  if (ready(arc)) title.current = arc.title
  const trashQuery = title.current ?? project.key
  const writes = useWrites('arc', () => setArc('gone'), trashQuery)
  const ticketUrl = (id?: string) => `/tasks?${query({ view: 'tickets', project: project.key, arc: arcId, id })}`
  useEffect(() => { if (ready(arc) && arc.project.key !== project.key) onMismatch() }, [arc, project.key])
  useTaskChangeListener((event) => {
    if (arcId === NEW) return
    if (event.kind === 'reset') {
      if (mode === 'edit' && loadedArc !== 'gone') void checkGone()
      else void reload()
      return
    }
    const arcChange = event.changes.find((change) => change.entity_type === 'arc' && change.entity_id === arcId)
    const projectGone = event.changes.some((change) => change.entity_type === 'project' && change.entity_id === project.id && isGoneChange(change))
    if ((arcChange && isGoneChange(arcChange)) || projectGone) {
      setArc('gone')
      return
    }
    if (arcChange?.op === 'restore') {
      void reload()
      return
    }
    if (arcChange?.op === 'update' && mode !== 'edit') void reload()
  })
  const back = <Button type="button" className="ghost mt-1 mb-3 mx-0" onClick={onBack}>back to project</Button>
  if (arcId === NEW) return <div className={panelStyle}>{back}
    <ArcForm project={project} onSaved={(saved) => {
      notice.success(`created arc ${saved.title}.`)
      void setUrlParams({ arc: saved.id })
      onChanged()
    }} /></div>
  if (!ready(arc)) return <div className={panelStyle}>{back}
    <Loading value={arc} what="this arc" q={trashQuery} seen={seen} keyed={false} restoreLabel={title.current ? undefined : `check ${project.key} in trash`} /></div>

  const patch = (fields: object, clear?: () => void) => writes.run(async () => {
    const saved = await request<Arc>('PATCH', arcPath(arc.id), isArc, { version: arc.version, ...fields })
    requireSaved(saved?.id === arc.id)
    clear?.()
    setArc(saved)
    setMode('view')
    onChanged()
  }, `save arc “${arc.title}”`)
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else { writes.reset(); landOnEdit() }
  })
  const loaded = tickets && !('error' in tickets) ? tickets : null
  const grouped = statuses.map((status) => [status, loaded ? loaded.items.filter((ticket) => ticket.status === status) : []] as const)
  // The page is in queue order, so only the last loaded group can be partial.
  const partial = loaded?.has_more ? loaded.items.at(-1)?.status : undefined
  return <div className={panelStyle}>
    {back}
    <p className="event-kind mb-2 mt-0 flex items-center gap-2 font-mono text-2xs font-medium text-muted"><ArcStatusGlyph status={arc.status} /> arc <span className="font-code text-2xs shrink-0 text-muted font-normal">{project.key}</span></p>
    {mode === 'edit' ? <>
      {writes.conflict && <Conflict what="arc" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent} />}
      <ArcForm arc={arc} project={project} busy={writes.busy} gone={deleted} error={writes.error} formRef={writes.form}
        onSubmit={patch} onCancel={() => { writes.reset(); setMode('view') }} />
      {deleted && <Note tone="warn" className={conflictStyle} role="status"><p>this arc was moved to trash elsewhere, so it cannot be saved. your draft stays in the form: <RestoreFromTrash q={trashQuery} /> to save it, or copy it into a new arc.</p></Note>}
    </> : <>
      <h2>{arc.title}</h2>
      <p className={`${metaStyle} m-0 text-[.9em]`}><span>{statusName(arc.status)}</span><span>{arc.progress.done} of {arc.progress.total} done</span></p>
      {arc.description && <Markdown text={arc.description} />}
      <Audit value={arc} />
      <div className="tasks-section-heading mt-[1.75rem] flex items-center justify-between gap-[12px] border-b border-line-soft [&>h3]:my-0!"><h3>tickets</h3><Link data-primitive="" className={`${buttonStyle} button primary h-control`} to={ticketUrl(NEW)}>new ticket</Link></div>
      {!tickets ? <p className="text-muted mt-[1.25rem] mb-0 mx-0" role="status">loading tickets…</p>
        : 'error' in tickets ? <p className="font-medium mt-[1.25rem] mb-0 mx-0" role="alert">{tickets.error}</p>
          : tickets.items.length ? <div className="[&_h4]:mt-[16px] [&_h4]:mb-[4px] [&_h4]:text-muted [&_h4]:text-2xs/[15px]">{grouped.map(([status, rows]) => rows.length > 0 && <section key={status}>
            <h4>{statusName(status)} <span className="text-muted font-normal">{rows.length}{status === partial && '+'}</span></h4>
            <ul className="tasks-nested-list m-0 list-none p-0 [&>li+li]:border-t [&>li+li]:border-line-soft [&_a]:flex [&_a]:items-center [&_a]:min-w-0 [&_a]:min-h-[36px] [&_a]:gap-[8px] [&_a]:px-[2px] [&_a]:py-[4px] [&_a]:text-inherit [&_a]:no-underline [&_a]:hover:bg-hover [&_a]:focus-visible:outline-offset-[-2px] [&_.row-title]:min-w-0 [&_.row-title]:wrap-anywhere pointer-coarse:[&_a]:min-h-(--spacing-target-coarse)">{rows.map((ticket) => <li key={ticket.id}><Link to={ticketUrl(ticket.key)}>
              <StatusGlyph status={ticket.status} /><span className="font-code text-2xs shrink-0 text-muted font-normal">{ticket.key}</span><span className="row-title wrap-anywhere">{ticket.title}</span>
            </Link></li>)}</ul>
          </section>)}</div> : <p className="text-muted mt-[1.25rem] mb-0 mx-0">no tickets in this arc.</p>}
      {tickets && !('error' in tickets) && tickets.has_more && <Link className="inline-block mt-[12px]" to={ticketUrl()}>view all tickets</Link>}
      <Actions><Button ref={editButton} type="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</Button>
        <Button className="danger" busy={writes.busy}
          onClick={() => void writes.run(async () => onTrashed(await moveToTrash(`${arcPath(arc.id)}?version=${arc.version}`)), `move arc “${arc.title}” to trash`)}>{writes.busy ? 'moving to trash…' : 'move to trash'}</Button></Actions>
      {writes.conflict && <Conflict what="arc" editing={false} onReload={reloadCurrent} />}
      <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{writes.error}</p>
    </>}
  </div>
}

export function TicketPanel({ ticketKey, onChanged, onDeleted }: { ticketKey: string; onChanged: () => void; onDeleted: (entry: TrashEntry) => void }) {
  const client = useQueryClient()
  const query = useQuery(ticketQuery(client, ticketKey))
  const loaded: Loaded<Ticket> = query.data === null ? 'gone' : query.data ?? (query.isError ? { error: failure(query.error) } : undefined)
  useAgentContextRef('ticket', ready(loaded) ? loaded.key : null, ready(loaded) ? `${loaded.key} ${loaded.title}` : undefined)
  const reload = () => query.refetch().then(({ data }) => data)
  const ticketChange = useTicketChange()
  const [mode, setMode, editButton, landOnEdit] = useEditMode<'view' | 'edit'>(() => hasTaskDraft('ticket', ticketKey) ? 'edit' : 'view')
  // A ticket deleted elsewhere while its form is open keeps the form, so the draft is never lost.
  const last = useRef<Ticket>(null)
  if (ready(loaded)) last.current = loaded
  const deleted = loaded === 'gone' && mode === 'edit' && !!last.current
  const ticket = deleted ? last.current! : loaded
  const writes = useWrites('ticket', () => { void reload() }, ticketKey)
  const notifyDraftScope = useNotifyTaskDraftScope()
  const mounted = useMounted()
  const arcs = useProjectArcs(ready(ticket) ? ticket.project.key : '')
  const currentWrite = useRef<Record<string, number>>({})
  const serverVersion = useServerVersion(ready(ticket) ? ticket.id : '')
  // The feed left the detail alone while the form was open; read it once the form closes.
  const behind = ready(ticket) && mode !== 'edit' && serverVersion > ticket.version
  useEffect(() => { if (behind) void query.refetch() }, [behind])
  if (!ready(ticket)) return <Loading value={ticket} what={ticketKey} q={ticketKey} seen={!!last.current} />

  const patch = (fields: TicketFields | { priority: Priority } | { status: Status }, clear?: () => void) => {
    // A newer write of the same fields owns the outcome; an older one settling late stays silent.
    const owner = Object.keys(fields).join()
    const sequence = (currentWrite.current[owner] ?? 0) + 1
    currentWrite.current[owner] = sequence
    writes.reset()
    holdFocusForWrite(writes.form.current)
    return ticketChange.mutateAsync({ ticket, fields }).then(() => {
      if (sequence !== currentWrite.current[owner]) return
      if ('title' in fields) {
        clear?.()
        if (mounted.current) { setMode('view'); onChanged() }
      }
    }, (error) => {
      if (sequence !== currentWrite.current[owner]) return
      if (error instanceof ApiError && error.status === 409) {
        const current = isTicket(error.current) ? error.current as Ticket : undefined
        // The query already installed this authoritative conflict response; the form can review it directly.
        if (mounted.current && (!('title' in fields) || current?.id !== ticket.id || current.version <= ticket.version)) writes.setConflict('changed')
      }
      else if ('title' in fields) {
        if (mounted.current) writes.setError(writeFailure(`save ${ticket.key}`, error))
      }
      else notice.error(writeFailure(`change the ${owner} of ${ticket.key}`, error), { id: `ticket:${ticket.id}:${owner}`, action: { label: 'retry', run: () => {
        void reload().then((fresh) => {
          if (fresh) void ticketChange.mutateAsync({ ticket: fresh, fields }).catch((error) => writes.setError(writeFailure(`change the ${owner} of ${ticket.key}`, error)))
        })
      } } })
    })
  }
  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else { writes.reset(); landOnEdit() }
  })

  return (
    <div className={panelStyle}>
      <TicketIdentity ticket={ticket} project={<Link className="min-w-0 wrap-anywhere" to={`/tasks?view=tickets&project=${encodeURIComponent(ticket.project.key)}`}>{ticket.project.name}</Link>} />
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="ticket" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent}>
          <CurrentVersion title={ticket.title} body={ticket.body}
            meta={`${statusName(ticket.status)} · ${ticket.priority} priority${ticket.arc ? ` · ${ticket.arc.title}` : ''}${ticket.labels.length > 0 ? ` · ${ticket.labels.join(', ')}` : ''}`} />
        </Conflict>}
        <TicketForm ticket={ticket} arcs={Array.isArray(arcs) ? arcs : []} arcError={Array.isArray(arcs) ? '' : arcs.error} busy={ticketChange.isPending} gone={deleted} error={writes.error} formRef={writes.form}
          onSubmit={patch} onCancel={() => { writes.reset(); setMode('view') }} />
        {/* After the form actions: a notice must not move or cover the field being typed in. */}
        {deleted ? <Note tone="warn" className={conflictStyle} role="status"><p>{ticket.key} was moved to trash elsewhere, so it cannot be saved. your draft stays in the form: <RestoreFromTrash q={ticket.key} /> to save it, or copy it into a new ticket.</p></Note>
          : !writes.conflict && serverVersion > ticket.version && <Note tone="warn" className={conflictStyle} role="status">
            <p>newer server version available. your draft is kept; reload the server version to review the difference.</p>
            <Button type="button" onClick={reloadCurrent}>reload current</Button>
          </Note>}
      </> : <>
        <h2>{ticket.title}</h2>
        <div className="tasks-controls -ml-[8px] mt-3 mb-0 mr-0 flex flex-wrap items-center gap-2">
          <Select label="status" value={ticket.status} options={statusOptions} fit onValueChange={(status) => void patch({ status: status as Status })} />
          <Select label="priority" value={ticket.priority} options={priorityOptions} fit onValueChange={(priority) => void patch({ priority: priority as Priority })} />
        </div>
        {(ticket.arc || ticket.labels.length > 0) && (
          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-2xs text-muted">
            {ticket.arc && <Link className="max-w-full box-border text-muted no-underline wrap-anywhere pointer-coarse:py-[calc((var(--spacing-target-coarse)-18px)/2)] hover:text-fg hover:underline" to={`/tasks?view=projects&id=${encodeURIComponent(ticket.project.key)}&arc=${ticket.arc.id}`}>{ticket.arc.title}</Link>}
            {ticket.labels.map((label) => <Link key={label} className="text-muted no-underline whitespace-nowrap pointer-coarse:py-[calc((var(--spacing-target-coarse)-18px)/2)] hover:text-fg hover:underline" to={`/tasks?view=tickets&label=${encodeURIComponent(label)}`}>#{label}</Link>)}
          </div>
        )}
        {writes.conflict && <Conflict what="ticket" editing={false} onReload={reloadCurrent} />}
        <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{writes.error}</p>
        <TicketDescription body={ticket.body} />
        {ticket.links.length > 0 && (
          <ul className="mt-[16px] mb-0 mx-0 pl-[20px] wrap-anywhere [&>li+li]:mt-[.2rem]">
            {ticket.links.map(({ url, title }) => <li key={url}><a href={url} target={url.startsWith('/') ? undefined : '_blank'} rel="noreferrer">{title || url}</a></li>)}
          </ul>
        )}
        <Audit value={ticket} />
        <Actions>
          <Button ref={editButton} type="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</Button>
          <Button className="danger" busy={writes.busy}
            onClick={() => void writes.run(async () => onDeleted(await moveToTrash(`${ticketPath(ticket.key)}?version=${ticket.version}`)), `move ${ticket.key} to trash`)}>{writes.busy ? 'moving to trash…' : 'move to trash'}</Button>
        </Actions>
      </>}
      {!deleted && <Comments ticket={ticket} onAdded={() => { notifyDraftScope(); void reload() }} />}
    </div>
  )
}

const inFlightComments = new Set<string>()
const commentRefreshers = new Map<string, (comment: Comment, version: number) => void>()
const commentRetryMessage = 'could not confirm whether this comment was saved. check the connection and retry.'

type CommentPostOutcome =
  | { kind: 'confirmed'; comment: Comment; ticketVersion: number }
  | { kind: 'refused'; error: string }
  | { kind: 'uncertain' }

async function postCommentOnce(ticketKey: string, item: Pick<Sent, 'key' | 'body'>): Promise<CommentPostOutcome> {
  try {
    const added = await request<{ comment: Comment; ticket_version: number }>(
      'POST',
      `${ticketPath(ticketKey)}/comments`,
      isCommentAdded,
      { body: item.body },
      undefined,
      { 'Idempotency-Key': item.key },
    )
    requireSaved(!!added?.comment.id && added.ticket_version > 0 && added.comment.body === item.body)
    return { kind: 'confirmed', comment: added.comment, ticketVersion: added.ticket_version }
  } catch (error) {
    if (error instanceof ApiError && isWriteRefusal(error.status)) {
      return {
        kind: 'refused',
        error: error.status === 404
          ? `${ticketKey} was moved to trash. copy your comment, or restore it from trash to add it.`
          : failure(error),
      }
    }
    return { kind: 'uncertain' }
  }
}

function settleCommentOutcome(
  ticketKey: string,
  outcome: CommentPostOutcome,
  handle: SentHandle,
  notify: () => void,
): 'settled' | 'uncertain' {
  if (outcome.kind === 'confirmed') {
    // Reload the complete thread; never publish a one-comment prefix after a failed read.
    handle.confirm(outcome.comment.id)
    notify()
    commentRefreshers.get(ticketKey)?.(outcome.comment, outcome.ticketVersion)
    return 'settled'
  }
  if (outcome.kind === 'refused') {
    handle.fail(outcome.error)
    notify()
    return 'settled'
  }
  if (pageLeaving()) {
    handle.unknown()
    return 'settled'
  }
  return 'uncertain'
}

function Comments({ ticket, onAdded }: { ticket: Ticket; onAdded: (version: number) => void }) {
  const [comments, setComments] = useState<Comment[] | { error: string }>()
  // Comments already confirmed by a 201 POST response, held briefly until the server list read includes them.
  const [confirmed, setConfirmed] = useState<Comment[]>([])
  const textarea = useRef<HTMLTextAreaElement>(null)
  // The draft owns the field text and every sent comment the server has not confirmed yet.
  const draft = useCommentDraft(ticket.key)
  const notifyDraftScope = useNotifyTaskDraftScope()
  const currentTicket = useRef({ key: ticket.key, version: ticket.version, onAdded })
  currentTicket.current = { key: ticket.key, version: ticket.version, onAdded }
  const [refresh, setRefresh] = useState(0)

  useEffect(() => {
    setConfirmed([])
    const key = ticket.key
    const onConfirmed = (comment: Comment, version: number) => {
      setConfirmed((current) => current.some(({ id }) => id === comment.id) ? current : [...current, comment])
      if (version <= currentTicket.current.version) setRefresh(count => count + 1)
      currentTicket.current.onAdded(version)
    }
    commentRefreshers.set(key, onConfirmed)
    return () => {
      if (commentRefreshers.get(key) === onConfirmed) commentRefreshers.delete(key)
    }
  }, [ticket.key])

  useRegisterCommentOutbox(draft.slotDirty, {
    hasPendingSends: () => draft.outbox.length > 0,
    hasEditableDraft: () => !!draft.body,
    discardEditable: () => { draft.discardText(); notifyDraftScope() },
  })

  function dispatch(item: Pick<Sent, 'id' | 'key' | 'body'>, handle: SentHandle, autoReplay: boolean) {
    const ticketKey = ticket.key
    const flightKey = `${ticketKey}:${item.key}`
    if (inFlightComments.has(flightKey)) return
    inFlightComments.add(flightKey)
    const run = async () => {
      const first = await postCommentOnce(ticketKey, item)
      if (settleCommentOutcome(ticketKey, first, handle, notifyDraftScope) === 'settled') return
      if (autoReplay) {
        handle.checking()
        notifyDraftScope()
        if (commentRefreshers.has(ticketKey)) setRefresh(count => count + 1)
        const replay = await postCommentOnce(ticketKey, item)
        if (settleCommentOutcome(ticketKey, replay, handle, notifyDraftScope) === 'settled') return
      }
      handle.retryLater(commentRetryMessage)
      notifyDraftScope()
    }
    void run().finally(() => { inFlightComments.delete(flightKey) })
  }

  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      const items: Comment[] = []
      const ids = new Set<string>()
      const encoder = new TextEncoder()
      let bytes = encoder.encode(ticket.body).length
      const limit = 50
      let total: number | undefined
      for (;;) {
        const offset = items.length
        const page = await get<Page<Comment>>(`${ticketPath(ticket.key)}/comments?limit=${limit}&offset=${offset}`, isPage(isComment), controller.signal)
        if (page.total > 2000) throw new Error('conversation is too large to display safely.')
        if ((total !== undefined && total !== page.total) || page.offset !== offset || page.items.length > limit ||
            offset + page.items.length > page.total || (!page.items.length && offset < page.total)) throw new Error('conversation changed while loading. reload the ticket to try again.')
        total = page.total
        for (const comment of page.items) {
          if (ids.has(comment.id)) throw new Error('conversation changed while loading. reload the ticket to try again.')
          ids.add(comment.id)
          bytes += encoder.encode(comment.body).length
          if (bytes > 2 * 1024 ** 2) throw new Error('conversation is too large to display safely.')
          items.push(comment)
        }
        if (items.length === page.total) return items
      }
    }
    void load().then(items => {
      if (!controller.signal.aborted) {
        setComments(items)
        setConfirmed(current => current.filter(({ id }) => !items.some(item => item.id === id)))
      }
    }, error => {
      if (!controller.signal.aborted) setComments({ error: failure(error) })
    })
    return () => controller.abort()
    // A new version (a save, a comment, "reload current") can come with comments from elsewhere.
  }, [ticket.key, ticket.version, refresh])

  // Settle any sends restored from an earlier page load by replaying their exact Idempotency-Key.
  useEffect(() => {
    for (const item of draft.outbox) {
      if (!inFlightComments.has(`${ticket.key}:${item.key}`) && isOrphanSend(item)) {
        dispatch(item, draft.beginCheck(item.id), false)
      }
    }
  }, [ticket.key, draft.outbox])

  function add(event: FormEvent) {
    event.preventDefault()
    const body = draft.body
    if (!body.trim()) return
    const sent = draft.send(Array.isArray(comments) ? comments.map(({ id }) => id) : [])
    // The textarea keeps focus, ready for the next comment, also when the button was clicked.
    textarea.current?.focus()
    if (!sent) return
    dispatch(sent, sent, true)
  }

  const activePending = draft.outbox.filter((item) => item.state !== 'retry')
  const retryPending = draft.outbox.filter((item) => item.state === 'retry')
  const listedComments = Array.isArray(comments)
    ? [...comments, ...confirmed.filter(({ id }) => !comments.some(item => item.id === id))]
    : null
  const visiblePending = [
    ...(Array.isArray(comments) ? unconfirmed(activePending, comments) : activePending),
    ...retryPending,
  ].sort((a, b) => a.id - b.id)

  return (
    <section className="tasks-comments mt-[2rem]" aria-label="comments">
      <h3>comments</h3>
      {comments === undefined ? <p className="text-muted" role="status">loading…</p>
        : 'error' in comments ? <Note tone="danger" role="alert">{comments.error}</Note>
        : listedComments!.map((comment) => <TicketComment key={comment.id} comment={comment} className="max-w-reading border-l-2 border-line-strong pl-3" />)}
      {visiblePending.map((comment) => (
        <article key={comment.id} className="comment sending mt-4 max-w-reading border-l-2 border-line-strong pl-3">
          <p className={`${metaStyle} m-0 text-[.9em] flex flex-wrap items-center gap-2`} role="status">
            <span>{sendStatus(comment)}</span>
            {comment.state === 'retry' && (
              <Button type="button" className="ghost" onClick={() => dispatch(comment, draft.beginCheck(comment.id), false)}>
                retry
              </Button>
            )}
          </p>
          <Markdown text={comment.body} />
        </article>
      ))}
      <form className="relative grid gap-[8px] mt-[16px] [&_:is(.button,.input,select)]:min-h-(--spacing-target-coarse) [&_:is(.button,.input,select)]:min-w-(--spacing-target-coarse)" onSubmit={add} onKeyDown={submitKey}>
        <label className="sr-only" htmlFor={`comment-${ticket.id}`}>comment</label>
        <textarea ref={textarea} id={`comment-${ticket.id}`} data-primitive="" className="input box-border min-h-(--spacing-target-coarse) min-w-(--spacing-target-coarse) rounded-control border border-line-control bg-canvas p-[8px] font-mono text-base text-fg placeholder:text-muted [@media(max-width:700px)]:text-input-touch pointer-coarse:text-input-touch focus-visible:[outline:var(--focus-ring-width)_solid_var(--color-fg)] focus-visible:outline-offset-(--focus-ring-offset)" rows={3} required placeholder="add a comment (markdown)" value={draft.body} onChange={(event) => draft.change(event.target.value)} />
        <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{draft.error}</p>
        <div className="flex items-center gap-3"><Button type="submit" disabled={!draft.body.trim()}>comment</Button>
          {draft.body && <Button type="button" className="ghost" onClick={() => { draft.discardText(); notifyDraftScope() }}>discard draft</Button>}</div>
      </form>
    </section>
  )
}

export function DocPanel({ docId, item, onChanged, onDeleted }: { docId: string; item?: Doc; onChanged: () => void; onDeleted: (entry: TrashEntry) => void }) {
  const [loadedDoc, setDoc, reload, seen, , checkGone] = useResource<Doc>(docPath(docId), isDoc, item)
  const [mode, setMode, editButton, landOnEdit] = useEditMode<'view' | 'edit'>(() => hasTaskDraft('doc', docId) ? 'edit' : 'view')
  // A doc trashed elsewhere while its form is open keeps the form, so the draft is never lost.
  const last = useRef<Doc>(null)
  if (ready(loadedDoc)) last.current = loadedDoc
  const deleted = loadedDoc === 'gone' && mode === 'edit' && !!last.current
  const doc = deleted ? last.current! : loadedDoc
  // Trash finds a doc by its title (else by the project in the route).
  const params = useUrlParams()
  const title = useRef(item?.title)
  if (ready(doc)) title.current = doc.title
  const trashQuery = title.current ?? params.get('project') ?? ''
  const mounted = useMounted()
  const writes = useWrites('doc', () => { if (mounted.current) setDoc('gone') }, trashQuery)
  useTaskChangeListener((event) => {
    if (event.kind === 'reset') {
      if (mode === 'edit' && loadedDoc !== 'gone') void checkGone()
      else void reload()
      return
    }
    const docChange = event.changes.find((change) => change.entity_type === 'doc' && change.entity_id === docId)
    const projectId = last.current?.project.id
    const projectGone = !!projectId && event.changes.some((change) => change.entity_type === 'project' && change.entity_id === projectId && isGoneChange(change))
    if ((docChange && isGoneChange(docChange)) || projectGone) {
      setDoc('gone')
      return
    }
    if (docChange?.op === 'restore') {
      void reload()
      return
    }
    if (docChange?.op === 'update' && mode !== 'edit') void reload()
  })
  if (!ready(doc)) return <Loading value={doc} what="this doc" q={trashQuery} seen={seen} keyed={false}
    restoreLabel={title.current ? undefined : trashQuery ? `check ${trashQuery} in trash` : 'open trash'} />

  const reloadCurrent = () => void reload().then((fresh) => {
    if (!fresh) return
    if (mode === 'edit') writes.setConflict('reloaded')
    else { writes.reset(); landOnEdit() }
  })

  return (
    <div className={panelStyle}>
      <p className="event-kind mb-2 mt-0 flex items-center gap-2 font-mono text-2xs font-medium text-muted"><Glyph name="text" />doc in <Link to={`/tasks?view=docs&project=${encodeURIComponent(doc.project.key)}`}>{doc.project.name}</Link></p>
      {mode === 'edit' ? <>
        {writes.conflict && <Conflict what="doc" editing reloaded={writes.conflict === 'reloaded'} onReload={reloadCurrent}>
          <CurrentVersion title={doc.title} body={doc.body} />
        </Conflict>}
        <DocForm doc={doc} busy={writes.busy} gone={deleted} error={writes.error} formRef={writes.form} onCancel={() => { writes.reset(); setMode('view') }}
          onSubmit={(fields, clear) => writes.run(async () => {
            const saved = await request<Doc>('PATCH', docPath(doc.id), isDoc, { updated_at: doc.updated_at, ...fields })
            requireSaved(saved?.id === doc.id)
            clear()
            if (!mounted.current) return
            setDoc(saved)
            setMode('view')
            onChanged()
          }, `save doc “${doc.title}”`)} />
        {deleted && <Note tone="warn" className={conflictStyle} role="status"><p>this doc was moved to trash elsewhere, so it cannot be saved. your draft stays in the form: <RestoreFromTrash q={trashQuery} /> to save it, or copy it into a new doc.</p></Note>}
      </> : <>
        <h2>{doc.title}</h2>
        <Audit value={doc} />
        {doc.body ? <Markdown text={doc.body} /> : <p className="text-muted mt-[1.25rem] mb-0 mx-0">this doc is empty.</p>}
        {writes.conflict && <Conflict what="doc" editing={false} onReload={reloadCurrent} />}
        <p className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden" role="alert">{writes.error}</p>
        <Actions>
          <Button ref={editButton} type="button" onClick={() => { writes.reset(); setMode('edit') }}>edit</Button>
          <Button className="danger" busy={writes.busy}
            onClick={() => void writes.run(async () => onDeleted(await moveToTrash(`${docPath(doc.id)}?${new URLSearchParams({ updated_at: doc.updated_at })}`)), `move doc “${doc.title}” to trash`)}>{writes.busy ? 'moving to trash…' : 'move to trash'}</Button>
        </Actions>
      </>}
    </div>
  )
}
