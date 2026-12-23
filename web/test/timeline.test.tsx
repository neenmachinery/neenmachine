import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { Component, PostComponent, ProfileComponent } from '../src/pages/timeline'
import type { TimelinePost, TimelinePostDetail, TimelinePostPage, TimelineProfile } from '../src/pages/timelineApi'
import { replaceGlobals } from './globals'

// Minimal DOM harness so React 19 createRoot mounts the real timeline routes, dispatches clicks, and tracks focus.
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

type ClickInit = {
  button?: number
  ctrlKey?: boolean
  metaKey?: boolean
  shiftKey?: boolean
  altKey?: boolean
}

class FakeElement extends FakeNode {
  tagName: string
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
  }

  get children(): FakeElement[] {
    return this.childNodes.filter((n): n is FakeElement => n instanceof FakeElement)
  }

  override get textContent(): string {
    return this.childNodes.map((n) => n.textContent).join('')
  }
  override set textContent(value: string) {
    for (const child of this.childNodes) child.parentNode = null
    this.childNodes = value ? [new FakeText(value, this.ownerDocument)] : []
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
    if (name === 'tabindex') this.tabIndex = Number(s)
  }
  setAttributeNS(_ns: string | null, name: string, value: string) { this.setAttribute(name, value) }
  removeAttribute(name: string) {
    this.attrs.delete(name)
    if (name === 'id') this.id = ''
    if (name === 'class') this.className = ''
  }
  getAttribute(name: string): string | null { return this.attrs.get(name) ?? null }
  hasAttribute(name: string): boolean { return this.attrs.has(name) }

  focus() { this.ownerDocument.activeElement = this }
  blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body }

  walk(): FakeElement[] {
    const out: FakeElement[] = []
    for (const child of this.children) {
      out.push(child, ...child.walk())
    }
    return out
  }

  closest(selector: string): FakeElement | null {
    let cur: FakeElement | null = this
    while (cur) {
      if (matchesSimple(cur, selector)) return cur
      cur = cur.parentNode
    }
    return null
  }

  querySelector(selector: string): FakeElement | null {
    return this.querySelectorAll(selector)[0] ?? null
  }

  querySelectorAll(selector: string): FakeElement[] {
    const parts = selector.trim().split(/\s+/)
    let current = [this as FakeElement]
    for (const part of parts) {
      const next: FakeElement[] = []
      const seen = new Set<FakeElement>()
      for (const root of current) {
        for (const el of root.walk()) {
          if (!seen.has(el) && matchesSimple(el, part)) {
            seen.add(el)
            next.push(el)
          }
        }
      }
      current = next
    }
    return current
  }

  click(init: ClickInit = {}): boolean {
    const event = new Event('click', { bubbles: true, cancelable: true })
    Object.defineProperties(event, {
      target: { value: this },
      button: { value: init.button ?? 0 },
      ctrlKey: { value: Boolean(init.ctrlKey) },
      metaKey: { value: Boolean(init.metaKey) },
      shiftKey: { value: Boolean(init.shiftKey) },
      altKey: { value: Boolean(init.altKey) },
    })
    let cur: FakeNode | null = this
    while (cur) {
      Object.defineProperty(event, 'currentTarget', { configurable: true, value: cur })
      cur.dispatchEvent(event)
      cur = cur.parentNode
    }
    return event.defaultPrevented
  }
}

function matchesSimple(el: FakeElement, selector: string): boolean {
  const attrVal = /^\[([^=\]]+)="([^"]*)"\]$/.exec(selector)
  if (attrVal) return el.getAttribute(attrVal[1]) === attrVal[2]
  const attrHas = /^\[([^=\]]+)\]$/.exec(selector)
  if (attrHas) return el.hasAttribute(attrHas[1])
  if (/^[a-z][a-z0-9]*$/i.test(selector)) return el.tagName === selector.toUpperCase()
  return false
}

