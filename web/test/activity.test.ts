import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { kindLabel } from '../src/activityKinds'
import { diffLines } from '../src/highlight'
import { listSkips, stepTo } from '../src/ListDetail'
import { applyChanges, attachRouter, selectRow } from '../src/urlParams'
import { Component as ActivityPage, isListedForCurrentQuery, kindUnder, mergeNewest, prTab, readFilters, seekMore, shouldRevalidate, timeline, timelineProgress } from '../src/pages/activity'
import { isBoardContext, isPageContext } from '../src/pages/activityPageBoardDetail'
import { listStep } from '../src/ui'
import { replaceGlobals } from './globals'

test('notice imports without a document event listener', () => {
  // A fresh process isolates both the partial document and the notice module cache.
  const { exitCode, stderr } = Bun.spawnSync([process.execPath, '-e', `
    await import(${JSON.stringify(import.meta.resolve('sonner'))})
    const { replaceGlobals } = await import(${JSON.stringify(new URL('./globals.ts', import.meta.url).href)})
    replaceGlobals({ document: { querySelector: () => null } })
    await import(${JSON.stringify(new URL('../src/notice.tsx', import.meta.url).href)})
  `])
  expect({ exitCode, error: stderr.toString() }).toEqual({ exitCode: 0, error: '' })
})

const event = (id: number, minute: number) => ({
  id, source: 'github' as const, kind: 'push', title: `e${id}`, url: null, scope: null, actor: null,
  occurred_at: `2026-12-01T10:${String(minute).padStart(2, '0')}:00Z`,
})
const ids = (page: { events: { id: number }[] }) => page.events.map(({ id }) => id)

test('mergeNewest puts new rows in front and keeps the older loaded rows', () => {
  const loaded = { events: [event(5, 50), event(4, 40), event(3, 30), event(2, 20)], next: '2' }
  const fresh = { events: [event(6, 55), event(5, 50), event(4, 40)], next: '4' }
  expect(mergeNewest(fresh, loaded)).toEqual({ events: [...fresh.events, event(3, 30), event(2, 20)], next: '2' })
})

test('mergeNewest drops loaded rows it cannot connect to, and takes a complete fresh page as is', () => {
  const loaded = { events: [event(2, 20), event(1, 10)], next: '1' }
  // More new events than one page: the rows between are unknown, so the older ones go.
  expect(ids(mergeNewest({ events: [event(9, 59), event(8, 58)], next: '8' }, loaded))).toEqual([9, 8])
  expect(mergeNewest({ events: [event(3, 30), event(2, 20), event(1, 10)], next: null }, loaded).next).toBeNull()
})

test('the PR panel opens on description unless the URL says files, and a new row drops the tab', () => {
  expect(prTab(new URLSearchParams('id=7&tab=files'))).toBe('files')
  expect(prTab(new URLSearchParams('id=7'))).toBe('description')
  expect(prTab(new URLSearchParams('id=7&tab=nope'))).toBe('description')
  const open = new URLSearchParams('q=fix&id=7&tab=files')
  const select = (params: URLSearchParams, id: string | null) => applyChanges(params, selectRow(params, id)).toString()
  expect(select(open, '7')).toBe('q=fix&id=7&tab=files')
  expect(select(open, '8')).toBe('q=fix&id=8')
  expect(select(open, null)).toBe('q=fix')
  // A tab left in the URL with no panel open does not reach the next row.
  expect(select(new URLSearchParams('tab=files'), '8')).toBe('id=8')
})

const kinds = { github: ['pr_merged', 'comment'], linear: ['comment'], neenmachine: ['deploy'] }
const read = (search: string) => readFilters(new URLSearchParams(search), kinds, 'kind=pr_merged,comment,deploy')

test('changing source keeps a kind valid for it and resets another source kind to key activity', () => {
  expect(kindUnder('linear', 'github:comment')).toBe('key')
  expect(kindUnder('github', 'github:comment')).toBe('github:comment')
  expect(kindUnder('', 'linear:comment')).toBe('linear:comment')
  expect(kindUnder('neenmachine', 'all')).toBe('all')
  expect(kindUnder('neenmachine', 'key')).toBe('key')
})

