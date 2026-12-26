import { useAgentContextRef } from '../AgentContextRef'
import { CaptureUpdateAction, Excalidraw, FONT_FAMILY, restoreElements } from '@excalidraw/excalidraw'
import type { Collaborator, ExcalidrawImperativeAPI, ExcalidrawProps, SocketId } from '@excalidraw/excalidraw/types'
import type { ExcalidrawElement } from '@excalidraw/excalidraw/element/types'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { createPortal } from 'react-dom'
import { Link, useNavigate, useParams } from 'react-router'
import { boardBlockedChords, shortcuts } from '../shortcuts'
import { classifyScene, elbowNotice, imageNotice, invalidSceneNotice, linkNotice } from '../boardScene'
import { Dialog, openDialog } from '../Dialog'
import { ListMore, ListRows } from '../ListDetail'
import { NameField, buttonStyle, composing, Button, Icon, Note, PageState, StatusBadge } from '../ui'
import { BoardFailure, renderPng, type Change } from './boardApi'
import { BoardSession } from './boardSession'
import { boardTrashPath, moveBoardToTrash } from './boardTrash'
import { notice } from '../notice'
import { BOARD_FONT_FAMILY } from '../boardFontFamily'
import displayFont from '../assets/fonts/NotoSans-Regular-v2.015.woff2'
import './board.css'

Object.assign(FONT_FAMILY, { 'Noto Sans': BOARD_FONT_FAMILY })
// The WOFF2 copy has the pinned TTF's outlines (scripts/board-display-font.sh); export keeps the TTF.
// Load it with the route chunk, not after the first render.
const font = new FontFace('Noto Sans', `url(${displayFont}) format('woff2')`)
document.fonts.add(font)
void font.load().catch(() => {})
const canvasActions = { changeViewBackgroundColor: false, clearCanvas: false, loadScene: false, saveToActiveFile: false, export: false, saveAsImage: false, toggleTheme: false, toggleHyperlink: false } as NonNullable<NonNullable<ExcalidrawProps['UIOptions']>['canvasActions']>
const editorOptions = { tools: { image: false }, canvasActions } as const
const sceneDropNotice = 'drop text to add it; paste scenes or use the Library instead'
const spreadsheetNotice = 'spreadsheet paste is not supported on this board'
const blockedNotices = new Set([linkNotice, imageNotice, elbowNotice, invalidSceneNotice, sceneDropNotice, spreadsheetNotice, ...boardBlockedChords.map(chord => chord.feedback)])
const blockedNoticeDuration = 6000

function transferIssue(data: DataTransfer | null | undefined) {
  if (!data) return
  if (data.files.length || [...data.items].some(item => item.kind === 'file') || data.types.some(type => type.startsWith('image/'))) return imageNotice
  const text = data.getData('text/plain').trim()
  if (/^<svg\b/i.test(text)) return imageNotice
  if (data.getData('text/uri-list').split(/\r?\n/).some(line => line.trim() && !line.trimStart().startsWith('#'))) return linkNotice
  const html = data.getData('text/html')
  if (html) {
    const template = document.createElement('template')
    template.innerHTML = html
    if (template.content.querySelector('img[src], svg, picture')) return imageNotice
    if (template.content.querySelector('a[href]')) return linkNotice
  }
}

const TITLE_LIMIT = 200 // the board service's limit, counted in characters like Python's len()
// The service strips Unicode White_Space (pydantic), which differs from String.trim() on U+0085 and U+FEFF.
const trimTitle = (name: string) => name.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, '')

