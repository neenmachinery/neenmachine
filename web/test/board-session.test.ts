import { expect, test } from 'bun:test'
import { mock } from 'node:test'
import type { AppState } from '@excalidraw/excalidraw/types'
import { classifyScene, closure, elbowNotice, imageNotice, invalidSceneNotice, linkNotice, parseElement } from '../src/boardScene'
import { BoardFailure, parseScene, parseWatchEvent, renderPng, type Delta } from '../src/pages/boardApi'
import { advance, BoardSession, browserOperations, draftAgainst } from '../src/pages/boardSession'

const mark = (id: string, x = 100) => parseElement({ id, type: 'rectangle', x, y: 100, width: 80, height: 60, angle: 0, strokeColor: '#1e1e1e', backgroundColor: 'transparent', fillStyle: 'solid', strokeWidth: 2, strokeStyle: 'solid', roughness: 0, opacity: 100, groupIds: [], frameId: null, roundness: null, seed: 145, boundElements: null, locked: false })
const elements = (...items: ReturnType<typeof mark>[]) => new Map(items.map(e => [e.id, e]))
const head = { id: 'board', title: 'test board', revision: 2, updated_at: '2026-12-02T00:00:00Z', cursor: 10, tombstones: [], elements: [{ element: mark('a'), revision: 2 }], presence: [] }
const base = { cursor: 10, revision: 2, order: ['a', 'gone'], elements: elements(mark('a')), revisions: new Map([['a', 2], ['gone', 2]]) }
const human = { kind: 'human', name: 'one', login: null }
const delta = (overrides: Record<string, unknown> = {}, cursor = '20') => parseWatchEvent('delta', { board_revision: 3, operation_id: 'op', actor: human, summary: 'update', occurred_at: head.updated_at, elements: { a: mark('a', 120) }, element_revisions: { a: 3 }, created_ids: [], moves: [], ...overrides }, cursor) as Delta

const freehand = { ...mark('freehand'), type: 'freedraw', points: [[0, 0], [20, 10]], pressures: [0.3, 0.7], simulatePressure: false }
const line = { points: [[0, 0], [20, 10]], lastCommittedPoint: null }

for (const [name, item] of Object.entries({
  rectangle: mark('rect'), diamond: { ...mark('diamond'), type: 'diamond' }, ellipse: { ...mark('ellipse'), type: 'ellipse' },
  frame: { ...mark('frame'), type: 'frame', name: 'notes', strokeColor: '#bbb' },
  text: { ...mark('text'), type: 'text', fontSize: 20, fontFamily: 5, lineHeight: 1.25, text: 'hello', originalText: 'hello', textAlign: 'left', verticalAlign: 'top', containerId: null, autoResize: true },
  line: { ...mark('line'), ...line, type: 'line' }, arrow: { ...mark('arrow'), ...line, type: 'arrow', endArrowhead: 'arrow' },
  'migrated freehand': freehand,
})) test(`scene ingress projects ${name} without editor or copied agent metadata`, () => {
  const result = classifyScene([{ ...item, version: 9, index: 'a0', link: null, customData: { board: { semanticId: 'fixture' } } }])
  expect(result).toEqual({ elements: [parseElement(item)] })
})

const rectangle = mark('rect')
for (const [name, input, issue] of [
  ['image overrides link', [{ ...rectangle, link: 'https://example.com' }, { ...rectangle, type: 'image' }], imageNotice],
  ['linked rectangle', [{ ...rectangle, link: 'https://example.com' }], linkNotice],
  ['iframe', [{ ...rectangle, type: 'iframe' }], linkNotice],
  ['embeddable', [{ ...rectangle, type: 'embeddable' }], linkNotice],
  ['elbow', [{ ...rectangle, type: 'arrow', ...line, elbowed: true }], elbowNotice],
  ['magic frame', [{ ...rectangle, type: 'magicframe' }], invalidSceneNotice],
  ['unknown type in mixed input', [rectangle, { ...rectangle, type: 'future-shape' }], invalidSceneNotice],
  ['unsupported freehand variant', [{ ...freehand, type: 'draw' }], invalidSceneNotice],
  ['malformed pressure', [{ ...freehand, pressures: [0.3] }], invalidSceneNotice],
  ['unknown geometry field', [{ ...rectangle, geometry: {} }], invalidSceneNotice],
  ['noncanonical stroke width', [{ ...rectangle, strokeWidth: 7 }], invalidSceneNotice],
  ['missing required field', [{ ...rectangle, width: undefined }], invalidSceneNotice],
  ['duplicate IDs', [rectangle, rectangle], invalidSceneNotice],
  ['malformed element', [null], invalidSceneNotice],
  ['malformed scene', { elements: [] }, invalidSceneNotice],
  ['malformed nested binding', [{ ...rectangle, type: 'line', ...line, startBinding: undefined, endBinding: [] }], invalidSceneNotice],
  ['throwing input', [{ get type() { throw new Error('unreadable') } }], invalidSceneNotice],
] as const) test(`scene ingress rejects ${name} without throwing`, () => {
  expect(classifyScene(input)).toEqual({ issue })
})

