import { CaptureUpdateAction, Excalidraw, FONT_FAMILY, restoreElements } from '@excalidraw/excalidraw'
import type { ExcalidrawImperativeAPI, ExcalidrawProps } from '@excalidraw/excalidraw/types'
import '@excalidraw/excalidraw/index.css'
import { type MouseEvent, type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useParams } from 'react-router'
import { isHumanElementType, semanticLabel, AGENT_ID_PREFIX } from '../boardScene'
import { Dialog, openDialog } from '../Dialog'
import type { BoardDocument, BoardTurnHistory, HistoryEvent, ReviewChange } from './boardApi'
import { type BoardView, createBoardSession, emptyBoardView } from './boardSession'
import { boardFont, BOARD_FONT_FAMILY } from '../boardFont'
import './board.css'

// The v1 picker stays unchanged; only compiled text uses the pinned face.
Object.assign(FONT_FAMILY, { 'Noto Sans': BOARD_FONT_FAMILY })
const compiledFont = new FontFace('Noto Sans', `url(${boardFont.href})`)
globalThis.document.fonts.add(compiledFont)

type BoardModal = 'history' | 'handoff' | 'take-back' | 'undo' | null
type BoardTab = 'change' | 'outline' | 'history'
const DISABLED_CANVAS_KEYS = new Set(['3', '4', '5', '6', '9', '0', 'd', 'o', 'a', 'l', 'e', 'f', 'k', 'h', 'q', '/'])
// Excalidraw's action registry accepts action names here, though 0.18.1 omits hyperlink from its CanvasActions type.
const CANVAS_ACTIONS = { loadScene: false, saveToActiveFile: false, export: false, saveAsImage: false, toggleTheme: false, hyperlink: false } as NonNullable<NonNullable<ExcalidrawProps['UIOptions']>['canvasActions']>
const activeToolAllowed = (type: string) => type === 'selection' || isHumanElementType(type)
const agent = (element: Record<string, unknown>) => String(element.id).startsWith(AGENT_ID_PREFIX)

export function Component() {
  const { id = '' } = useParams()
  return <BoardEditor key={id} id={id} />
}

