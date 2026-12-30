import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { AgentImprovements } from '../src/pages/AgentImprovements'
import { replaceGlobals } from './globals'
import { OutageSurface, SurfaceAlert } from '../src/pages/agentOutage'

// Minimal DOM harness so React 19 createRoot mounts and dispatches delegated click events on real AgentImprovements.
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

  querySelector(selector: string): FakeElement | null {
    return this.querySelectorAll(selector)[0] ?? null
  }

  querySelectorAll(selector: string): FakeElement[] {
    const attr = /^\[([^=\]]+)="([^"]+)"\](?:\s+([a-z]+))?$/i.exec(selector.trim())
    if (!attr) return []
    const [, attrName, attrVal, descendantTag] = attr
    const matched = this.walk().filter((el) => el.getAttribute(attrName) === attrVal)
    if (!descendantTag) return matched
    const upper = descendantTag.toUpperCase()
    return matched.flatMap((el) => el.walk().filter((sub) => sub.tagName === upper))
  }

  click() {
    const event = new Event('click', { bubbles: true, cancelable: true })
    Object.defineProperty(event, 'target', { value: this })
    let cur: FakeNode | null = this
    while (cur) {
      Object.defineProperty(event, 'currentTarget', { configurable: true, value: cur })
      cur.dispatchEvent(event)
      cur = cur.parentNode
    }
  }
}

class FakeDocument extends FakeNode {
  documentElement: FakeElement
  body: FakeElement
  activeElement: FakeElement | null = null
  defaultView: Record<string, unknown> = {}

  constructor() {
    super(9, '#document', null as unknown as FakeDocument)
    this.ownerDocument = this
    this.documentElement = new FakeElement('html', this)
    this.body = new FakeElement('body', this)
    this.documentElement.appendChild(this.body)
  }

  createElement(tag: string) { return new FakeElement(tag, this) }
  createElementNS(_ns: string, tag: string) { return new FakeElement(tag, this) }
  createTextNode(text: string) { return new FakeText(text, this) }
  createComment(text: string) { return new FakeComment(text, this) }
  querySelector(selector: string) { return this.documentElement.querySelector(selector) }
  querySelectorAll(selector: string) { return this.documentElement.querySelectorAll(selector) }
}

const proposalRow = (seq: number, state: 'pending' | 'applied') => ({
  id: `IMP-${String(seq).padStart(3, '0')}`,
  seq,
  revision: 1,
  state,
  target_kind: 'skill',
  target_name: 'review',
  title: `${state} proposal ${seq}`,
  rationale: `rationale ${seq}`,
  risk: 'low',
  privacy_check: 'passed',
  evidence_count: 1,
  approval_command: null,
  batch_id: null,
  created_at: '2026-12-21T12:00:00+00:00',
  updated_at: '2026-12-21T12:00:00+00:00',
})

const counts = { all: 3, pending: 2, applied: 1, failed: 0, rolled_back: 0, dismissed: 0 }

test('delayed load-older response from previous filter does not contaminate newly selected filter', async () => {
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
    location: new URL('http://localhost/agent?improvements='),
    navigator: { onLine: true },
  })
  doc.defaultView = win

  const delayedOlder = Promise.withResolvers<Response>()
  let olderSignal: AbortSignal | undefined

  const restore = replaceGlobals({
    window: win,
    document: doc,
    HTMLElement: FakeElement,
    Element: FakeElement,
    Node: FakeNode,
    CSS: win.CSS,
    IS_REACT_ACT_ENVIRONMENT: true,
    fetch: async (input: string, init?: RequestInit) => {
      const url = new URL(input, 'http://localhost')
      const state = url.searchParams.get('state')
      const before = url.searchParams.get('before')
      if (state === 'pending' && !before) {
        return Response.json({ proposals: [proposalRow(20, 'pending')], counts, next_before: 20 })
      }
      if (state === 'pending' && before === '20') {
        olderSignal = init?.signal ?? undefined
        return delayedOlder.promise
      }
      if (state === 'applied' && !before) {
        return Response.json({ proposals: [proposalRow(100, 'applied')], counts, next_before: null })
      }
      throw new Error(`unexpected request: ${url.pathname}${url.search}`)
    },
  })

  const router = createMemoryRouter(
    [{ path: '/agent', element: createElement(OutageSurface, null, createElement(SurfaceAlert), createElement(AgentImprovements, { onClose: () => {} })) }],
    { initialEntries: ['/agent?improvements=&state=pending'] },
  )
  const root = createRoot(container as unknown as Element)
  const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)) })

  try {
    await act(async () => root.render(createElement(RouterProvider, { router })))
    await flush()

    const proposalIds = () => container.walk()
      .filter((el) => el.tagName === 'A' && el.hasAttribute('data-proposal'))
      .map((el) => el.getAttribute('data-proposal'))

    const buttonByText = (prefix: string) => {
      const found = container.walk().find((el) => el.tagName === 'BUTTON' && el.textContent.trim().startsWith(prefix))
      if (!found) throw new Error(`button not found: ${prefix}`)
      return found
    }

    // Filter `pending` loads page 1 with a `load older proposals` button.
    expect(proposalIds()).toEqual(['IMP-020'])

    // Start loading older `pending` proposals; keep the response in flight.
    await act(async () => { buttonByText('load older proposals').click() })
    expect(olderSignal).toBeDefined()

    // Switch filter to `applied` while `pending`'s load-older request is still in flight.
    await act(async () => { buttonByText('applied').click() })
    await flush()
    expect(proposalIds()).toEqual(['IMP-100'])

    // Now the old `pending` load-older request finishes late with an older pending row.
    await act(async () => {
      delayedOlder.resolve(Response.json({ proposals: [proposalRow(10, 'pending')], counts, next_before: 10 }))
    })
    await flush()

    // The `applied` list MUST NOT be contaminated by `IMP-010` from the abandoned `pending` filter,
    // and the old load-older request should have been aborted on filter switch.
    expect(proposalIds()).toEqual(['IMP-100'])
    expect(olderSignal?.aborted).toBe(true)
    expect(container.walk().some((el) => el.tagName === 'BUTTON' && el.textContent.includes('load older'))).toBe(false)
  } finally {
    await act(async () => root.unmount())
    router.dispose()
    restore()
  }
})