test('accepts migrated shape and direction intent', () => {
  const shape = { ...mark('shape'), customData: { board: { legacyShape: 'database' } } }
  const frame = { ...mark('frame'), type: 'frame', customData: { board: { legacyDirection: 'down' } } }
  expect(parseElement(shape)).toEqual(shape)
  expect(parseElement(frame)).toEqual(frame)
})

test('scene ingress preserves copied local relations and detaches relations outside the copy', () => {
  const frame = { ...mark('frame'), type: 'frame', strokeColor: '#bbb' }
  const child = { ...mark('child'), frameId: 'frame' }
  expect(classifyScene([frame, child])).toEqual({ elements: [frame, child] })
  expect(classifyScene([child])).toEqual({ elements: [mark('child')] })
  expect(classifyScene([{ ...frame, frameId: 'inner' }, { ...frame, id: 'inner', frameId: 'frame' }])).toEqual({ issue: invalidSceneNotice })
})

test('wire rejects partial deltas and malformed canonical snapshots before integration', () => {
  expect(() => parseScene({ ...head, elements: [{ element: { ...mark('a'), x: '100' }, revision: 2 }] }, 'board')).toThrow()
  expect(() => delta({ element_revisions: {} })).toThrow()
  expect(() => delta({ created_ids: ['a'] })).toThrow()
  expect(() => delta({}, '9007199254740992')).toThrow()
  expect(parseWatchEvent('snapshot', { cursor: 55, title: 'test board', presence: [] }, '')).toEqual({ type: 'snapshot', cursor: 55, title: 'test board', presence: [] })
  expect(parseWatchEvent('title', { title: 'renamed' }, '')).toEqual({ type: 'title', title: 'renamed' })
  const peers = ['one', 'two'].map(presence_id => ({ presence_id, actor: human, status: 'editing', connected: true, focus: [], target: null }))
  expect(parseScene({ ...head, presence: peers }, 'board').presence.map(p => p.presence_id)).toEqual(['one', 'two'])
})

test('layer actions target the selected element and replay authoritative order', () => {
  const order = ['a', 'x', 'y', 'b']
  const marks = (order: string[]) => elements(...order.map(id => mark(id)))
  const before = { ...base, order, elements: marks(order), revisions: new Map(order.map(id => [id, 2])) }
  for (const [id, desired, left, right] of [
    ['x', ['a', 'y', 'x', 'b'], 'y', 'b'], // forward
    ['x', ['a', 'y', 'b', 'x'], 'b', null], // front
    ['y', ['a', 'y', 'x', 'b'], 'a', 'x'], // backward
    ['y', ['y', 'a', 'x', 'b'], null, 'a'], // back
  ] as const) {
    const ref = (id: string | null) => id && { id, if_revision: 2 }
    expect(browserOperations(before, marks([...desired]), [id])).toEqual([{ op: 'move', id, if_revision: 2, after: ref(left), before: ref(right) }])
    const moved = delta({ elements: { [id]: mark(id) }, element_revisions: { [id]: 3 }, moves: [{ id, after: left, before: right }] })
    expect(advance(before, moved).order).toEqual([...desired])
  }
  const pair = delta({ elements: { a: mark('a'), b: mark('b') }, element_revisions: { a: 3, b: 3 }, moves: [{ id: 'b', after: 'y', before: 'a' }, { id: 'a', after: 'b', before: null }] })
  expect(advance(before, pair).order).toEqual(['x', 'y', 'b', 'a'])
  const local = marks(['a', 'x', 'b', 'y'])
  const remote = delta({ elements: { x: mark('x') }, element_revisions: { x: 3 }, moves: [{ id: 'x', after: 'b', before: null }] })
  const advanced = advance(before, remote)
  const disjoint = draftAgainst(before, advanced, local, ['y'], remote.moves)
  expect(disjoint.collisions).toEqual([])
  expect([...disjoint.merged.keys()]).toEqual(['a', 'b', 'y', 'x'])
  const conflict = draftAgainst(before, advanced, marks(['x', 'a', 'y', 'b']), ['x'], remote.moves)
  expect(conflict.collisions).toEqual(['x'])
  expect([...conflict.merged.keys()]).toEqual(['x', 'a', 'y', 'b'])
  expect(() => delta({ moves: [{ id: 'a', before: 'a', after: null }] })).toThrow()
})

test('durable resume ignores valid replay, accepts global gaps, and refuses board or element gaps', () => {
  const first = advance(base, delta())
  expect(first.cursor).toBe(20)
  expect(advance(first, delta())).toBe(first)
  expect(() => advance(base, delta({ board_revision: 4 }))).toThrow('missed a board revision')
  expect(() => advance(base, delta({ element_revisions: { a: 4 } }))).toThrow('invalid durable revision')
  expect(base.cursor).toBe(10)
  expect(base.elements.get('a')?.x).toBe(100)
  const append = advance(first, delta({ board_revision: 4, elements: { 2: mark('2'), 10: mark('10'), gone: mark('gone') }, element_revisions: { 2: 1, 10: 1, gone: 3 }, created_ids: ['10', '2'] }, '91'))
  expect([...append.elements.keys()]).toEqual(['a','gone','10','2'])
})