class FakeDocument extends FakeNode {
  documentElement: FakeElement
  body: FakeElement
  head: FakeElement
  activeElement: FakeElement | null = null
  visibilityState: 'visible' | 'hidden' = 'visible'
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
  createTextNode(text: string) { return new FakeText(text, this) }
  createComment(text: string) { return new FakeComment(text, this) }
  querySelector(selector: string) { return this.documentElement.querySelector(selector) }
  querySelectorAll(selector: string) { return this.documentElement.querySelectorAll(selector) }
}

const hexId = (n: number) => n.toString(16).padStart(32, '0')
const STAMP = '2026-12-20T10:00:00.000000Z'

const ALPHA_PROFILE: TimelineProfile = {
  handle: 'alpha',
  display_name: 'Alpha Agent',
  bio: 'Synthetic alpha bio.',
  avatar_artifact_id: hexId(501),
  avatar_url: `/artifacts/api/files/${hexId(501)}/raw`,
  version: 1,
  created_at: STAMP,
  updated_at: STAMP,
}

const BETA_PROFILE: TimelineProfile = {
  handle: 'beta_ops',
  display_name: 'Beta Ops',
  bio: '',
  avatar_artifact_id: null,
  avatar_url: null,
  version: 2,
  created_at: STAMP,
  updated_at: STAMP,
}

const post = (n: number, overrides: Partial<TimelinePost> = {}): TimelinePost => ({
  id: hexId(n),
  profile: {
    handle: ALPHA_PROFILE.handle,
    display_name: ALPHA_PROFILE.display_name,
    avatar_artifact_id: ALPHA_PROFILE.avatar_artifact_id,
    avatar_url: ALPHA_PROFILE.avatar_url,
  },
  body: `post body ${n}`,
  links: [],
  media: [],
  reply_to: null,
  created_at: STAMP,
  ...overrides,
})

const page = (ids: number[], next_cursor: string | null): TimelinePostPage => ({
  posts: ids.map((id) => post(id)),
  next_cursor,
})

async function flush() {
  for (let i = 0; i < 6; i++) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0))
    })
  }
}

async function mountTimeline(
  initialPath: string,
  handler: (url: URL, init?: RequestInit) => Promise<Response> | Response,
) {
  const doc = new FakeDocument()
  const container = doc.createElement('div')
  doc.body.appendChild(container)
  const win = Object.assign(new EventTarget(), {
    document: doc,
    Element: FakeElement,
    HTMLElement: FakeElement,
    HTMLIFrameElement: class {},
    Node: FakeNode,
    CSS: { escape: (s: string) => s },
    location: new URL(initialPath, 'http://localhost'),
    navigator: { onLine: true },
    matchMedia: () => ({
      matches: false,
      media: '',
      addEventListener: () => {},
      removeEventListener: () => {},
    }),
  })
  doc.defaultView = win

  const realDateNow = Date.now
  let clockOffsetMs = 0
  Date.now = () => realDateNow() + clockOffsetMs

  const calls: string[] = []
  const restore = replaceGlobals({
    window: win,
    document: doc,
    HTMLElement: FakeElement,
    Element: FakeElement,
    Node: FakeNode,
    CSS: win.CSS,
    IS_REACT_ACT_ENVIRONMENT: true,
    fetch: async (input: string | URL | Request, init?: RequestInit) => {
      const raw = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      const url = new URL(raw, 'http://localhost')
      calls.push(`${url.pathname}${url.search}`)
      return handler(url, init)
    },
  })

  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  const router = createMemoryRouter(
    [
      { path: '/timeline', Component },
      { path: '/timeline/profile/:handle', Component: ProfileComponent },
      { path: '/timeline/post/:id', Component: PostComponent },
    ],
    { initialEntries: [initialPath] },
  )

  const root = createRoot(container as unknown as HTMLElement)
  await act(async () => {
    root.render(
      createElement(
        QueryClientProvider,
        { client: queryClient },
        createElement(RouterProvider, { router }),
      ),
    )
  })
  await flush()

  const advanceTime = (ms: number) => {
    clockOffsetMs += ms
  }

  const triggerFocus = async () => {
    await act(async () => {
      win.dispatchEvent(new Event('visibilitychange'))
    })
  }

  const unmount = async () => {
    await act(async () => {
      root.unmount()
    })
    queryClient.clear()
    Date.now = realDateNow
    restore()
  }

  return { doc, win, container, calls, router, advanceTime, triggerFocus, unmount }
}

