import { expect, test } from 'bun:test'
import { canonicalizeHumanElements } from '../src/boardScene'
import type { BoardDocument, BoardFailure, BoardHistory } from '../src/pages/boardApi'
import { createBoardSession, emptyBoardView } from '../src/pages/boardSession'

const deferred = <T>() => Promise.withResolvers<T>()
const mark = (id: string, version = 1) => ({ id, type: 'rectangle', version })
const snapshot = (version = 1, cursor = 5, elements: BoardDocument['elements'] = []): BoardDocument => ({
  id: 'board', title: 'board', version, change_cursor: cursor, updated_at: '', elements,
  turn: { state: 'human', turn_id: null, agent: null }, structure: { items: [] }, layout: { items: [], bounds: null },
  image: { media_type: 'image/png', url: '', warnings: [] },
})
const failure = (status: number, code: string, body = {}): BoardFailure => Object.assign(new Error(code), { status, code, body })
const history = (turns: BoardHistory['turns'] = [], next_before: number | null = null): BoardHistory => ({ items: [], turns, next_before })
const review = (overrides: Partial<BoardHistory['turns'][number]> = {}): BoardHistory['turns'][number] => ({
  turn_id: 'turn', state: 'finished', agent: 'zeta', base_version: 1, last_version: 3, finished_version: 3,
  summary: 'done', created_at: '', claimed_at: '', finished_at: '', undone_at: null, can_take_back: false,
  can_undo: true, apply_count: 2, changes: [{ id: 'api', status: 'added' }], undo_unavailable_reason: null, ...overrides,
})

class TestStream extends EventTarget {
  closed = false
  onopen: EventSource['onopen'] = null
  onerror: EventSource['onerror'] = null
  constructor(readonly cursor: string | null) { super() }
  close() { this.closed = true }
  emit(kind: 'board' | 'reset', body: object, lastEventId = '') {
    this.dispatchEvent(new MessageEvent(kind, { data: JSON.stringify({ board_id: 'board', ...body }), lastEventId }))
  }
  board(cursor: number, version: number) { this.emit('board', { version, kind: 'save', turn: {} }, String(cursor)) }
  reset(version = 1) { this.emit('reset', { current_version: version, current_cursor: 42, reason: 'cursor_pruned' }) }
}

function setup() {
  const streams: TestStream[] = [], timers = new Map<() => void, number>()
  const reads: (ReturnType<typeof deferred<BoardDocument>> & { signal: AbortSignal | undefined })[] = []
  const writes: (typeof reads[number] & { version: number; ids: unknown[] })[] = []
  const handoffs: (typeof reads[number] & { version: number })[] = []
  const histories: (ReturnType<typeof deferred<BoardHistory>> & { before: number | undefined })[] = []
  const takeBacks: (typeof reads[number] & { turnId: string; version: number })[] = []
  const undos: (typeof reads[number] & { turnId: string; version: number })[] = []
  let view = emptyBoardView
  let online = true
  const session = createBoardSession('board', next => { view = next }, {
    getBoard: (_, signal) => { const request = { ...deferred<BoardDocument>(), signal }; reads.push(request); return request.promise },
    saveBoard: (_, version, elements, signal) => { const request = { ...deferred<BoardDocument>(), version, ids: elements.map(e => e.id), signal }; writes.push(request); return request.promise },
    handoffBoard: (_, version, signal) => { const request = { ...deferred<BoardDocument>(), version, signal }; handoffs.push(request); return request.promise },
    getBoardHistory: (_, _limit, before) => { const request = { ...deferred<BoardHistory>(), before }; histories.push(request); return request.promise },
    takeBackBoard: (_, turnId, version, signal) => { const request = { ...deferred<BoardDocument>(), turnId, version, signal }; takeBacks.push(request); return request.promise },
    undoBoard: (_, turnId, version, signal) => { const request = { ...deferred<BoardDocument>(), turnId, version, signal }; undos.push(request); return request.promise },
    online: () => online,
    stream: url => { const stream = new TestStream(new URL(url, 'https://example.invalid').searchParams.get('after')); streams.push(stream); return stream },
    delay: (fn, ms) => { timers.set(fn, ms); return () => { timers.delete(fn) } },
  })
  const settle = async () => { for (let i = 0; i < 12; i++) await Promise.resolve() }
  async function tick() { const fn = timers.keys().next().value!; expect(fn).toBeDefined(); timers.delete(fn); fn(); await settle() }
  async function start(turns: BoardHistory['turns'] = []) { reads[0].resolve(snapshot()); await settle(); histories[0].resolve(history(turns)); await settle() }
  return { session, reads, writes, handoffs, histories, takeBacks, undos, streams, timers, start, tick, settle, get view() { return view }, offline() { online = false; session.reconnect() }, online() { online = true } }
}