test('rebase preserves disjoint changes; same-ID conflicts preserve draft and require a choice', () => {
  const related = parseElement({ ...mark('b'), groupIds: ['g'] })
  const a = parseElement({ ...mark('a'), groupIds: ['g'] })
  const before = { ...base, elements: elements(a, related) }
  const after = { ...before, elements: elements(parseElement({ ...a, x: 120 }), related) }
  expect(draftAgainst(before, after, before.elements).merged.get('a')?.x).toBe(120)
  const draft = elements(a, parseElement({ ...related, y: 140 }))
  const rebase = draftAgainst(before, after, draft)
  expect(rebase.collisions).toEqual([])
  expect(rebase.merged.get('b')?.y).toBe(140)
  expect(rebase.merged.get('a')?.x).toBe(120)
  const conflict = draftAgainst(before, after, elements(parseElement({ ...a, x: 40 }), related))
  expect(conflict.collisions).toEqual(['a'])
  expect(conflict.merged.get('a')?.x).toBe(40)
})

test('closure includes reciprocal endpoints, frames, and old and new transitive memberships', () => {
  const a = parseElement({ ...mark('a'), frameId: 'frame', boundElements: [{ id: 'arrow', type: 'arrow' }] })
  const arrow = parseElement({ ...mark('arrow'), type: 'arrow', points: [[0,0],[10,0]], startBinding: { elementId: 'a', focus: 0, gap: 1 } })
  const frame = parseElement({ ...mark('frame'), type: 'frame', groupIds: ['old'] })
  const old = parseElement({ ...mark('old'), groupIds: ['old'], customData: { board: { layoutGroupId: 'old-layout' } } })
  const other = parseElement({ ...mark('other'), customData: { board: { layoutGroupId: 'old-layout' } } })
  const next = parseElement({ ...frame, groupIds: ['new'] })
  const newest = parseElement({ ...mark('new'), groupIds: ['new'] })
  expect([...closure(['arrow'], elements(a, arrow, frame, old, other), elements(a, arrow, next, newest))].sort()).toEqual(['a','arrow','frame','new','old','other'])
})

test('human batches are structural only and carry complete freehand', () => {
  const pen = parseElement({ ...mark('pen'), type: 'freedraw', points: [[0, 0],[10, 20]], pressures: [0.3,0.8], simulatePressure: false })
  const operations = browserOperations(base, elements(mark('a', 120), mark('gone'), pen))
  expect(operations.map(op => op.op)).toEqual(['update','restore','add'])
  expect(operations.at(-1)).toEqual({ op: 'add', element: pen })
})

test('browser batches guard unchanged relationship partners with their exact revisions', () => {
  const a = parseElement({ ...mark('a'), groupIds: ['g'] })
  const b = parseElement({ ...mark('b'), groupIds: ['g'] })
  expect(browserOperations({ ...base, elements: elements(a,b), revisions: new Map([['a',2],['b',4]]) }, elements({ ...a, x: 120 },b))).toEqual([
    { op: 'update', id: 'a', if_revision: 2, element: { ...a, x: 120 } },
    { op: 'update', id: 'b', if_revision: 4, element: b },
  ])
})

test('PNG requires a revision-paired response before exposing the blob', async () => {
  const fetchOriginal = globalThis.fetch
  try {
    let tag = '"board-revision-2-png-v1"'
    globalThis.fetch = Object.assign(async (url: string) => {
      expect(url).toMatch(/render\.png\?revision=[23]$/)
      return new Response('image bytes', { headers: { 'Content-Type': 'image/png', ETag: tag } })
    }, { preconnect: fetchOriginal.preconnect }) as typeof fetch
    await expect(renderPng('board', 3, new AbortController().signal)).rejects.toThrow('stale')
    expect((await renderPng('board', 2, new AbortController().signal)).board_revision).toBe(2)
    tag = '"board-2-png-v1"'
    await expect(renderPng('board', 2, new AbortController().signal)).rejects.toThrow()
  } finally { globalThis.fetch = fetchOriginal }
})

test('a history reload during a read runs once after it and keeps loaded older operations', async () => {
  const originalFetch = globalThis.fetch
  const op = (n: number) => ({ operation_id: `op-${n}`, cursor: n, board_revision: n, actor: human, summary: `edit ${n}`, occurred_at: head.updated_at, touched_ids: [], can_undo: true })
  const page = (from: number, to: number, next_before: number | null) => ({ items: Array.from({ length: from - to + 1 }, (_, i) => op(from - i)), next_before })
  const replies: ((body: unknown) => void)[] = []
  const urls: string[] = []
  globalThis.fetch = Object.assign((url: string) => { urls.push(url); return new Promise<Response>(resolve => replies.push(body => resolve(Response.json(body)))) },
    { preconnect: originalFetch.preconnect }) as typeof fetch
  const session = new BoardSession('board', input => [...input ?? []])
  ;(session as unknown as { life: AbortController }).life = new AbortController()
  const ids = () => session.getSnapshot().history.map(item => item.operation_id)
  const settle = () => new Promise(resolve => setTimeout(resolve, 0))
  try {
    const first = session.loadHistory(); replies.shift()!(page(6, 5, 5)); await first
    const older = session.loadHistory(true); replies.shift()!(page(4, 3, 3)); await older
    expect(ids()).toEqual(['op-6', 'op-5', 'op-4', 'op-3'])
    // two revisions land while a reload is in flight: one more read follows, and the older pages stay
    const reload = session.loadHistory()
    void session.loadHistory(); void session.loadHistory()
    replies.shift()!(page(7, 6, 6)); await reload; await settle()
    expect(urls.filter(url => !url.includes('before='))).toHaveLength(3)
    replies.shift()!(page(8, 7, 7)); await settle()
    expect(replies).toHaveLength(0)
    expect(ids()).toEqual(['op-8', 'op-7', 'op-6', 'op-5', 'op-4', 'op-3'])
    expect(session.getSnapshot().historyNext).toBe(3)
  } finally { globalThis.fetch = originalFetch }
})