const correctionRow = (seq: number, state: 'pending' | 'resolved') => ({
  id: `COR-${String(seq).padStart(3, '0')}`,
  seq,
  source: 'operator_correction',
  confirmed: true,
  event_id: `ev-${seq}`,
  channel: 'web',
  event_at: '2026-12-21T12:00:00+00:00',
  actor: 'operator',
  area: 'code',
  severity: 'high',
  class_key: `key-${seq}`,
  summary: `${state} correction ${seq}`,
  expected: `expected ${seq}`,
  state,
  linked_proposals: [],
  created_at: '2026-12-21T12:00:00+00:00',
  terminal_at: state === 'resolved' ? '2026-12-21T12:00:00+00:00' : null,
})

function mountImprovements(
  initialEntry: string,
  responder: (url: URL, init?: RequestInit) => Promise<Response>,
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
    location: new URL(`http://localhost${initialEntry}`),
    navigator: { onLine: true },
  })
  doc.defaultView = win
  const restore = replaceGlobals({
    window: win,
    document: doc,
    HTMLElement: FakeElement,
    Element: FakeElement,
    Node: FakeNode,
    CSS: win.CSS,
    IS_REACT_ACT_ENVIRONMENT: true,
    fetch: (input: string, init?: RequestInit) => responder(new URL(input, 'http://localhost'), init),
  })
  const router = createMemoryRouter(
    [{ path: '/agent', element: createElement(OutageSurface, null, createElement(SurfaceAlert), createElement(AgentImprovements, { onClose: () => {} })) }],
    { initialEntries: [initialEntry] },
  )
  const root = createRoot(container as unknown as Element)
  const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)) })
  const buttonByText = (prefix: string) => {
    const found = container.walk().find((el) => el.tagName === 'BUTTON' && el.textContent.trim().startsWith(prefix))
    if (!found) throw new Error(`button not found: ${prefix}`)
    return found
  }
  return {
    doc,
    container,
    flush,
    buttonByText,
    render: async () => {
      await act(async () => root.render(createElement(RouterProvider, { router })))
      await flush()
    },
    close: async () => {
      await act(async () => root.unmount())
      router.dispose()
      restore()
    },
  }
}

test('corrections tab ignores delayed old-filter load-older resolution and late rejection', async () => {
  const delayedOlder = Promise.withResolvers<Response>()
  let olderSignal: AbortSignal | undefined
  const harness = mountImprovements('/agent?improvements=&tab=corrections&cstate=pending', async (url, init) => {
    const state = url.searchParams.get('state')
    const before = url.searchParams.get('before')
    if (state === 'pending' && !before) {
      return Response.json({ corrections: [correctionRow(30, 'pending')], next_before: 30 })
    }
    if (state === 'pending' && before === '30') {
      olderSignal = init?.signal ?? undefined
      return delayedOlder.promise
    }
    if (state === 'resolved' && !before) {
      return Response.json({ corrections: [correctionRow(90, 'resolved')], next_before: 80 })
    }
    throw new Error(`unexpected request: ${url.pathname}${url.search}`)
  })

  const seqs = () => harness.container.walk()
    .filter((el) => el.tagName === 'LI' && el.hasAttribute('data-seq'))
    .map((el) => el.getAttribute('data-seq'))

  try {
    await harness.render()
    expect(seqs()).toEqual(['30'])

    await act(async () => { harness.buttonByText('load older corrections').click() })
    await act(async () => { harness.buttonByText('resolved').click() })
    await harness.flush()
    expect(seqs()).toEqual(['90'])
    expect(olderSignal?.aborted).toBe(true)

    // Late rejection from abandoned `pending` load-older must not mark `resolved` as failed.
    await act(async () => { delayedOlder.reject(new Error('late network error')) })
    await harness.flush()
    expect(seqs()).toEqual(['90'])
    expect(harness.buttonByText('load older corrections').getAttribute('data-failed')).toBeNull()
  } finally {
    await harness.close()
  }
})