test('one write at a time; only the last local revision clears unsaved', async () => {
  const h = setup(); await h.start()
  h.session.edit([mark('one')]); void h.session.save()
  h.session.edit([mark('two')]); void h.session.save(); await h.tick()
  expect(h.writes.map(w => w.ids)).toEqual([['one']])
  h.writes[0].resolve(snapshot(2)); await h.settle()
  expect(h.view.save).toBe('unsaved')
  expect(h.view.draft.map(e => e.id)).toEqual(['two'])
  await h.tick(); expect(h.writes.map(w => [w.version, w.ids])).toEqual([[1, ['one']], [2, ['two']]])
  h.writes[1].resolve(snapshot(3)); await h.settle()
  expect(h.view.save).toBe('saved')
  expect(h.streams.filter(s => !s.closed)).toHaveLength(1)
  h.session.dispose()
})

test('cursor gaps are valid, duplicate or older IDs and non-newer versions do not replace', async () => {
  const h = setup(); await h.start(); const first = h.streams[0]
  first.board(50, 1); first.board(50, 5); first.board(49, 5); first.board(51, 0)
  expect(h.reads).toHaveLength(1)
  first.board(70, 2); expect(h.reads).toHaveLength(2)
  h.reads[1].resolve(snapshot(2, 71, [mark('new')])); await h.settle()
  expect(h.view.scene.map(e => e.id)).toEqual(['new']); expect(h.streams[1].cursor).toBe('71')
  first.board(99, 6); expect(h.reads).toHaveLength(2)
  h.streams[1].reset(2); h.reads[2].resolve(snapshot(2, 4, [mark('same-version')])); await h.settle()
  expect(h.view.scene.map(e => e.id)).toEqual(['new']); expect(h.streams[2].cursor).toBe('4')
  h.session.edit([mark('local')]); void h.session.save(); h.writes[0].resolve(snapshot(2)); await h.settle()
  expect(h.view.save).toBe('unsaved')
  h.session.dispose()
})

test('reset fetch failure retries the snapshot once, then owns one live stream', async () => {
  const h = setup(); await h.start(); const first = h.streams[0]
  first.reset(3); first.reset(3); first.onerror?.call(first as never, new Event('error'))
  h.session.reconnect(); expect(h.reads).toHaveLength(2)
  expect(first.closed).toBe(true)
  h.reads[1].reject(failure(503, 'database_busy')); await h.settle()
  expect([...h.timers.values()]).toEqual([1000]); expect(h.streams).toHaveLength(1)
  await h.tick(); expect(h.reads).toHaveLength(3)
  h.reads[2].resolve(snapshot(3, 17)); await h.settle()
  h.session.reconnect(); h.session.reconnect()
  expect(h.streams.map(s => s.cursor)).toEqual(['5', '17'])
  expect(h.timers.size).toBe(0)
  h.streams[1].onerror?.call(h.streams[1] as never, new Event('error'))
  h.streams[1].onerror?.call(h.streams[1] as never, new Event('error'))
  expect(h.timers.size).toBe(1)
  h.offline(); expect(h.timers.size).toBe(0)
  h.session.dispose()
})