function BoardEditor({ id }: { id: string }) {
  const [view, setView] = useState(emptyBoardView)
  const { document, scene, draft, save: saveState, failure, connection, notice, overlap, handingOff, history, historyLoading, historyFailure, action } = view
  const session = useRef<ReturnType<typeof createBoardSession>>(null)
  const [dialog, setDialog] = useState<BoardModal>(null)
  const [tab, setTab] = useState<BoardTab>('history')
  const [expandedTurns, setExpandedTurns] = useState<Set<string>>(() => new Set())
  const [focusedChanges, setFocusedChanges] = useState<string[]>([])
  const [selected, setSelected] = useState<string[]>([])
  const [zoom, setZoom] = useState(1)
  const api = useRef<ExcalidrawImperativeAPI>(null)
  const historyButton = useRef<HTMLButtonElement>(null)
  const [viewport, setViewport] = useState({ x: 0, y: 0, zoom: 1 })
  const activeScene = useRef<BoardView['scene'] | null>(null)
  const canvasSignature = useRef('')
  const appliedScene = useRef(scene)
  const fitted = useRef(false)
  const [fontReady, setFontReady] = useState(false)
  useEffect(() => { void compiledFont.load().then(() => setFontReady(true), () => setFontReady(true)) }, [])
  const minimap = [...draft, ...scene.filter(agent)]
  const review = history?.turns.find(turn => turn.state === 'waiting' || turn.state === 'active' || (turn.state === 'finished' && (turn.changes !== null || turn.undo_unavailable_reason !== null)))
  const reviewChanges = review?.changes ?? []
  const canonicalIds = useMemo(() => new Set(scene.filter(element => !agent(element)).map(element => element.id)), [scene])

  useEffect(() => {
    const owner = createBoardSession(id, setView)
    session.current = owner
    const visible = () => { if (globalThis.document.visibilityState === 'visible') owner.reconnect() }
    window.addEventListener('online', owner.reconnect); window.addEventListener('offline', owner.reconnect)
    globalThis.document.addEventListener('visibilitychange', visible)
    return () => {
      owner.dispose(); session.current = null
      window.removeEventListener('online', owner.reconnect); window.removeEventListener('offline', owner.reconnect)
      globalThis.document.removeEventListener('visibilitychange', visible)
    }
  }, [id])

  useLayoutEffect(() => {
    if (document?.turn.state !== 'human' && !dialog && globalThis.document.activeElement === globalThis.document.body) historyButton.current?.focus()
  }, [document?.turn.state, dialog])

  const initialData = useMemo(() => ({ elements: restoreElements(scene as never, null), appState: { viewBackgroundColor: '#ffffff' } }), [scene])
  const locked = useMemo(() => initialData.elements.filter(agent).map(element => ({ ...element })), [initialData])
  const captureApi = useCallback((next: ExcalidrawImperativeAPI) => { api.current = next }, [])
  useLayoutEffect(() => {
    if (appliedScene.current === scene || !api.current || !fontReady) return
    appliedScene.current = scene
    activeScene.current = null
    api.current.updateScene({ elements: initialData.elements, captureUpdate: CaptureUpdateAction.NEVER })
    api.current.history.clear()

  }, [initialData, scene, fontReady])

  const onCanvasChange: NonNullable<ExcalidrawProps['onChange']> = (elements, state) => {
    if (!fitted.current && fontReady && elements.length && state.width && state.height) {
      fitted.current = true
      const mobile = state.width <= 700
      api.current?.scrollToContent(elements.filter(e => !e.isDeleted), {
        fitToViewport: true, maxZoom: 1, viewportZoomFactor: .94, animate: false,
        canvasOffsets: mobile ? { top: 38, bottom: 110, left: 8, right: 8 } : { top: 64, bottom: 48, left: 48, right: 48 },
      })
    }
    if (!activeToolAllowed(state.activeTool.type)) api.current?.setActiveTool({ type: 'selection' })
    const admissible = (e: (typeof elements)[number]) => e.isDeleted || canonicalIds.has(e.id) || (isHumanElementType(e.type) && e.link == null && e.customData == null)
    const liveAgent = elements.filter(agent)
    // Excalidraw's context menu can unlock its own elements; compiled marks are never human edits.
    const agentChanged = liveAgent.length !== locked.length || liveAgent.some((e, i) => e.id !== locked[i].id || e.isDeleted || !e.locked || e.version !== locked[i].version || e.versionNonce !== locked[i].versionNonce)
    if (agentChanged || elements.some(e => !agent(e) && !admissible(e))) {
      api.current?.updateScene({ elements: [...elements.filter(e => !agent(e) && admissible(e)), ...locked.map(e => ({ ...e }))], captureUpdate: CaptureUpdateAction.NEVER })
      return
    }
    const key = elements.filter(e => !agent(e)).map(e => `${e.id}:${e.version}:${e.versionNonce}:${e.isDeleted}`).join('|')
    if (activeScene.current !== scene) { activeScene.current = scene; canvasSignature.current = key }
    if (key !== canvasSignature.current) { canvasSignature.current = key; session.current?.edit(elements) }
    if (state.zoom.value !== zoom) setZoom(state.zoom.value)
    const selectedIds = Object.keys(state.selectedElementIds).filter(key => state.selectedElementIds[key])
    if (selectedIds.join('|') !== selected.join('|')) setSelected(selectedIds)
    if ((overlap || focusedChanges.length) && (viewport.x !== state.scrollX || viewport.y !== state.scrollY || viewport.zoom !== state.zoom.value)) setViewport({ x: state.scrollX, y: state.scrollY, zoom: state.zoom.value })
  }

  function downloadDraft() {
    const elements = draft.filter(e => !e.isDeleted)
    const blob = new Blob([JSON.stringify({ version: document?.version, elements }, null, 2)], { type: 'application/json' })
    const link = globalThis.document.createElement('a'); link.href = URL.createObjectURL(blob); link.download = `${document?.title ?? 'board'}-local-drawing.json`; link.click(); URL.revokeObjectURL(link.href)
  }
  function openHistory(event: MouseEvent<HTMLButtonElement>, nextTab: BoardTab) {
    setTab(nextTab)
    openDialog(event, () => setDialog('history'))
  }
  function closeDialog() { setDialog(null) }
  function semanticElement(id: string) {
    return minimap.find(candidate => (candidate.customData as { board?: { semanticId?: string } } | undefined)?.board?.semanticId === id)
  }
  function focusSemantic(ids: string[]) {
    const elements = ids.map(semanticElement).filter((element): element is Record<string, unknown> => Boolean(element))
    const selectedElementIds = Object.fromEntries(elements.map(element => [String(element.id), true]))
    api.current?.updateScene({ appState: { selectedElementIds } as never })
    api.current?.scrollToContent(elements as never, { fitToViewport: true, viewportZoomFactor: .7, animate: false })
    setSelected(Object.keys(selectedElementIds)); setFocusedChanges(ids)
  }
  const focusedElements = focusedChanges.map(semanticElement).filter((element): element is Record<string, unknown> => Boolean(element))

  if (!document && !failure) return <main className="board-loading" aria-label="loading board"><div className="board-bar-skeleton" /><div className="board-canvas-skeleton" /></main>
  if (!document) return <main className="board-unavailable"><h1>board unavailable</h1><p role="alert">{failure}</p><button className="button" onClick={() => session.current?.reconnect()}>retry</button></main>

  const readOnly = document.turn.state !== 'human'
  const status = handingOff ? 'handing off…' : saveState === 'saved' ? `saved · version ${document.version}` : saveState === 'saving' ? 'saving…' : saveState === 'unsaved' ? 'unsaved' : 'save conflict'
  const connectionText = connection === 'live' ? 'live' : connection === 'offline' ? 'offline — changes are kept here' : connection === 'connecting' ? 'connecting to live updates…' : connection === 'resyncing' ? 'resyncing live updates…' : 'live updates disconnected — changes are kept here; reconnecting…'
  const selectedAgent = selected.some(value => value.startsWith(AGENT_ID_PREFIX))
  const selectedHuman = document.elements.find(element => selected.includes(element.id as string))

  return <main className="board-editor">
    <header className="board-bar">
      <div className="board-title"><h1 title={document.title}>{document.title}</h1><p aria-live="polite"><span>{status}</span><span className={`board-connection ${connection}`}>{connectionText}</span></p></div>
      <div className="board-actions">
        {document.turn.state === 'human' ? <button className="button primary" aria-disabled={handingOff || saveState === 'saving' || saveState === 'conflict'} onClick={event => { if (!handingOff && saveState !== 'saving' && saveState !== 'conflict') openDialog(event, () => setDialog('handoff')) }}>hand to agent</button> : <span className="board-turn">{document.turn.state === 'agent_waiting' ? 'waiting for agent' : `${document.turn.agent ?? 'agent'} is working`}</span>}
        <button ref={historyButton} className="button ghost" onClick={event => openHistory(event, 'history')}>history</button>
      </div>
    </header>
    {document.layout.warning && <p className="board-recovery" role="status">{document.layout.warning.detail} {document.layout.warning.recovery}</p>}
    {review && <section className="board-review" aria-label="latest agent review">
      {review.state === 'finished' ? <>
        <p><strong>{review.agent ?? 'agent'}</strong>{review.changes === null ? ' item diff unavailable' : <> changed {reviewChanges.length} {reviewChanges.length === 1 ? 'item' : 'items'} in {review.apply_count} {review.apply_count === 1 ? 'update' : 'updates'}</>}{review.summary ? <> · {review.summary}</> : null}</p>
        <div>{review.changes !== null && <button className="button ghost" onClick={event => { focusSemantic(reviewChanges.filter(change => change.status !== 'removed').map(change => change.id)); openHistory(event, 'change') }}>review change</button>}
          {review.can_undo ? <button className="button ghost" onClick={event => openDialog(event, () => setDialog('undo'))}>undo agent turn</button> : review.undo_unavailable_reason && <span>{review.undo_unavailable_reason}</span>}
        </div>
      </> : <>
        <p><strong>{review.state === 'waiting' ? 'waiting for an agent' : `${review.agent ?? 'agent'} is working`}</strong> · {review.apply_count} {review.apply_count === 1 ? 'update' : 'updates'} · {review.state === 'waiting' ? 'handed off' : 'started'} {when(review.claimed_at ?? review.created_at)}</p>
        {review.can_take_back && <div><button className="button ghost" onClick={event => openDialog(event, () => setDialog('take-back'))}>take back</button></div>}
      </>}
    </section>}
    {(failure || saveState === 'conflict' || connection === 'offline' || connection === 'reconnecting') && <div className="board-recovery" role={failure ? 'alert' : 'status'}><span>{failure || connectionText}{overlap?.length ? <> marks: <code>{overlap.join(', ')}</code>.</> : null}</span><div>{saveState === 'conflict' && <><button onClick={downloadDraft}>download local drawing</button><button onClick={() => void session.current?.reload()}>reload server version</button></>} {saveState === 'unsaved' && <button onClick={() => void session.current?.save()}>retry saving</button>} {(connection === 'offline' || connection === 'reconnecting' || failure.includes('resync')) && saveState !== 'conflict' && <button onClick={() => session.current?.retryNow()}>retry now</button>}</div></div>}
    <section className={`board-canvas ${readOnly ? 'read-only' : ''} ${focusedChanges.length ? 'change-focus' : ''}`} aria-label="board canvas" onPointerDownCapture={event => {
      if (focusedChanges.length) setFocusedChanges([])
      const editor = api.current
      if (editor && !activeToolAllowed(editor.getAppState().activeTool.type)) { event.stopPropagation(); editor.setActiveTool({ type: 'selection' }) }
    }} onPointerUp={event => {
      // Excalidraw focuses its container on pointer-down; the clicked canvas is the dialog opener.
      if (event.target instanceof HTMLCanvasElement && event.target.matches('canvas.interactive')) {
        event.target.tabIndex = -1
        event.target.focus({ preventScroll: true })
      }
    }} onDropCapture={event => { event.preventDefault(); event.stopPropagation() }} onKeyDownCapture={event => {
      if (event.target instanceof HTMLElement && event.target.closest('textarea, input:not([type="radio"]), [contenteditable="true"]')) return
      const key = event.key.toLowerCase()
      if (!(event.metaKey || event.ctrlKey || event.altKey) && DISABLED_CANVAS_KEYS.has(key)) { event.preventDefault(); event.stopPropagation() }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); event.stopPropagation(); void session.current?.save() }
    }}>
      <Excalidraw
        excalidrawAPI={captureApi}
        initialData={initialData}
        onChange={onCanvasChange}
        onPaste={data => !data.spreadsheet && !data.elements?.some(e => !isHumanElementType(e.type) || ('link' in e && e.link != null) || ('customData' in e && e.customData != null))}
        onPointerUpdate={({ button }) => session.current?.pointer(button === 'down')}
        autoFocus
        theme="light"
        viewModeEnabled={readOnly || handingOff}
        zenModeEnabled
        UIOptions={{ tools: { image: false }, canvasActions: CANVAS_ACTIONS }}
        validateEmbeddable={() => false}
      />
      <div className="board-zoom" aria-label="canvas zoom">
        <button aria-label="zoom out" onClick={() => api.current?.updateScene({ appState: { zoom: { value: Math.max(.1, zoom - .1) } } as never })}>−</button>
        <button aria-label="reset zoom" onClick={() => api.current?.updateScene({ appState: { zoom: { value: 1 } } as never })}>{Math.round(zoom * 100)}%</button>
        <button aria-label="zoom in" onClick={() => api.current?.updateScene({ appState: { zoom: { value: Math.min(4, zoom + .1) } } as never })}>+</button>
      </div>
      {overlap && document.layout.bounds && <svg className="board-reserved" aria-label="reserved agent region" role="img">
        <rect x={(document.layout.bounds.min_x - 64 + viewport.x) * viewport.zoom} y={(document.layout.bounds.min_y - 64 + viewport.y) * viewport.zoom}
          width={(document.layout.bounds.max_x - document.layout.bounds.min_x + 128) * viewport.zoom} height={(document.layout.bounds.max_y - document.layout.bounds.min_y + 128) * viewport.zoom} />
      </svg>}
      {focusedElements.length > 0 && <svg className="board-change-focus" aria-hidden="true">{focusedElements.map(element => <rect key={String(element.id)}
        x={(Number(element.x) + viewport.x) * viewport.zoom - 4} y={(Number(element.y) + viewport.y) * viewport.zoom - 4}
        width={Math.max(8, Number(element.width) * viewport.zoom + 8)} height={Math.max(8, Number(element.height) * viewport.zoom + 8)} />)}</svg>}
      <MiniMap elements={minimap} />
      {selectedAgent && <div className="board-lock-note" role="status">agent content · locked</div>}
    </section>
    <span className="sr-only" aria-live="polite">{notice}</span>
    {dialog && <Dialog open onOpenChange={closeDialog} className={`board-dialog ${dialog === 'history' ? 'board-history-sheet' : ''}`}
      title={dialog === 'handoff' ? 'hand to agent' : dialog === 'take-back' ? 'take back agent turn' : dialog === 'undo' ? 'undo agent turn' : 'board review and history'}
      initialFocus={dialog === 'history' ? 'first' : 'cancel'} busy={Boolean(action)} intent={dialog === 'take-back' || dialog === 'undo' ? 'danger' : 'default'}
      closeLabel={dialog === 'history' ? 'close history' : 'cancel'}
      description={dialog === 'handoff' ? <p>the board becomes read-only until the agent finishes.</p> : dialog === 'take-back' ? <p>all changes in the open turn will be restored to the handoff base.</p> : dialog === 'undo' ? <p>the latest finished agent turn will be restored to its handoff base. your drawing stays unchanged.</p> : undefined}>
      {(cancel, complete) => dialog === 'handoff' ? <div className="actions">
        {cancel}<button className="button primary" onClick={() => complete(() => { void session.current?.handoff() })}>hand to agent</button>
      </div> : dialog === 'take-back' || dialog === 'undo' ? <div className="actions">
        {cancel}<button className="button danger" disabled={Boolean(action)} onClick={() => {
          if (!review) return
          const request = dialog === 'take-back' ? session.current?.takeBack(review.turn_id) : session.current?.undo(review.turn_id)
          void request?.then(closeDialog)
        }}>{action ? 'working…' : dialog === 'take-back' ? 'take back turn' : 'undo agent turn'}</button>
      </div> : <BoardHistoryPanel document={document} history={history} review={review} changes={reviewChanges} tab={tab} setTab={setTab}
        selectedAgent={selectedAgent} selectedHuman={selectedHuman} selectedSemanticIds={new Set(selected.map(id => {
          const element = minimap.find(candidate => candidate.id === id)
          return (element?.customData as { board?: { semanticId?: string } } | undefined)?.board?.semanticId
        }).filter((value): value is string => Boolean(value)))}
        historyLoading={historyLoading} historyFailure={historyFailure} expandedTurns={expandedTurns} setExpandedTurns={setExpandedTurns}
        focusSemantic={focusSemantic} loadMore={() => void session.current?.loadMoreHistory()} close={cancel} />}
    </Dialog>}
  </main>
}

