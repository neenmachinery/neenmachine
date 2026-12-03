import { CaptureUpdateAction, Excalidraw, restoreElements } from '@excalidraw/excalidraw'
import type { ExcalidrawImperativeAPI, ExcalidrawProps } from '@excalidraw/excalidraw/types'
import '@excalidraw/excalidraw/index.css'
import { type FormEvent, type KeyboardEvent, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useParams } from 'react-router'
import { isHumanElementType, semanticLabel, AGENT_ID_PREFIX } from '../boardScene'
import { IconButton } from '../ui'
import { type BoardView, createBoardSession, emptyBoardView } from './boardSession'
import './board.css'

type Dialog = 'details' | 'handoff' | null
const DISABLED_CANVAS_KEYS = new Set(['3', '4', '5', '6', '9', '0', 'd', 'o', 'a', 'l', 'e', 'f', 'k', 'h', 'q', '/'])
const systemTheme = () => window.matchMedia('(prefers-color-scheme: dark)')
const activeToolAllowed = (type: string) => type === 'selection' || isHumanElementType(type)
const agent = (element: Record<string, unknown>) => String(element.id).startsWith(AGENT_ID_PREFIX)

function trapDialogFocus(event: KeyboardEvent<HTMLDialogElement>) {
  if (event.key !== 'Tab') return
  const controls = [...event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), [href], input:not(:disabled), [tabindex]:not([tabindex="-1"])')]
  if (!controls.length) return
  const [first] = controls, last = controls.at(-1)!
  if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) { event.preventDefault(); last.focus() }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
}

export function Component() {
  const { id = '' } = useParams()
  return <BoardEditor key={id} id={id} />
}

