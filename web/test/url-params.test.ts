import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, type Location, RouterProvider } from 'react-router'
import {
  advanceIntent,
  attachRouter,
  classifyNavigation,
  type IntentTracker,
  type ParamChanges,
  planSearchFlush,
  planWrite,
  type Snapshot,
  type Unwritten,
  useUrlSearch,
} from '../src/urlParams'
import { replaceGlobals } from './globals'

const at = (href: string, key: string, state: unknown = null): Location => {
  const url = new URL(href, 'http://x.invalid')
  return { pathname: url.pathname, search: url.search, hash: '', state, key }
}
const shown = at('/tasks?view=active&id=A-1', 'k1', { from: 'switcher' })
const idle: Snapshot = { entry: 'k1', location: shown, pending: null, own: null }
const plan = (snapshot: Snapshot, changes: ParamChanges, how = {}, box: Unwritten = null) => planWrite(snapshot, changes, how, box)

test('a write replaces the shown entry and keeps its state', () => {
  expect(plan(idle, { status: 'todo' })).toEqual({ to: '/tasks?view=active&id=A-1&status=todo', push: false, state: { from: 'switcher' } })
})

test('a write with state sets it; a push carries only its own state', () => {
  expect(plan(idle, { id: 'A-2' }, { state: { focus: 'A-2' } })?.state).toEqual({ focus: 'A-2' })
  expect(plan(idle, { id: 'A-2' }, { push: true })).toEqual({ to: '/tasks?view=active&id=A-2', push: true, state: undefined })
})

test('null and empty delete a key; an array repeats it', () => {
  expect(plan(idle, { id: null, view: '', label: ['a', 'b'] })?.to).toBe('/tasks?label=a&label=b')
})

test('a push to the URL already shown is a replace', () => {
  expect(plan(idle, { id: 'A-1' }, { push: true })).toEqual({ to: '/tasks?view=active&id=A-1', push: false, state: { from: 'switcher' } })
})

test('a Back the router has not committed refuses the write (NM-167)', () => {
  expect(plan({ ...idle, entry: 'k0' }, { label: ['zq9'] })).toBeNull()
})

test('the first entry has no key in history.state: both sides read default', () => {
  expect(plan({ ...idle, entry: 'default', location: at('/tasks', 'default') }, { q: 'a' })?.to).toBe('/tasks?q=a')
})

test("someone else's pending navigation refuses the write", () => {
  expect(plan({ ...idle, pending: at('/board', 'k2') }, { q: 'a' })).toBeNull()
  // A pending hop to the URL the owner wrote last is the owner's only when it is that write.
  expect(plan({ ...idle, pending: at('/board', 'k2'), own: { href: '/tasks?q=a', push: false } }, { q: 'b' })).toBeNull()
})

test("a write during the owner's own pending write builds on it, and is a push if either is", () => {
  const own = { ...idle, pending: at('/tasks?view=active&q=tic', 'k2'), own: { href: '/tasks?view=active&q=tic', push: false } }
  expect(plan(own, { id: 'A-2' }, { push: true })).toEqual({ to: '/tasks?view=active&q=tic&id=A-2', push: true, state: undefined })
  const pushed = { ...own, own: { ...own.own, push: true } }
  expect(plan(pushed, { status: 'todo' })?.push).toBe(true)
})

test("a write folded into the owner's pending push keeps that push's state", () => {
  const pushed = { ...idle, pending: at('/artifacts?folder=f2', 'k2', { finderPath: ['f1', 'f2'] }), own: { href: '/artifacts?folder=f2', push: true } }
  expect(plan(pushed, { q: 'a' })).toEqual({ to: '/artifacts?folder=f2&q=a', push: true, state: { finderPath: ['f1', 'f2'] } })
  expect(plan(pushed, { q: 'a' }, { push: true })).toEqual({ to: '/artifacts?folder=f2&q=a', push: true, state: { finderPath: ['f1', 'f2'] } })
})