test('a slow rename reply does not overwrite a newer remote title', async () => {
  const originalFetch = globalThis.fetch
  let reply!: () => void
  const session = new BoardSession('board', input => [...input ?? []])
  globalThis.fetch = Object.assign(() => new Promise<Response>(resolve => {
    reply = () => resolve(Response.json({ id: 'board', title: 'mine', revision: 2, updated_at: head.updated_at }))
  }), { preconnect: originalFetch.preconnect }) as typeof fetch
  try {
    const renamed = session.rename('mine')
    expect(session.getSnapshot().title).toBe('mine')
    // the watch stream delivers a newer rename from another client before this reply
    ;(session as unknown as { publish(patch: { title: string }): void }).publish({ title: 'theirs' })
    reply()
    await renamed
    expect(session.getSnapshot().title).toBe('theirs')
  } finally { globalThis.fetch = originalFetch }
})

test('a rename refused because the board is in trash ends in the trashed state, not a rename error', async () => {
  const originalFetch = globalThis.fetch
  const session = new BoardSession('board', input => [...input ?? []])
  globalThis.fetch = Object.assign(async () => Response.json({ code: 'board_trashed', detail: 'board is in trash' }, { status: 410 }),
    { preconnect: originalFetch.preconnect }) as typeof fetch
  try {
    await session.rename('mine')
    expect(session.getSnapshot().transport).toBe('trashed')
  } finally { globalThis.fetch = originalFetch }
})

test('the trashed state never names the board by a rename the server refused', async () => {
  const originalFetch = globalThis.fetch
  const session = new BoardSession('board', input => [...input ?? []])
  const shown: string[] = []
  session.subscribe(() => { const view = session.getSnapshot(); if (view.transport === 'trashed') shown.push(view.title) })
  let refuse!: () => void
  globalThis.fetch = Object.assign(() => new Promise<Response>(resolve => {
    refuse = () => resolve(Response.json({ code: 'board_trashed', detail: 'board is in trash' }, { status: 410 }))
  }), { preconnect: originalFetch.preconnect }) as typeof fetch
  try {
    ;(session as unknown as { publish(patch: { title: string }): void }).publish({ title: 'saved' })
    const renamed = session.rename('mine')
    // the watch stream reports the trash while the rename waits for its reply
    ;(session as unknown as { trashed(e: unknown): boolean }).trashed(new BoardFailure(410, { code: 'board_trashed', detail: 'board is in trash' }))
    refuse()
    await renamed
    expect(shown.length).toBeGreaterThan(0)
    expect(shown.every(title => title === 'saved')).toBe(true)
  } finally { globalThis.fetch = originalFetch }
})

test('attached scene absorbs a queued existing delta exactly once, then reconnect uses only the fully integrated cursor', async () => {
  const { BoardSession } = await import('../src/pages/boardSession')
  const originalFetch = globalThis.fetch
  const session = new BoardSession('board', input => [...input ?? []])
  const requests: string[] = []
  const peer = { presence_id: 'me', actor: human, status: 'editing', connected: false, focus: [], target: null }
  const frame = (cursor: number, boardRevision: number, x: number) => `id: ${cursor}\nevent: delta\ndata: ${JSON.stringify({ board_revision: boardRevision, operation_id: `op-${cursor}`, actor: human, summary: 'update', occurred_at: head.updated_at, elements: { a: mark('a', x) }, element_revisions: { a: boardRevision }, created_ids: [], moves: [] })}\n\n`
  const send = (controller: ReadableStreamDefaultController<Uint8Array>, text: string) => controller.enqueue(new TextEncoder().encode(text))
  let attached!: ReadableStreamDefaultController<Uint8Array>
  let reads = 0
  let watches = 0
  const renders: number[] = []
  let displayed = session.getInitial()
  session.attach({ getSceneElementsIncludingDeleted: () => displayed, replace: elements => { displayed = elements; if (elements[0]) renders.push(elements[0].x) } })
  globalThis.fetch = Object.assign(async (url: string | URL | Request, options?: RequestInit) => {
    const path = String(url).replace('/board/api/boards/board', '')
    requests.push(`${options?.method ?? 'GET'} ${path}`)
    if (path === '/presence') return Response.json({ cursor: 10, presence_id: 'me', presence: peer })
    if (path === '/scene') {
      reads++
      send(attached, frame(20, 3, 120) + frame(30, 4, 130));
      await Promise.resolve()
      return Response.json({ ...head, cursor: 20, revision: 3, elements: [{ element: mark('a', 120), revision: 3 }] })
    }
    if (path.startsWith('/watch?')) {
      watches++
      return new Response(new ReadableStream({ start(controller) {
        attached = controller
        send(controller, `event: snapshot\ndata: {"cursor":${watches === 1 ? 10 : 30},"title":"test board","presence":[]}\n\n`)
        if (watches > 1) send(controller, frame(30, 4, 130) + frame(90, 5, 140))
      } }), { headers: { 'Content-Type': 'text/event-stream' } })
    }
    return Response.json({ ...peer, connected: true })
  }, { preconnect: originalFetch.preconnect }) as typeof fetch
  const reached = async (revision: number) => {
    const deadline = Date.now() + 2000
    while (session.getSnapshot().revision !== revision && Date.now() < deadline) await Bun.sleep(5)
    expect(session.getSnapshot().revision).toBe(revision)
  }
  try {
    session.start()
    await reached(4)
    expect(requests.slice(0, 3)).toEqual(['POST /presence', 'GET /watch?after=10&presence_id=me', 'GET /scene'])
    expect(renders).toEqual([130])
    send(attached, ': heartbeat\n\n' + `event: presence\ndata: ${JSON.stringify({ kind: 'upsert', generation: 1, presence: { ...peer, presence_id: 'other' } })}\n\n`)
    attached.close()
    await reached(5)
    expect(reads).toBe(1)
    expect(requests).toContain('GET /watch?after=30&presence_id=me')
    expect(renders).toEqual([130, 140])
  } finally {
    session.stop()
    try { attached?.close() } catch { /* already closed by reader */ }
    globalThis.fetch = originalFetch
  }
})

