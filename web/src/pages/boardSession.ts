import { AGENT_ID_PREFIX, canonicalizeHumanElements, compileAgentElements } from '../boardScene'
import {
  type BoardDocument, type BoardFailure, type BoardHistory, getBoard, getBoardHistory,
  handoffBoard, isBoardEvent, isResetEvent, saveBoard, takeBackBoard, undoBoard,
} from './boardApi'

type Elements = readonly Record<string, unknown>[]
type Connection = 'connecting' | 'live' | 'offline' | 'reconnecting' | 'resyncing'
type Stream = Pick<EventSource, 'addEventListener' | 'close' | 'onopen' | 'onerror'>
type TurnAction = 'take-back' | 'undo'
const RETRIES = [1000, 2000, 5000, 10000, 30000]
const conflictMessage = 'the server changed while this drawing was unsaved. download it or reload the server version.'
const undoUnavailable = 'newer work exists; this turn can no longer be undone.'
const message = (error: unknown) => error instanceof Error ? error.message : 'the board could not save this change.'
const stale = (error: BoardFailure) => error.status === 412 || (error.status === 409 && error.code === 'stale_version')
const signature = (elements: Elements) => elements.map(e => `${e.id}:${e.version}:${e.versionNonce}:${e.isDeleted}`).join('|')
const browser = {
  getBoard, getBoardHistory, saveBoard, handoffBoard, takeBackBoard, undoBoard,
  online: () => navigator.onLine,
  stream: (url: string): Stream => new EventSource(url),
  delay: (fn: () => void, ms: number) => { const timer = setTimeout(fn, ms); return () => clearTimeout(timer) },
}

export type BoardView = {
  document?: BoardDocument
  scene: Elements
  draft: Elements
  save: 'saved' | 'unsaved' | 'saving' | 'conflict'
  connection: Connection
  failure: string
  overlap: string[] | null
  notice: string
  handingOff: boolean
  history?: BoardHistory
  historyLoading: boolean
  historyFailure: string
  action?: TurnAction
}
export const emptyBoardView: BoardView = {
  scene: [], draft: [], save: 'saved', connection: 'connecting', failure: '', overlap: null,
  notice: '', handingOff: false, historyLoading: false, historyFailure: '',
}