test('editing during reset preserves the dirty draft without save or reconnect', async () => {
  const h = setup(); await h.start(); h.streams[0].reset(2)
  h.session.edit([mark('keep')]); expect(h.view.save).toBe('conflict')
  h.reads[1].resolve(snapshot(2, 23, [mark('remote')])); await h.settle()
  h.session.reconnect(); expect(h.timers.size).toBe(0); expect(h.streams).toHaveLength(1)
  expect(h.view.draft.map(e => e.id)).toEqual(['keep']); expect(h.view.document?.version).toBe(1)
  await h.session.reload()
  expect(h.view.scene.map(e => e.id)).toEqual(['remote']); expect(h.streams[1].cursor).toBe('23')
  h.session.dispose()
})

test('overlap retains IDs and allows corrected save; stale 409/412 remain terminal', async () => {
  const h = setup(); await h.start(); h.session.edit([mark('keep'), mark('move')]); void h.session.save()
  h.writes[0].reject(failure(409, 'scene_overlaps_agent_layer', { element_ids: ['move'] })); await h.settle()
  expect(h.view.overlap).toEqual(['move']); expect(h.view.save).toBe('unsaved')
  h.session.edit([mark('keep'), mark('move', 2)]); await h.tick()
  expect(h.writes[1].ids).toEqual(['keep', 'move']); h.writes[1].resolve(snapshot(2)); await h.settle()
  expect(h.view.save).toBe('saved')
  for (const status of [409, 412]) {
    h.session.edit([mark('keep', status)]); void h.session.save()
    h.writes.at(-1)!.reject(failure(status, status === 409 ? 'stale_version' : 'request_failed')); await h.settle()
    expect(h.view.save).toBe('conflict'); expect(h.view.overlap).toBeNull()
    h.session.edit([mark('keep', status + 100)]); expect(await h.session.save()).toBe(false); expect(h.timers.size).toBe(0)
    void h.session.reload(); h.reads.at(-1)!.resolve(snapshot(status)); await h.settle()
  }
  h.session.dispose()
})

test('503 retains a draft and retries the current revision; handoff flushes before posting', async () => {
  const h = setup(); await h.start(); h.session.edit([mark('one')]); void h.session.save()
  h.writes[0].reject(failure(503, 'database_busy')); await h.settle()
  expect(h.view.save).toBe('unsaved'); expect(h.view.draft.map(e => e.id)).toEqual(['one']); expect([...h.timers.values()]).toEqual([2000])
  await h.tick(); expect(h.writes[1].ids).toEqual(['one']); expect(h.writes[1].version).toBe(1)
  h.session.edit([mark('newer')]); void h.session.handoff(); expect(h.handoffs).toHaveLength(0)
  h.writes[1].resolve(snapshot(2)); await h.settle(); expect(h.writes[2].ids).toEqual(['newer']); expect(h.handoffs).toHaveLength(0)
  h.writes[2].resolve(snapshot(3)); await h.settle(); expect(h.handoffs.map(w => w.version)).toEqual([3])
  const next = snapshot(4); next.turn.state = 'agent_waiting'; h.handoffs[0].resolve(next); await h.settle()
  expect(h.view.document?.turn.state).toBe('agent_waiting'); expect(h.timers.size).toBe(0)
  h.session.dispose()
})

test('dispose aborts reads and writes and rejects late completions without reopening', async () => {
  const a = setup(); a.session.dispose(); expect(a.reads[0].signal?.aborted).toBe(true)
  a.reads[0].resolve(snapshot()); await a.settle(); expect(a.streams).toHaveLength(0)
  const h = setup(); await h.start(); h.session.edit([mark('first')]); void h.session.save(); h.session.edit([mark('second')])
  h.session.dispose(); expect(h.writes[0].signal?.aborted).toBe(true); expect(h.timers.size).toBe(0)
  h.writes[0].resolve(snapshot(2)); await h.settle(); expect(h.view.document?.version).toBe(1); expect(h.streams.every(s => s.closed)).toBe(true)
})