test('filters read from the URL keep their param names and values', () => {
  expect(read('')).toEqual({ source: '', kind: 'key', q: '', query: 'kind=pr_merged%2Ccomment%2Cdeploy' })
  expect(read('source=linear&q=bug')).toEqual({ source: 'linear', kind: 'key', q: 'bug', query: 'kind=pr_merged%2Ccomment%2Cdeploy&source=linear&q=bug' })
  expect(read('source=github&kind=github:comment').query).toBe('source=github&kind=comment')
  expect(read('kind=linear:comment').query).toBe('source=linear&kind=comment')
  expect(read('kind=all&source=neenmachine').query).toBe('source=neenmachine')
  // Unknown values and a kind of another source read as the default.
  expect(read('source=gitlab&kind=github:nope')).toMatchObject({ source: '', kind: 'key' })
  expect(read('source=linear&kind=github:comment')).toMatchObject({ source: 'linear', kind: 'key' })
})

test('list keys move the active option and stop at the ends', () => {
  expect([listStep('ArrowDown', 0, 3), listStep('ArrowDown', 2, 3), listStep('ArrowUp', 0, 3)]).toEqual([1, 2, 0])
  expect([listStep('Home', 2, 3), listStep('End', 0, 3), listStep('a', 0, 3)]).toEqual([0, 2, null])
})

test('a patch cut after a newline does not end in an empty diff line', () => {
  expect(diffLines('@@ -1 +1 @@\n-a\n+b\n').map(({ text }) => text)).toEqual(['@@ -1 +1 @@', '-a', '+b'])
  expect(diffLines('@@ -1 +1 @@\r\n-a\r\n').map(({ text }) => text)).toEqual(['@@ -1 +1 @@\r', '-a'])
})

// A key event on a stand-in element inside the panel, whose ancestors match only the given selectors; the element itself matches none.
const keyOn = (key: string, ...within: string[]) => {
  const target = {
    closest: (list: string) => (list.split(', ').some((selector) => within.includes(selector)) ? target : null),
    matches: () => false,
  }
  return { key, target } as unknown as KeyboardEvent
}
const panel = { contains: () => true } as unknown as Element

test('list keys reach the list from the panel tabs and buttons, not from its media and scroll boxes', () => {
  // underModal reads the page; bun has none.
  let caret: object | null = null
  let modal: object | null = null
  const restore = replaceGlobals({ document: { querySelector: () => modal, getSelection: () => ({ focusNode: caret }) } })
  try {
    for (const key of ['j', 'k', 'ArrowDown', 'ArrowUp']) expect(listSkips(keyOn(key, '[role=tab]'), panel)).toBe(false)
    expect(listSkips(keyOn('Enter', '[role=tab]'), panel)).toBe(true)
    // A file link in the PR tabpanel, a json fold in a scroll region, a video, a drawn diagram: arrows stay theirs, j still moves the list.
    for (const box of ['[role=tabpanel]', '[role=region]', 'video', 'pre', '.mermaid']) {
      expect(listSkips(keyOn('ArrowDown', box), panel)).toBe(true)
      expect(listSkips(keyOn('j', box), panel)).toBe(false)
    }
    // The panel itself (focused on a phone, or after a click on its text) keeps no keys.
    const sheet = keyOn('Enter')
    expect(listSkips(sheet, sheet.target as Element)).toBe(false)
    // A click in a rendered code block (not focusable) focuses the panel itself, with the caret in the block: arrows stay there.
    const focused = { contains: () => true, closest: () => null, matches: () => false } as unknown as Element
    const clicked = { key: 'ArrowDown', target: focused }
    caret = { nodeType: 1, ...keyOn('ArrowDown', 'pre').target }
    expect(listSkips(clicked as unknown as KeyboardEvent, focused)).toBe(true)
    expect(listSkips({ ...clicked, key: 'j' } as unknown as KeyboardEvent, focused)).toBe(false)
    caret = { nodeType: 1, ...keyOn('ArrowDown').target }
    expect(listSkips(clicked as unknown as KeyboardEvent, focused)).toBe(false)
    caret = null
    expect(listSkips(keyOn('j', 'input'), null)).toBe(true)
    expect(listSkips(keyOn('j', '.choice-popup'), null)).toBe(true)
    // An open modal dialog (the image viewer) takes every key.
    modal = {}
    expect(listSkips(keyOn('j'), null)).toBe(true)
  } finally {
    restore()
  }
})