const eventNames: Record<string, string> = {
  board_created: 'Board created', human_saved: 'Human drawing saved', agent_handoff: 'Handed to agent',
  agent_claimed: 'Agent started', agent_applied: 'Agent update', agent_finished: 'Agent finished',
  agent_taken_back: 'Turn taken back', agent_undone: 'Agent turn undone',
}
const absoluteTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })
const relativeTime = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' })
function when(value: string) {
  const difference = new Date(value).getTime() - Date.now()
  const minutes = Math.round(difference / 60_000)
  if (Math.abs(minutes) < 60) return relativeTime.format(minutes, 'minute')
  const hours = Math.round(minutes / 60)
  if (Math.abs(hours) < 24) return relativeTime.format(hours, 'hour')
  return relativeTime.format(Math.round(hours / 24), 'day')
}

type HistoryGroup = { key: string; turnId: string | null; turn?: BoardTurnHistory; events: HistoryEvent[] }
function historyGroups(history: BoardView['history']): HistoryGroup[] {
  const turns = new Map((history?.turns ?? []).map(turn => [turn.turn_id, turn]))
  return (history?.items ?? []).reduce<HistoryGroup[]>((groups, event) => {
    const current = groups.at(-1)
    if (current?.turnId === event.turn_id) current.events.push(event)
    else groups.push({ key: `${event.turn_id ?? 'board'}-${event.id}`, turnId: event.turn_id, turn: event.turn_id ? turns.get(event.turn_id) : undefined, events: [event] })
    return groups
  }, [])
}