function BoardEditor({ id }: { id: string }) {
  const [view, setView] = useState(emptyBoardView)
  const { document, scene, draft, save: saveState, failure, connection, notice, overlap, handingOff } = view
  const session = useRef<ReturnType<typeof createBoardSession>>(null)
  const [dialog, setDialog] = useState<Dialog>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [zoom, setZoom] = useState(1)
  const [theme, setTheme] = useState(() => systemTheme().matches ? 'dark' as const : 'light' as const)
  const api = useRef<ExcalidrawImperativeAPI>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const detailsButton = useRef<HTMLButtonElement>(null)
  const [viewport, setViewport] = useState({ x: 0, y: 0, zoom: 1 })
  const activeScene = useRef<BoardView['scene'] | null>(null)
  const canvasSignature = useRef('')
  const appliedScene = useRef(scene)
  const minimap = [...draft, ...scene.filter(agent)]
  const canonicalIds = useMemo(() => new Set(scene.filter(element => !agent(element)).map(element => element.id)), [scene])

  useEffect(() => {
    const owner = createBoardSession(id, setView)
    session.current = owner
    const visible = () => { if (globalThis.document.visibilityState === 'visible') owner.reconnect() }
    const media = systemTheme()
    const syncTheme = () => setTheme(media.matches ? 'dark' : 'light')
    syncTheme()
    media.addEventListener('change', syncTheme)
    window.addEventListener('online', owner.reconnect); window.addEventListener('offline', owner.reconnect)
    globalThis.document.addEventListener('visibilitychange', visible)
    return () => {
      owner.dispose(); session.current = null
      media.removeEventListener('change', syncTheme)
      window.removeEventListener('online', owner.reconnect); window.removeEventListener('offline', owner.reconnect)
      globalThis.document.removeEventListener('visibilitychange', visible)
    }
  }, [id])

  useEffect(() => { if (dialog) dialogRef.current?.showModal() }, [dialog])
  useLayoutEffect(() => {
    if (document?.turn.state !== 'human' && !dialog && globalThis.document.activeElement === globalThis.document.body) detailsButton.current?.focus()
  }, [document?.turn.state, dialog])

  const initialData = useMemo(() => ({ elements: restoreElements(scene as never, null), appState: { viewBackgroundColor: '#ffffff' } }), [scene])
  const locked = useMemo(() => initialData.elements.filter(agent).map(element => ({ ...element })), [initialData])
  const captureApi = useCallback((next: ExcalidrawImperativeAPI) => { api.current = next }, [])
  useLayoutEffect(() => {
    if (appliedScene.current === scene || !api.current) return
    appliedScene.current = scene
    activeScene.current = null
    api.current.updateScene({ elements: initialData.elements, captureUpdate: CaptureUpdateAction.NEVER })
    api.current.history.clear()
  }, [initialData, scene])

  const onCanvasChange: NonNullable<ExcalidrawProps['onChange']> = (elements, state) => {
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
    if (overlap && (viewport.x !== state.scrollX || viewport.y !== state.scrollY || viewport.zoom !== state.zoom.value)) setViewport({ x: state.scrollX, y: state.scrollY, zoom: state.zoom.value })
  }

  async function handoff() {
    dialogRef.current?.close()
    await session.current?.handoff()
  }

  function downloadDraft() {
    const elements = draft.filter(e => !e.isDeleted)
    const blob = new Blob([JSON.stringify({ version: document?.version, elements }, null, 2)], { type: 'application/json' })
    const link = globalThis.document.createElement('a'); link.href = URL.createObjectURL(blob); link.download = `${document?.title ?? 'board'}-local-drawing.json`; link.click(); URL.revokeObjectURL(link.href)
  }

  if (!document && !failure) return <main className="board-loading" aria-label="loading board"><div className="board-bar-skeleton" /><div className="board-canvas-skeleton" /></main>
  if (!document) return <main className="board-unavailable"><h1>board unavailable</h1><p role="alert">{failure}</p><button className="button" onClick={() => session.current?.reconnect()}>retry</button></main>

  const readOnly = document.turn.state !== 'human'
  const status = handingOff ? 'handing off…' : saveState === 'saved' ? `saved · version ${document.version}` : saveState === 'saving' ? 'saving…' : saveState === 'unsaved' ? 'unsaved' : 'save conflict'
  const connectionText = connection === 'live' ? 'live' : connection === 'offline' ? 'offline; changes stay local' : connection === 'connecting' ? 'connecting to live updates…' : connection === 'resyncing' ? 'resyncing live updates…' : 'live updates disconnected; reconnecting…'
  const selectedAgent = selected.some(value => value.startsWith(AGENT_ID_PREFIX))
  const selectedHuman = document.elements.find(element => selected.includes(element.id as string))

  return <main className="board-editor">
    <header className="board-bar">
      <div className="board-title"><h1 title={document.title}>{document.title}</h1><p aria-live="polite"><span>{status}</span><span className={`board-connection ${connection}`}>{connectionText}</span></p></div>
      <div className="board-actions">
        {document.turn.state === 'human' ? <button className="button primary" aria-disabled={handingOff || saveState === 'saving' || saveState === 'conflict'} onClick={() => { if (!handingOff && saveState !== 'saving' && saveState !== 'conflict') setDialog('handoff') }}>hand to agent</button> : <span className="board-turn">{document.turn.state === 'agent_waiting' ? 'waiting for agent' : `${document.turn.agent ?? 'agent'} is working`}</span>}
        <button ref={detailsButton} className="button ghost" onClick={() => setDialog('details')}>details</button>
      </div>
    </header>
    {readOnly && <div className="board-readonly" role="status"><strong>agent turn</strong><span>the drawing is read-only while {document.turn.agent ?? 'an agent'} works.</span></div>}
    {(failure || saveState === 'conflict') && <div className="board-recovery" role="alert"><span>{failure}{overlap?.length ? <> marks: <code>{overlap.join(', ')}</code>.</> : null}</span><div>{saveState === 'conflict' && <><button onClick={downloadDraft}>download local drawing</button><button onClick={() => void session.current?.reload()}>reload server version</button></>} {saveState === 'unsaved' && <button onClick={() => void session.current?.save()}>retry saving</button>}</div></div>}
    <section className={`board-canvas ${readOnly ? 'read-only' : ''}`} aria-label="board canvas" onPointerDownCapture={event => {
      const editor = api.current
      if (editor && !activeToolAllowed(editor.getAppState().activeTool.type)) { event.stopPropagation(); editor.setActiveTool({ type: 'selection' }) }
    }} onDropCapture={event => { event.preventDefault(); event.stopPropagation() }} onKeyDownCapture={event => {
      if (event.target instanceof HTMLElement && event.target.closest('textarea, input:not([type="radio"]), [contenteditable="true"]')) return
      const key = event.key.toLowerCase()
      if ((!(event.metaKey || event.ctrlKey || event.altKey) && DISABLED_CANVAS_KEYS.has(key)) || ((event.metaKey || event.ctrlKey) && key === 'k')) { event.preventDefault(); event.stopPropagation() }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); event.stopPropagation(); void session.current?.save() }
    }}>
      <Excalidraw
        excalidrawAPI={captureApi}
        initialData={initialData}
        onChange={onCanvasChange}
        onPaste={data => !data.spreadsheet && !data.elements?.some(e => !isHumanElementType(e.type) || ('link' in e && e.link != null) || ('customData' in e && e.customData != null))}
        onPointerUpdate={({ button }) => session.current?.pointer(button === 'down')}
        autoFocus
        theme={theme}
        viewModeEnabled={readOnly || handingOff}
        zenModeEnabled
        UIOptions={{ tools: { image: false }, canvasActions: { loadScene: false, saveToActiveFile: false, export: false, saveAsImage: false, toggleTheme: false } }}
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
      <MiniMap elements={minimap} />
      {selectedAgent && <div className="board-lock-note" role="status">agent content · locked</div>}
    </section>
    <span className="sr-only" aria-live="polite">{notice}</span>
    <dialog ref={dialogRef} className="board-dialog" onKeyDown={trapDialogFocus} onClose={() => setDialog(null)}>
      {dialog === 'handoff' ? <form method="dialog" onSubmit={(event: FormEvent) => { event.preventDefault(); void handoff() }}>
        <div className="board-dialog-head"><h2>hand to agent</h2><IconButton aria-label="close" onClick={() => dialogRef.current?.close()}>×</IconButton></div>
        <p>the board becomes read-only until the agent finishes.</p>
        <div className="actions"><button type="button" className="button ghost" onClick={() => dialogRef.current?.close()}>cancel</button><button className="button primary">hand to agent</button></div>
      </form> : <div>
        <div className="board-dialog-head"><h2>board details</h2><IconButton aria-label="close details" onClick={() => dialogRef.current?.close()}>×</IconButton></div>
        <dl className="board-facts"><div><dt>turn</dt><dd>{document.turn.state === 'human' ? 'human turn' : document.turn.state === 'agent_waiting' ? 'waiting for agent' : `${document.turn.agent ?? 'agent'} active`}</dd></div><div><dt>connection</dt><dd>{connectionText}</dd></div><div><dt>version</dt><dd>{document.version}</dd></div></dl>
        <h3>selection</h3>
        {selectedAgent ? <p className="locked-detail"><strong>agent content is locked.</strong> it stays visible but cannot be moved, edited, deleted, or included in human undo.</p> : selectedHuman ? <dl className="board-facts"><div><dt>type</dt><dd>{String(selectedHuman.type)}</dd></div><div><dt>position</dt><dd>{Math.round(Number(selectedHuman.x))}, {Math.round(Number(selectedHuman.y))}</dd></div></dl> : <p>select an item to inspect it.</p>}
        {document.structure.items.length > 0 && <><h3>agent outline</h3><ul className="board-outline">{document.structure.items.map(item => <li key={item.id}><button onClick={() => {
          const element = minimap.find(candidate => (candidate.customData as { board?: { semanticId?: string } } | undefined)?.board?.semanticId === item.id)
          if (element) { api.current?.updateScene({ appState: { selectedElementIds: { [String(element.id)]: true } } as never }); setSelected([String(element.id)]); dialogRef.current?.close() }
        }}><span>{item.kind}</span>{semanticLabel(item)}</button></li>)}</ul></>}
      </div>}
    </dialog>
  </main>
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