test('late history cannot replace a dirty draft or start another transport', async () => {
  const h = setup(); await h.start()
  void h.session.refreshHistory(); expect(h.histories).toHaveLength(2)
  h.session.edit([mark('local', 2)])
  h.histories[1].resolve(history([review()])); await h.settle()
  expect(h.view.draft.map(element => element.id)).toEqual(['local'])
  expect(h.view.save).toBe('unsaved')
  expect(h.streams.filter(stream => !stream.closed)).toHaveLength(0)
  h.session.dispose()
})

test('take-back and undo install only canonical responses and ignore duplicate submits', async () => {
  const take = setup(); await take.start([review({ state: 'active', can_take_back: true, can_undo: false, finished_version: null })])
  void take.session.takeBack('turn'); void take.session.takeBack('turn')
  expect(take.takeBacks).toHaveLength(1); expect(take.view.document?.version).toBe(1)
  const restored = snapshot(2, 18)
  restored.layout = { anchor: { x: 44, y: 55 }, items: [], bounds: { min_x: 44, min_y: 55, max_x: 124, max_y: 85 } }
  take.takeBacks[0].resolve(restored); await take.settle()
  expect(take.view.document?.layout).toEqual(restored.layout); expect(take.view.notice).toBe('agent turn taken back.')
  expect(take.histories).toHaveLength(2); take.histories[1].resolve(history()); await take.settle()
  expect(take.streams.at(-1)?.cursor).toBe('18'); take.session.dispose()

  const undo = setup(); await undo.start([review()])
  void undo.session.undo('turn'); void undo.session.undo('turn')
  expect(undo.undos).toHaveLength(1); expect(undo.view.document?.version).toBe(1)
  const undone = snapshot(2, 19, [mark('human')]); undo.undos[0].resolve(undone); await undo.settle()
  expect(undo.view.scene.map(element => element.id)).toEqual(['human']); expect(undo.view.notice).toBe('agent turn undone.')
  undo.histories[1].resolve(history()); await undo.settle(); expect(undo.streams.at(-1)?.cursor).toBe('19')
  undo.session.dispose()
})

test('stale undo keeps the scene and persists its explanation while canonical state refreshes', async () => {
  const h = setup(); await h.start([review()]); const original = h.view.scene
  void h.session.undo('turn'); h.undos[0].reject(failure(409, 'undo_unavailable')); await h.settle()
  expect(h.view.scene).toBe(original); expect(h.view.history?.turns[0].can_undo).toBe(false)
  expect(h.view.history?.turns[0].undo_unavailable_reason).toBe('newer work exists; this turn can no longer be undone.')
  expect(h.histories).toHaveLength(2); expect(h.reads).toHaveLength(2)
  h.histories[1].resolve(history([review({ can_undo: false, changes: null, undo_unavailable_reason: 'newer work exists; this turn can no longer be undone.' })]))
  h.reads[1].resolve(snapshot(2, 20, [mark('remote')])); await h.settle()
  expect(h.view.scene.map(element => element.id)).toEqual(['remote'])
  h.session.dispose()
})

test('retry now cancels the retry timer and leaves one live transport owner', async () => {
  const h = setup(); await h.start(); const first = h.streams[0]
  first.onerror?.call(first as never, new Event('error'))
  expect(h.timers.size).toBe(1)
  h.session.retryNow(); expect(h.timers.size).toBe(0)
  expect(h.streams.filter(stream => !stream.closed)).toHaveLength(1)
  const second = h.streams.at(-1)!; h.session.retryNow()
  expect(second.closed).toBe(true); expect(h.streams.filter(stream => !stream.closed)).toHaveLength(1)
  expect(h.timers.size).toBe(0)
  h.session.dispose()
})

test('human canonical save rejects live unsupported elements, not deleted marks', () => {
  for (const type of ['arrow', 'diamond', 'ellipse', 'line', 'frame', 'image']) {
    const mark = { id: 'unsupported', type }
    expect(() => canonicalizeHumanElements([mark])).toThrow(/unsupported/)
    expect(canonicalizeHumanElements([{ ...mark, isDeleted: true }])).toEqual([])
  }
})