function BoardHistoryPanel({ document, history, review, changes, tab, setTab, selectedAgent, selectedHuman, selectedSemanticIds,
  historyLoading, historyFailure, expandedTurns, setExpandedTurns, focusSemantic, loadMore, close,
}: {
  document: BoardDocument
  history: BoardView['history']
  review?: BoardTurnHistory
  changes: ReviewChange[]
  tab: BoardTab
  setTab: (tab: BoardTab) => void
  selectedAgent: boolean
  selectedHuman?: Record<string, unknown>
  selectedSemanticIds: Set<string>
  historyLoading: boolean
  historyFailure: string
  expandedTurns: Set<string>
  setExpandedTurns: (turns: Set<string>) => void
  focusSemantic: (ids: string[]) => void
  loadMore: () => void
  close: ReactNode
}) {
  const changeTab = review ? 'change' : 'outline'
  const activeTab = tab === 'history' ? 'history' : changeTab
  const events = history?.items ?? []
  const groups = historyGroups(history)
  function outline() {
    return <>
      <h3>Selection</h3>
      {selectedAgent ? <p className="locked-detail"><strong>Agent content is locked.</strong> It stays visible but cannot be moved, edited, deleted, or included in human undo.</p> : selectedHuman ? <dl className="board-facts"><div><dt>Type</dt><dd>{String(selectedHuman.type)}</dd></div><div><dt>Position</dt><dd>{Math.round(Number(selectedHuman.x))}, {Math.round(Number(selectedHuman.y))}</dd></div></dl> : <p>Select an item to inspect it.</p>}
      {document.structure.items.length > 0 && <><h3>Agent outline</h3><ul className="board-outline">{document.structure.items.map(item => <li key={item.id}><button aria-current={selectedSemanticIds.has(item.id) || undefined} onClick={() => focusSemantic([item.id])}><span>{item.kind}</span>{semanticLabel(item)}</button></li>)}</ul></>}
    </>
  }
  return <div className="board-history-panel">
    <div className="board-tabs" role="tablist" aria-label="Board details">
      <button className="button ghost" role="tab" aria-selected={activeTab === changeTab} onClick={() => setTab(changeTab)}>{review ? 'Change' : 'Outline'}</button>
      <button className="button ghost" role="tab" aria-selected={activeTab === 'history'} onClick={() => setTab('history')}>History</button>
    </div>
    {activeTab !== 'history' ? <section className="board-tab-panel" role="tabpanel">
      {review && <>
        <h3>{review.state === 'finished' ? 'Latest agent change' : review.state === 'waiting' ? 'Waiting turn' : 'Active turn'}</h3>
        <dl className="board-facts"><div><dt>Agent</dt><dd>{review.agent ?? 'Not claimed'}</dd></div><div><dt>State</dt><dd>{review.state.replace('_', ' ')}</dd></div><div><dt>Updates</dt><dd>{review.apply_count}</dd></div>{review.summary && <div><dt>Summary</dt><dd>{review.summary}</dd></div>}</dl>
        {changes.length ? <><h3>Changed items</h3><ul className="board-changes">{changes.map(change => <li key={change.id}><button disabled={change.status === 'removed'} onClick={() => focusSemantic([change.id])} aria-current={selectedSemanticIds.has(change.id) || undefined}><span className={`change-status ${change.status}`}>{change.status}</span><code translate="no">{change.id}</code></button></li>)}</ul>
          <button className="button ghost board-focus-all" onClick={() => focusSemantic(changes.filter(change => change.status !== 'removed').map(change => change.id))}>focus changed items</button></> : <p>{review.changes === null ? 'A live item diff is not available for this historical turn.' : 'This turn has no semantic item changes yet.'}</p>}
        {review.undo_unavailable_reason && <p className="board-stale-undo">{review.undo_unavailable_reason}</p>}
      </>}
      {outline()}
    </section> : <section className="board-tab-panel" role="tabpanel">
      <h3>Activity</h3>
      {historyFailure && <p role="alert">{historyFailure}</p>}
      {!history && historyLoading ? <p>Loading history…</p> : events.length === 0 ? <p>No activity yet.</p> : <div className="board-event-groups">
        {groups.map(group => {
          const turn = group.turn
          if (!turn) return <section key={group.key} aria-labelledby={`activity-${group.key}`}><h4 id={`activity-${group.key}`}>Board activity</h4><EventList events={group.events} /></section>
          const applyEvents = group.events.filter(event => event.kind === 'agent_applied')
          const expanded = expandedTurns.has(turn.turn_id)
          return <section key={group.key} aria-labelledby={`turn-${group.key}`}><h4 id={`turn-${group.key}`}>{turn.agent ?? 'Unclaimed agent'} turn</h4>
            {turn.summary && <p>{turn.summary}</p>}
            {applyEvents.length > 0 && <button className="button ghost board-expand" aria-expanded={expanded} onClick={() => { const next = new Set(expandedTurns); if (expanded) next.delete(turn.turn_id); else next.add(turn.turn_id); setExpandedTurns(next) }}>{expanded ? 'hide' : 'show'} {applyEvents.length} agent {applyEvents.length === 1 ? 'update' : 'updates'}</button>}
            <EventList events={group.events.filter(event => event.kind !== 'agent_applied' || expanded)} />
          </section>
        })}
      </div>}
      {history?.next_before && <button className="button ghost" disabled={historyLoading} onClick={loadMore}>{historyLoading ? 'Loading…' : 'Load older activity'}</button>}
    </section>}
    <div className="actions">{close}</div>
  </div>
}