test('same-filter refresh keeps cached rows with stale banner on failure, recovers on retry, and focuses final appended row', async () => {
  let failRefresh = false
  let page1Calls = 0
  const harness = mountImprovements('/agent?improvements=&state=pending', async (url) => {
    const before = url.searchParams.get('before')
    if (!before) {
      page1Calls++
      if (failRefresh) return Response.json({ code: 'busy', detail: 'Database busy.' }, { status: 503 })
      return Response.json({ proposals: [proposalRow(20, 'pending')], counts, next_before: 20 })
    }
    return Response.json({ proposals: [proposalRow(10, 'pending')], counts, next_before: null })
  })

  const proposalIds = () => harness.container.walk()
    .filter((el) => el.tagName === 'A' && el.hasAttribute('data-proposal'))
    .map((el) => el.getAttribute('data-proposal'))

  try {
    await harness.render()
    expect(proposalIds()).toEqual(['IMP-020'])

    // Same-filter refresh fails -> cached rows stay visible alongside stale alert banner.
    failRefresh = true
    await act(async () => { harness.buttonByText('refresh').click() })
    await harness.flush()
    expect(proposalIds()).toEqual(['IMP-020'])
    const alert = () => harness.container.walk().find((el) => el.getAttribute('role') === 'alert')?.textContent ?? ''
    expect(alert()).toBe('cannot refresh proposals.')
    expect(harness.container.textContent).toContain('showing last loaded proposals')

    // Retry succeeds -> stale alert clears.
    failRefresh = false
    await act(async () => { harness.buttonByText('retry').click() })
    await harness.flush()
    expect(page1Calls).toBe(3)
    expect(alert()).toBe('')

    // Loading the final page removes `load older` and moves focus to the first appended row link.
    await act(async () => { harness.buttonByText('load older proposals').click() })
    await harness.flush()
    expect(proposalIds()).toEqual(['IMP-020', 'IMP-010'])
    expect(harness.doc.activeElement?.getAttribute('data-proposal')).toBe('IMP-010')
  } finally {
    await harness.close()
  }
})

test('readImprovementProposal validates truncation and transition continuation metadata', async () => {
  const { readImprovementProposal } = await import('../src/pages/agentMainApi')
  const validDetail = {
    id: 'IMP-001',
    seq: 1,
    revision: 1,
    state: 'pending',
    target_kind: 'skill',
    target_name: 'review',
    title: 'Title',
    rationale: 'Rationale',
    expected_benefit: 'Benefit',
    before_document: 'before',
    before_truncated: false,
    after_document: 'after',
    after_truncated: false,
    diff: 'diff',
    diff_truncated: false,
    base_revision: 'r0',
    content_hash: 'h1',
    risk: 'low',
    risk_notes: '',
    checks: [],
    privacy_check: 'passed',
    rollback_plan: 'Restore r0.',
    approval_command: null,
    evidence: [],
    evidence_truncated: false,
    batch: null,
    pr: null,
    memory: null,
    library: null,
    code: null,
    code_flow_ready: null,
    transitions: [],
    transitions_truncated: true,
    transitions_next_before: 6,
    created_at: '2026-12-21T12:00:00+00:00',
    updated_at: '2026-12-21T12:00:00+00:00',
  }
  const restore = replaceGlobals({
    fetch: async () => Response.json(validDetail),
  })
  try {
    const parsed = await readImprovementProposal('IMP-001', new AbortController().signal)
    expect(parsed.transitions_truncated).toBe(true)
    expect(parsed.transitions_next_before).toBe(6)
    expect(parsed.evidence_truncated).toBe(false)
  } finally {
    restore()
  }

  const restoreBad = replaceGlobals({
    fetch: async () => Response.json({ ...validDetail, transitions_truncated: 'yes' }),
  })
  try {
    await expect(readImprovementProposal('IMP-001', new AbortController().signal)).rejects.toThrow()
  } finally {
    restoreBad()
  }
})

test('sidebar right-edge ResizeHandle stays flush inside aside without extending past clientWidth', async () => {
  const source = await Bun.file(new URL('../src/AppShell.tsx', import.meta.url)).text()
  expect(source).not.toContain('-right-[4px]')
  expect(source).toContain("edge === 'left' ? '-left-[4px] after:inset-x-[3px]' : 'right-0 after:right-0 after:w-[2px]'")
})
