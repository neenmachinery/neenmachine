import { afterAll, beforeAll, expect, spyOn, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { replaceGlobals, useGlobals } from './globals'
import { dispatch, pressGlobals } from './press-window'
import { notice } from '../src/notice'
import { actsOnOnePress } from '../src/onePress'
import { Component as BoardTrash, rowSettle } from '../src/pages/boardTrash'

useGlobals(pressGlobals)
// onePress listens from its first guard on (an earlier file may have loaded it without a window).
let unguard = () => {}
beforeAll(() => { unguard = actsOnOnePress({ localName: 'div', contains: () => false } as unknown as Element)! })
afterAll(() => unguard())

// A row action: one tap trashes or restores its row, the row leaves, and the next row's same button moves into place.
// A tap is a pointerdown, a pointerup and a click at `at` ms; a key is a click with detail 0. onePress sees each event
// first (window capture), then the list's settle (document capture).
let clock = 0
const noop = () => {}
function press(settle: ReturnType<typeof rowSettle>, target: object, at: number, detail = 1, x = 0) {
  const timeStamp = clock + at
  if (detail) {
    dispatch('pointerdown', { target, timeStamp, clientX: x, clientY: 0, preventDefault: noop, stopPropagation: noop })
    dispatch('pointerup', { target, timeStamp })
  }
  let dropped = false
  const click = { target, detail, timeStamp, preventDefault: noop, stopPropagation: () => { dropped = true }, stopImmediatePropagation: noop }
  dispatch('click', click)
  settle.click(click as unknown as MouseEvent)
  return !dropped
}

const control = { closest: () => control }
// `apart`: the second tap is on another row's control, that many px below the first (0: the row that moved up).
function rows(gap: number, { leaves = true, detail = 1, inside = true, on = control as object, apart = 0 } = {}) {
  clock += 100_000
  const settle = rowSettle(() => ({ contains: () => inside }) as unknown as Element)
  const acted: number[] = []
  for (const [row, at] of [[1, 1000], [2, 1000 + gap]]) {
    if (!press(settle, row === 2 && apart ? { closest: () => control } : on, at, detail, row === 2 ? apart : 0)) continue
    acted.push(row)
    if (leaves) settle.left() // the request finished before the second tap: the row leaves at once
  }
  return acted
}

test('a double tap on a row action acts on one row, not on the row that moved under it', () => {
  expect(rows(120)).toEqual([1])
  expect(rows(450)).toEqual([1])
})

test('a deliberate second tap after the double-press window acts on the next row', () => {
  expect(rows(550)).toEqual([1, 2])
})

// Restoring one board, then another further down (NM-196).
test('a tap on another row at another spot acts, even after a row left', () => {
  expect(rows(300, { apart: 40 })).toEqual([1, 2])
})

test('a double tap acts twice when no row left in between', () => {
  expect(rows(120, { leaves: false })).toEqual([1, 2])
})

// Keys are not a double tap: focus moved to the next row's control as its row left, so Enter acts on what is focused.
test('a key on the next row acts', () => {
  expect(rows(120, { detail: 0 })).toEqual([1, 2])
})

test('clicks outside the list or off its links and buttons are never dropped', () => {
  expect(rows(120, { inside: false })).toEqual([1, 2]) // the undo notice, outside the list
  expect(rows(120, { on: { closest: () => null } })).toEqual([1, 2]) // row text, not an action
})

// Minimal DOM harness so React 19 createRoot mounts BoardTrash and drives its real restore action.
class FakeNode extends EventTarget {
  nodeType: number
  nodeName: string
  ownerDocument: FakeDocument
  parentNode: FakeElement | null = null
  childNodes: FakeNode[] = []

  constructor(nodeType: number, nodeName: string, doc: FakeDocument) {
    super()
    this.nodeType = nodeType
    this.nodeName = nodeName
    this.ownerDocument = doc
  }

  get firstChild(): FakeNode | null { return this.childNodes[0] ?? null }
  get lastChild(): FakeNode | null { return this.childNodes.at(-1) ?? null }
  get nextSibling(): FakeNode | null {
    if (!this.parentNode) return null
    const i = this.parentNode.childNodes.indexOf(this)
    return i >= 0 ? this.parentNode.childNodes[i + 1] ?? null : null
  }
  get previousSibling(): FakeNode | null {
    if (!this.parentNode) return null
    const i = this.parentNode.childNodes.indexOf(this)
    return i > 0 ? this.parentNode.childNodes[i - 1] ?? null : null
  }
  get isConnected(): boolean {
    let cur: FakeNode | null = this
    while (cur) {
      if (cur === this.ownerDocument.documentElement) return true
      cur = cur.parentNode
    }
    return false
  }
  get textContent(): string { return '' }
  set textContent(_: string) {}
}

class FakeText extends FakeNode {
  data: string
  constructor(data: string, doc: FakeDocument) {
    super(3, '#text', doc)
    this.data = data
  }
  get nodeValue(): string { return this.data }
  set nodeValue(value: string) { this.data = value }
  override get textContent(): string { return this.data }
  override set textContent(value: string) { this.data = value }
}

class FakeComment extends FakeNode {
  data: string
  constructor(data: string, doc: FakeDocument) {
    super(8, '#comment', doc)
    this.data = data
  }
}

class FakeElement extends FakeNode {
  tagName: string
  localName: string
  namespaceURI = 'http://www.w3.org/1999/xhtml'
  attrs = new Map<string, string>()
  style: Record<string, string> = {}
  tabIndex = 0
  disabled = false
  type = ''
  href = ''
  className = ''
  id = ''

  constructor(tag: string, doc: FakeDocument) {
    const upper = tag.toUpperCase()
    super(1, upper, doc)
    this.tagName = upper
    this.localName = tag.toLowerCase()
  }

  get children(): FakeElement[] { return this.childNodes.filter((n): n is FakeElement => n instanceof FakeElement) }
  override get textContent(): string { return this.childNodes.map(n => n.textContent).join('') }
  override set textContent(value: string) {
    for (const child of this.childNodes) child.parentNode = null
    this.childNodes = value ? [new FakeText(String(value), this.ownerDocument)] : []
    if (this.childNodes[0]) this.childNodes[0].parentNode = this
  }

  appendChild<T extends FakeNode>(child: T): T {
    if (child.parentNode) child.parentNode.removeChild(child)
    child.parentNode = this
    this.childNodes.push(child)
    return child
  }
  insertBefore<T extends FakeNode>(child: T, ref: FakeNode | null): T {
    if (!ref) return this.appendChild(child)
    if (child.parentNode) child.parentNode.removeChild(child)
    const idx = this.childNodes.indexOf(ref)
    if (idx < 0) return this.appendChild(child)
    child.parentNode = this
    this.childNodes.splice(idx, 0, child)
    return child
  }
  removeChild<T extends FakeNode>(child: T): T {
    const idx = this.childNodes.indexOf(child)
    if (idx >= 0) this.childNodes.splice(idx, 1)
    child.parentNode = null
    return child
  }
  setAttribute(name: string, value: string) {
    const s = String(value)
    this.attrs.set(name, s)
    if (name === 'id') this.id = s
    if (name === 'class') this.className = s
    if (name === 'href') this.href = s
    if (name === 'type') this.type = s
    if (name === 'disabled') this.disabled = true
  }
  setAttributeNS(_ns: string | null, name: string, value: string) { this.setAttribute(name, value) }
  removeAttribute(name: string) {
    this.attrs.delete(name)
    if (name === 'id') this.id = ''
    if (name === 'class') this.className = ''
    if (name === 'disabled') this.disabled = false
  }
  getAttribute(name: string): string | null { return this.attrs.get(name) ?? null }
  hasAttribute(name: string): boolean { return this.attrs.has(name) }
  matches(): boolean { return false }
  closest(): FakeElement | null { return null }
  contains(other: FakeNode | null): boolean {
    let cur = other
    while (cur) {
      if (cur === this) return true
      cur = cur.parentNode
    }
    return false
  }
  focus() { this.ownerDocument.activeElement = this }
  blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body }
  walk(): FakeElement[] {
    const out: FakeElement[] = []
    for (const child of this.children) out.push(child, ...child.walk())
    return out
  }
  querySelector(selector: string): FakeElement | null {
    const m = /^\[data-board="(.+)"\]$/.exec(selector)
    if (m) return this.walk().find(el => el.getAttribute('data-board') === m[1]) ?? null
    return null
  }
  querySelectorAll(selector: string): FakeElement[] {
    if (selector === 'a, button') return this.walk().filter(el => el.tagName === 'A' || el.tagName === 'BUTTON')
    return []
  }
  click() {
    const event = new Event('click', { bubbles: true, cancelable: true })
    Object.defineProperty(event, 'target', { value: this, configurable: true })
    let cur: FakeNode | null = this
    while (cur) {
      Object.defineProperty(event, 'currentTarget', { value: cur, configurable: true })
      cur.dispatchEvent(event)
      cur = cur.parentNode
    }
  }
  attachEvent() {}
  detachEvent() {}
}