test('watch activity renews the deadline; a silent stream aborts once and a new presence rebases the draft', async () => {
  const { BoardSession } = await import('../src/pages/boardSession')
  const originalFetch = globalThis.fetch
  const session = new BoardSession('board', input => [...input ?? []])
  const requests: string[] = []
  const peer = { actor: human, status: 'editing', connected: false, focus: [], target: null }
  const watches: AbortSignal[] = []
  let aborts = 0
  let cancels = 0
  let attached!: ReadableStreamDefaultController<Uint8Array>
  let displayed = session.getInitial()
  const settle = () => new Promise<void>(resolve => setImmediate(resolve))
  const tick = async (ms: number) => { mock.timers.tick(ms); await settle() }
  const send = (text: string) => attached.enqueue(new TextEncoder().encode(text))
  mock.timers.enable({ apis: ['setTimeout'] })
  globalThis.fetch = Object.assign(async (url: string | URL | Request, options?: RequestInit) => {
    const path = String(url).replace('/board/api/boards/board', '')
    requests.push(`${options?.method ?? 'GET'} ${path}`)
    const id = watches.length < 2 ? 'before' : 'after'
    if (path === '/presence') return Response.json({ cursor: id === 'before' ? 10 : 20, presence_id: id, presence: { ...peer, presence_id: id } })
    if (path === '/scene') return Response.json({ ...head, ...(id === 'after' && { cursor: 20, revision: 3 }), elements: [...head.elements, { element: mark('b', id === 'before' ? 400 : 450), revision: id === 'before' ? 1 : 2 }] })
    if (path.startsWith('/watch?')) {
      const signal = options!.signal!
      watches.push(signal)
      signal.addEventListener('abort', () => { aborts++ }, { once: true })
      if (watches.length === 2) return Response.json({ code: 'presence_expired' }, { status: 404 })
      return new Response(new ReadableStream({
        start(controller) {
          attached = controller
          send(`event: snapshot\ndata: {"cursor":${id === 'before' ? 10 : 20},"title":"test board","presence":[]}\n\n`)
        },
        cancel() { cancels++ },
      }), { headers: { 'Content-Type': 'text/event-stream' } })
    }
    return Response.json({ ...peer, presence_id: id })
  }, { preconnect: originalFetch.preconnect }) as typeof fetch
  try {
    session.start()
    await settle()
    expect(session.getSnapshot().transport).toBe('live')
    session.attach({ getSceneElementsIncludingDeleted: () => displayed, replace: elements => { displayed = elements } })
    for (let i = 0; i < 3; i++) {
      await tick(15_000)
      send(': heartbeat\n\n')
      await settle()
    }
    expect(watches).toHaveLength(1)
    expect(aborts).toBe(0)
    await tick(34_999)
    expect(watches[0].aborted).toBe(false)
    session.changed(displayed.map(e => e.id === 'a' ? { ...e, x: 140 } : e), { selectedElementIds: {} } as AppState)
    await tick(1)
    expect(watches[0].aborted).toBe(true)
    expect(aborts).toBe(1)
    expect(cancels).toBe(1)
    expect(session.getSnapshot().transport).toBe('reconnecting')
    await tick(200)
    expect(requests).toContain('GET /watch?after=10&presence_id=before')
    expect(requests.filter(r => r === 'GET /watch?after=10&presence_id=before')).toHaveLength(2)
    await tick(400)
    expect(watches).toHaveLength(3)
    expect(requests.filter(r => !r.startsWith('GET /history')).slice(-3)).toEqual(['POST /presence', 'GET /watch?after=20&presence_id=after', 'GET /scene'])
    expect(session.getSnapshot()).toMatchObject({ transport: 'live', revision: 3, dirty: true, conflict: [] })
    expect(displayed.map(e => [e.id, e.x])).toEqual([['a', 140], ['b', 450]])
    session.stop()
    await settle()
    expect(aborts).toBe(3) // the timed-out watch, the 404 watch, and the replacement on stop
    expect(cancels).toBe(2)
    const stopped = requests.length
    await tick(70_000)
    expect(aborts).toBe(3)
    expect(cancels).toBe(2)
    expect(requests).toHaveLength(stopped)
  } finally {
    session.stop()
    mock.timers.reset()
    globalThis.fetch = originalFetch
  }
})

