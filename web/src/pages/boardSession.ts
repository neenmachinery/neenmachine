import type { restoreElements } from '@excalidraw/excalidraw'
import type { AppState, ExcalidrawImperativeAPI } from '@excalidraw/excalidraw/types'
import type { ExcalidrawElement } from '@excalidraw/excalidraw/element/types'
import * as api from './boardApi'
import { changedIds, closure, equal, hydrate, projectScene, validateRelationships, type Elements } from '../boardScene'

type Baseline = { cursor: number; revision: number; order: string[]; elements: Elements; revisions: Map<string, number> }
type Transport = 'loading' | 'live' | 'reconnecting' | 'disconnected' | 'resync' | 'error' | 'trashed'
type Status = {
  transport: Transport; title: string; revision: number; empty: boolean; ready: boolean
  peers: api.Presence[]; saving: boolean; dirty: boolean; issue?: string; conflict: api.Change[]; deletedConflict?: string
  history: api.HistoryItem[]; historyLoading: boolean; historyError?: { message: string; older: boolean }; historyNext: number | null; undoFailure?: { operation: string; message: string; changes: api.Change[] }
}
const initial: Status = { transport: 'loading', title: '', revision: 0, empty: true, ready: false, peers: [], saving: false, dirty: false, conflict: [], history: [], historyLoading: false, historyNext: null }
const delay = (ms: number, signal: AbortSignal) => new Promise<void>(resolve => {
  const end = () => { clearTimeout(timer); signal.removeEventListener('abort', end); resolve() }
  const timer = setTimeout(end, ms)
  if (signal.aborted) end()
  else signal.addEventListener('abort', end, { once: true })
})
const message = (e: unknown) => e instanceof Error ? e.message : 'board request failed'
const saveFailure = 'the board could not save your changes. your draft is kept. try again.'
// A failed history read names no transport detail (a browser's "Failed to fetch").
const historyFailure = 'could not load the history.'
const saveMessage = (e: unknown) => e instanceof api.BoardFailure ? e.message : saveFailure
// Newest first. Keeps the loaded items older than the first page's last item, and the cursor past them.
function firstPage(loaded: api.HistoryItem[], next: number | null, page: { items: api.HistoryItem[]; next_before: number | null }) {
  const last = page.items.at(-1)
  const at = last ? loaded.findIndex(item => item.operation_id === last.operation_id) : -1
  if (at < 0 || at === loaded.length - 1) return { history: page.items, historyNext: page.next_before }
  return { history: [...page.items, ...loaded.slice(at + 1)], historyNext: next }
}
function snapshot(scene: api.Scene): Baseline {
  const elements: Elements = new Map(scene.elements.map(row => [row.element.id, row.element]))
  validateRelationships(elements)
  const order = [...elements.keys()]
  for (const mark of [...scene.tombstones].sort((a,b) => a.position - b.position)) order.splice(mark.position, 0, mark.id)
  return { cursor: scene.cursor, revision: scene.revision, order, elements, revisions: new Map([...scene.elements.map(row => [row.element.id, row.revision] as const), ...scene.tombstones.map(row => [row.id, row.revision] as const)]) }
}
function ordered(order: string[], elements: Elements): Elements {
  const result: Elements = new Map()
  for (const id of order) { const element = elements.get(id); if (element) result.set(id, element) }
  for (const [id, element] of elements) if (!result.has(id)) result.set(id, element)
  return result
}
function dirty(before: Elements, after: Elements) {
  return !equal([...before.keys()], [...after.keys()]) || changedIds(before, after).length > 0
}

function applyMoves(order: string[], moves: api.Move[]) {
  const result = [...order]
  for (const { id, after, before } of moves) {
    result.splice(result.indexOf(id), 1)
    result.splice(before !== null ? result.indexOf(before) : after !== null ? result.indexOf(after) + 1 : result.length, 0, id)
  }
  return result
}