// Inline rename: Enter or a press anywhere else saves, Escape cancels. The title updates at once and rolls back on
// failure. A failed or invalid name is never lost: a press outside an invalid field closes it, and the field opens
// with that name again. Errors show in `notices`, below the header and any recovery banner, and let presses through.
function BoardTitle({ title, rename, notices, editable }: { title: string; editable: boolean; rename: (title: string) => Promise<void>; notices: HTMLElement | null }) {
  const [draft, setDraft] = useState<string | null>(null)
  const [tried, setTried] = useState(false)
  const [failure, setFailure] = useState<string | null>(null)
  const kept = useRef<string | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const field = useRef<HTMLTextAreaElement>(null)
  const refocus = useRef(false)
  const editing = useRef(false)
  const closedByPress = useRef(false)
  const open = draft !== null
  useLayoutEffect(() => { if (!open && refocus.current) { refocus.current = false; trigger.current?.focus() } }, [open])
  // Excalidraw keeps focus on a canvas press (touch above all), so any press outside the field leaves it. Any press
  // dismisses a failure; the press still reaches what is under the message. WebKit touch can send the click of the
  // press that closed the field to the title button that replaces it; that click must not reopen the field.
  useEffect(() => {
    if (!open && !failure) return
    const press = (event: PointerEvent) => {
      const target = event.target instanceof Element ? event.target : null
      if (open) {
        if (field.current?.contains(target)) return
        closedByPress.current = true
        // Cleared after this press's own click (bubble, so the title button still sees the flag). When no click follows
        // (a drag, a touch the canvas cancels), the next press or key clears it, or the click window after the press ends.
        let timer = 0
        const done = new AbortController()
        const reset = () => { closedByPress.current = false; window.clearTimeout(timer); done.abort() }
        const ended = () => { timer = window.setTimeout(reset, 400) }
        const early = { capture: true, signal: done.signal }
        window.addEventListener('click', reset, { signal: done.signal })
        window.addEventListener('pointerdown', reset, early)
        window.addEventListener('keydown', reset, early)
        window.addEventListener('pointerup', ended, early)
        window.addEventListener('pointercancel', ended, early)
        field.current?.blur()
      } else setFailure(null)
    }
    document.addEventListener('pointerdown', press, true)
    return () => document.removeEventListener('pointerdown', press, true)
  }, [open, failure])
  const length = draft === null ? 0 : [...trimTitle(draft)].length
  const valid = length > 0 && length <= TITLE_LIMIT
  const invalid = draft !== null && (length > TITLE_LIMIT || (tried && !length))
  const message = invalid ? (length ? `a name can have up to ${TITLE_LIMIT} characters; this one has ${length}. shorten it to save.` : 'a board needs a name.')
    : !failure ? null
    : `the name was not saved (${failure}). select the title to try again.`
  const close = (focusTitle: boolean) => { editing.current = false; refocus.current = focusTitle; setTried(false); setDraft(null) }
  const save = (focusTitle: boolean) => {
    if (!editable || !editing.current || draft === null) return
    if (!valid) { setTried(true); return }
    const next = trimTitle(draft)
    kept.current = null
    close(focusTitle)
    if (next !== title) rename(next).catch(e => {
      kept.current = next
      setFailure(e instanceof BoardFailure ? e.message.replace(/\.$/, '') : 'no connection')
    })
  }
  const leave = () => {
    if (!editing.current || draft === null) return
    if (editable && valid) save(false)
    else { kept.current = draft; close(false) }
  }
  const error = message && notices && createPortal(<p id="board-title-error" className="pointer-events-none absolute top-[4px] left-[12px] m-0 box-border max-w-[min(48ch,calc(100%-24px))] border border-solid border-[var(--color-line-control)] rounded-[var(--radius-control)] bg-canvas px-[8px] py-[4px] font-mono text-2xs text-danger [@media(width<=700px)]:top-[76px] [@media(width<=700px)]:left-[8px] [@media(width<=700px)]:max-w-[calc(100%-16px)]" role="alert">{message}</p>, notices)
  if (draft !== null) return <><h1 className="m-0 flex min-w-0 text-sm/[17px]" aria-label={title}><NameField ref={field} className="board-title-input w-[min(100%,40ch)] min-h-target-pointer max-[700px]:min-h-target-coarse pointer-coarse:min-h-target-coarse px-[10px] focus-visible:-outline-offset-[1px] pointer-coarse:text-input-touch" aria-label="board title" autoFocus readOnly={!editable} value={draft}
    aria-invalid={invalid || undefined} aria-describedby={message ? 'board-title-error' : undefined}
    onFocus={event => event.currentTarget.select()} onChange={event => setDraft(event.target.value)} onBlur={leave}
    onKeyDown={event => {
      if (composing(event) || (event.key !== 'Enter' && event.key !== 'Escape')) return
      event.preventDefault()
      event.stopPropagation()
      if (event.key === 'Enter') save(true)
      else { kept.current = null; close(true) }
    }} /></h1>{error}</>
  return <><h1 className="m-0 flex min-w-0 text-sm/[17px]" aria-label={title}><Button ref={trigger} disabled={!editable} className="ghost flex h-auto! min-w-target-pointer min-h-target-pointer max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-w-full gap-1.5 py-2 text-left text-fg focus-visible:-outline-offset-[2px] [@media(hover:hover)]:hover:bg-selected [&>.icon]:hidden [&>.icon]:size-[14px] [&>.icon]:text-muted pointer-coarse:[&>.icon]:block" title={title} aria-label="rename board"
    aria-describedby={message ? 'board-title-error' : undefined}
    onClick={() => { if (closedByPress.current) return; editing.current = true; setFailure(null); setTried(kept.current !== null); setDraft(kept.current ?? title) }}><span className="min-w-0 wrap-anywhere font-mono text-md font-normal">{title}</span><Icon name="edit" /></Button></h1>{error}</>
}