test("a write folded into the owner's pending push that returns to the shown URL replaces without copying push state", () => {
  const pushed = { ...idle, pending: at('/tasks?view=active&id=A-2', 'k2', { focus: 'A-2' }), own: { href: '/tasks?view=active&id=A-2', push: true } }
  expect(plan(pushed, { id: 'A-1' })).toEqual({ to: '/tasks?view=active&id=A-1', push: false, state: { from: 'switcher' } })
  expect(plan(pushed, { id: 'A-1' }, { push: true })).toEqual({ to: '/tasks?view=active&id=A-1', push: false, state: { from: 'switcher' } })
})

test('a write that does not name q carries the typed search, dropping the params the box drops unless it sets them (NM-163)', () => {
  const box = { text: 'ticket', drop: ['id', 'tab'] }
  expect(plan(idle, { id: 'A-2' }, { push: true }, box)?.to).toBe('/tasks?view=active&id=A-2&q=ticket')
  expect(plan(idle, { status: 'todo' }, {}, box)?.to).toBe('/tasks?view=active&status=todo&q=ticket')
  expect(plan(idle, { q: 'other' }, {}, box)?.to).toBe('/tasks?view=active&id=A-1&q=other')
})

test("a commit the owner did not write resets the box to the URL's q and cancels its timer", async () => {
  // Just enough DOM for react-dom to mount a page that renders nothing.
  const listen = { addEventListener() {}, removeEventListener() {} }
  const doc: Record<string, unknown> = { nodeType: 9, ...listen }
  const container = { nodeType: 1, nodeName: 'DIV', tagName: 'DIV', ownerDocument: doc, ...listen }
  doc.documentElement = container
  let shown = ''
  let type: (value: string) => void = () => {}
  function Page() {
    ;[shown, type] = useUrlSearch({ drop: ['id'] })
    return null
  }
  const router = createMemoryRouter([{ path: '/tasks', Component: Page }], { initialEntries: ['/tasks?q=a'] })
  doc.defaultView = { event: undefined, document: doc, HTMLIFrameElement: class {}, history: { get state() { return { key: router.state.location.key } } } }
  const hadWindow = Object.prototype.hasOwnProperty.call(globalThis, 'window')
  const restore = replaceGlobals({ window: doc.defaultView, IS_REACT_ACT_ENVIRONMENT: true })
  let root: ReturnType<typeof createRoot> | undefined
  try {
    root = createRoot(container as unknown as Element)
    attachRouter(router)
    await act(async () => root!.render(createElement(RouterProvider, { router })))
    await act(async () => type('abc'))
    expect(shown).toBe('abc')
    // A link to the same page: the box shows its q, and the typed text (with its drop of id) is never written.
    await act(async () => { await router.navigate('/tasks?q=zz&id=7') })
    expect(shown).toBe('zz')
    await act(() => new Promise((resolve) => setTimeout(resolve, 400)))
    expect(router.state.location.search).toBe('?q=zz&id=7')
  } finally {
    try {
      if (root) await act(async () => root!.unmount())
    } finally {
      try {
        router.dispose()
      } finally {
        restore()
      }
    }
  }
  expect(Object.prototype.hasOwnProperty.call(globalThis, 'window')).toBe(hadWindow)
})

function makeDom(history: { state: unknown; replaceState?: (state: unknown, unused: string, url?: string | URL | null) => void }) {
  const listen = { addEventListener() {}, removeEventListener() {} }
  const doc: Record<string, unknown> = { nodeType: 9, ...listen }
  const container = { nodeType: 1, nodeName: 'DIV', tagName: 'DIV', ownerDocument: doc, ...listen }
  doc.documentElement = container
  doc.defaultView = { event: undefined, document: doc, HTMLIFrameElement: class {}, history }
  return { container: container as unknown as Element, view: doc.defaultView }
}