// The watch ends with an error frame (board moved to trash or purged) or closes and the next watch is refused.
for (const [name, ends, transport] of [
  ['a board_trashed error frame', ['event: error\ndata: {"status":410,"code":"board_trashed","detail":"board is in trash"}\n\n'], 'trashed'],
  ['a close, then 410 on the next watch', ['', 410], 'trashed'],
  ['a board_not_found error frame', ['event: error\ndata: {"status":404,"code":"board_not_found","detail":"board not found"}\n\n'], 'error'],
] as const) test(`watch ended by ${name} stops the session as ${transport}`, async () => {
  const { BoardSession } = await import('../src/pages/boardSession')
  const originalFetch = globalThis.fetch
  const session = new BoardSession('board', input => [...input ?? []])
  const peer = { presence_id: 'me', actor: human, status: 'editing', connected: true, focus: [], target: null }
  let watches = 0
  globalThis.fetch = Object.assign(async (url: string | URL | Request) => {
    const path = String(url).replace('/board/api/boards/board', '')
    if (path === '/presence') return Response.json({ cursor: 10, presence_id: 'me', presence: peer })
    if (path === '/scene') return Response.json(head)
    if (path.startsWith('/watch?')) {
      const end = ends[watches++]
      if (typeof end === 'number') return Response.json({ code: 'board_trashed', detail: 'board is in trash' }, { status: end })
      return new Response(new ReadableStream({ start(controller) {
        controller.enqueue(new TextEncoder().encode('event: snapshot\ndata: {"cursor":10,"title":"test board","presence":[]}\n\n'))
        setTimeout(() => { if (end) controller.enqueue(new TextEncoder().encode(end)); controller.close() }, 20)
      } }), { headers: { 'Content-Type': 'text/event-stream' } })
    }
    return Response.json(peer)
  }, { preconnect: originalFetch.preconnect }) as typeof fetch
  try {
    session.start()
    const deadline = Date.now() + 2000
    while (session.getSnapshot().transport !== transport && Date.now() < deadline) await Bun.sleep(5)
    expect(session.getSnapshot().transport).toBe(transport)
    await Bun.sleep(300)
    expect(watches).toBe(ends.length)
  } finally {
    session.stop()
    globalThis.fetch = originalFetch
  }
})