function moveIntents(base: Baseline, draft: Elements, preferred: string[]): api.MoveIntent[] {
  const old = [...base.elements.keys()].filter(id => draft.has(id))
  const desired = [...draft.keys()].filter(id => base.elements.has(id))
  if (equal(old, desired)) return []
  const rank = new Map(old.map((id, i) => [id, i]))
  const selected = new Set(preferred)
  // Keep a longest increasing subsequence, favoring unselected IDs on ties.
  const scores: number[] = [], parents: number[] = []
  let best = -1
  for (const [i, id] of desired.entries()) {
    let parent = -1
    for (let j = 0; j < i; j++) {
      if (rank.get(desired[j])! < rank.get(id)! && (parent < 0 || scores[j] > scores[parent])) parent = j
    }
    parents[i] = parent
    scores[i] = (scores[parent] ?? 0) + desired.length + (selected.has(id) ? 0 : 1)
    if (best < 0 || scores[i] > scores[best]) best = i
  }
  const kept = new Set<string>()
  for (let i = best; i >= 0; i = parents[i]) kept.add(desired[i])
  const ref = (id: string | undefined) => id === undefined ? null : { id, if_revision: base.revisions.get(id)! }
  return desired.flatMap((id, i) => {
    if (kept.has(id)) return []
    const right = desired.slice(i + 1).find(id => kept.has(id))
    const left = desired[i - 1]
    const after = right && left && rank.get(left)! > rank.get(right)! ? null : ref(left)
    return [{ op: 'move', id, if_revision: base.revisions.get(id)!, after, before: ref(right) }]
  })
}

function rebaseOrder(base: Baseline, elements: Elements, intents: api.MoveIntent[]) {
  const order = [...base.order, ...[...elements.keys()].filter(id => !base.revisions.has(id))]
  const moves = intents.filter(m => elements.has(m.id)).flatMap(m => {
    const after = m.after && elements.has(m.after.id) ? m.after.id : null
    const before = m.before && elements.has(m.before.id) ? m.before.id : null
    return after || before ? [{ id: m.id, after, before }] : []
  })
  return ordered(applyMoves(order, moves), elements)
}

export function advance(base: Baseline, delta: api.Delta): Baseline {
  if (delta.cursor <= base.cursor) {
    if (delta.board_revision > base.revision) throw new Error('watch cursor went backwards')
    return base
  }
  if (delta.board_revision !== base.revision + 1) throw new Error('watch missed a board revision')
  const elements = new Map(base.elements)
  const revisions = new Map(base.revisions)
  const additions = new Set(delta.created_ids)
  for (const [id, after] of delta.elements) {
    const previous = revisions.get(id)
    const revision = delta.revisions.get(id)
    if (revision !== (previous ?? 0) + 1 || (previous === undefined) !== additions.has(id) || (!after && !elements.has(id))) throw new Error(`invalid durable revision for ${id}`)
    if (after) elements.set(id, after)
    else elements.delete(id)
    revisions.set(id, revision)
  }
  const targets = new Set(delta.moves.map(m => m.id))
  const order = [...base.order, ...delta.created_ids].filter(id => !targets.has(id))
  let run: string[] = []
  let left: string | null = null
  for (const move of delta.moves) {
    if (!base.elements.has(move.id) || [move.after, move.before].some(i => i !== null && !elements.has(i))) throw new Error('invalid durable move')
    if (!run.length) left = move.after
    run.push(move.id)
    if (move.before !== null && targets.has(move.before)) continue
    const anchor = move.before ?? left
    const slot = anchor === null ? order.length : order.indexOf(anchor)
    if (slot < 0) throw new Error('invalid durable move anchor')
    order.splice(slot + (move.before === null && left !== null ? 1 : 0), 0, ...run)
    run = []
  }
  if (run.length) throw new Error('invalid durable move run')
  const live = order.filter(id => elements.has(id))
  for (const { id, after, before } of delta.moves) {
    const at = live.indexOf(id)
    if (at < 0 || (live[at - 1] ?? null) !== after || (live[at + 1] ?? null) !== before) throw new Error('invalid durable move neighbors')
  }
  validateRelationships(elements)
  return { cursor: delta.cursor, revision: delta.board_revision, order, elements: ordered(order, elements), revisions }
}
export function draftAgainst(before: Baseline, after: Baseline, draft: Elements, preferred: string[] = [], remoteMoves?: api.Move[]) {
  const moves = moveIntents(before, draft, preferred)
  const moved = new Set(moves.map(m => m.id))
  const local = changedIds(before.elements, draft)
  const remoteOrder = remoteMoves ?? moveIntents(before, after.elements, [...after.revisions].filter(([id, rev]) => before.revisions.get(id) !== rev).map(([id]) => id))
  const remotelyMoved = new Set(remoteOrder.map(m => m.id))
  const revisedTargets = remoteMoves === undefined ? [...moved].filter(id => before.revisions.get(id) !== after.revisions.get(id)) : []
  const remote = [...new Set([...changedIds(before.elements, after.elements), ...remotelyMoved, ...revisedTargets])]
  const related = closure(local, before.elements, after.elements, draft)
  const theirClosure = closure(remote, before.elements, after.elements, draft)
  const localIds = new Set(local)
  let collisions = remote.filter(id => moved.has(id) || (localIds.has(id) && (remotelyMoved.has(id) || !equal(draft.get(id), after.elements.get(id)))))
  const merged = new Map(after.elements)
  for (const id of local) {
    const mark = draft.get(id)
    if (mark) merged.set(id, mark)
    else merged.delete(id)
  }
  try { validateRelationships(merged) }
  catch (error) {
    collisions = [...new Set([...collisions, ...remote.filter(id => related.has(id) && theirClosure.has(id))])]
    if (!collisions.length) throw error
  }
  // Preserve the local side of each conflicting closure until the user chooses.
  if (collisions.length) for (const id of closure(collisions, before.elements, draft)) {
    const mark = draft.get(id)
    if (mark) merged.set(id, mark)
    else merged.delete(id)
  }
  return { merged: rebaseOrder(after, merged, moves), collisions }
}
export function browserOperations(base: Baseline, draft: Elements, preferred: string[] = []): api.Operation[] {
  validateRelationships(draft)
  const changed = changedIds(base.elements, draft)
  const edits = [...closure(changed, base.elements, draft)].flatMap<api.Operation>(id => {
    const element = draft.get(id)
    const if_revision = base.revisions.get(id)
    if (!element) return base.elements.has(id) && if_revision ? [{ op: 'delete', id, if_revision }] : []
    if (!if_revision) return [{ op: 'add', element }]
    return [{ op: base.elements.has(id) ? 'update' : 'restore', id, if_revision, element }]
  })
  return [...edits, ...moveIntents(base, draft, preferred)]
}