test('pending non-POP navigation flushes unwritten debounced search into the entry being left while preserving native history.state (NM-160)', async () => {
  let type: (value: string) => void = () => {}
  function TasksPage() {
    ;[, type] = useUrlSearch({ drop: ['id', 'tab'], trim: true })
    return null
  }
  const boardGate = Promise.withResolvers<null>()
  const router = createMemoryRouter([
    { path: '/tasks', Component: TasksPage },
    { path: '/board', loader: () => boardGate.promise, Component: () => null },
  ], { initialEntries: ['/tasks?view=active&id=A-1&tab=details'] })
  const initialKey = router.state.location.key
  const initialState = { usr: { from: 'switcher', nested: ['a'] }, key: initialKey, idx: 4, extra: 'keep' }
  const replaced: { state: unknown; url: string | URL | null | undefined }[] = []
  const history = {
    state: initialState as unknown,
    replaceState(state: unknown, _unused: string, url?: string | URL | null) {
      replaced.push({ state, url })
      this.state = state
    },
  }
  const { container, view } = makeDom(history)
  const restore = replaceGlobals({ window: view, IS_REACT_ACT_ENVIRONMENT: true })
  let root: ReturnType<typeof createRoot> | undefined
  try {
    root = createRoot(container)
    attachRouter(router)
    await act(async () => root!.render(createElement(RouterProvider, { router })))
    await act(async () => type('  needle  '))
    let pendingNav: Promise<void> | undefined
    await act(async () => {
      pendingNav = router.navigate('/board')
    })
    expect(router.state.navigation.state).toBe('loading')
    expect(replaced).toHaveLength(1)
    expect(replaced[0].url).toBe('/tasks?view=active&q=needle')
    expect(replaced[0].state).toEqual(initialState)
    expect(replaced[0].state).not.toBe(initialState)
    await act(async () => {
      boardGate.resolve(null)
      await pendingNav
    })
    expect(router.state.location.pathname).toBe('/board')
    await act(() => new Promise((resolve) => setTimeout(resolve, 320)))
    expect(replaced).toHaveLength(1)
    expect(router.state.location.pathname).toBe('/board')
  } finally {
    boardGate.resolve(null)
    try {
      if (root) await act(async () => root!.unmount())
    } finally {
      try {
        router.dispose()
      } finally {
        restore()
      }
    }
  }
})

test('pending POP navigation does not flush unwritten debounced search into history (NM-160)', async () => {
  let type: (value: string) => void = () => {}
  function TasksPage() {
    ;[, type] = useUrlSearch({ drop: ['id'] })
    return null
  }
  let holdBoard = false
  const boardGate = Promise.withResolvers<null>()
  const router = createMemoryRouter([
    { path: '/board', loader: () => (holdBoard ? boardGate.promise : null), Component: () => null },
    { path: '/tasks', Component: TasksPage },
  ], { initialEntries: ['/board', '/tasks?id=A-1'], initialIndex: 1 })
  let currentState: unknown = { usr: null, key: router.state.location.key, idx: 1 }
  const replaced: { state: unknown; url: string | URL | null | undefined }[] = []
  const history = {
    get state() { return currentState },
    replaceState(state: unknown, _unused: string, url?: string | URL | null) {
      replaced.push({ state, url })
      currentState = state
    },
  }
  const { container, view } = makeDom(history)
  const restore = replaceGlobals({ window: view, IS_REACT_ACT_ENVIRONMENT: true })
  let root: ReturnType<typeof createRoot> | undefined
  try {
    root = createRoot(container)
    attachRouter(router)
    await act(async () => root!.render(createElement(RouterProvider, { router })))
    await act(async () => type('needle'))
    holdBoard = true
    currentState = { usr: null, key: 'board-entry', idx: 0 }
    let pendingPop: Promise<void> | undefined
    await act(async () => {
      pendingPop = router.navigate(-1)
    })
    expect(router.state.navigation.state).toBe('loading')
    expect(replaced).toEqual([])
    await act(async () => {
      boardGate.resolve(null)
      await pendingPop
    })
    expect(router.state.location.pathname).toBe('/board')
    expect(replaced).toEqual([])
  } finally {
    boardGate.resolve(null)
    try {
      if (root) await act(async () => root!.unmount())
    } finally {
      try {
        router.dispose()
      } finally {
        restore()
      }
    }
  }
})