function EventList({ events }: { events: HistoryEvent[] }) {
  return <ol className="board-events">{events.map(event => <li key={event.id}><div><strong>{eventNames[event.kind] ?? event.kind}</strong><span>version {event.version}</span></div><p>{event.actor_name}{event.summary ? ` · ${event.summary}` : ''}</p><time dateTime={event.occurred_at}>{when(event.occurred_at)} · {absoluteTime.format(new Date(event.occurred_at))}</time></li>)}</ol>
}

function MiniMap({ elements }: { elements: Record<string, unknown>[] }) {
  const visible = elements.filter(element => !element.isDeleted && Number.isFinite(Number(element.x)) && Number.isFinite(Number(element.y)))
  if (!visible.length) return <div className="board-minimap empty" aria-label="canvas minimap">empty canvas</div>
  const minX = Math.min(...visible.map(element => Number(element.x))); const minY = Math.min(...visible.map(element => Number(element.y)))
  const maxX = Math.max(...visible.map(element => Number(element.x) + Number(element.width))); const maxY = Math.max(...visible.map(element => Number(element.y) + Number(element.height)))
  const width = Math.max(1, maxX - minX); const height = Math.max(1, maxY - minY)
  return <svg className="board-minimap" viewBox={`${minX - 20} ${minY - 20} ${width + 40} ${height + 40}`} role="img" aria-label={`canvas minimap with ${visible.length} items`}>
    {visible.map(element => <rect key={String(element.id)} x={Number(element.x)} y={Number(element.y)} width={Math.max(2, Number(element.width))} height={Math.max(2, Number(element.height))} className={String(element.id).startsWith(AGENT_ID_PREFIX) ? 'agent' : undefined} />)}
  </svg>
}
