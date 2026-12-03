import { Excalidraw } from '@excalidraw/excalidraw'
import type { ExcalidrawImperativeAPI } from '@excalidraw/excalidraw/types'
import '@excalidraw/excalidraw/index.css'
import { type FormEvent, type KeyboardEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useParams } from 'react-router'
import { canonicalizeHumanElements, compileAgentElements, semanticLabel, AGENT_ID_PREFIX } from '../boardScene'
import { IconButton } from '../ui'
import { type BoardDocument, type BoardFailure, getBoard, handoffBoard, isBoardEvent, isResetEvent, saveBoard } from './boardApi'
import './board.css'

type SaveState = 'saved' | 'unsaved' | 'saving' | 'conflict'
type Connection = 'connecting' | 'live' | 'offline' | 'reconnecting' | 'resyncing'
type Dialog = 'details' | 'handoff' | null
const RETRIES = [1000, 2000, 5000, 10000, 30000]
const DISABLED_CANVAS_KEYS = new Set(['9', '0'])

const humanElements = (elements: readonly Record<string, unknown>[]) => elements.filter(element => typeof element.id === 'string' && !element.id.startsWith(AGENT_ID_PREFIX))
const signature = (elements: readonly Record<string, unknown>[]) => humanElements(elements).map(element => `${element.id}:${element.version ?? 0}:${element.isDeleted ?? false}`).join('|')
const message = (error: unknown) => error instanceof Error ? error.message : 'the board could not save this change.'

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
  const [document, setDocument] = useState<BoardDocument>()
  const [loadingError, setLoadingError] = useState('')
  const [saveState, setSaveState] = useState<SaveState>('saved')
  const [connection, setConnection] = useState<Connection>(navigator.onLine ? 'connecting' : 'offline')
  const [notice, setNotice] = useState('')
  const [failure, setFailure] = useState('')
  const [dialog, setDialog] = useState<Dialog>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [minimap, setMinimap] = useState<Record<string, unknown>[]>([])
  const [zoom, setZoom] = useState(1)
  const api = useRef<ExcalidrawImperativeAPI>(null)
  const dialogRef = useRef<HTMLDialogElement>(null)
  const mounted = useRef(true)
  const version = useRef(0)
  const cursor = useRef(0)
  const current = useRef<BoardDocument | null>(null)
  const eventSource = useRef<EventSource | null>(null)
  const retryTimer = useRef<number | null>(null)
  const retryIndex = useRef(0)
  const requestToken = useRef(0)
  const requests = useRef(new Set<AbortController>())
  const pending = useRef<readonly Record<string, unknown>[]>([])
  const draftSequence = useRef(0)
  const savedSequence = useRef(0)
  const savedSignature = useRef('')
  const latestSignature = useRef('')
  const saveTimer = useRef<number | null>(null)
  const savePromise = useRef<Promise<boolean> | null>(null)
  const commitDraftRef = useRef<() => Promise<boolean>>(async () => false)
  const suppressChange = useRef(true)
  const settleFrame = useRef<number | null>(null)
  const pointerDown = useRef(false)
  const conflictSnapshot = useRef<BoardDocument | null>(null)

  const abortable = useCallback(async <T,>(run: (signal: AbortSignal) => Promise<T>): Promise<T> => {
    const controller = new AbortController(); requests.current.add(controller)
    try { return await run(controller.signal) } finally { requests.current.delete(controller) }
  }, [])

  const merged = useCallback(async (next: BoardDocument) => [...next.elements, ...await compileAgentElements(next.id, next.structure, next.layout)], [])

  const settleCanvas = useCallback(() => {
    if (settleFrame.current) cancelAnimationFrame(settleFrame.current)
    suppressChange.current = true
    settleFrame.current = requestAnimationFrame(() => {
      settleFrame.current = requestAnimationFrame(() => {
        settleFrame.current = null
        const elements = api.current?.getSceneElementsIncludingDeleted() as unknown as Record<string, unknown>[] | undefined
        if (elements) {
          pending.current = humanElements(elements)
          latestSignature.current = signature(elements)
          savedSignature.current = latestSignature.current
        }
        suppressChange.current = false
      })
    })
  }, [])

  const install = useCallback(async (next: BoardDocument, announce = '') => {
    const elements = await merged(next)
    if (!mounted.current || next.version < version.current) return false
    current.current = next; version.current = next.version; cursor.current = next.change_cursor
    setDocument(next); setMinimap(elements); setLoadingError(''); setFailure('')
    savedSignature.current = signature(next.elements); latestSignature.current = savedSignature.current
    pending.current = next.elements; savedSequence.current = draftSequence.current
    setSaveState('saved'); conflictSnapshot.current = null
    if (api.current) {
      suppressChange.current = true
      api.current.updateScene({ elements: elements as never })
      api.current.history.clear()
      settleCanvas()
    }
    if (announce) setNotice(announce)
    return true
  }, [merged, settleCanvas])

  const stopStream = useCallback(() => {
    eventSource.current?.close(); eventSource.current = null
    if (retryTimer.current) window.clearTimeout(retryTimer.current)
    retryTimer.current = null
  }, [])

  const dirty = useCallback(() => draftSequence.current > savedSequence.current, [])

  const load = useCallback(async (expected = 0, reset = false) => {
    const token = ++requestToken.current
    if (reset) setConnection('resyncing')
    try {
      const next = await abortable(signal => getBoard(id, signal))
      if (!mounted.current || token !== requestToken.current || next.version < expected || next.version < version.current) return false
      if (dirty()) {
        conflictSnapshot.current = next; cursor.current = next.change_cursor
        setSaveState('conflict'); setFailure('the server changed while this drawing was unsaved. download it or reload the server version.')
        stopStream()
        return false
      }
      return install(next, next.version > version.current && next.turn.agent ? `${next.turn.agent} updated the board.` : '')
    } catch (error) {
      if ((error as Error).name === 'AbortError') return false
      if (!current.current) setLoadingError(message(error))
      else setFailure(`live updates could not resync. ${message(error)}`)
      return false
    }
  }, [abortable, dirty, id, install, stopStream])

  const scheduleSave = useCallback((delay = 500) => {
    if (saveTimer.current) window.clearTimeout(saveTimer.current)
    saveTimer.current = window.setTimeout(() => { saveTimer.current = null; void commitDraftRef.current() }, delay)
  }, [])

  async function commitDraft(): Promise<boolean> {
    if (savePromise.current) return savePromise.current
    if (!current.current || current.current.turn.state !== 'human' || !dirty() || saveState === 'conflict') return saveState !== 'conflict'
    const sequence = draftSequence.current
    let elements: Record<string, unknown>[]
    try { elements = canonicalizeHumanElements(pending.current) }
    catch (error) { setSaveState('conflict'); setFailure(message(error)); return false }
    setSaveState('saving'); setFailure('')
    const run = (async () => {
      try {
        const next = await abortable(signal => saveBoard(id, version.current, elements, signal))
        if (!mounted.current || next.version < version.current) return false
        current.current = next; version.current = next.version; cursor.current = Math.max(cursor.current, next.change_cursor); setDocument(next)
        savedSequence.current = sequence; savedSignature.current = signature(elements)
        if (sequence === draftSequence.current) { setSaveState('saved'); setNotice(`saved version ${next.version}.`); openStream() }
        else { setSaveState('unsaved'); scheduleSave(0) }
        return true
      } catch (error) {
        if ((error as Error).name === 'AbortError') return false
        const failed = error as BoardFailure
        if ([409, 412].includes(failed.status)) {
          setSaveState('conflict'); setFailure('the board changed before this drawing could save. download it or reload the server version.')
          await load(version.current, true)
        } else {
          setSaveState('unsaved')
          setFailure(failed.status === 503 ? 'the board is busy. your drawing is still here and will retry.' : `your drawing is still here. ${message(error)}`)
          if (failed.status === 503) scheduleSave(2000)
        }
        return false
      } finally { savePromise.current = null }
    })()
    savePromise.current = run
    return run
  }

  commitDraftRef.current = commitDraft

  const openStream = useCallback(() => {
    stopStream()
    if (!mounted.current || !current.current || dirty() || !navigator.onLine) { if (!navigator.onLine) setConnection('offline'); return }
    setConnection(retryIndex.current ? 'reconnecting' : 'connecting')
    const source = new EventSource(`/board/api/stream?board_id=${encodeURIComponent(id)}&after=${cursor.current}`)
    eventSource.current = source
    source.onopen = () => { if (eventSource.current !== source) return; retryIndex.current = 0; setConnection('live') }
    source.addEventListener('board', event => {
      if (eventSource.current !== source) return
      const eventCursor = Number(event.lastEventId)
      let body: unknown
      try { body = JSON.parse(event.data) } catch { source.close(); setFailure('live updates sent an invalid event. reconnecting…'); return scheduleReconnect() }
      if (!Number.isSafeInteger(eventCursor) || eventCursor <= cursor.current || !isBoardEvent(body)) return
      cursor.current = eventCursor
      if (body.version <= version.current) return
      source.close(); eventSource.current = null
      if (dirty()) {
        setSaveState('conflict'); setFailure('the server changed while this drawing was unsaved. download it or reload the server version.')
        return
      }
      void load(body.version).then(ok => { if (ok) openStream(); else if (!dirty()) scheduleReconnect() })
    })
    source.addEventListener('reset', event => {
      if (eventSource.current !== source) return
      let body: unknown
      try { body = JSON.parse(event.data) } catch { body = null }
      source.close(); eventSource.current = null
      if (!isResetEvent(body)) { setFailure('live updates could not reset safely. reconnecting…'); return scheduleReconnect() }
      void load(body.current_version, true).then(ok => { if (ok) openStream() })
    })
    source.onerror = () => {
      if (eventSource.current !== source) return
      source.close(); eventSource.current = null
      setConnection(navigator.onLine ? 'reconnecting' : 'offline')
      scheduleReconnect()
    }
  // scheduleReconnect and openStream are recursive stable callbacks through refs/state-free branches.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dirty, id, load, stopStream])

  const scheduleReconnect = useCallback(() => {
    if (!mounted.current || dirty() || retryTimer.current || !navigator.onLine) return
    setConnection('reconnecting')
    const delay = RETRIES[Math.min(retryIndex.current++, RETRIES.length - 1)]
    retryTimer.current = window.setTimeout(() => { retryTimer.current = null; openStream() }, delay)
  }, [dirty, openStream])

  useEffect(() => {
    mounted.current = true
    void load().then(ok => { if (ok) openStream() })
    const online = () => { retryIndex.current = 0; openStream() }
    const offline = () => { stopStream(); setConnection('offline') }
    const visible = () => { if (globalThis.document.visibilityState === 'visible') { retryIndex.current = 0; openStream() } }
    window.addEventListener('online', online); window.addEventListener('offline', offline); globalThis.document.addEventListener('visibilitychange', visible)
    return () => {
      mounted.current = false; stopStream(); if (saveTimer.current) window.clearTimeout(saveTimer.current)
      if (settleFrame.current) cancelAnimationFrame(settleFrame.current)
      for (const request of requests.current) request.abort()
      window.removeEventListener('online', online); window.removeEventListener('offline', offline); globalThis.document.removeEventListener('visibilitychange', visible)
    }
  }, [id]) // The route id owns one complete editor lifecycle.

  useEffect(() => {
    if (!dialog) return
    dialogRef.current?.showModal()
  }, [dialog])

  const onCanvasChange = (elements: readonly Record<string, unknown>[], appState: { selectedElementIds: Record<string, boolean>; zoom: { value: number } }) => {
    if (appState.zoom.value !== zoom) setZoom(appState.zoom.value)
    const selectedIds = Object.keys(appState.selectedElementIds).filter(key => appState.selectedElementIds[key])
    const selectedKey = selectedIds.join('|')
    if (selectedKey !== selected.join('|')) setSelected(selectedIds)
    if (suppressChange.current) { pending.current = humanElements(elements); latestSignature.current = signature(elements); return }
    if (!current.current || current.current.turn.state !== 'human') return
    const nextSignature = signature(elements)
    if (nextSignature === latestSignature.current) return
    latestSignature.current = nextSignature; pending.current = humanElements(elements)
    if (!dirty()) stopStream()
    draftSequence.current += 1
    if (saveState !== 'unsaved') setSaveState('unsaved')
    if (!pointerDown.current) scheduleSave()
  }

  const captureApi = useCallback((next: ExcalidrawImperativeAPI) => { api.current = next; settleCanvas() }, [settleCanvas])
  const initialData = useMemo(() => document ? merged(document).then(elements => ({ elements: elements as never, appState: { viewBackgroundColor: '#ffffff' } })) : undefined, [document?.id])

  async function handoff() {
    setDialog(null)
    if (!await commitDraft() || !current.current) return
    setSaveState('saving')
    try {
      const next = await abortable(signal => handoffBoard(id, version.current, signal))
      await install(next, 'the board is waiting for an agent.')
    } catch (error) {
      setSaveState(dirty() ? 'unsaved' : 'saved'); setFailure(message(error))
    }
  }

  function downloadDraft() {
    const blob = new Blob([JSON.stringify({ version: version.current, elements: canonicalizeHumanElements(pending.current) }, null, 2)], { type: 'application/json' })
    const link = globalThis.document.createElement('a'); link.href = URL.createObjectURL(blob); link.download = `${current.current?.title ?? 'board'}-local-drawing.json`; link.click(); URL.revokeObjectURL(link.href)
  }

  async function reloadServer() {
    const next = conflictSnapshot.current ?? await abortable(signal => getBoard(id, signal))
    draftSequence.current = savedSequence.current
    await install(next, 'server version loaded.')
    openStream()
  }

  if (!document && !loadingError) return <main className="board-loading" aria-label="loading board"><div className="board-bar-skeleton" /><div className="board-canvas-skeleton" /></main>
  if (!document) return <main className="board-unavailable"><h1>board unavailable</h1><p role="alert">{loadingError}</p><button className="button" onClick={() => void load().then(ok => { if (ok) openStream() })}>retry</button></main>

  const readOnly = document.turn.state !== 'human'
  const status = saveState === 'saved' ? `saved · version ${document.version}` : saveState === 'saving' ? 'saving…' : saveState === 'unsaved' ? 'unsaved' : 'save conflict'
  const connectionText = connection === 'live' ? 'live' : connection === 'offline' ? 'offline; changes stay local' : connection === 'connecting' ? 'connecting to live updates…' : connection === 'resyncing' ? 'resyncing live updates…' : 'live updates disconnected; reconnecting…'
  const selectedAgent = selected.some(value => value.startsWith(AGENT_ID_PREFIX))
  const selectedHuman = document.elements.find(element => selected.includes(element.id as string))

  return <main className="board-editor">
    <header className="board-bar">
      <div className="board-title"><h1 title={document.title}>{document.title}</h1><p aria-live="polite"><span>{status}</span><span className={`board-connection ${connection}`}>{connectionText}</span></p></div>
      <div className="board-actions">
        {document.turn.state === 'human' ? <button className="button primary" disabled={saveState === 'saving' || saveState === 'conflict'} onClick={() => setDialog('handoff')}>hand to agent</button> : <span className="board-turn">{document.turn.state === 'agent_waiting' ? 'waiting for agent' : `${document.turn.agent ?? 'agent'} is working`}</span>}
        <button className="button ghost" onClick={() => setDialog('details')}>details</button>
      </div>
    </header>
    {readOnly && <div className="board-readonly" role="status"><strong>agent turn</strong><span>the drawing is read-only while {document.turn.agent ?? 'an agent'} works.</span></div>}
    {(failure || saveState === 'conflict') && <div className="board-recovery" role="alert"><span>{failure}</span><div>{saveState === 'conflict' && <><button onClick={downloadDraft}>download local drawing</button><button onClick={() => void reloadServer()}>reload server version</button></>} {saveState === 'unsaved' && <button onClick={() => void commitDraft()}>retry saving</button>}</div></div>}
    <section className={`board-canvas ${readOnly ? 'read-only' : ''}`} aria-label="board canvas" onKeyDownCapture={event => {
      if (DISABLED_CANVAS_KEYS.has(event.key) || ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k')) { event.preventDefault(); event.stopPropagation() }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); void commitDraft() }
    }}>
      <Excalidraw
        excalidrawAPI={captureApi}
        initialData={initialData as never}
        onChange={onCanvasChange as never}
        onPointerUpdate={({ button }) => {
          pointerDown.current = button === 'down'
          if (button === 'up') { setMinimap([...(pending.current as Record<string, unknown>[]), ...minimap.filter(element => String(element.id).startsWith(AGENT_ID_PREFIX))]); scheduleSave() }
        }}
        autoFocus
        viewModeEnabled={readOnly}
        zenModeEnabled
        UIOptions={{ tools: { image: false }, canvasActions: { loadScene: false, saveToActiveFile: false, export: false, saveAsImage: false, toggleTheme: false } }}
        validateEmbeddable={() => false}
      />
      <div className="board-zoom" aria-label="canvas zoom">
        <button aria-label="zoom out" onClick={() => api.current?.updateScene({ appState: { zoom: { value: Math.max(.1, zoom - .1) } } as never })}>−</button>
        <button aria-label="reset zoom" onClick={() => api.current?.updateScene({ appState: { zoom: { value: 1 } } as never })}>{Math.round(zoom * 100)}%</button>
        <button aria-label="zoom in" onClick={() => api.current?.updateScene({ appState: { zoom: { value: Math.min(4, zoom + .1) } } as never })}>+</button>
      </div>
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