test('canceled pending non-POP navigation reconciles router state to the flushed URL once idle (NM-160)', async () => {
  let type: (value: string) => void = () => {}
  function TasksPage() {
    ;[, type] = useUrlSearch({ drop: ['id'] })
    return null
  }
  const router = createMemoryRouter([{ path: '/tasks', Component: TasksPage }], { initialEntries: ['/tasks?view=active&id=A-1'] })
  const originalLocation = { ...router.state.location, state: { from: 'switcher' } }
  const initialState = { usr: { from: 'switcher' }, key: originalLocation.key, idx: 2 }
  const replaced: { state: unknown; url: string | URL | null | undefined }[] = []
  const navCalls: { to: unknown; opts: unknown }[] = []
  const history = {
    state: initialState as unknown,
    replaceState(state: unknown, _unused: string, url?: string | URL | null) {
      replaced.push({ state, url })
      this.state = state
    },
  }
  const subscribers = new Set<(state: typeof router.state) => void>()
  let currentRouterState = {
    ...router.state,
    location: originalLocation,
    navigation: { state: 'idle' as const, location: undefined, historyAction: undefined },
  }
  const fakeRouter = {
    get state() { return currentRouterState },
    subscribe(fn: (state: typeof router.state) => void) {
      subscribers.add(fn)
      return () => subscribers.delete(fn)
    },
    navigate(to: unknown, opts?: unknown) {
      navCalls.push({ to, opts })
      return Promise.resolve()
    },
  }
  const emit = (next: typeof currentRouterState) => {
    currentRouterState = next
    for (const fn of subscribers) fn(next as typeof router.state)
  }
  const { container, view } = makeDom(history)
  const restore = replaceGlobals({ window: view, IS_REACT_ACT_ENVIRONMENT: true })
  let root: ReturnType<typeof createRoot> | undefined
  try {
    root = createRoot(container)
    attachRouter(fakeRouter as unknown as Parameters<typeof attachRouter>[0])
    await act(async () => root!.render(createElement(RouterProvider, { router })))
    await act(async () => type('needle'))
    await act(async () => emit({
      ...currentRouterState,
      navigation: { state: 'loading', location: at('/board', 'k-board'), historyAction: 'PUSH' } as unknown as typeof currentRouterState.navigation,
    }))
    expect(replaced).toHaveLength(1)
    expect(replaced[0].url).toBe('/tasks?view=active&q=needle')
    expect(navCalls).toEqual([])
    // Pending navigation cancels and returns to idle on the same entry.
    await act(async () => emit({
      ...currentRouterState,
      navigation: { state: 'idle', location: undefined, historyAction: undefined },
    }))
    await Promise.resolve()
    expect(navCalls).toEqual([
      { to: '/tasks?view=active&q=needle', opts: { replace: true, state: { from: 'switcher' }, preventScrollReset: true } },
    ])
  } finally {
    try {
      if (root) await act(async () => root!.unmount())
    } finally {
      try {
        router.dispose()
      } finally {
        restore()
      }
    }
  }
})

test('planSearchFlush preserves complete native history.state and flushes only non-POP departure', () => {
  const nativeState = { usr: { from: 'switcher', path: ['a'] }, key: 'k1', idx: 5, masked: undefined, custom: 9 }
  const withHash: Location = { ...shown, hash: '#sec' }
  const leaving = { entry: 'k1', location: withHash, pending: at('/board', 'k2'), kind: 'push' as const, own: null, historyState: nativeState }
  const flushed = planSearchFlush(leaving, { text: 'needle', drop: ['id', 'tab'] })
  expect(flushed).toEqual({
    to: '/tasks?view=active&q=needle#sec',
    href: '/tasks?view=active&q=needle',
    state: nativeState,
    key: 'k1',
  })
  expect(flushed!.state).not.toBe(nativeState)
  expect((flushed!.state as typeof nativeState).usr).not.toBe(nativeState.usr)
  // REPLACE departure also flushes.
  expect(planSearchFlush({ ...leaving, kind: 'replace' }, { text: 'needle', drop: ['id'] })?.href).toBe('/tasks?view=active&q=needle')
  // POP or already-moved browser entry never flushes.
  expect(planSearchFlush({ ...leaving, kind: 'pop' }, { text: 'needle', drop: ['id'] })).toBeNull()
  expect(planSearchFlush({ ...leaving, entry: 'k0' }, { text: 'needle', drop: ['id'] })).toBeNull()
  // Owner's own pending write never native-flushes.
  expect(planSearchFlush({ ...leaving, own: { href: '/board', push: false } }, { text: 'needle', drop: ['id'] })).toBeNull()
  // Empty/unchanged flush is a no-op.
  expect(planSearchFlush({ ...leaving, location: at('/tasks?view=active&q=needle', 'k1') }, { text: 'needle', drop: [] })).toBeNull()
  expect(planSearchFlush(leaving, null)).toBeNull()
})