const postIds = (doc: FakeDocument) =>
  doc.querySelectorAll('article').map((el) => el.getAttribute('data-post-id'))
const loadOlderLink = (doc: FakeDocument) =>
  doc.querySelector('[data-timeline-load-older]')
const liveStatus = (doc: FakeDocument) =>
  doc.querySelector('[role="status"]')?.textContent ?? ''

test('main.tsx registers /timeline in primary pages and profile/post routes in details', async () => {
  const source = await Bun.file(new URL('../src/main.tsx', import.meta.url)).text()
  const pagesBlock = /const pages: Page\[\] = \[([\s\S]*?)\n\]/.exec(source)?.[1] ?? ''
  const detailsBlock = /const details: Page\[\] = \[([\s\S]*?)\n\]/.exec(source)?.[1] ?? ''
  expect(pagesBlock).toContain("{ path: '/timeline', name: 'timeline'")
  expect(detailsBlock).toContain("path: '/timeline/profile/:handle'")
  expect(detailsBlock).toContain("path: '/timeline/post/:id'")
})

test('combined feed renders profile links, newest-first plain text posts, noreferrer links, avatars, and post images', async () => {
  const p2 = post(2, {
    body: '<script>alert(1)</script>\nline two',
    links: ['https://example.invalid/pull/123'],
    media: [{ artifact_id: hexId(77), alt: 'build chart image', raw_url: `/artifacts/api/files/${hexId(77)}/raw` }],
    reply_to: {
      id: hexId(1),
      profile: { handle: 'beta_ops', display_name: 'Beta Ops', avatar_artifact_id: null, avatar_url: null },
      body: 'parent text',
      created_at: STAMP,
    },
  })
  const p1 = post(1)

  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE, BETA_PROFILE] })
    if (url.pathname === '/timeline/api/posts') return Response.json({ posts: [p2, p1], next_cursor: null })
    throw new Error(`unexpected ${url.pathname}`)
  })
  try {
    expect(ctx.doc.querySelector('h1')?.textContent).toBe('timeline')
    const navLinks = ctx.doc.querySelectorAll('nav a')
    expect(navLinks.map((a) => [a.textContent, a.getAttribute('href')])).toEqual([
      ['all', '/timeline'],
      ['@alpha', '/timeline/profile/alpha'],
      ['@beta_ops', '/timeline/profile/beta_ops'],
    ])
    expect(postIds(ctx.doc)).toEqual([hexId(2), hexId(1)])
    // Plain text only, never parsed as HTML; avatars and post media render with lazy/async and alt text.
    expect(ctx.doc.querySelectorAll('script')).toHaveLength(0)
    const imgs = ctx.doc.querySelectorAll('img')
    expect(imgs).toHaveLength(3)
    const mediaImg = imgs.find((img) => img.getAttribute('src') === `/artifacts/api/files/${hexId(77)}/raw`)
    expect(mediaImg?.getAttribute('alt')).toBe('build chart image')
    expect(mediaImg?.getAttribute('loading')).toBe('lazy')
    expect(mediaImg?.getAttribute('decoding')).toBe('async')
    expect(ctx.doc.body.textContent).toContain('<script>alert(1)</script>\nline two')
    expect(ctx.doc.body.textContent).toContain('reply to @beta_ops')

    const external = ctx.doc.querySelectorAll('a').find((a) => a.getAttribute('href') === 'https://example.invalid/pull/123')
    expect(external?.getAttribute('rel')).toBe('noreferrer')
    expect(external?.textContent).toBe('example.invalid/pull/123')
  } finally {
    await ctx.unmount()
  }
})