test('flush saves a pending draft at once and resolves when the server holds it', async () => {
  const { BoardSession } = await import('../src/pages/boardSession')
  const originalFetch = globalThis.fetch
  const session = new BoardSession('board', input => [...input ?? []])
  const peer = { presence_id: 'me', actor: human, status: 'editing', connected: true, focus: [], target: null }
  let attached!: ReadableStreamDefaultController<Uint8Array>
  let applied = 0
  globalThis.fetch = Object.assign(async (url: string | URL | Request) => {
    const path = String(url).replace('/board/api/boards/board', '')
    if (path === '/presence') return Response.json({ cursor: 10, presence_id: 'me', presence: peer })
    if (path === '/scene') return Response.json(head)
    if (path === '/apply') {
      applied++
      setTimeout(() => attached.enqueue(new TextEncoder().encode(`id: 20\nevent: delta\ndata: ${JSON.stringify({ board_revision: 3, operation_id: 'op', actor: human, summary: 'edit board', occurred_at: head.updated_at, elements: { a: mark('a', 140) }, element_revisions: { a: 3 }, created_ids: [], moves: [] })}\n\n`)), 10)
      return Response.json({ operation_id: 'op', board_revision: 3, cursor: 20, element_revisions: { a: 3 }, created_ids: [] })
    }
    if (path.startsWith('/watch?')) return new Response(new ReadableStream({ start(controller) {
      attached = controller
      controller.enqueue(new TextEncoder().encode('event: snapshot\ndata: {"cursor":10,"title":"test board","presence":[]}\n\n'))
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
    return Response.json(peer)
  }, { preconnect: originalFetch.preconnect }) as typeof fetch
  try {
    session.start()
    const deadline = Date.now() + 2000
    while (session.getSnapshot().transport !== 'live' && Date.now() < deadline) await Bun.sleep(5)
    let displayed = session.getInitial()
    session.attach({ getSceneElementsIncludingDeleted: () => displayed, replace: elements => { displayed = elements } })
    session.changed(displayed.map(e => e.id === 'a' ? { ...e, x: 140 } : e), { selectedElementIds: {} } as AppState)
    expect(session.getSnapshot().dirty).toBe(true)
    const started = Date.now()
    expect(await session.flush()).toBe(true)
    expect(Date.now() - started).toBeLessThan(300) // not the 350 ms edit delay
    expect(applied).toBe(1)
    expect(session.getSnapshot()).toMatchObject({ dirty: false, saving: false, revision: 3 })
  } finally {
    session.stop()
    globalThis.fetch = originalFetch
  }
})

async function startLiveSession(handlers: {
  title?: string
  onRename?: (title: string) => Promise<Response>
  onApply?: (body: string) => Promise<Response>
} = {}) {
  const originalFetch = globalThis.fetch
  const session = new BoardSession('board', input => [...input ?? []])
  const peer = { presence_id: 'me', actor: human, status: 'editing', connected: true, focus: [], target: null }
  const initialTitle = handlers.title ?? 'initial'
  let attached!: ReadableStreamDefaultController<Uint8Array>
  const send = (text: string) => attached.enqueue(new TextEncoder().encode(text))
  globalThis.fetch = Object.assign(async (url: string | URL | Request, options?: RequestInit) => {
    const path = String(url).replace('/board/api/boards/board', '')
    const method = options?.method ?? 'GET'
    if (path === '/presence') return Response.json({ cursor: 10, presence_id: 'me', presence: peer })
    if (path === '/scene') return Response.json({ ...head, title: initialTitle })
    if (path.startsWith('/watch?')) return new Response(new ReadableStream({ start(controller) {
      attached = controller
      send(`event: snapshot\ndata: ${JSON.stringify({ cursor: 10, title: initialTitle, presence: [] })}\n\n`)
    } }), { headers: { 'Content-Type': 'text/event-stream' } })
    if (path === '' && method === 'PATCH' && handlers.onRename) {
      const body = JSON.parse(String(options?.body ?? '{}')) as { title: string }
      return handlers.onRename(body.title)
    }
    if (path === '/apply' && method === 'POST' && handlers.onApply) {
      return handlers.onApply(String(options?.body ?? '{}'))
    }
    return Response.json(peer)
  }, { preconnect: originalFetch.preconnect }) as typeof fetch
  session.start()
  const deadline = Date.now() + 2000
  while (session.getSnapshot().transport !== 'live' && Date.now() < deadline) await Bun.sleep(5)
  expect(session.getSnapshot().transport).toBe('live')
  expect(session.getSnapshot().title).toBe(initialTitle)
  return {
    session,
    send,
    cleanup() {
      session.stop()
      try { attached?.close() } catch { /* stream already closed */ }
      globalThis.fetch = originalFetch
    },
  }
}

const waitFor = async (predicate: () => boolean, label: string) => {
  const deadline = Date.now() + 2000
  while (!predicate() && Date.now() < deadline) await Bun.sleep(5)
  expect(predicate(), label).toBe(true)
}

const trashedResponse = () => Response.json({ code: 'board_trashed', detail: 'board is in trash' }, { status: 410 })
const renamedResponse = (title: string) => Response.json({ id: 'board', title, revision: 2, updated_at: head.updated_at })

test('live title frame updates durable title before trash during a pending rename', async () => {
  const pending = new Map<string, PromiseWithResolvers<Response>>()
  const { session, send, cleanup } = await startLiveSession({
    onRename: (title) => {
      const gate = Promise.withResolvers<Response>()
      pending.set(title, gate)
      return gate.promise
    },
  })
  const trashedTitles: string[] = []
  session.subscribe(() => { const view = session.getSnapshot(); if (view.transport === 'trashed') trashedTitles.push(view.title) })
  try {
    const mine = session.rename('mine')
    expect(session.getSnapshot().title).toBe('mine')
    send(`event: title\ndata: ${JSON.stringify({ title: 'theirs' })}\n\n`)
    await waitFor(() => session.getSnapshot().title === 'theirs', 'live title frame applied')
    send('event: error\ndata: {"status":410,"code":"board_trashed","detail":"board is in trash"}\n\n')
    await waitFor(() => session.getSnapshot().transport === 'trashed', 'watch stream reported trash')
    pending.get('mine')!.resolve(trashedResponse())
    await mine
    expect(session.getSnapshot().transport).toBe('trashed')
    expect(session.getSnapshot().title).toBe('theirs')
    expect(trashedTitles.length).toBeGreaterThan(0)
    expect(trashedTitles.every(title => title === 'theirs')).toBe(true)
  } finally { cleanup() }
})

test('three pending renames resolving out of order keep greatest successful generation as durable title on trash', async () => {
  const pending = new Map<string, PromiseWithResolvers<Response>>()
  const { session, cleanup } = await startLiveSession({
    onRename: (title) => {
      const gate = Promise.withResolvers<Response>()
      pending.set(title, gate)
      return gate.promise
    },
  })
  const trashedTitles: string[] = []
  session.subscribe(() => { const view = session.getSnapshot(); if (view.transport === 'trashed') trashedTitles.push(view.title) })
  try {
    const renameA = session.rename('A')
    const renameB = session.rename('B')
    const renameC = session.rename('C')
    expect(session.getSnapshot().title).toBe('C')

    pending.get('C')!.resolve(renamedResponse('C'))
    await renameC
    pending.get('B')!.resolve(renamedResponse('B'))
    await renameB
    pending.get('A')!.resolve(trashedResponse())
    await renameA

    expect(session.getSnapshot().transport).toBe('trashed')
    expect(session.getSnapshot().title).toBe('C')
    expect(trashedTitles.length).toBeGreaterThan(0)
    expect(trashedTitles.every(title => title === 'C')).toBe(true)
  } finally { cleanup() }
})

test('newer authoritative title frame beats all older pending rename replies', async () => {
  const pending = new Map<string, PromiseWithResolvers<Response>>()
  const { session, send, cleanup } = await startLiveSession({
    onRename: (title) => {
      const gate = Promise.withResolvers<Response>()
      pending.set(title, gate)
      return gate.promise
    },
  })
  try {
    const renameA = session.rename('A')
    const renameB = session.rename('B')
    send(`event: title\ndata: ${JSON.stringify({ title: 'C' })}\n\n`)
    await waitFor(() => session.getSnapshot().title === 'C', 'frame C applied')
    const renameE = session.rename('E')
    expect(session.getSnapshot().title).toBe('E')

    pending.get('B')!.resolve(renamedResponse('B'))
    await renameB
    pending.get('A')!.resolve(renamedResponse('A'))
    await renameA
    pending.get('E')!.resolve(trashedResponse())
    await renameE

    expect(session.getSnapshot().transport).toBe('trashed')
    expect(session.getSnapshot().title).toBe('C')
  } finally { cleanup() }
})

test('successful rename issued after an authoritative frame becomes the durable title', async () => {
  const pending = new Map<string, PromiseWithResolvers<Response>>()
  const { session, send, cleanup } = await startLiveSession({
    onRename: (title) => {
      const gate = Promise.withResolvers<Response>()
      pending.set(title, gate)
      return gate.promise
    },
  })
  try {
    const renameA = session.rename('A')
    send(`event: title\ndata: ${JSON.stringify({ title: 'C' })}\n\n`)
    await waitFor(() => session.getSnapshot().title === 'C', 'frame C applied')
    const renameD = session.rename('D')
    const renameE = session.rename('E')

    pending.get('D')!.resolve(renamedResponse('D'))
    await renameD
    pending.get('E')!.resolve(trashedResponse())
    await renameE

    expect(session.getSnapshot().transport).toBe('trashed')
    expect(session.getSnapshot().title).toBe('D')

    pending.get('A')!.resolve(renamedResponse('A'))
    await renameA
    expect(session.getSnapshot().title).toBe('D')
  } finally { cleanup() }
})

test('save transport failure uses fixed sanitized copy, preserves draft, and retries cleanly', async () => {
  let attempt = 0
  let savedBodies: string[] = []
  let emitDelta!: (x: number, revision: number, cursor: number, op: string) => void
  const { session, send, cleanup } = await startLiveSession({
    onApply: async (body) => {
      attempt++
      savedBodies.push(body)
      if (attempt === 1) throw new TypeError('Failed to fetch')
      if (attempt === 2) {
        emitDelta(160, 3, 20, 'op-retry')
        return Response.json({ operation_id: 'op-retry', board_revision: 3, cursor: 20, element_revisions: { a: 3 }, created_ids: [] })
      }
      return Response.json({ code: 'invalid_scene', detail: 'board rejected invalid stroke' }, { status: 422 })
    },
  })
  emitDelta = (x, revision, cursor, op) => {
    setTimeout(() => send(`id: ${cursor}\nevent: delta\ndata: ${JSON.stringify({ board_revision: revision, operation_id: op, actor: human, summary: 'edit board', occurred_at: head.updated_at, elements: { a: mark('a', x) }, element_revisions: { a: revision }, created_ids: [], moves: [] })}\n\n`), 10)
  }
  try {
    let displayed = session.getInitial()
    session.attach({ getSceneElementsIncludingDeleted: () => displayed, replace: elements => { displayed = elements } })
    session.changed(displayed.map(e => e.id === 'a' ? { ...e, x: 160 } : e), { selectedElementIds: {} } as AppState)
    expect(session.getSnapshot().dirty).toBe(true)

    expect(await session.flush()).toBe(false)
    expect(session.getSnapshot().dirty).toBe(true)
    expect(session.getSnapshot().saving).toBe(false)
    expect(session.getSnapshot().issue).toBe('the board could not save your changes. your draft is kept. try again.')
    expect(session.getSnapshot().issue).not.toContain('Failed to fetch')

    session.retry()
    expect(await session.flush()).toBe(true)
    expect(session.getSnapshot()).toMatchObject({ dirty: false, saving: false, issue: undefined, revision: 3 })
    expect(savedBodies).toHaveLength(2)
    expect(savedBodies[1]).toBe(savedBodies[0])

    // Intentional BoardFailure detail remains visible.
    session.changed(displayed.map(e => e.id === 'a' ? { ...e, x: 180 } : e), { selectedElementIds: {} } as AppState)
    expect(await session.flush()).toBe(false)
    expect(session.getSnapshot().dirty).toBe(true)
    expect(session.getSnapshot().issue).toBe('board rejected invalid stroke')
  } finally { cleanup() }
})