test('a list step starts from the open row, else from the focused row, else the first', () => {
  // Tab to row 0 (nothing open), then ↓: row 1, not row 0.
  expect([stepTo(-1, 0, 1, 5), stepTo(-1, 2, -1, 5), stepTo(-1, -1, 1, 5)]).toEqual([1, 1, 0])
  // An open row wins over focus elsewhere; the ends hold.
  expect([stepTo(3, 0, 1, 5), stepTo(4, -1, 1, 5), stepTo(0, -1, -1, 5)]).toEqual([4, 4, 0])
})

test('a linked event below the loaded rows loads older pages until it is found or cannot be', () => {
  const page: { events: ReturnType<typeof event>[]; next: string | null } = { events: [event(5, 50), event(4, 40)], next: '4' }
  const seek = { selected: '2' as string | null, page, pending: false, failed: false, at: undefined as string | undefined, pages: 0 }
  const cases: [string, Partial<typeof seek>, string | undefined][] = [
    ['no detail yet', {}, '4'],
    ['no link', { selected: null }, undefined],
    ['found', { selected: '4' }, undefined],
    ['no next cursor', { page: { ...page, next: null } }, undefined],
    ['pending', { pending: true }, undefined],
    ['failed', { failed: true }, undefined],
    ['9 pages', { pages: 9 }, '4'],
    ['10-page cap', { pages: 10 }, undefined],
    ['loaded rows older than the event', { at: event(2, 41).occurred_at }, undefined],
    ['equal timestamp', { at: event(2, 40).occurred_at }, '4'],
    ['event older than the loaded rows', { at: event(2, 20).occurred_at }, '4'],
  ]
  for (const [name, change, before] of cases) expect([name, seekMore({ ...seek, ...change })]).toEqual([name, before])
})

test('timeline keeps the last rows while a new query loads, and drops responses for an old query', () => {
  const a = { events: [event(2, 20), event(1, 10)], next: '1' }
  const b = { events: [event(3, 30)], next: null }
  let state = timeline({ query: 'a', shown: { query: 'a', page: a }, pending: null, failed: false }, { type: 'query', query: 'b' })
  // Loading b: a's rows stay shown, the cursor starts over.
  expect(state).toEqual({ query: 'b', shown: { query: 'a', page: a }, pending: {}, failed: false })
  state = timeline(state, { type: 'query', query: 'c' })
  // A late response for b must not replace the list for c.
  expect(timeline(state, { type: 'loaded', query: 'b', page: b })).toBe(state)
  expect(timeline(state, { type: 'failed', query: 'b' })).toBe(state)
  expect(timeline(state, { type: 'refreshed', query: 'c', page: b })).toBe(state)
  // c's first page replaces a's rows; it is not appended to them.
  state = timeline(state, { type: 'loaded', query: 'c', page: b })
  expect(state).toEqual({ query: 'c', shown: { query: 'c', page: b }, pending: null, failed: false })
  // A failed new query clears rows that belong to another query.
  expect(timeline(timeline(state, { type: 'query', query: 'd' }), { type: 'failed', query: 'd' }))
    .toEqual({ query: 'd', shown: undefined, pending: null, failed: true })
  // An older page for the current query is appended.
  expect(timeline({ ...state, pending: { before: '1' } }, { type: 'loaded', query: 'c', before: '1', page: a }).shown!.page.events.map(({ id }) => id)).toEqual([3, 2, 1])
})

test('timeline keeps a failed load failed while it retries, so the retry button stays until a load succeeds', () => {
  let state = timeline({ query: 'a', pending: null, failed: true }, { type: 'load', before: '5' })
  expect(state).toEqual({ query: 'a', pending: { before: '5' }, failed: true })
  state = timeline(state, { type: 'loaded', query: 'a', before: '5', page: { events: [], next: null } })
  expect(state.failed).toBe(false)
})