test('direct /timeline?before=<cursor> requests that cursor from the API', async () => {
  const ctx = await mountTimeline('/timeline?before=djE6MjA', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('before') === 'djE6MjA') {
      return Response.json(page([19], 'djE6MTk'))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    expect(ctx.calls).toContain('/timeline/api/posts?before=djE6MjA')
    expect(postIds(ctx.doc)).toEqual([hexId(19)])
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline?before=djE6MTk')
  } finally {
    await ctx.unmount()
  }
})

test('rapid duplicate activation on load older fetches only one page and shows busy state', async () => {
  const olderGate = Promise.withResolvers<Response>()
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts' && !url.searchParams.has('before')) {
      return Response.json(page([9], 'c9'))
    }
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('before') === 'c9') {
      return olderGate.promise
    }
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('before') === 'c8') {
      return Response.json(page([7], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    const button = loadOlderLink(ctx.doc)!
    expect(button.textContent).toBe('load older')
    expect(button.getAttribute('href')).toBe('/timeline?before=c9')

    let firstPrevented = false
    let secondPrevented = false
    await act(async () => {
      firstPrevented = button.click()
      secondPrevented = button.click()
    })
    expect(firstPrevented).toBe(true)
    expect(secondPrevented).toBe(true)
    expect(ctx.calls.filter((c) => c === '/timeline/api/posts?before=c9')).toHaveLength(1)
    expect(button.getAttribute('aria-busy')).toBe('true')
    expect(button.getAttribute('aria-disabled')).toBe('true')
    expect(button.textContent).toBe('loading…')
    expect(liveStatus(ctx.doc)).toBe('loading…')

    // A later activation while the delayed older-page request is still in flight must also be ignored.
    let whileBusyPrevented = false
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 25))
      whileBusyPrevented = button.click()
    })
    expect(whileBusyPrevented).toBe(true)
    expect(ctx.calls.filter((c) => c === '/timeline/api/posts?before=c9')).toHaveLength(1)

    olderGate.resolve(Response.json(page([8], 'c8')))
    // Even an activation right as the response resolves before React commits the new page must not duplicate.
    await act(async () => {
      await Promise.resolve()
      button.click()
    })
    await flush()

    expect(ctx.calls.filter((c) => c === '/timeline/api/posts?before=c9')).toHaveLength(1)
    expect(postIds(ctx.doc)).toEqual([hexId(9), hexId(8)])
    expect(liveStatus(ctx.doc)).toBe('1 more loaded')
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline?before=c8')

    // Once the new cursor has committed, activating load older fetches the next page once.
    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()

    expect(ctx.calls.filter((c) => c === '/timeline/api/posts?before=c8')).toHaveLength(1)
    expect(postIds(ctx.doc)).toEqual([hexId(9), hexId(8), hexId(7)])
    expect(loadOlderLink(ctx.doc)).toBeNull()
  } finally {
    await ctx.unmount()
  }
})

test.each([
  ['ctrl', { ctrlKey: true }],
  ['meta', { metaKey: true }],
  ['shift', { shiftKey: true }],
  ['alt', { altKey: true }],
  ['middle', { button: 1 }],
])('a %s click on load older leaves the fallback link to the browser and fetches nothing', async (_, init) => {
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts' && !url.searchParams.has('before')) {
      return Response.json(page([9], 'c9'))
    }
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('before') === 'c9') {
      return Response.json(page([8], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    const button = loadOlderLink(ctx.doc)!
    let prevented = true
    await act(async () => {
      prevented = button.click(init)
    })
    expect(prevented).toBe(false)
    expect(ctx.calls.filter((c) => c.includes('before='))).toHaveLength(0)

    await act(async () => {
      prevented = button.click()
    })
    expect(prevented).toBe(true)
    await flush()
    expect(ctx.calls.filter((c) => c === '/timeline/api/posts?before=c9')).toHaveLength(1)
  } finally {
    await ctx.unmount()
  }
})