export class BoardSession {
  private state = initial
  private readonly listeners = new Set<() => void>()
  private life?: AbortController
  private stream?: AbortController
  private self?: string
  private base?: Baseline
  private draft?: Elements
  private editor?: Pick<ExcalidrawImperativeAPI, 'getSceneElementsIncludingDeleted'> & { replace: (elements: readonly ExcalidrawElement[]) => void }
  private queued: api.Delta[] = []
  private historyPending = false
  private generation = new Map<string, number>()
  private peers = new Map<string, api.Presence>()
  private received = new Map<number, string>()
  private gesture = false
  private busy = false
  private reading = false
  private deferred = false
  private localWrite?: { desired: Elements; targets: string[]; operation?: string; cursor?: number; waiting: boolean }
  private presenceTimer?: ReturnType<typeof setTimeout>
  private focus: string[] = []
  private layerTargets: string[] = []
  private target: api.Presence['target'] = null
  private sentPresence = ''
  private saveTimer?: ReturnType<typeof setTimeout>
  private lastError?: string
  private initialScene: readonly ExcalidrawElement[] = []

  constructor(readonly board: string, private readonly restore: typeof restoreElements) {}
  getSnapshot = () => this.state
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener) } }
  getInitial = () => this.initialScene
  attach = (editor: NonNullable<BoardSession['editor']>) => { this.editor = editor; this.paint() }
  private publish(patch: Partial<Status>) {
    if (Object.entries(patch).every(([key,value]) => Object.is(value, this.state[key as keyof Status]))) return
    this.state = { ...this.state, ...patch }
    for (const listener of this.listeners) listener()
  }
  private sharedPresence() { this.publish({ peers: [...this.peers.values()].filter(p => p.presence_id !== this.self) }) }
  private replacePeers(peers: api.Presence[]) { this.peers = new Map(peers.map(p => [p.presence_id, p])); this.generation.clear(); this.sharedPresence() }
  start = (forceScene = false) => {
    if (this.life) return
    const life = this.life = new AbortController()
    void this.connect(life.signal, forceScene || !this.base)
  }
  // Only the Board editor preloads. A validated scene is the baseline for the normal watch resume.
  openEditor = () => {
    if (this.life) return
    if (this.base) { this.start(); return }
    const life = this.life = new AbortController()
    this.publish({ transport: 'loading', issue: undefined })
    void this.preloadEditor(life)
  }
  private async preloadEditor(life: AbortController) {
    try {
      const scene = await api.getScene(this.board, life.signal)
      if (life.signal.aborted) return
      this.loadInitialScene(snapshot(scene))
      this.applyAuthoritativeTitle(scene.title)
      this.publish({ title: scene.title, revision: scene.revision, empty: !this.draft?.size, ready: true, issue: undefined })
    } catch (e) {
      if (!life.signal.aborted && !this.trashed(e)) this.publish({ transport: 'error', issue: message(e) })
      return
    } finally {
      if (this.life === life) this.life = undefined
    }
    if (!life.signal.aborted) this.start()
  }
  stop = () => {
    this.life?.abort(); this.life = undefined
    this.stream?.abort(); this.stream = undefined
    clearTimeout(this.saveTimer)
    clearTimeout(this.presenceTimer); this.presenceTimer = undefined
    this.queued = []; this.reading = false
    this.gesture = false; this.busy = false
    if (this.localWrite?.waiting) { this.localWrite = undefined; this.publish({ saving: false }) }
    this.endPresence()
    if (this.state.transport === 'live') this.publish({ transport: 'reconnecting' })
  }
  // Another tab or an agent moved the board to trash: every route now refuses it, so stop and say so.
  private trashed(e: unknown) {
    if (!api.isTrashed(e)) return false
    this.stop()
    // A rename still waiting for its reply was never saved, so the trashed state names the board by its saved title.
    this.publish({ transport: 'trashed', saving: false, title: this.renames ? this.savedTitle : this.state.title })
    return true
  }
  private endPresence() {
    const id = this.self
    this.self = undefined
    this.sentPresence = ''
    if (id) void api.done(this.board, id).catch(() => {})
  }
  private async connect(signal: AbortSignal, fresh: boolean) {
    let elapsed = 0
    let latency = 200
    let from = this.base?.cursor ?? 0
    while (!signal.aborted) {
      const link = this.stream = new AbortController()
      let attached = false
      let sceneRead: Promise<void> | undefined
      try {
        if (!this.self) {
          const joined = await api.createPresence(this.board, signal)
          if (signal.aborted) { void api.done(this.board, joined.session.presence_id).catch(() => {}); return }
          this.self = joined.session.presence_id
          if (fresh) from = joined.cursor
        }
        await api.watch(this.board, this.self, fresh ? from : this.base!.cursor, link, frame => {
          if (signal.aborted || link.signal.aborted) return
          if (frame.type === 'snapshot') {
            if (attached) throw new Error('unexpected watch snapshot')
            attached = true
            this.applyAuthoritativeTitle(frame.title)
            this.publish({ title: frame.title })
            this.replacePeers(frame.presence)
            if (fresh) {
              this.reading = true
              sceneRead = this.refreshScene(link.signal, frame.cursor).catch(e => { if (!link.signal.aborted && !this.trashed(e)) { this.lastError = message(e); link.abort() } })
            } else this.live()
            elapsed = 0; latency = 200
          } else {
            if (!attached) throw new Error('watch did not attach')
            if (frame.type === 'title') { this.applyAuthoritativeTitle(frame.title); this.publish({ title: frame.title }) }
            else if (frame.type === 'presence') {
              const id = frame.presence.presence_id
              if (frame.generation <= (this.generation.get(id) ?? 0)) return
              this.generation.set(id, frame.generation)
              if (frame.remove) this.peers.delete(id)
              else this.peers.set(id, frame.presence)
              this.sharedPresence()
            } else {
              this.queued.push(frame)
              if (this.queued.length > 512) throw new Error('board replay is too large')
              this.drain()
            }
          }
        })
      } catch (e) {
        if (signal.aborted || this.trashed(e)) return
        if (e instanceof api.BoardFailure && e.status === 404) {
          if (e.code === 'presence_expired') { this.endPresence(); fresh = true }
          else { this.publish({ transport: 'error', issue: e.message }); return }
        } else if (e instanceof api.BoardFailure && e.code === 'presence_attached') {
          // The previous request is already aborted; allow the server to detach it before retrying.
        } else if (e instanceof api.BoardFailure && ['cursor_ahead', 'cursor_pruned'].includes(e.code)) {
          this.publish({ transport: 'resync', issue: e.message }); return
        } else if (this.lastError || (e instanceof Error && !(e instanceof TypeError) && e.name !== 'AbortError' && !(e instanceof api.BoardFailure && e.status >= 500))) {
          this.publish({ transport: 'resync', issue: this.lastError ?? message(e) }); return
        }
      } finally {
        link.abort()
        await sceneRead
        this.reading = false
      }
      if (signal.aborted) return
      if (this.lastError) { this.publish({ transport: 'resync', issue: this.lastError }); return }
      fresh = !this.base || fresh && this.state.transport !== 'live'
      this.queued = []
      this.publish({ transport: elapsed >= 5000 ? 'disconnected' : 'reconnecting' })
      await delay(latency, signal)
      elapsed += latency
      latency = Math.min(5000, latency * 2)
      if (elapsed >= 40000) { this.endPresence(); fresh = true; elapsed = 0 }
    }
  }
  private live() { this.publish({ transport: 'live' }); this.schedule(); this.schedulePresence() }
  private async refreshScene(signal: AbortSignal, attachedCursor: number) {
    const scene = await api.getScene(this.board, signal)
    if (signal.aborted) return
    const next = snapshot(scene)
    if (next.cursor < attachedCursor || (this.base && next.cursor < this.base.cursor)) throw new Error('scene is older than the attached watch')
    if (this.base) this.integrate(next, this.localWrite?.cursor !== undefined && next.cursor >= this.localWrite.cursor ? this.localWrite.operation : undefined)
    else this.loadInitialScene(next)
    this.reading = false
    this.drain()
    this.applyAuthoritativeTitle(scene.title)
    this.publish({ title: scene.title, revision: this.base!.revision, empty: !this.draft?.size, ready: true })
    this.live()
  }
  private loadInitialScene(scene: Baseline) {
    this.initialScene = hydrate(this.restore, scene.elements, scene.revisions)
    this.base = scene; this.draft = scene.elements
    void this.loadHistory()
  }
  private drain() {
    if (!this.base || this.reading || this.busy || this.gesture || this.localWrite?.waiting) return
    while (this.queued.length) {
      const delta = this.queued[0]
      const old = this.received.get(delta.cursor)
      const identity = JSON.stringify([delta.operation_id, delta.board_revision, [...delta.elements], [...delta.revisions], delta.created_ids, delta.moves])
      if (old && old !== identity) throw new Error('watch replay changed a durable event')
      const next = advance(this.base, delta)
      if (next !== this.base) {
        this.integrate(next, delta.operation_id, delta.moves)
        this.received.set(delta.cursor, identity)
        if (this.received.size > 64) this.received.delete(this.received.keys().next().value!)
      }
      this.queued.shift()
    }
  }
  private integrate(next: Baseline, operation?: string, remoteMoves?: api.Move[]) {
    const before = this.base!
    let comparison = before
    if (operation && operation === this.localWrite?.operation) {
      comparison = { ...before, elements: this.localWrite.desired }
      remoteMoves = []
      this.localWrite = undefined
      this.publish({ saving: false })
    }
    const draft = this.draft ?? before.elements
    const result = draftAgainst(comparison, next, draft, this.layerTargets, remoteMoves)
    if (this.localWrite) this.localWrite.desired = draftAgainst(before, next, this.localWrite.desired, this.localWrite.targets, remoteMoves).merged
    const additions = result.collisions.map(id => ({ id, expected_revision: before.revisions.get(id) ?? null, current_revision: next.revisions.get(id) ?? null }))
    const conflicts = new Map(this.state.conflict.map(change => [change.id, { ...change, current_revision: next.revisions.get(change.id) ?? null }]))
    for (const change of additions) if (!conflicts.has(change.id)) conflicts.set(change.id, change)
    this.base = next
    this.draft = result.merged
    this.paint()
    if (conflicts.size) {
      const deletedConflict = [...conflicts.keys()].find(id => !next.elements.has(id) && this.draft?.has(id) && next.revisions.has(id))
      this.publish({ deletedConflict, conflict: [...conflicts.values()], dirty: true, revision: next.revision })
    } else {
      this.publish({ revision: next.revision, empty: !this.draft.size, dirty: dirty(next.elements, this.draft) })
      this.schedule()
    }
    void this.loadHistory()
  }
  private paint() {
    if (!this.editor || !this.base || !this.draft || this.gesture || this.busy) return
    this.editor.replace(hydrate(this.restore, this.draft, this.base.revisions, this.editor.getSceneElementsIncludingDeleted()))
  }
  setGesture = (active: boolean) => { this.gesture = active; if (!active) this.schedule() }
  changed = (elements: readonly ExcalidrawElement[], state: AppState) => {
    if (!this.base) return
    const focus = Object.keys(state.selectedElementIds).filter(id => state.selectedElementIds[id] && this.base!.elements.has(id)).sort()
    if (!equal(focus, this.focus)) { this.focus = focus; this.schedulePresence() }
    this.busy = !!(state.editingTextElement || state.newElement || state.isResizing || state.isRotating || state.editingLinearElement)
    if (this.busy || this.gesture) return
    try {
      const draft = projectScene(elements, this.draft ?? this.base.elements, new Set(this.base.revisions.keys()))
      const previous = this.draft ?? this.base.elements
      if (!equal([...previous.keys()].filter(id => draft.has(id)), [...draft.keys()].filter(id => previous.has(id)))) {
        this.layerTargets = [...new Set([...focus, ...this.layerTargets])]
      }
      this.draft = draft
      this.publish({ dirty: dirty(this.base.elements, draft), empty: !draft.size })
    } catch (e) {
      this.publish({ issue: message(e) }); this.paint()
    }
    this.schedule()
  }
  point = (target: api.Presence['target']) => { this.target = target; this.schedulePresence() }
  private schedulePresence() {
    if (this.presenceTimer || !this.self || !this.life || this.state.transport !== 'live') return
    const p = this.self
    const signal = this.life.signal
    this.presenceTimer = setTimeout(() => {
      this.presenceTimer = undefined
      if (this.self !== p || signal.aborted || this.state.transport !== 'live') return
      const metadata = JSON.stringify([this.focus, this.target])
      if (metadata === this.sentPresence) return
      this.sentPresence = metadata
      void api.updatePresence(this.board, p, this.focus, this.target, signal).catch(() => {})
    }, 100)
  }
  private renames = 0
  private savedTitle = ''
  private renameGeneration = 0
  private titleAuthorityGeneration = 0
  private applyAuthoritativeTitle(title: string) {
    this.savedTitle = title
    this.titleAuthorityGeneration = this.renameGeneration
  }
  rename = async (title: string) => {
    const previous = this.state.title
    const generation = ++this.renameGeneration
    if (!this.renames++) this.savedTitle = previous
    this.publish({ title })
    try {
      const saved = (await api.renameBoard(this.board, title)).title
      if (generation > this.titleAuthorityGeneration) {
        this.savedTitle = saved
        this.titleAuthorityGeneration = generation
      }
      if (this.state.title === title) this.publish({ title: saved }) // a newer title (a live frame) wins over a slow reply
    }
    catch (e) {
      // A board in trash refuses the rename: the editor shows the one trashed state, not a rename error.
      if (this.trashed(e)) return
      if (this.state.title === title) this.publish({ title: previous })
      throw e
    }
    finally { this.renames-- }
  }
  notice = (issue: string) => this.publish({ issue })
  dismiss = () => this.publish({ issue: undefined })
  private schedule() {
    clearTimeout(this.saveTimer)
    if (this.gesture || this.busy || !this.base || !this.life) return
    this.saveTimer = setTimeout(() => {
      try { this.drain() } catch (e) { this.lastError = message(e); this.stream?.abort(); return }
      void this.save()
    }, this.state.dirty && !this.flushing ? 350 : 0)
  }
  private flushing = false
  // Saves the draft at once. True when the server holds every edit; false when a save cannot finish (conflict, failure, offline).
  flush = () => new Promise<boolean>(resolve => {
    this.flushing = true
    const done = (saved: boolean) => { this.flushing = false; unsubscribe(); clearTimeout(timer); resolve(saved) }
    const check = () => {
      if (!this.state.dirty && !this.state.saving) done(true)
      else if (this.state.conflict.length || this.deferred || this.state.transport !== 'live') done(false)
    }
    const unsubscribe = this.subscribe(check)
    const timer = setTimeout(() => done(false), 10_000)
    check()
    if (this.flushing) this.schedule()
  })
  private async save() {
    if (this.gesture || this.busy || this.deferred || this.state.transport !== 'live' || !this.base || !this.draft || this.state.conflict.length || this.localWrite || !this.state.dirty || !this.life) return
    const desired = this.draft
    let operations: api.Operation[]
    try { operations = browserOperations(this.base, desired, this.layerTargets) } catch (e) { this.deferred = true; this.notice(message(e)); return }
    if (operations.length) await this.submit(signal => api.apply(this.board, operations, signal), desired)
    else { this.draft = ordered(this.base.order, desired); this.paint(); this.publish({ dirty: false }) }
  }
  private async submit(write: (signal: AbortSignal) => ReturnType<typeof api.apply>, desired: Elements, undo?: string) {
    const signal = this.life!.signal
    const pending: NonNullable<BoardSession['localWrite']> = { desired, targets: this.layerTargets, waiting: true }
    this.localWrite = pending
    this.publish({ saving: true, issue: undefined, undoFailure: undefined })
    try {
      const ack = await write(signal)
      if (signal.aborted) return
      if (ack.cursor <= this.base!.cursor) throw new Error('write acknowledgement is older than the board')
      pending.operation = ack.operation_id
      pending.cursor = ack.cursor
      pending.waiting = false
    } catch (e) {
      if (signal.aborted || this.trashed(e)) return
      this.localWrite = undefined
      const changes = e instanceof api.BoardFailure ? e.changes : []
      this.deferred = true
      if (undo) this.publish({ saving: false, undoFailure: { operation: undo, message: saveMessage(e), changes } })
      else this.publish({ saving: false, issue: saveMessage(e), conflict: changes })
    }
    try { this.drain() } catch (e) { this.lastError = message(e); this.stream?.abort() }
  }
  reconnect = () => {
    const requireScene = this.state.transport === 'resync'
    this.stop(); this.lastError = undefined; this.deferred = false
    this.publish({ transport: 'reconnecting', issue: undefined })
    this.start(requireScene)
  }
  retry = () => { this.deferred = false; this.dismiss(); this.schedule() }
  recover = (action: 'current' | 'retry' | 'reload') => {
    if (!this.base || !this.draft || this.gesture || this.busy || this.localWrite) return
    if (action === 'retry') {
      if (this.state.conflict.some(change => change.current_revision !== null && !this.base!.elements.has(change.id) && this.draft!.has(change.id))) return
      try { validateRelationships(this.draft) } catch (e) { this.notice(message(e)); return }
    } else if (action === 'current') {
      const merged = new Map(this.draft)
      for (const id of closure(this.state.conflict.map(change => change.id), this.base.elements, this.draft)) {
        const current = this.base.elements.get(id)
        if (current) merged.set(id, current)
        else merged.delete(id)
      }
      const rejected = new Set(this.state.conflict.map(c => c.id))
      const moves = moveIntents(this.base, this.draft, this.layerTargets).filter(m => !rejected.has(m.id) && !rejected.has(m.after?.id ?? '') && !rejected.has(m.before?.id ?? ''))
      this.draft = rebaseOrder(this.base, merged, moves)
    } else {
      this.draft = this.base.elements
    }
    this.publish({ conflict: [], deletedConflict: undefined, issue: undefined, dirty: dirty(this.base.elements, this.draft), undoFailure: undefined })
    this.paint()
    if (action === 'reload') { this.stop(); this.lastError = undefined; this.deferred = false; this.publish({ transport: 'reconnecting' }); this.start(true) }
    else this.retry()
  }
  // A reload asked for during a read runs once when that read ends. A reload merges the first page into the loaded
  // older pages; when the first page does not reach them (a gap), it replaces them.
  loadHistory = async (more = false) => {
    const signal = this.life?.signal
    if (!signal) return
    if (this.state.historyLoading) { if (!more) this.historyPending = true; return }
    this.publish({ historyLoading: true, historyError: undefined })
    try {
      const result = await api.history(this.board, more ? this.state.historyNext : null, signal)
      if (!signal.aborted) this.publish(more
        ? { history: [...this.state.history, ...result.items], historyNext: result.next_before }
        : firstPage(this.state.history, this.state.historyNext, result))
    } catch (e) { if (!signal.aborted && !this.trashed(e)) this.publish({ historyError: { message: historyFailure, older: more } }) }
    finally {
      if (!signal.aborted) this.publish({ historyLoading: false })
      const pending = this.historyPending
      this.historyPending = false
      if (pending && !signal.aborted) void this.loadHistory()
    }
  }
  undoOperation = async (id: string) => {
    if (!this.base || !this.life || this.state.dirty || this.state.transport !== 'live' || this.localWrite) return
    await this.submit(signal => api.undo(this.board, id, signal), this.base.elements, id)
  }
}