test('timelineProgress separates initial footer, keyed stale-row replacement, pagination, and current-query listing', () => {
  const aPage = { events: [event(2, 20), event(1, 10)], next: '1' }
  const bPage = { events: [event(3, 30)], next: null }

  // Initial load with no shown rows: immediate footer, no delayed filter cue, not listed.
  const initial = { query: 'a', shown: undefined, pending: {}, failed: false }
  expect(timelineProgress(initial)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: false, delayedQueryKey: null, showInitialFooter: true,
  })
  expect(isListedForCurrentQuery(initial, event(2, 20))).toBe(false)

  // Loaded current query: neither footer nor replacement cue; present item is listed.
  const loadedA = timeline(initial, { type: 'loaded', query: 'a', page: aPage })
  expect(timelineProgress(loadedA)).toEqual({
    page: aPage, firstPagePending: false, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })
  expect(isListedForCurrentQuery(loadedA, event(2, 20))).toBe(true)
  expect(isListedForCurrentQuery(loadedA, undefined)).toBe(false)

  // Stale-row replacement: keyed by new query, no initial footer, stale rows never prove current listing.
  const replacingB = timeline(loadedA, { type: 'query', query: 'b' })
  expect(timelineProgress(replacingB)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: true, delayedQueryKey: 'b', showInitialFooter: false,
  })
  expect(isListedForCurrentQuery(replacingB, event(2, 20))).toBe(false)

  // Superseding replacement changes the delay key to the newest query.
  const replacingC = timeline(replacingB, { type: 'query', query: 'c' })
  expect(timelineProgress(replacingC).delayedQueryKey).toBe('c')

  // Failed replacement drops stale rows and hides both cue and initial footer.
  const failedC = timeline(replacingC, { type: 'failed', query: 'c' })
  expect(timelineProgress(failedC)).toEqual({
    page: undefined, firstPagePending: false, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })

  // Failed query -> new filter shows immediate initial footer and no delayed cue.
  const recoverD = timeline(failedC, { type: 'query', query: 'd' })
  expect(timelineProgress(recoverD)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: false, delayedQueryKey: null, showInitialFooter: true,
  })

  // Retrying a failed query keeps failed=true so retry button owns progress, not the initial footer.
  const retryFailed = timeline(failedC, { type: 'load' })
  expect(timelineProgress(retryFailed)).toEqual({
    page: undefined, firstPagePending: true, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })

  // Manual load-more / older-page seek does not trigger replacement cue or initial footer.
  const loadOlder = timeline(loadedA, { type: 'load', before: '1' })
  expect(timelineProgress(loadOlder)).toEqual({
    page: aPage, firstPagePending: false, queryReplacing: false, delayedQueryKey: null, showInitialFooter: false,
  })
  expect(isListedForCurrentQuery(loadOlder, event(2, 20))).toBe(true)

  // Minute refresh stays quiet.
  const refreshed = timeline(loadedA, { type: 'refreshed', query: 'a', page: bPage })
  expect(timelineProgress(refreshed).delayedQueryKey).toBeNull()
  expect(timelineProgress(refreshed).showInitialFooter).toBe(false)
})