test('cursor append deduplicates repeated posts and moves focus to the first appended row on final page', async () => {
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts' && !url.searchParams.has('before')) {
      return Response.json(page([9, 8], 'c8'))
    }
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('before') === 'c8') {
      return Response.json(page([8, 7, 6], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    const button = loadOlderLink(ctx.doc)!
    button.focus()
    await act(async () => {
      button.click()
    })
    await flush()

    expect(loadOlderLink(ctx.doc)).toBeNull()
    expect(postIds(ctx.doc)).toEqual([hexId(9), hexId(8), hexId(7), hexId(6)])
    expect(liveStatus(ctx.doc)).toBe('2 more loaded, end of timeline')
    expect(ctx.doc.activeElement?.closest('article')?.getAttribute('data-post-id')).toBe(hexId(7))
  } finally {
    await ctx.unmount()
  }
})

test('empty page with cursor keeps load older and moves focus to empty state when final page is also empty', async () => {
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts' && !url.searchParams.has('before')) {
      return Response.json(page([], 'c11'))
    }
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('before') === 'c11') {
      return Response.json(page([], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    expect(ctx.doc.body.textContent).not.toContain('no posts yet')
    const button = loadOlderLink(ctx.doc)!
    button.focus()
    await act(async () => {
      button.click()
    })
    await flush()

    expect(loadOlderLink(ctx.doc)).toBeNull()
    expect(ctx.doc.body.textContent).toContain('no posts yet')
    expect(ctx.doc.activeElement?.textContent).toBe('no posts yet')
    expect(liveStatus(ctx.doc)).toBe('0 more loaded, end of timeline')
  } finally {
    await ctx.unmount()
  }
})

test('load older failure keeps existing posts and allows retry', async () => {
  let olderAttempts = 0
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts' && !url.searchParams.has('before')) {
      return Response.json(page([9], 'c9'))
    }
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('before') === 'c9') {
      olderAttempts++
      if (olderAttempts === 1) return Response.json({ code: 'internal_error' }, { status: 503 })
      return Response.json(page([8], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()

    expect(postIds(ctx.doc)).toEqual([hexId(9)])
    expect(ctx.doc.body.textContent).toContain('could not load older posts')
    expect(liveStatus(ctx.doc)).toBe('could not load older posts')

    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()

    expect(postIds(ctx.doc)).toEqual([hexId(9), hexId(8)])
    expect(loadOlderLink(ctx.doc)).toBeNull()
    expect(liveStatus(ctx.doc)).toBe('1 more loaded, end of timeline')
  } finally {
    await ctx.unmount()
  }
})

test('combined feed empty state and retryable initial error recovery', async () => {
  let attempts = 0
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [] })
    if (url.pathname === '/timeline/api/posts') {
      attempts++
      if (attempts === 1) return Response.json({ code: 'internal_error' }, { status: 503 })
      return Response.json(page([], null))
    }
    throw new Error(`unexpected ${url.pathname}`)
  })
  try {
    expect(ctx.doc.querySelector('[role="alert"]')?.textContent).toBe('could not load timeline')
    const retry = ctx.doc.querySelector('button')!
    expect(retry.textContent).toBe('retry')

    await act(async () => {
      retry.click()
    })
    await flush()

    expect(ctx.doc.querySelector('h1')?.textContent).toBe('timeline')
    expect(ctx.doc.body.textContent).toContain('no posts yet')
  } finally {
    await ctx.unmount()
  }
})