class FakeDocument extends FakeNode {
  documentElement: FakeElement
  head: FakeElement
  body: FakeElement
  activeElement: FakeElement | null = null
  defaultView: Record<string, unknown> = {}
  constructor() {
    super(9, '#document', null as unknown as FakeDocument)
    this.ownerDocument = this
    this.documentElement = new FakeElement('html', this)
    this.head = new FakeElement('head', this)
    this.body = new FakeElement('body', this)
    this.documentElement.appendChild(this.head)
    this.documentElement.appendChild(this.body)
    this.activeElement = this.body
  }
  createElement(tag: string) { return new FakeElement(tag, this) }
  createElementNS(_ns: string, tag: string) { return new FakeElement(tag, this) }
  createTextNode(data: string) { return new FakeText(data, this) }
  createComment(data: string) { return new FakeComment(data, this) }
  querySelector() { return null }
  querySelectorAll() { return [] }
}

test('restore uses a stable per-board notice id across failure, success retry, already-gone, and distinct boards', async () => {
  const doc = new FakeDocument()
  const container = doc.createElement('div')
  doc.body.appendChild(container)
  const view = {
    ...globalThis.window,
    document: doc,
    Node: FakeNode,
    Element: FakeElement,
    HTMLElement: FakeElement,
    HTMLIFrameElement: FakeElement,
    Event,
    MouseEvent: Event,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (cb: FrameRequestCallback) => setTimeout(() => cb(0), 0),
    cancelAnimationFrame: (id: number) => clearTimeout(id),
  }
  doc.defaultView = view
  const restoreGlobals = replaceGlobals({
    window: view,
    document: doc,
    Node: FakeNode,
    Element: FakeElement,
    HTMLElement: FakeElement,
    HTMLIFrameElement: FakeElement,
    CSS: { escape: (s: string) => s },
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  const errorSpy = spyOn(notice, 'error').mockImplementation(() => {})
  const successSpy = spyOn(notice, 'success').mockImplementation(() => {})
  const originalFetch = globalThis.fetch
  const now = new Date().toISOString()
  const purgeAt = new Date(Date.now() + 30 * 86_400_000).toISOString()
  const items = [
    { id: 'board-alpha', title: 'alpha board', deleted_at: now, purge_at: purgeAt },
    { id: 'board-beta', title: 'beta board', deleted_at: now, purge_at: purgeAt },
  ]
  const attempts = new Map<string, number>()
  globalThis.fetch = Object.assign(async (url: string | URL | Request) => {
    const path = String(url)
    if (path.endsWith('/board-alpha/restore')) {
      const n = (attempts.get('board-alpha') ?? 0) + 1
      attempts.set('board-alpha', n)
      if (n === 1) return Response.json({ detail: 'service temporarily unavailable' }, { status: 503 })
      return Response.json({ id: 'board-alpha', title: 'alpha board', revision: 1, updated_at: now })
    }
    if (path.endsWith('/board-beta/restore')) {
      const n = (attempts.get('board-beta') ?? 0) + 1
      attempts.set('board-beta', n)
      if (n === 1) return Response.json({ detail: 'service temporarily unavailable' }, { status: 503 })
      return Response.json({ detail: 'not found in trash' }, { status: 404 })
    }
    throw new Error(`unexpected fetch ${path}`)
  }, { preconnect: originalFetch.preconnect }) as typeof fetch

  const router = createMemoryRouter(
    [{ path: '/board/trash', loader: () => ({ items, total: items.length, offset: 0 }), Component: BoardTrash }],
    { initialEntries: ['/board/trash'] },
  )
  const root = createRoot(container as unknown as Element)
  const restoreButton = (title: string) => container.walk().find(el => el.tagName === 'BUTTON' && el.getAttribute('aria-label') === `restore ${title}`)
  try {
    await act(async () => {
      root.render(createElement(RouterProvider, { router }))
      await Promise.resolve()
    })

    // 1. alpha fails, then succeeds on retry with the exact same per-board id and Open action preserved.
    await act(async () => { restoreButton('alpha board')!.click(); await Bun.sleep(10) })
    expect(errorSpy).toHaveBeenCalledTimes(1)
    expect(errorSpy.mock.calls[0]?.[0]).toContain('could not restore alpha board')
    expect(errorSpy.mock.calls[0]?.[1]).toEqual({ id: 'board-restore:board-alpha' })

    await act(async () => { restoreButton('alpha board')!.click(); await Bun.sleep(10) })
    expect(successSpy).toHaveBeenCalledTimes(1)
    expect(successSpy.mock.calls[0]?.[0]).toBe('restored alpha board.')
    expect(successSpy.mock.calls[0]?.[1]?.id).toBe('board-restore:board-alpha')
    expect(successSpy.mock.calls[0]?.[1]?.action?.label).toBe('open')

    // 2. beta fails, then reports already-gone using beta's own distinct per-board id.
    await act(async () => { restoreButton('beta board')!.click(); await Bun.sleep(10) })
    expect(errorSpy).toHaveBeenCalledTimes(2)
    expect(errorSpy.mock.calls[1]?.[0]).toContain('could not restore beta board')
    expect(errorSpy.mock.calls[1]?.[1]).toEqual({ id: 'board-restore:board-beta' })

    await act(async () => { restoreButton('beta board')!.click(); await Bun.sleep(10) })
    expect(errorSpy).toHaveBeenCalledTimes(3)
    expect(errorSpy.mock.calls[2]?.[0]).toBe('beta board was already restored or deleted.')
    expect(errorSpy.mock.calls[2]?.[1]).toEqual({ id: 'board-restore:board-beta' })
    expect(errorSpy.mock.calls[2]?.[1]?.id).not.toBe(errorSpy.mock.calls[0]?.[1]?.id)
  } finally {
    act(() => { root.unmount() })
    errorSpy.mockRestore()
    successSpy.mockRestore()
    globalThis.fetch = originalFetch
    restoreGlobals()
  }
})
