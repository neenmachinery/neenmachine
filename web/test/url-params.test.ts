import { expect, test } from 'bun:test'
import type { Location } from 'react-router'
import { type ParamChanges, planWrite, type Snapshot, type Unwritten } from '../src/urlParams'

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

test('a write that does not name q carries the typed search, dropping the params the box drops unless it sets them (NM-163)', () => {
  const box = { text: 'ticket', drop: ['id', 'tab'] }
  expect(plan(idle, { id: 'A-2' }, { push: true }, box)?.to).toBe('/tasks?view=active&id=A-2&q=ticket')
  expect(plan(idle, { status: 'todo' }, {}, box)?.to).toBe('/tasks?view=active&status=todo&q=ticket')
  expect(plan(idle, { q: 'other' }, {}, box)?.to).toBe('/tasks?view=active&id=A-1&q=other')
})