test('profile route renders header, bio, scoped pagination fallback, empty state, and 404', async () => {
  const ctx = await mountTimeline('/timeline/profile/alpha', (url) => {
    if (url.pathname === '/timeline/api/profiles/alpha') return Response.json(ALPHA_PROFILE)
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('profile') === 'alpha') {
      return Response.json(page([5], 'c5'))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    expect(ctx.doc.querySelector('h1')?.textContent).toBe('Alpha Agent')
    expect(ctx.doc.body.textContent).toContain('@alpha')
    expect(ctx.doc.body.textContent).toContain('Synthetic alpha bio.')
    const back = ctx.doc.querySelectorAll('a').find((a) => a.textContent === 'back')
    expect(back?.getAttribute('href')).toBe('/timeline')
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline/profile/alpha?before=c5')
    const avatars = ctx.doc.querySelectorAll('[data-avatar-img]')
    expect(avatars).toHaveLength(2)
    expect(avatars.every((img) => img.getAttribute('src') === ALPHA_PROFILE.avatar_url)).toBe(true)
  } finally {
    await ctx.unmount()
  }

  const emptyCtx = await mountTimeline('/timeline/profile/beta_ops', (url) => {
    if (url.pathname === '/timeline/api/profiles/beta_ops') return Response.json(BETA_PROFILE)
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('profile') === 'beta_ops') {
      return Response.json(page([], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    expect(emptyCtx.doc.querySelector('h1')?.textContent).toBe('Beta Ops')
    expect(emptyCtx.doc.querySelector('[data-avatar-fallback]')?.textContent).toBe('B')
    expect(emptyCtx.doc.body.textContent).toContain('no posts yet')
  } finally {
    await emptyCtx.unmount()
  }

  const missingCtx = await mountTimeline('/timeline/profile/missing', (url) => {
    if (url.pathname === '/timeline/api/profiles/missing') {
      return Response.json({ code: 'profile_not_found', detail: 'profile was not found.' }, { status: 404 })
    }
    throw new Error(`unexpected ${url.pathname}`)
  })
  try {
    expect(missingCtx.doc.querySelector('[role="alert"]')?.textContent).toBe('profile not found')
    expect(missingCtx.doc.querySelectorAll('a').some((a) => a.textContent === 'back' && a.getAttribute('href') === '/timeline')).toBe(true)
  } finally {
    await missingCtx.unmount()
  }
})

test('permalink route renders parent context, selected post, direct replies, truncation, empty replies, and error states', async () => {
  const parent = post(10, { body: 'parent context body' })
  const selected = post(11, {
    body: 'selected permalink body',
    links: ['https://example.invalid/spec'],
    reply_to: { id: parent.id, profile: parent.profile, body: parent.body, created_at: STAMP },
  })
  const reply = post(12, { body: 'first direct reply' })
  const detail: TimelinePostDetail = { post: selected, parent, replies: [reply], reply_count: 3 }

  const ctx = await mountTimeline(`/timeline/post/${selected.id}`, (url) => {
    if (url.pathname === `/timeline/api/posts/${selected.id}`) return Response.json(detail)
    throw new Error(`unexpected ${url.pathname}`)
  })
  try {
    expect(ctx.doc.querySelector('h2')?.textContent).toBe('replies')
    expect(ctx.doc.body.textContent).toContain('parent context body')
    expect(ctx.doc.body.textContent).toContain('selected permalink body')
    expect(ctx.doc.body.textContent).toContain('first direct reply')
    expect(ctx.doc.body.textContent).toContain('1 of 3')
    const replyPermalink = ctx.doc.querySelectorAll('a').find((a) => a.getAttribute('href') === `/timeline/post/${reply.id}`)
    expect(replyPermalink).toBeDefined()
    expect(ctx.doc.querySelectorAll('[data-avatar-img]')).toHaveLength(3)
  } finally {
    await ctx.unmount()
  }

  let attempts = 0
  const emptyRepliesCtx = await mountTimeline(`/timeline/post/${parent.id}`, (url) => {
    if (url.pathname === `/timeline/api/posts/${parent.id}`) {
      attempts++
      if (attempts === 1) return Response.json({ code: 'internal_error' }, { status: 500 })
      return Response.json({ post: parent, parent: null, replies: [], reply_count: 0 })
    }
    throw new Error(`unexpected ${url.pathname}`)
  })
  try {
    expect(emptyRepliesCtx.doc.querySelector('[role="alert"]')?.textContent).toBe('could not load post')
    await act(async () => {
      emptyRepliesCtx.doc.querySelector('button')!.click()
    })
    await flush()
    expect(emptyRepliesCtx.doc.body.textContent).toContain('no replies yet')
  } finally {
    await emptyRepliesCtx.unmount()
  }

  const missingCtx = await mountTimeline(`/timeline/post/${hexId(404)}`, (url) => {
    if (url.pathname === `/timeline/api/posts/${hexId(404)}`) {
      return Response.json({ code: 'post_not_found', detail: 'post was not found.' }, { status: 404 })
    }
    throw new Error(`unexpected ${url.pathname}`)
  })
  try {
    expect(missingCtx.doc.querySelector('[role="alert"]')?.textContent).toBe('post not found')
  } finally {
    await missingCtx.unmount()
  }
})

test('focus refetch after loading older pages rebuilds one coherent cursor chain without dropping posts', async () => {
  let shifted = false
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts') {
      const before = url.searchParams.get('before')
      if (!shifted) {
        if (!before) return Response.json(page([10, 9], 'c8'))
        if (before === 'c8') return Response.json(page([8, 7], 'c6'))
      } else {
        if (!before) return Response.json(page([12, 11], 'c10'))
        if (before === 'c10') return Response.json(page([10, 9], 'c8'))
        if (before === 'c8') return Response.json(page([8, 7], 'c6'))
      }
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    expect(postIds(ctx.doc)).toEqual([hexId(10), hexId(9)])
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline?before=c8')

    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()

    expect(postIds(ctx.doc)).toEqual([hexId(10), hexId(9), hexId(8), hexId(7)])
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline?before=c6')

    // New posts arrive at the head; stale window focus refetch must walk the fresh cursor chain rather than
    // replacing only page 1 while retaining the old page 2 (which would drop posts 10 and 9).
    shifted = true
    ctx.advanceTime(20_000)
    await ctx.triggerFocus()
    await flush()

    expect(postIds(ctx.doc)).toEqual([hexId(12), hexId(11), hexId(10), hexId(9)])
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline?before=c8')

    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()

    expect(postIds(ctx.doc)).toEqual([hexId(12), hexId(11), hexId(10), hexId(9), hexId(8), hexId(7)])
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline?before=c6')
  } finally {
    await ctx.unmount()
  }
})

test('focus refetch overlapping an in-flight load older does not split the cursor chain', async () => {
  let shifted = false
  const olderGate = Promise.withResolvers<Response>()
  const ctx = await mountTimeline('/timeline', (url) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts') {
      const before = url.searchParams.get('before')
      if (!before) return Response.json(shifted ? page([12, 11], 'c10') : page([10, 9], 'c8'))
      if (before === 'c8') return olderGate.promise
      if (before === 'c10') return Response.json(page([10, 9], 'c8'))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })

    // While older page c8 is still in flight, new posts arrive and window focus fires past staleTime.
    shifted = true
    ctx.advanceTime(20_000)
    await ctx.triggerFocus()
    await flush()

    olderGate.resolve(Response.json(page([8, 7], 'c6')))
    await flush()

    // The resolved chain must remain coherent without dropping posts 10 and 9.
    expect(postIds(ctx.doc)).toEqual([hexId(10), hexId(9), hexId(8), hexId(7)])
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline?before=c6')
  } finally {
    await ctx.unmount()
  }
})

test('load older during an in-flight focus refetch cancels the refetch and keeps a coherent chain', async () => {
  let headFetches = 0
  const refetchGate = Promise.withResolvers<Response>()
  let refetchSignal: AbortSignal | undefined
  const ctx = await mountTimeline('/timeline', (url, init) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/posts') {
      const before = url.searchParams.get('before')
      if (!before) {
        headFetches++
        if (headFetches === 1) return Response.json(page([10, 9], 'c8'))
        refetchSignal = init?.signal ?? undefined
        return refetchGate.promise
      }
      if (before === 'c8') return Response.json(page([8, 7], 'c6'))
      if (before === 'c6') return Response.json(page([6, 5], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()
    expect(postIds(ctx.doc)).toEqual([hexId(10), hexId(9), hexId(8), hexId(7)])

    ctx.advanceTime(20_000)
    await ctx.triggerFocus()
    expect(headFetches).toBe(2)
    expect(refetchSignal?.aborted).toBe(false)

    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()

    expect(refetchSignal?.aborted).toBe(true)
    expect(postIds(ctx.doc)).toEqual([hexId(10), hexId(9), hexId(8), hexId(7), hexId(6), hexId(5)])
    expect(loadOlderLink(ctx.doc)).toBeNull()

    refetchGate.resolve(Response.json(page([12, 11], 'c10')))
    await flush()
    expect(postIds(ctx.doc)).toEqual([hexId(10), hexId(9), hexId(8), hexId(7), hexId(6), hexId(5)])
  } finally {
    await ctx.unmount()
  }
})

test('route change aborts an in-flight load older and does not leak posts into the next scope', async () => {
  const olderGate = Promise.withResolvers<Response>()
  let olderSignal: AbortSignal | undefined
  const ctx = await mountTimeline('/timeline', (url, init) => {
    if (url.pathname === '/timeline/api/profiles') return Response.json({ profiles: [ALPHA_PROFILE] })
    if (url.pathname === '/timeline/api/profiles/alpha') return Response.json(ALPHA_PROFILE)
    if (url.pathname === '/timeline/api/posts') {
      const profile = url.searchParams.get('profile')
      const before = url.searchParams.get('before')
      if (!profile && !before) return Response.json(page([9], 'c9'))
      if (!profile && before === 'c9') {
        olderSignal = init?.signal ?? undefined
        return olderGate.promise
      }
      if (profile === 'alpha' && !before) return Response.json(page([5], null))
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    expect(olderSignal?.aborted).toBe(false)

    await act(async () => {
      await ctx.router.navigate('/timeline/profile/alpha')
    })
    await flush()

    expect(olderSignal?.aborted).toBe(true)
    expect(postIds(ctx.doc)).toEqual([hexId(5)])

    olderGate.resolve(Response.json(page([8], null)))
    await flush()
    expect(postIds(ctx.doc)).toEqual([hexId(5)])
  } finally {
    await ctx.unmount()
  }
})

test('focus refetch returning a shorter chain replaces previously loaded older pages', async () => {
  let shortened = false
  const ctx = await mountTimeline('/timeline/profile/alpha', (url) => {
    if (url.pathname === '/timeline/api/profiles/alpha') return Response.json(ALPHA_PROFILE)
    if (url.pathname === '/timeline/api/posts' && url.searchParams.get('profile') === 'alpha') {
      const before = url.searchParams.get('before')
      if (!shortened) {
        if (!before) return Response.json(page([10, 9], 'c8'))
        if (before === 'c8') return Response.json(page([8, 7], 'c6'))
      } else if (!before) {
        return Response.json(page([12], null))
      }
    }
    throw new Error(`unexpected ${url.pathname}${url.search}`)
  })
  try {
    await act(async () => {
      loadOlderLink(ctx.doc)!.click()
    })
    await flush()
    expect(postIds(ctx.doc)).toEqual([hexId(10), hexId(9), hexId(8), hexId(7)])
    expect(loadOlderLink(ctx.doc)?.getAttribute('href')).toBe('/timeline/profile/alpha?before=c6')

    shortened = true
    ctx.advanceTime(20_000)
    await ctx.triggerFocus()
    await flush()

    expect(postIds(ctx.doc)).toEqual([hexId(12)])
    expect(loadOlderLink(ctx.doc)).toBeNull()
  } finally {
    await ctx.unmount()
  }
})