test('classifyNavigation and advanceIntent track pending kind, destination, and attempt tokens', () => {
  const k1 = at('/tasks', 'k1')
  const k2 = at('/board', 'k2')
  const k3 = at('/activity', 'k3')
  const k0 = at('/', 'k0')
  expect(classifyNavigation('k1', k1, { state: 'idle', historyAction: undefined })).toBe('idle')
  expect(classifyNavigation('k1', k1, { state: 'loading', historyAction: 'PUSH' })).toBe('push')
  expect(classifyNavigation('k1', k1, { state: 'loading', historyAction: 'REPLACE' })).toBe('replace')
  expect(classifyNavigation('k1', k1, { state: 'loading', historyAction: 'POP' })).toBe('pop')
  expect(classifyNavigation('k0', k1, { state: 'loading', historyAction: 'PUSH' })).toBe('pop')

  const start: IntentTracker = {
    intent: { token: 0, committed: k1, destination: k1, pending: false, kind: 'idle' },
    pendingId: null,
  }
  // Idle no-op keeps object identity.
  expect(advanceIntent(start, { entry: 'k1', location: k1, navigation: { state: 'idle', location: undefined, historyAction: undefined } })).toBe(start)

  // Idle -> pending PUSH increments token once and switches destination to pending location.
  const p1 = advanceIntent(start, { entry: 'k1', location: k1, navigation: { state: 'loading', location: k2, historyAction: 'PUSH' } })
  expect(p1.intent).toEqual({ token: 1, committed: k1, destination: k2, pending: true, kind: 'push' })
  // Duplicate notification during the same pending attempt preserves identity and token.
  expect(advanceIntent(p1, { entry: 'k1', location: k1, navigation: { state: 'loading', location: k2, historyAction: 'PUSH' } })).toBe(p1)

  // Settlement of that pending attempt keeps the same token so an already-opened phone menu ignores it.
  const settled = advanceIntent(p1, { entry: 'k2', location: k2, navigation: { state: 'idle', location: undefined, historyAction: undefined } })
  expect(settled.intent).toEqual({ token: 1, committed: k2, destination: k2, pending: false, kind: 'idle' })

  // Retargeting while pending increments token to a new attempt.
  const retargeted = advanceIntent(p1, { entry: 'k1', location: k1, navigation: { state: 'loading', location: k3, historyAction: 'PUSH' } })
  expect(retargeted.intent).toEqual({ token: 2, committed: k1, destination: k3, pending: true, kind: 'push' })

  // Cancellation back to idle on the original entry settles without minting a new token.
  const canceled = advanceIntent(retargeted, { entry: 'k1', location: k1, navigation: { state: 'idle', location: undefined, historyAction: undefined } })
  expect(canceled.intent).toEqual({ token: 2, committed: k1, destination: k1, pending: false, kind: 'idle' })

  // Synchronous commit from idle (no pending transition) still increments token.
  const syncCommit = advanceIntent(settled, { entry: 'k3', location: k3, navigation: { state: 'idle', location: undefined, historyAction: undefined } })
  expect(syncCommit.intent).toEqual({ token: 2, committed: k3, destination: k3, pending: false, kind: 'idle' })

  // Pending POP classified from browser entry mismatch.
  const popPending = advanceIntent(settled, { entry: 'k0', location: k2, navigation: { state: 'loading', location: k0, historyAction: 'POP' } })
  expect(popPending.intent).toEqual({ token: 2, committed: k2, destination: k0, pending: true, kind: 'pop' })
})