test('delayed query replacement cue waits 150ms, resets on key supersession, ignores old timers, and cancels on settle or unmount', async () => {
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
      const i = this.parentNode ? this.parentNode.childNodes.indexOf(this) : -1
      return i >= 0 ? this.parentNode!.childNodes[i + 1] ?? null : null
    }
    get previousSibling(): FakeNode | null {
      const i = this.parentNode ? this.parentNode.childNodes.indexOf(this) : -1
      return i > 0 ? this.parentNode!.childNodes[i - 1] ?? null : null
    }
    get isConnected(): boolean {
      return this === this.ownerDocument.documentElement || (this.parentNode?.isConnected ?? false)
    }
    get textContent(): string { return '' }
    set textContent(_: string) {}
    contains(other: FakeNode | null): boolean {
      for (let cur: FakeNode | null = other; cur; cur = cur.parentNode) if (cur === this) return true
      return false
    }
  }
  class FakeText extends FakeNode {
    data: string
    constructor(data: string, doc: FakeDocument) { super(3, '#text', doc); this.data = data }
    get nodeValue() { return this.data }
    set nodeValue(v: string) { this.data = v }
    override get textContent() { return this.data }
    override set textContent(v: string) { this.data = v }
  }
  class FakeComment extends FakeNode {
    data: string
    constructor(data: string, doc: FakeDocument) { super(8, '#comment', doc); this.data = data }
  }
  class FakeElement extends FakeNode {
    tagName: string
    namespaceURI = 'http://www.w3.org/1999/xhtml'
    attrs = new Map<string, string>()
    style: Record<string, string> = {}
    dataset: Record<string, string> = {}
    className = ''
    id = ''
    tabIndex = 0
    disabled = false
    type = ''
    value = ''
    href = ''
    clientWidth = 1000
    scrollTop = 0
    constructor(tag: string, doc: FakeDocument) {
      const upper = tag.toUpperCase()
      super(1, upper, doc)
      this.tagName = upper
    }
    get children(): FakeElement[] { return this.childNodes.filter((n): n is FakeElement => n instanceof FakeElement) }
    override get textContent(): string { return this.childNodes.map(n => n.textContent).join('') }
    override set textContent(v: string) {
      for (const child of this.childNodes) child.parentNode = null
      this.childNodes = v ? [new FakeText(v, this.ownerDocument)] : []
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
      const i = this.childNodes.indexOf(ref)
      if (i < 0) return this.appendChild(child)
      child.parentNode = this
      this.childNodes.splice(i, 0, child)
      return child
    }
    removeChild<T extends FakeNode>(child: T): T {
      const i = this.childNodes.indexOf(child)
      if (i >= 0) this.childNodes.splice(i, 1)
      child.parentNode = null
      return child
    }
    setAttribute(name: string, value: string) {
      const s = String(value)
      this.attrs.set(name, s)
      if (name === 'id') this.id = s
      if (name === 'class') this.className = s
      if (name.startsWith('data-')) this.dataset[name.slice(5)] = s
    }
    setAttributeNS(_ns: string | null, name: string, value: string) { this.setAttribute(name, value) }
    removeAttribute(name: string) { this.attrs.delete(name) }
    getAttribute(name: string) { return this.attrs.get(name) ?? null }
    hasAttribute(name: string) { return this.attrs.has(name) }
    focus() { this.ownerDocument.activeElement = this }
    blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body }
    scrollIntoView() {}
    closest() { return null }
    matches() { return false }
    querySelector() { return null }
    querySelectorAll() { return [] }
    getBoundingClientRect() { return { top: 0, left: 0, bottom: 0, right: 0, width: 0, height: 0, x: 0, y: 0, toJSON() {} } }
    walk(): FakeElement[] { return this.children.flatMap(c => [c, ...c.walk()]) }
  }
  class FakeDocument extends FakeNode {
    documentElement: FakeElement
    head: FakeElement
    body: FakeElement
    activeElement: FakeElement | null = null
    hidden = false
    defaultView: Record<string, unknown> = {}
    constructor() {
      super(9, '#document', null as unknown as FakeDocument)
      this.ownerDocument = this
      this.documentElement = new FakeElement('html', this)
      this.head = new FakeElement('head', this)
      this.body = new FakeElement('body', this)
      this.documentElement.appendChild(this.head)
      this.documentElement.appendChild(this.body)
    }
    createElement(tag: string) { return new FakeElement(tag, this) }
    createElementNS(_ns: string, tag: string) { return new FakeElement(tag, this) }
    createTextNode(text: string) { return new FakeText(text, this) }
    createComment(text: string) { return new FakeComment(text, this) }
    getElementById() { return null }
    querySelector() { return null }
    querySelectorAll() { return [] }
  }

  type Timer = { id: number; at: number; delay: number; fn: () => void; cleared: boolean; fired: boolean }
  let now = 0
  let nextTimerId = 1
  const timers: Timer[] = []
  const advance = async (ms: number) => {
    const target = now + ms
    await act(async () => {
      while (true) {
        const due = timers.filter(t => !t.cleared && !t.fired && t.at <= target).sort((a, b) => a.at - b.at || a.id - b.id)[0]
        if (!due) break
        now = due.at
        due.fired = true
        due.fn()
      }
      now = target
    })
  }

  const pendingFetches = new Map<string, (page: { events: ReturnType<typeof event>[]; next: string | null }) => void>()
  const savedFetch = globalThis.fetch
  const savedError = console.error
  const errors: unknown[][] = []
  console.error = (...args: unknown[]) => { errors.push(args) }
  globalThis.fetch = ((input: string | URL | Request) => {
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, 'http://x.invalid')
    return new Promise<Response>((resolve) => {
      pendingFetches.set(url.searchParams.toString(), (page) => resolve(Response.json(page)))
    })
  }) as typeof fetch

  const doc = new FakeDocument()
  const container = doc.createElement('div')
  doc.body.appendChild(container)
  const initialKinds = { github: ['pr_merged'], linear: ['comment'], neenmachine: ['deploy'] }
  const defaultQuery = 'kind=pr_merged%2Ccomment%2Cdeploy'
  const initialLoaderData = {
    sources: [
      { name: 'github' as const, status: 'ok' as const, last_polled_at: null, last_success_at: null, error: null },
      { name: 'linear' as const, status: 'ok' as const, last_polled_at: null, last_success_at: null, error: null },
      { name: 'neenmachine' as const, status: 'ok' as const, last_polled_at: null, last_success_at: null, error: null },
    ],
    kinds: initialKinds,
    initial: { events: [event(2, 20)], next: null },
    initialQuery: defaultQuery,
    defaultQuery,
  }
  const router = createMemoryRouter([{
    id: 'activity',
    path: '/activity',
    loader: () => initialLoaderData,
    shouldRevalidate,
    Component: ActivityPage,
  }], {
    initialEntries: ['/activity'],
    hydrationData: { loaderData: { activity: initialLoaderData } },
  })

  doc.defaultView = {
    document: doc,
    event: undefined,
    Node: FakeNode,
    Element: FakeElement,
    HTMLElement: FakeElement,
    HTMLIFrameElement: class {},
    location: { origin: 'http://x.invalid', pathname: '/activity', search: '' },
    history: { get state() { return { key: router.state.location.key } } },
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    addEventListener() {},
    removeEventListener() {},
    setInterval: () => 0,
    clearInterval() {},
    requestIdleCallback: () => 0,
    cancelIdleCallback() {},
    setTimeout: (fn: () => void, delay = 0) => {
      const id = nextTimerId++
      timers.push({ id, at: now + delay, delay, fn, cleared: false, fired: false })
      return id
    },
    clearTimeout: (id: number) => {
      const found = timers.find(t => t.id === id)
      if (found) found.cleared = true
    },
  }
  const restore = replaceGlobals({
    window: doc.defaultView,
    document: doc,
    navigator: { userAgent: '' },
    Node: FakeNode,
    Element: FakeElement,
    HTMLElement: FakeElement,
    CSS: { escape: (s: string) => s },
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  const hasCue = () => container.walk().some(el => el.getAttribute('role') === 'status' && el.textContent.includes('updating activity…'))
  const delayedTimers = () => timers.filter(t => t.delay === 150)

  let root: ReturnType<typeof createRoot> | undefined
  try {
    root = createRoot(container as unknown as Element)
    attachRouter(router)
    await act(async () => root!.render(createElement(RouterProvider, { router })))
    expect(errors).toEqual([])
    expect(hasCue()).toBe(false)
    expect(delayedTimers()).toHaveLength(0)

    // 1. Key becomes non-null: no cue <150ms, visible at >=150ms for the same key.
    await act(async () => { await router.navigate('/activity?source=github') })
    expect(hasCue()).toBe(false)
    expect(delayedTimers()).toHaveLength(1)
    await advance(149)
    expect(hasCue()).toBe(false)
    await advance(1)
    expect(hasCue()).toBe(true)

    // 2. Changing key immediately hides the visible cue and requires a fresh full 150ms.
    await act(async () => { await router.navigate('/activity?source=linear') })
    expect(hasCue()).toBe(false)
    await advance(149)
    expect(hasCue()).toBe(false)
    await advance(1)
    expect(hasCue()).toBe(true)

    // 3. Superseding before 150ms cancels the old timer so it cannot reveal the new key.
    await act(async () => { await router.navigate('/activity?source=neenmachine') })
    const supersededTimer = delayedTimers().at(-1)!
    expect(supersededTimer.cleared).toBe(false)
    await advance(100)
    expect(hasCue()).toBe(false)
    await act(async () => { await router.navigate('/activity?q=alpha') })
    expect(supersededTimer.cleared).toBe(true)
    expect(hasCue()).toBe(false)
    // Past the old timer's 150ms deadline (50ms into the new key): old timer is cancelled and even a stale callback cannot reveal the new key.
    await advance(50)
    expect(supersededTimer.fired).toBe(false)
    expect(hasCue()).toBe(false)
    await act(async () => { supersededTimer.fn() })
    expect(hasCue()).toBe(false)
    // Full 150ms for the new key reveals it.
    await advance(99)
    expect(hasCue()).toBe(false)
    await advance(1)
    expect(hasCue()).toBe(true)

    // 4. Returning key to null cancels a pending timer and keeps the cue hidden.
    await act(async () => { await router.navigate('/activity?q=beta') })
    const betaTimer = delayedTimers().at(-1)!
    await advance(100)
    expect(hasCue()).toBe(false)
    const resolveBeta = pendingFetches.get(`${defaultQuery}&q=beta`)
    expect(resolveBeta).toBeDefined()
    await act(async () => { resolveBeta!({ events: [event(3, 30)], next: null }) })
    expect(betaTimer.cleared).toBe(true)
    expect(hasCue()).toBe(false)
    await advance(200)
    expect(betaTimer.fired).toBe(false)
    expect(hasCue()).toBe(false)

    // 5. Unmounting cancels a pending timer with no post-unmount state update or React warning.
    await act(async () => { await router.navigate('/activity?q=gamma') })
    const unmountTimer = delayedTimers().at(-1)!
    expect(unmountTimer.cleared).toBe(false)
    await act(async () => { root!.unmount() })
    root = undefined
    expect(unmountTimer.cleared).toBe(true)
    await advance(200)
    expect(unmountTimer.fired).toBe(false)
    expect(errors).toEqual([])
  } finally {
    console.error = savedError
    globalThis.fetch = savedFetch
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

test('activity kind labels include the documents reminder and failure kinds', () => {
  expect(kindLabel('document_failed')).toBe('document failed')
  expect(kindLabel('expiry_due')).toBe('document expiry due')
  expect(kindLabel('tax_packet_due')).toBe('tax packet due')
})

test('activity kind labels cover all nine page and board kinds', () => {
  expect([
    kindLabel('page_published'), kindLabel('page_updated'), kindLabel('page_restored'), kindLabel('page_noted'),
    kindLabel('board_created'), kindLabel('board_renamed'), kindLabel('board_updated'), kindLabel('board_trashed'), kindLabel('board_restored'),
  ]).toEqual([
    'page published', 'page updated', 'page restored', 'page note',
    'board created', 'board renamed', 'board updated', 'board trashed', 'board restored',
  ])
})

const hex32 = '0123456789abcdef0123456789abcdef'
const opHex32 = 'fedcba9876543210fedcba9876543210'
const iso = '2026-12-22T12:34:56.123456Z'

const samplePage = {
  id: hex32, title: 'release notes', subtitle: 'weekly summary', kind: 'report' as const,
  cover_url: `/artifacts/api/pages/${hex32}/cover`, tags: ['ops', 'weekly-2026'],
  duration_sec: 125, reading_time_min: 4, author: 'alice',
  series: { slug: 'weekly-notes', title: 'Weekly Notes', position: 2 },
  version: 3, updated_at: iso, url: `https://pages.example.test/p/${hex32}/`,
}

test('isPageContext validates live/revoked variants, exact kind/change pairs, Unicode bounds, and rejects malformed replies', () => {
  const pageEvent = (kind: string) => ({ source: 'neenmachine', kind })
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(true)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: null, subtitle: null, kind: null, tags: [], duration_sec: null, reading_time_min: null, author: null, series: null }, change: { type: 'updated', version: 2, object_title: 'release notes' } }, pageEvent('page_updated'))).toBe(true)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'restored', version: 3, restored_from: 1, object_title: 'release notes' } }, pageEvent('page_restored'))).toBe(true)
  // Worst valid 4000-scalar 4-byte Unicode note body + 200-scalar title stays under 20,480 canonical UTF-8 bytes.
  const maxBody = '😀'.repeat(4000)
  const maxTitle = '🚀'.repeat(200)
  expect(isPageContext({
    type: 'neenmachine_page_live', page: samplePage,
    change: { type: 'noted', version: 3, object_title: maxTitle, note_id: 9, body: maxBody, live: true, resolved: false },
  }, pageEvent('page_noted'))).toBe(true)
  expect(isPageContext({
    type: 'neenmachine_page_live', page: samplePage,
    change: { type: 'noted', version: 3, object_title: 'release notes', note_id: 9, body: 'line 1\n\tline 2', live: false, resolved: null },
  }, pageEvent('page_noted'))).toBe(true)
  expect(isPageContext({
    type: 'neenmachine_page_revoked', page: null,
    change: { type: 'noted', version: 3, object_title: 'release notes', note_id: 9, body: 'kept after revoke', live: false, resolved: null },
  }, pageEvent('page_noted'))).toBe(true)

  // Reject kind/change mismatch, revoked live note, live/resolved invariant violations, overlong cover_url, bad URLs, extra keys, and over-limit body.
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'updated', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_revoked', page: null, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: 'x', live: true, resolved: false } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: 'x', live: true, resolved: null } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: 'x', live: false, resolved: true } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: `/${'a'.repeat(2048)}` }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: 'javascript:alert(1)' }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, cover_url: '//evil.example/a.png' }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: { ...samplePage, url: 'https://pages.example.test/p/other/' }, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'noted', version: 1, object_title: 'release notes', note_id: 1, body: '😀'.repeat(4001), live: true, resolved: false } }, pageEvent('page_noted'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_live', page: samplePage, change: { type: 'published', version: 1, object_title: 'release notes' }, author: { name: 'alice', login: null } }, pageEvent('page_published'))).toBe(false)
  expect(isPageContext({ type: 'neenmachine_page_revoked', page: samplePage, change: { type: 'published', version: 1, object_title: 'release notes' } }, pageEvent('page_published'))).toBe(false)
})