export function Component() {
  const { id = '' } = useParams()
  // A navigation to the open board keeps its session and unsaved edits. Only an undo of this board's own trash starts a
  // new one, also when it comes before /board opens.
  const [reopened, setReopened] = useState({ id: '', generation: 0 })
  const generation = reopened.id === id ? reopened.generation : 0
  const reopen = () => setReopened(current => ({ id, generation: current.id === id ? current.generation + 1 : 1 }))
  return <BoardEditor key={`${id}:${generation}`} id={id} reopen={reopen} />
}
function useDark() {
  const [query] = useState(() => window.matchMedia('(prefers-color-scheme: dark)'))
  return useSyncExternalStore(callback => { query.addEventListener('change', callback); return () => query.removeEventListener('change', callback) }, () => query.matches)
}
const touchedShown = 4
type Scene = { byId: Map<string, ExcalidrawElement>; labels: Map<string, string> }
// One pass per render: elements by id, and each container's bound text.
function sceneIndex(elements: readonly ExcalidrawElement[]): Scene {
  const byId = new Map(elements.map(e => [e.id, e]))
  const labels = new Map(elements.flatMap(e => e.type === 'text' && e.containerId && !e.isDeleted ? [[e.containerId, e.text] as const] : []))
  return { byId, labels }
}
// An element's kind and, for text or a labelled shape, its first words.
function elementLabel(element: ExcalidrawElement, scene: Scene) {
  const text = element.type === 'text' ? element.text : scene.labels.get(element.id) ?? ''
  const words = text.replace(/\s+/g, ' ').trim()
  const quoted = words.length > 24 ? `"${words.slice(0, 23)}…"` : words && `"${words}"`
  return [element.type, quoted, element.isDeleted && '(deleted)'].filter(Boolean).join(' ')
}
function Touched({ ids, scene, show }: { ids: string[]; scene: Scene; show: (id: string) => void }) {
  const known = ids.flatMap(id => scene.byId.get(id) ?? [])
  const gone = ids.length - known.length
  const rest = Math.max(0, known.length - touchedShown) + gone
  const more = rest > 0 && (known.length ? `+${rest} more` : `${rest} removed ${rest === 1 ? 'element' : 'elements'}`)
  return <p className="mt-[4px] mb-[16px] flex flex-wrap items-center gap-x-[16px] gap-y-[24px] text-muted">
    {known.slice(0, touchedShown).map(element => element.isDeleted
      ? <span key={element.id}>{elementLabel(element, scene)}</span>
      : <button type="button" className="min-h-target-coarse bg-transparent px-[.35rem] py-3 text-muted [font:inherit] underline decoration-line-strong underline-offset-[.2em] cursor-pointer touch-manipulation hover:enabled:text-fg hover:enabled:decoration-current active:enabled:text-fg disabled:no-underline disabled:cursor-progress" key={element.id} title="show on board" onClick={() => show(element.id)}>{elementLabel(element, scene)}</button>)}
    {more && <span>{more}</span>}
  </p>
}
function Revisions({ changes }: { changes: Change[] }) {
  return <ul className="board-revisions m-0 max-h-[9rem] overflow-auto ps-[1.35em] wrap-anywhere">{changes.map(change => <li key={change.id}><code>{change.id}</code> · revision {change.expected_revision ?? 'absent'} → {change.current_revision ?? 'absent'}</li>)}</ul>
}
function BoardEditor({ id, reopen }: { id: string; reopen: () => void }) {
  const [session] = useState(() => new BoardSession(id, restoreElements))
  const view = useSyncExternalStore(session.subscribe, session.getSnapshot)
  const editable = view.transport === 'live'
  useAgentContextRef('board', view.ready && view.transport !== 'trashed' ? id : null, view.title)
  const dark = useDark()
  const [panel, setPanel] = useState<'history' | 'image' | null>(null)
  const [notices, setNotices] = useState<HTMLElement | null>(null)
  const editor = useRef<ExcalidrawImperativeAPI>(null)
  const dismissButton = useRef<HTMLButtonElement>(null)
  const feedbackOrigin = useRef<HTMLElement | null>(null)
  const blockedNotice = view.ready && !view.conflict.length && !view.dirty && view.issue &&
    view.transport !== 'resync' && view.transport !== 'disconnected' && blockedNotices.has(view.issue) ? view.issue : undefined
  const dismissBlockedNotice = useCallback(() => {
    const origin = feedbackOrigin.current
    // If focus stayed in the editor or moved elsewhere, leave it there.
    if (document.activeElement === dismissButton.current && origin?.isConnected) origin.focus({ preventScroll: true })
    session.dismiss()
  }, [session])
  useLayoutEffect(() => {
    if (!blockedNotice) return
    const active = document.activeElement
    if (active instanceof HTMLElement && active !== dismissButton.current) feedbackOrigin.current = active
    const timer = window.setTimeout(dismissBlockedNotice, blockedNoticeDuration)
    return () => window.clearTimeout(timer)
  }, [blockedNotice, dismissBlockedNotice])
  const [marks, setMarks] = useState<readonly ExcalidrawElement[]>([])
  const [zoom, setZoom] = useState(1)
  const [trashing, setTrashing] = useState(false)
  const navigate = useNavigate()
  const fitted = useRef(false)
  const attach = useCallback((api: ExcalidrawImperativeAPI) => { editor.current = api; session.attach({ getSceneElementsIncludingDeleted: api.getSceneElementsIncludingDeleted, replace: elements => api.updateScene({ elements, captureUpdate: CaptureUpdateAction.NEVER }) }) }, [session])
  useEffect(() => {
    session.openEditor()
    const leave = () => session.stop()
    const enter = session.openEditor
    window.addEventListener('pagehide', leave)
    window.addEventListener('pageshow', enter)
    return () => { window.removeEventListener('pagehide', leave); window.removeEventListener('pageshow', enter); session.stop() }
  }, [session])
  const initialData = useMemo(() => ({ elements: view.ready ? session.getInitial() : [] }), [session, view.ready])
  const changed = useCallback<NonNullable<ExcalidrawProps['onChange']>>((elements, state) => {
    if (!fitted.current && elements.some(e => !e.isDeleted) && state.width && state.height) {
      fitted.current = true
      editor.current?.scrollToContent(elements.filter(e => !e.isDeleted), { fitToViewport: true, maxZoom: 1, viewportZoomFactor: .85, animate: false })
    }
    setMarks(previous => previous.length === elements.length && previous.every((element, i) => element === elements[i]) ? previous : elements)
    setZoom(state.zoom.value)
    if (session.getSnapshot().transport === 'live') session.changed(elements, state)
  }, [session])
  useEffect(() => {
    const entries = view.peers.filter(peer => peer.connected).map((peer, i) => {
      const hue = (210 + i * 137) % 360
      const collaborator: Collaborator = {
        username: `${peer.actor.name} · ${peer.presence_id.slice(-4)}`,
        selectedElementIds: Object.fromEntries(peer.focus.map(id => [id, true])),
        color: { background: `hsl(${hue} 68% ${dark ? '25' : '87'}%)`, stroke: `hsl(${hue} 82% ${dark ? '76' : '33'}%)` },
      }
      return [peer.presence_id as SocketId, collaborator] as const
    })
    editor.current?.updateScene({ collaborators: new Map(entries), captureUpdate: CaptureUpdateAction.NEVER })
  }, [dark, view.peers, view.ready])
  // History items take focus (their undo button can be disabled), so a loaded older page moves focus to its first item.
  const historyList = useRef<HTMLOListElement>(null)
  const operations = useCallback(() => historyList.current?.querySelectorAll<HTMLElement>(':scope > li') ?? [], [])
  const changeZoom = (value: number) => editor.current?.updateScene({ appState: { zoom: { value: value as never } }, captureUpdate: CaptureUpdateAction.NEVER })
  const showElements = (ids: string[]) => {
    const api = editor.current
    const found = api?.getSceneElements().filter(e => ids.includes(e.id)) ?? []
    if (!api || !found.length) return
    api.updateScene({ appState: { selectedElementIds: Object.fromEntries(found.map(e => [e.id, true])) }, captureUpdate: CaptureUpdateAction.NEVER })
    api.scrollToContent(found, { animate: false })
  }
  // This tab's own move to trash ends its watch too; it stays on the editor until /board opens.
  if (view.transport === 'trashed' && !trashing) return <PageState title="board in trash" header={view.title || 'board'} role="alert"
    message={<>{view.title ? `${view.title} was` : 'this board was'} moved to trash, from another tab or by an agent.{view.dirty && ' your unsaved changes were not saved.'} restore it from trash to keep working.</>}
    action={<div className="actions flex flex-wrap items-center gap-1.5"><Link data-primitive="" data-ui="button" className={`${buttonStyle} button primary min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to={boardTrashPath}>open trash</Link><Link data-primitive="" data-ui="button" className={`${buttonStyle} button ghost min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} to="/board">all boards</Link></div>} />
  if (!view.ready) return view.transport === 'error' || view.transport === 'resync' || view.transport === 'disconnected'
    ? <main className="grid h-full w-full max-w-data mx-auto place-content-center justify-items-start p-0"><title>board · neenmachine</title><h1>board unavailable</h1><p role="alert">{view.issue ?? 'the board could not connect'}</p><Button className="min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse" onClick={session.openEditor}>retry</Button></main>
    : <main className="board-loading [.content:has(>&)]:overflow-hidden grid h-full w-full max-w-data mx-auto grid-rows-[52px_minmax(0,1fr)] gap-px bg-line-soft p-0" aria-label="loading board" aria-busy="true"><title>board · neenmachine</title><div className="bg-canvas bg-[linear-gradient(90deg,transparent,var(--color-hover),transparent)] bg-size-[35%_100%]" /><div className="bg-canvas" /></main>
  const close = () => { setPanel(null); session.showHistory(false) }
  // An open edit conflict holds unsaved edits that a save cannot send; trash waits until it is resolved.
  const conflicted = view.conflict.length > 0
  const moveToTrash = async () => {
    if (conflicted || !editable) return
    setTrashing(true)
    // Unsaved edits reach the server first, so undo brings them back.
    const saved = await session.flush() && session.getSnapshot().transport === 'live'
    if (!saved) notice.error('your changes could not be saved, so the board was not moved to trash.')
    if (!saved || !await moveBoardToTrash({ id, title: view.title }, () => navigate('/board'), () => { reopen(); navigate(`/board/${encodeURIComponent(id)}`) })) setTrashing(false)
  }
  const scene = panel === 'history' ? sceneIndex(marks) : null
  const olderMore = view.historyNext === null ? 'done' : view.historyLoading ? 'loading' : view.historyError?.older ? view.historyError.message : 'idle'
  return <main className="board-editor [.content:has(>&)]:overflow-hidden flex h-full w-full max-w-data mx-auto flex-col bg-canvas p-0 motion-reduce:[&_*]:duration-[0s]! motion-reduce:[&_*]:[animation-duration:0s]!" onKeyDownCapture={event => {
    if (!blockedNotice || event.key !== 'Escape' || (event.target !== dismissButton.current &&
      (event.target !== feedbackOrigin.current || !feedbackOrigin.current?.closest('.board-canvas')))) return
    event.preventDefault()
    event.stopPropagation()
    dismissBlockedNotice()
  }}>
    <title>{`${view.title} · board · neenmachine`}</title>
    <header className="z-[5] flex min-h-[52px] min-w-0 flex-none items-center gap-2 bg-toolbar pr-3 pl-[8px] [@media(width<=700px)]:grid [@media(width<=700px)]:grid-cols-[auto_minmax(0,1fr)] [@media(width<=700px)]:p-[8px]">
      <Link data-primitive="" data-ui="button" className={`${buttonStyle} button ghost min-h-target-pointer min-w-target-pointer flex-none [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse`} to="/board" aria-label="back to boards"><span aria-hidden="true">←</span><span className="[@media(width<=700px)]:hidden">boards</span></Link>
      <div className="board-title min-w-0 flex-1"><BoardTitle title={view.title} rename={session.rename} notices={notices} editable={editable} /><p className="m-0 mt-[2px] flex min-w-0 gap-[8px] pl-[11px] font-mono text-2xs tabular-nums text-muted pointer-coarse:[.board-title:has(.board-title-input)_>_&]:hidden" role="status"><span className={`board-connection ${view.transport} wrap-anywhere before:mr-[5px] before:mb-px before:inline-block before:size-[6px] before:rounded-[50%] ${view.transport === 'live' ? 'before:bg-positive' : view.transport === 'disconnected' ? 'before:bg-muted' : 'before:bg-warning'}`}>{view.transport === 'resync' ? 'refresh required' : view.transport}</span>{!editable && <span>read only</span>}<span>{view.saving ? 'saving…' : view.dirty ? 'draft unsaved' : `revision ${view.revision}`}</span></p></div>
      <div className="flex items-center gap-[8px] [@media(width<=700px)]:flex-wrap [@media(width<=700px)]:col-span-full [@media(width<=700px)]:justify-start">
        {view.peers.length > 0 && <details className="board-peers relative z-[5] font-mono text-2xs"><summary className="flex min-h-target-pointer min-w-target-pointer cursor-pointer items-center px-2 text-muted [@media(width<=700px)]:min-h-target-coarse [@media(width<=700px)]:min-w-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse">{view.peers.length} here</summary><ul className="absolute right-0 m-0 min-w-[190px] list-none border border-solid border-[var(--color-line-control)] rounded-[var(--radius-control)] bg-canvas p-[8px]">{view.peers.map(peer => <li className="p-[4px] wrap-anywhere" key={peer.presence_id}>{peer.actor.name} · {peer.presence_id.slice(-4)} · {peer.connected ? peer.status : 'reconnecting'}</li>)}</ul></details>}
        <Button className="min-h-target-pointer min-w-target-pointer [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" onClick={event => openDialog(event, () => { setPanel('history'); void session.showHistory(true) })}>history</Button>
        <Button className="min-h-target-pointer min-w-target-pointer [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" onClick={event => openDialog(event, () => setPanel('image'))}>view board image</Button>
        <Button className="danger [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" busy={trashing} disabled={!editable} aria-disabled={conflicted || undefined} aria-describedby={conflicted ? 'board-trash-blocked' : undefined} onClick={() => void moveToTrash()}>{trashing ? 'moving to trash…' : 'move to trash'}</Button>
        {conflicted && <span id="board-trash-blocked" className="font-mono text-2xs text-muted">resolve the conflict to move to trash</span>}
      </div>
    </header>
    {view.conflict.length > 0 ? <section className="flex flex-none items-center justify-between gap-[8px] border-b [border-bottom-style:solid] border-line-soft bg-canvas px-[12px] py-[8px] font-mono text-2xs [@media(width<=700px)]:flex-col [@media(width<=700px)]:items-start" aria-label="edit conflict">
      <div role="alert"><strong>changes overlap. your draft is kept.</strong><Revisions changes={view.conflict} /></div>
      <div className="flex items-center gap-[8px] [@media(width<=700px)]:flex-wrap [@media(width<=700px)]:justify-end">
        {view.deletedConflict && <p className="m-0 wrap-anywhere"><code>{view.deletedConflict}</code> was deleted</p>}
        <Button className="[@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" busy={view.saving} onClick={() => session.recover('current')}>use current board</Button>
        <Button className="[@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" busy={view.saving} disabled={!!view.deletedConflict || view.transport !== 'live'} onClick={() => session.recover('retry')}>retry my changes</Button>
        <Button className="[@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" busy={view.saving} title="discard unsaved board changes" onClick={() => session.recover('reload')}>reload and discard draft</Button>
      </div>
    </section> : (view.issue || view.transport === 'resync' || view.transport === 'disconnected') && <section className="flex flex-none items-center justify-between gap-[8px] border-b [border-bottom-style:solid] border-line-soft bg-canvas px-[12px] py-[8px] font-mono text-2xs [@media(width<=700px)]:flex-col [@media(width<=700px)]:items-start"><p className="m-0 wrap-anywhere" role="alert">{view.issue ?? 'live updates disconnected; draft stays here'}</p><div className="flex items-center gap-[8px] [@media(width<=700px)]:flex-wrap [@media(width<=700px)]:justify-end">{!editable || view.transport === 'resync' || view.transport === 'disconnected' ? <Button className="min-h-target-pointer min-w-target-pointer [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" onClick={session.reconnect}>reconnect</Button> : view.dirty ? <Button className="min-h-target-pointer min-w-target-pointer [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" onClick={session.retry}>retry</Button> : <Button className="min-h-target-pointer min-w-target-pointer [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" data-prevent-outside-click={blockedNotice ? true : undefined} ref={blockedNotice ? dismissButton : undefined} tabIndex={blockedNotice ? 0 : undefined} onClick={blockedNotice ? dismissBlockedNotice : session.dismiss}>dismiss</Button>}</div></section>}
    <div className="relative z-[6] h-0 flex-none" ref={setNotices} />
    {/* The page's landing: the shell focuses the editor in it once it mounts, so single-key tools work at once. */}
    <section className="board-canvas relative isolate min-h-0 flex-1 overflow-hidden bg-canvas" aria-label="board canvas" data-landing onPointerUpCapture={() => session.setGesture(false)} onPointerCancelCapture={() => session.setGesture(false)} onPointerLeave={() => session.point(null)} onClickCapture={event => {
      if (!(event.target instanceof Element)) return
      // Excalidraw 0.18.1 does not offer a public action veto for these controls.
      const linkMenu = event.target.closest('.context-menu [data-testid="hyperlink"]')
      const issue = linkMenu || event.target.closest('button[aria-label="Add link"]') ? linkNotice
        : event.target.closest('label:has([data-testid="elbow-arrow"])') ? elbowNotice : undefined
      if (!issue) return
      event.preventDefault(); event.stopPropagation()
      if (linkMenu) {
        editor.current?.updateScene({ appState: { contextMenu: null }, captureUpdate: CaptureUpdateAction.NEVER })
        event.currentTarget.querySelector<HTMLElement>('.excalidraw')?.focus({ preventScroll: true })
      }
      session.notice(issue)
    }} onKeyDownCapture={event => {
      if (!editable) return
      if (event.target instanceof HTMLElement && event.target.closest('textarea, input:not([type="radio"]), [contenteditable="true"]')) return
      const key = event.key.toLowerCase()
      const mod = event.metaKey || event.ctrlKey
      const save = mod && shortcuts.board.save.keys.includes(key)
      const blocked = boardBlockedChords.find(chord => Boolean(chord.mod) === mod &&
        (chord.alt || chord.shift !== undefined
          ? event.code === chord.code && event.altKey === Boolean(chord.alt) && (chord.shift === undefined || event.shiftKey === chord.shift)
          : key === chord.key.toLowerCase()))
      if (blocked || save) {
        event.preventDefault(); event.stopPropagation()
        if (blocked) session.notice(blocked.feedback)
        else session.retry()
      }
    }}>
      <Excalidraw excalidrawAPI={attach} initialData={initialData} onChange={changed} onPointerUpdate={({ button, pointer }) => { if (editable) { session.setGesture(button === 'down'); session.point({ x: pointer.x, y: pointer.y }) } }} viewModeEnabled={!editable} theme={dark ? 'dark' : 'light'} zenModeEnabled UIOptions={editorOptions} validateEmbeddable={() => false}
        onInsertScene={(elements, source) => {
          if (!editable) return false
          const result = classifyScene(elements, source)
          if (result.issue !== undefined) { session.notice(result.issue); return false }
          return result.elements
        }}
        onPaste={(data, event) => {
          if (!editable) return false
          const transfer = event?.clipboardData
          const issue = transferIssue(transfer) ?? (data.spreadsheet ? spreadsheetNotice : undefined) ??
            (event?.type === 'drop' && (data.elements || data.mixedContent || transfer?.types.includes('application/vnd.excalidrawlib+json'))
              ? (data.elements && classifyScene(data.elements).issue) || sceneDropNotice : undefined)
          if (issue) session.notice(issue)
          return !issue
        }} />
      {view.empty && <div className="pointer-events-none absolute inset-[45%_0_auto] text-center text-(length:--text-xs) text-muted">{editable ? 'empty canvas · choose a tool to start' : 'empty canvas'}</div>}
      <div className="board-zoom absolute bottom-[max(12px,env(safe-area-inset-bottom))] left-[14px] z-[4] flex bg-toolbar text-fg [@media(width<=700px)]:top-[8px] [@media(width<=700px)]:bottom-auto [@media(width<=700px)]:left-[8px]" aria-label="canvas zoom">
        <button className="min-h-[40px] min-w-target-pointer cursor-pointer touch-manipulation bg-transparent px-[6px] py-0 text-inherit [font:inherit] focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-fg focus-visible:-outline-offset-[2px] [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" aria-label="zoom out" onClick={() => changeZoom(Math.max(.1, zoom - .1))}>−</button>
        <button className="min-h-[40px] min-w-target-pointer cursor-pointer touch-manipulation bg-transparent px-[6px] py-0 text-inherit [font:inherit] focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-fg focus-visible:-outline-offset-[2px] [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" aria-label="reset zoom" onClick={() => changeZoom(1)}>{Math.round(zoom * 100)}%</button>
        <button className="min-h-[40px] min-w-target-pointer cursor-pointer touch-manipulation bg-transparent px-[6px] py-0 text-inherit [font:inherit] focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-fg focus-visible:-outline-offset-[2px] [@media(width<=700px)]:min-w-target-coarse [@media(width<=700px)]:min-h-target-coarse pointer-coarse:min-w-target-coarse pointer-coarse:min-h-target-coarse" aria-label="zoom in" onClick={() => changeZoom(Math.min(4, zoom + .1))}>+</button>
      </div>
      <MiniMap elements={marks} />
    </section>
    <Dialog open={panel === 'history'} onOpenChange={open => { if (!open) close() }} title="board history" closeLabel="close" className="board-history-sheet [@media(width>700px)]:inset-[0_0_0_auto] [@media(width>700px)]:m-0 [@media(width>700px)]:h-dvh [@media(width>700px)]:max-h-none [@media(width>700px)]:w-[320px] [@media(width>700px)]:border-y-0 [@media(width>700px)]:border-r-0 [@media(width>700px)]:border-l [&_.list-note]:px-0 [&_.list-note]:pt-[10px] [&_.list-note]:pb-0 motion-reduce:[&_*]:duration-[0s]! motion-reduce:[&_*]:[animation-duration:0s]!">
      {closeButton => <>
      {closeButton}
      {view.historyLoading && !view.history.length && <p role="status">loading operations…</p>}
      {view.historyError && !view.historyError.older && <Note tone="danger" role="alert">{view.historyError.message} <Button className="min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse" onClick={() => void session.loadHistory()}>retry</Button></Note>}
      {!view.historyLoading && !view.historyError && !view.history.length && <Note>no operations yet</Note>}
      <ol ref={historyList} className="board-history my-3 ms-1 list-none border-s border-line-strong p-0">{view.history.map(item => <li className="relative min-w-0 ps-4 pb-4 last:pb-0 before:absolute before:-start-1 before:top-2 before:size-[7px] before:bg-fg wrap-anywhere [scroll-margin:var(--focus-space)] [&_p:not(:has(.text-action))]:mt-[4px] [&_p:not(:has(.text-action))]:mb-[8px] [&_p]:text-muted" key={item.operation_id} tabIndex={-1}>
        <p className="m-0 flex flex-wrap items-center gap-2"><strong className="text-fg">{item.summary}</strong><StatusBadge>revision {item.board_revision}</StatusBadge></p><p>{item.actor.name} · <time dateTime={item.occurred_at}>{new Date(item.occurred_at).toLocaleString()}</time></p>
        {scene && item.touched_ids.length > 0 && <Touched ids={item.touched_ids} scene={scene} show={touched => showElements([touched])} />}
        {item.can_undo
          ? <Button busy={view.saving} disabled={view.dirty || view.transport !== 'live'} onClick={() => void session.undoOperation(item.operation_id)}>undo operation</Button>
          : <p>this operation can't be undone</p>}
        {view.undoFailure?.operation === item.operation_id && <div role="alert"><p>{view.undoFailure.message}</p><Revisions changes={view.undoFailure.changes} /><Button className="min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse" onClick={() => showElements(view.undoFailure!.changes.map(change => change.id))}>show current elements</Button><Button className="min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse" onClick={() => void session.loadHistory()}>refresh history</Button></div>}
      </li>)}</ol>
      <ListRows value={operations}>
        <ListMore label="older operations" onLoad={() => void session.loadHistory(true)}
          more={olderMore} />
      </ListRows>
      </>}
    </Dialog>
    <Dialog open={panel === 'image'} onOpenChange={open => { if (!open) close() }} title="board image" closeLabel="close" className="motion-reduce:[&_*]:duration-[0s]! motion-reduce:[&_*]:[animation-duration:0s]!">
      {closeButton => <>{closeButton}{panel === 'image' && <BoardImage id={id} revision={view.revision} live={view.transport === 'live'} />}</>}
    </Dialog>
  </main>
}
function BoardImage({ id, revision, live }: { id: string; revision: number; live: boolean }) {
  const [requested, setRequested] = useState(revision)
  const [image, setImage] = useState<{ revision: number; url: string }>()
  const [failure, setFailure] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (requested !== revision || !live) return
    const load = new AbortController()
    let url: string | undefined
    void renderPng(id, requested, load.signal).then(result => {
      if (load.signal.aborted) return
      url = URL.createObjectURL(result.blob)
      setImage({ revision: result.board_revision, url })
    }).catch(error => { if (!load.signal.aborted) setFailure(error instanceof Error ? error.message : 'could not render board image') })
    return () => { load.abort(); if (url) URL.revokeObjectURL(url) }
  }, [id, requested, revision, live, attempt])
  const stale = requested !== revision || !live
  const retry = () => { setRequested(revision); setImage(undefined); setFailure(''); setAttempt(a => a + 1) }
  if (stale || failure) return <><p role="alert">{stale ? 'board image is stale. load the current revision to continue.' : failure}</p><Button className="min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse" disabled={!live} onClick={retry}>load current image</Button></>
  if (!image || image.revision !== revision) return <p role="status">rendering revision {revision}…</p>
  return <><p>revision {revision}</p><img className="mb-[12px] block max-h-[65dvh] max-w-full object-contain" src={image.url} alt={`board at revision ${revision}`} /><a data-primitive="" data-ui="button" className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`} href={image.url} download={`${id}-r${revision}.png`}>download PNG</a></>
}
function MiniMap({ elements }: { elements: readonly ExcalidrawElement[] }) {
  const visible = elements.filter(e => !e.isDeleted)
  if (!visible.length) return null
  const minX = Math.min(...visible.map(e => e.x)), minY = Math.min(...visible.map(e => e.y))
  const maxX = Math.max(...visible.map(e => e.x + e.width)), maxY = Math.max(...visible.map(e => e.y + e.height))
  return <svg className="board-minimap pointer-events-none absolute top-[12px] right-[12px] z-[3] h-[76px] w-[112px] border border-solid border-[var(--color-line-control)] rounded-[var(--radius-control)] bg-canvas p-[5px] text-muted [@media(width<=700px)]:top-[8px] [@media(width<=700px)]:right-[8px] [@media(width<=700px)]:h-[60px] [@media(width<=700px)]:w-[88px]" viewBox={`${minX - 20} ${minY - 20} ${Math.max(1, maxX - minX) + 40} ${Math.max(1, maxY - minY) + 40}`} role="img" aria-label={`canvas minimap with ${visible.length} items`}>
    {visible.map(e => <rect className="fill-selected stroke-muted [vector-effect:non-scaling-stroke]" key={e.id} x={e.x} y={e.y} width={Math.max(2, e.width)} height={Math.max(2, e.height)} />)}
  </svg>
}
