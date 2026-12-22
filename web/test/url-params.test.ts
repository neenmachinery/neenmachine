import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, type Location, RouterProvider } from 'react-router'
import { attachRouter, type ParamChanges, planWrite, type Snapshot, type Unwritten, useUrlSearch } from '../src/urlParams'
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