test('isBoardContext validates live/trashed/purged variants, exact URLs, revision rules, and UTF-8 bounds', () => {
  const boardEvent = (kind: string) => ({ source: 'neenmachine', kind })
  const liveBoard = {
    id: hex32, title: 'architecture', revision: 4, updated_at: iso,
    url: `/board/${hex32}`, render_url: `/board/api/boards/${hex32}/render.png?revision=4`,
  }
  const trashedBoard = {
    id: hex32, title: 'architecture', revision: 4, updated_at: iso,
    url: '/board/trash', render_url: null,
  }
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'created', revision: 0, object_title: 'architecture' } }, boardEvent('board_created'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'renamed', revision: 2, object_title: 'architecture' } }, boardEvent('board_renamed'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'updated', revision: 4, operation_id: opHex32, object_title: 'architecture', change_summary: '😀'.repeat(500) } }, boardEvent('board_updated'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_trashed', board: trashedBoard, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(true)
  expect(isBoardContext({ type: 'neenmachine_board_purged', board: null, change: { type: 'restored', revision: 4, object_title: 'architecture' } }, boardEvent('board_restored'))).toBe(true)

  // Reject wrong created revision, wrong URLs, trashed with render_url, kind mismatch, >2000-byte summary, and extra keys.
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'created', revision: 1, object_title: 'architecture' } }, boardEvent('board_created'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: { ...liveBoard, render_url: `/board/api/boards/${hex32}/render.png?revision=3` }, change: { type: 'renamed', revision: 4, object_title: 'architecture' } }, boardEvent('board_renamed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_trashed', board: { ...trashedBoard, url: `/board/${hex32}` }, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_trashed', board: { ...trashedBoard, render_url: liveBoard.render_url }, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'updated', revision: 4, operation_id: opHex32, object_title: 'architecture', change_summary: '😀'.repeat(501) } }, boardEvent('board_updated'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_live', board: liveBoard, change: { type: 'renamed', revision: 4, object_title: 'architecture' } }, boardEvent('board_updated'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_purged', board: liveBoard, change: { type: 'trashed', revision: 4, object_title: 'architecture' } }, boardEvent('board_trashed'))).toBe(false)
  expect(isBoardContext({ type: 'neenmachine_board_purged', board: null, change: { type: 'trashed', revision: 4, object_title: 'architecture' }, extra: true }, boardEvent('board_trashed'))).toBe(false)
})