export function createBoardSession(id: string, render: (view: BoardView) => void, io = browser) {
  const lifetime = new AbortController()
  const { signal } = lifetime
  let view = emptyBoardView
  let cursor = 0, revision = 0, saved = 0, rejected = -1, retryIndex = 0, historySequence = 0
  let lastSignature = '', drawing = false, reloading = false
  let source: Stream | null = null
  let cancelRetry: (() => void) | undefined, cancelSave: (() => void) | undefined
  let reading: Promise<void> | undefined, writing: Promise<boolean> | undefined
  let replacement: BoardDocument | undefined
  let resync: { version: number; reset: boolean } | undefined
  const dirty = () => revision > saved
  const version = () => view.document?.version ?? 0
  const conflicted = () => view.save === 'conflict'
  function publish(patch: Partial<BoardView>) {
    if (signal.aborted) return
    view = { ...view, ...patch }; render(view)
  }
  function closeStream() { source?.close(); source = null }
  function stopRetry() { cancelRetry?.(); cancelRetry = undefined }
  function stopSave() { cancelSave?.(); cancelSave = undefined }
  function conflict(failure = conflictMessage) {
    closeStream(); stopRetry(); stopSave()
    publish({ save: 'conflict', failure, overlap: null })
  }
  async function refreshHistory(before?: number) {
    const sequence = ++historySequence
    publish({ historyLoading: true, historyFailure: '' })
    try {
      const next = await io.getBoardHistory(id, 50, before, signal)
      if (signal.aborted || sequence !== historySequence) return
      if (before && view.history) {
        const itemIds = new Set(view.history.items.map(item => item.id))
        const turnIds = new Set(view.history.turns.map(turn => turn.turn_id))
        publish({ history: {
          items: [...view.history.items, ...next.items.filter(item => !itemIds.has(item.id))],
          turns: [...view.history.turns, ...next.turns.filter(turn => !turnIds.has(turn.turn_id))],
          next_before: next.next_before,
        }, historyLoading: false })
      } else publish({ history: next, historyLoading: false })
    } catch (error) {
      if (!signal.aborted && sequence === historySequence) publish({ historyLoading: false, historyFailure: `history could not load. ${message(error)}` })
    }
  }
  async function install(next: BoardDocument, replace = false, announce = '') {
    if (next.version < version()) throw new Error('the server returned an older board.')
    if (!replace && next.version === version()) return false
    const scene = [...next.elements, ...await compileAgentElements(id, next.structure, next.layout)]
    if (signal.aborted) return false
    if (!replace && dirty()) { replacement = next; conflict(); return false }
    saved = revision; replacement = undefined; lastSignature = signature(next.elements)
    publish({ document: next, scene, draft: next.elements, save: 'saved', failure: '', overlap: null, notice: announce })
    return true
  }
  function scheduleReconnect() {
    if (signal.aborted || cancelRetry || source || dirty() || conflicted() || !io.online()) return
    publish({ connection: 'reconnecting' })
    cancelRetry = io.delay(() => { cancelRetry = undefined; connect() }, RETRIES[Math.min(retryIndex++, RETRIES.length - 1)])
  }
  function connect() {
    if (signal.aborted) return
    if (!io.online()) { closeStream(); stopRetry(); publish({ connection: 'offline' }); return }
    if (source || reading || reloading || dirty() || conflicted() || view.handingOff || view.action) return
    stopRetry()
    if (!view.document || resync) {
      const target = resync
      publish({ connection: target?.reset ? 'resyncing' : 'connecting' })
      reading = (async () => {
        try {
          const next = await io.getBoard(id, signal)
          if (signal.aborted) return
          if (next.version < Math.max(target?.version ?? 0, version())) throw new Error('the server returned an older board.')
          if (dirty()) { replacement = next; conflict(); return }
          const installed = await install(next, false, next.turn.agent ? `${next.turn.agent} updated the board.` : '')
          if (signal.aborted || conflicted()) return
          cursor = target?.reset ? next.change_cursor : Math.max(cursor, next.change_cursor)
          resync = undefined
          publish({ failure: '' })
          if (installed || !view.history) void refreshHistory()
        } catch (error) {
          if (signal.aborted) return
          if (dirty()) conflict()
          else {
            publish({ failure: view.document ? `live updates could not resync. ${message(error)}` : message(error) })
            if (view.document) scheduleReconnect()
          }
        } finally { reading = undefined }
        if (!cancelRetry && view.document && !resync) connect()
      })()
      return
    }
    publish({ connection: retryIndex ? 'reconnecting' : 'connecting' })
    const stream = io.stream(`/board/api/stream?board_id=${encodeURIComponent(id)}&after=${cursor}`)
    source = stream
    stream.onopen = () => { if (source === stream) { retryIndex = 0; publish({ connection: 'live' }) } }
    stream.onerror = () => { if (source === stream) { closeStream(); if (io.online()) scheduleReconnect(); else connect() } }
    for (const kind of ['board', 'reset'] as const) stream.addEventListener(kind, (event: Event) => {
      if (source !== stream) return
      const { data, lastEventId } = event as MessageEvent<string>
      let body: unknown
      try { body = JSON.parse(data) } catch { closeStream(); scheduleReconnect(); return }
      if (kind === 'reset') {
        closeStream()
        if (!isResetEvent(body) || body.board_id !== id) { scheduleReconnect(); return }
        resync = { version: body.current_version, reset: true }
      } else {
        if (!isBoardEvent(body) || body.board_id !== id) return
        const eventCursor = Number(lastEventId)
        if (!Number.isSafeInteger(eventCursor) || eventCursor <= cursor) return
        cursor = eventCursor
        if (body.version <= version()) return
        closeStream()
        resync = { version: body.version, reset: false }
      }
      if (dirty()) conflict()
      else connect()
    })
  }
  function scheduleSave(ms = 500) {
    stopSave()
    if (!signal.aborted && dirty() && !drawing && !conflicted()) {
      cancelSave = io.delay(() => { cancelSave = undefined; void save() }, ms)
    }
  }
  function save(): Promise<boolean> {
    if (writing) return writing
    if (signal.aborted || conflicted()) return Promise.resolve(false)
    if (!dirty() || view.document?.turn.state !== 'human') return Promise.resolve(!dirty())
    stopSave()
    const sequence = revision
    const previous = version()
    writing = (async () => {
      let next: BoardDocument
      try {
        const elements = canonicalizeHumanElements(view.draft)
        publish({ save: 'saving', failure: '', overlap: null })
        next = await io.saveBoard(id, previous, elements, signal)
        if (signal.aborted || conflicted()) return false
        if (next.version <= version()) throw new Error('the save did not return a newer board.')
      } catch (error) {
        if (signal.aborted || conflicted()) return false
        const failure = error as BoardFailure
        if (stale(failure)) conflict()
        else if (failure.code === 'scene_overlaps_agent_layer') {
          rejected = sequence
          const ids: unknown = failure.body.element_ids
          publish({ save: 'unsaved', overlap: Array.isArray(ids) ? ids.filter((value): value is string => typeof value === 'string') : [], failure: message(error) })
          if (sequence !== revision) scheduleSave()
        } else {
          publish({ save: 'unsaved', failure: failure.status === 503 ? 'the board is busy. your drawing is still here and will retry.' : `your drawing is still here. ${message(error)}` })
          if (failure.status === 503) scheduleSave(2000)
        }
        return false
      }
      cursor = Math.max(cursor, next.change_cursor); saved = sequence
      publish({ document: next, save: dirty() ? 'unsaved' : 'saved', notice: `saved version ${next.version}.` })
      if (dirty()) scheduleSave(0)
      else connect()
      return true
    })().finally(() => { writing = undefined })
    return writing
  }
  async function act(kind: TurnAction, turnId: string) {
    if (signal.aborted || view.action || dirty() || conflicted() || !view.document) return
    const allowed = view.history?.turns.find(turn => turn.turn_id === turnId)
    if (!allowed || (kind === 'take-back' ? !allowed.can_take_back : !allowed.can_undo)) return
    closeStream(); stopRetry(); publish({ action: kind, failure: '' })
    try {
      const next = await (kind === 'take-back' ? io.takeBackBoard : io.undoBoard)(id, turnId, version(), signal)
      if (signal.aborted) return
      if (next.version <= version()) throw new Error(`the ${kind} action did not return a newer board.`)
      if (dirty()) { replacement = next; conflict(); return }
      await install(next, false, kind === 'take-back' ? 'agent turn taken back.' : 'agent turn undone.')
      cursor = Math.max(cursor, next.change_cursor); resync = undefined
      void refreshHistory()
    } catch (error) {
      if (signal.aborted) return
      const failure = error as BoardFailure
      if (kind === 'undo' && failure.status === 409 && failure.code === 'undo_unavailable') {
        const history = view.history && { ...view.history, turns: view.history.turns.map(turn => turn.turn_id === turnId ? { ...turn, can_undo: false, changes: null, undo_unavailable_reason: undoUnavailable } : turn) }
        publish({ history, notice: undoUnavailable })
        resync = { version: version(), reset: false }
        void refreshHistory()
      } else if (stale(failure)) resync = { version: version(), reset: false }
      else publish({ failure: `${kind === 'take-back' ? 'take back' : 'undo'} failed. ${message(error)}` })
    } finally {
      publish({ action: undefined }); connect()
    }
  }
  connect()
  return {
    reconnect: () => { retryIndex = 0; connect() },
    retryNow: () => { closeStream(); stopRetry(); retryIndex = 0; connect() },
    refreshHistory: () => refreshHistory(),
    loadMoreHistory: () => view.history?.next_before ? refreshHistory(view.history.next_before) : Promise.resolve(),
    edit(draft: Elements) {
      if (signal.aborted || reloading || view.handingOff || view.action || view.document?.turn.state !== 'human') return
      const human = draft.filter(e => typeof e.id === 'string' && !e.id.startsWith(AGENT_ID_PREFIX))
      const key = signature(human)
      if (key === lastSignature) return
      lastSignature = key; revision++
      closeStream(); stopRetry()
      if (resync && !conflicted()) conflict()
      if (drawing && view.save === 'unsaved') view = { ...view, draft: human }
      else publish({ draft: human, save: conflicted() ? 'conflict' : 'unsaved' })
      scheduleSave()
    },
    pointer(down: boolean) {
      if (drawing === down) return
      drawing = down
      if (down) stopSave()
      else if (dirty()) { publish({ draft: view.draft }); if (revision !== rejected) scheduleSave() }
    },
    save,
    async handoff() {
      if (signal.aborted || view.handingOff || view.document?.turn.state !== 'human' || conflicted()) return
      publish({ handingOff: true }); closeStream(); stopRetry()
      try {
        while (dirty()) if (!await save()) return
        if (signal.aborted || conflicted()) return
        const next = await io.handoffBoard(id, version(), signal)
        if (signal.aborted) return
        if (next.version <= version()) throw new Error('the handoff did not return a newer board.')
        await install(next, false, 'the board is waiting for an agent.')
        cursor = Math.max(cursor, next.change_cursor)
        void refreshHistory()
      } catch (error) {
        if (signal.aborted) return
        if (stale(error as BoardFailure)) conflict()
        else publish({ failure: message(error) })
      } finally {
        publish({ handingOff: false }); connect()
      }
    },
    takeBack: (turnId: string) => act('take-back', turnId),
    undo: (turnId: string) => act('undo', turnId),
    async reload() {
      if (signal.aborted || !conflicted() || reloading) return
      reloading = true
      try {
        if (reading) await reading
        if (writing) await writing
        const next = replacement ?? await io.getBoard(id, signal)
        await install(next, true, 'server version loaded.')
        cursor = next.change_cursor; resync = undefined
        void refreshHistory()
      } catch (error) { publish({ failure: `could not reload the server version. ${message(error)}` }) }
      finally { reloading = false; connect() }
    },
    dispose() { lifetime.abort(); historySequence++; closeStream(); stopRetry(); stopSave() },
  }
}
