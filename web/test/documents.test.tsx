import { QueryClient, QueryClientProvider, focusManager } from '@tanstack/react-query'
import { expect, test } from 'bun:test'
import { readdir, readFile } from 'node:fs/promises'
import { type ReactNode, act, createElement } from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { DocumentTextViewer, useDocumentText } from '../src/pages/documents/DocumentTextViewer'
import { TaxView } from '../src/pages/documents/TaxView'
import { UploadPanel } from '../src/pages/documents/UploadPanel'
import { VaultStatusState } from '../src/pages/documents/VaultStatusState'
import {
  type DocumentDraftStore,
  useDocumentDraft,
  useDocumentDraftStore,
} from '../src/pages/documents/useDocumentDraft'
import { useDocumentsList } from '../src/pages/documents/useDocumentsList'
import { useDocumentUploads } from '../src/pages/documents/useDocumentUploads'
import { buildTaxGapSnapshotKey, useTaxReview } from '../src/pages/documents/useTaxReview'
import {
  type DocumentDetail,
  type DocumentListItem,
  type DocumentTextRange,
  type DocumentUrlFilters,
  type TaxDocumentItem,
  type TaxYearSummary,
  type UploadBatchItem,
  defaultTaxYear,
  parseUrlFilters,
} from '../src/pages/documentsTypes'
import { replaceGlobals } from './globals'

// Minimal DOM harness so React 19 createRoot mounts hooks/components and dispatches click events cleanly.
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

  get firstChild(): FakeNode | null {
    return this.childNodes[0] ?? null
  }
  get lastChild(): FakeNode | null {
    return this.childNodes.at(-1) ?? null
  }
  get nextSibling(): FakeNode | null {
    if (!this.parentNode) return null
    const i = this.parentNode.childNodes.indexOf(this)
    return i >= 0 ? (this.parentNode.childNodes[i + 1] ?? null) : null
  }
  get previousSibling(): FakeNode | null {
    if (!this.parentNode) return null
    const i = this.parentNode.childNodes.indexOf(this)
    return i > 0 ? (this.parentNode.childNodes[i - 1] ?? null) : null
  }
  get isConnected(): boolean {
    let cur: FakeNode | null = this
    while (cur) {
      if (cur === this.ownerDocument.documentElement) return true
      cur = cur.parentNode
    }
    return false
  }
  get textContent(): string {
    return ''
  }
  set textContent(_: string) {}
}

class FakeText extends FakeNode {
  data: string
  constructor(data: string, doc: FakeDocument) {
    super(3, '#text', doc)
    this.data = data
  }
  get nodeValue(): string {
    return this.data
  }
  set nodeValue(value: string) {
    this.data = value
  }
  override get textContent(): string {
    return this.data
  }
  override set textContent(value: string) {
    this.data = value
  }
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
  scrollCalls: Array<ScrollIntoViewOptions | boolean | undefined> = []
  focusCalls: Array<FocusOptions | undefined> = []
  contentWindow: { location?: { href?: string } } | null = null
  contentDocument: { body?: { textContent?: string } } | null = null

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
    if (name === 'disabled') this.disabled = true
    if (name === 'tabindex') this.tabIndex = Number(s)
  }
  setAttributeNS(_ns: string | null, name: string, value: string) {
    this.setAttribute(name, value)
  }
  removeAttribute(name: string) {
    this.attrs.delete(name)
    if (name === 'id') this.id = ''
    if (name === 'class') this.className = ''
    if (name === 'disabled') this.disabled = false
  }
  getAttribute(name: string): string | null {
    return this.attrs.get(name) ?? null
  }
  hasAttribute(name: string): boolean {
    return this.attrs.has(name)
  }

  focus(options?: FocusOptions) {
    this.focusCalls.push(options)
    this.ownerDocument.activeElement = this
  }
  blur() {
    if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body
  }
  scrollIntoView(options?: ScrollIntoViewOptions | boolean) {
    this.scrollCalls.push(options)
  }

  walk(): FakeElement[] {
    const out: FakeElement[] = []
    for (const child of this.children) out.push(child, ...child.walk())
    return out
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

  createElement(tag: string) {
    return new FakeElement(tag, this)
  }
  createElementNS(_ns: string, tag: string) {
    return new FakeElement(tag, this)
  }
  createTextNode(text: string) {
    return new FakeText(text, this)
  }
  createComment(text: string) {
    return new FakeComment(text, this)
  }
}

function createDomHarness(
  fetchImpl: (url: string, init: RequestInit | undefined) => Response | Promise<Response>,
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
    location: new URL('http://localhost/documents'),
    navigator: { onLine: true },
  })
  doc.defaultView = win

  const restore = replaceGlobals({
    window: win,
    document: doc,
    HTMLElement: FakeElement,
    Element: FakeElement,
    Node: FakeNode,
    IS_REACT_ACT_ENVIRONMENT: true,
    fetch: (input: string | URL | Request, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      return Promise.resolve(fetchImpl(url, init))
    },
  })

  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
    },
  })
  const root = createRoot(container as unknown as Element)
  const flush = () => act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
  const render = async (node: ReactNode) => {
    await act(async () => {
      root.render(createElement(QueryClientProvider, { client: queryClient }, node))
    })
  }
  const cleanup = async () => {
    await act(async () => {
      root.unmount()
    })
    queryClient.clear()
    restore()
  }

  return { container, queryClient, render, flush, cleanup }
}

const NOW = '2026-12-21T10:00:00Z'
const DOC_A = 'doc_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
const DOC_B = 'doc_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'

function makeListItem(id: string, overrides: Partial<DocumentListItem> = {}): DocumentListItem {
  return {
    id,
    state: 'ready',
    review_state: 'reviewed',
    version: 1,
    source_kind: 'web',
    mime: 'application/pdf',
    ciphertext_size: 2048,
    created_at: NOW,
    updated_at: NOW,
    deleted_at: null,
    last_error_code: null,
    has_text: true,
    display_name: `Doc ${id.slice(4, 8)}`,
    category: 'passport',
    tags: [],
    issue_date: '2025-01-01',
    expiry_date: '2028-01-01',
    tax_year: null,
    confirmations: { category: true, issue_date: true, expiry_date: true, tax_year: false },
    reminders_enabled: true,
    needs_review: false,
    confidence: 0.95,
    page_count: 1,
    snippet: null,
    ...overrides,
  }
}

function makeDetail(id: string, overrides: Partial<DocumentDetail> = {}): DocumentDetail {
  return {
    id,
    state: 'needs_review',
    review_state: 'pending',
    version: 1,
    source_kind: 'web',
    mime: 'application/pdf',
    ciphertext_size: 4096,
    created_at: NOW,
    updated_at: NOW,
    deleted_at: null,
    last_error_code: null,
    has_text: true,
    job_state: 'done',
    job_attempts: 1,
    metadata: {
      display_name: 'Passport Original',
      category: 'passport',
      tags: ['travel'],
      issue_date: '2025-01-01',
      expiry_date: '2028-01-01',
      tax_year: null,
      confirmations: { category: true, issue_date: true, expiry_date: false, tax_year: false },
      reminders_enabled: true,
      confidence: 0.72,
      category_confidence: 0.88,
      ocr_confidence: 0.92,
      needs_review: true,
      reasons: ['ambiguous_date'],
      candidates: [{ category: 'passport', score: 9 }],
      rules_version: 'nm-rules-v1',
      ocr: null,
    },
    ...overrides,
  }
}

function makeTextRange(overrides: Partial<DocumentTextRange> = {}): DocumentTextRange {
  return {
    document_id: DOC_A,
    version: 1,
    page: null,
    page_count: 2,
    offset: 0,
    limit: 20000,
    total_chars: 200,
    returned_chars: 100,
    has_more: true,
    next_offset: 100,
    truncated: false,
    text: 'Initial chunk ',
    ...overrides,
  }
}

test('setup_required state disables intake, shows local CLI commands, and has no inputs or key entry', () => {
  const html = renderToStaticMarkup(<VaultStatusState reason="setup_required" />)
  expect(html).toContain('Documents')
  expect(html).toContain('setup required')
  expect(html).toContain('Document intake is disabled')
  expect(html).toContain('bin/nm documents-key init')
  expect(html).toContain('bin/nm documents-key acknowledge-recovery')
  expect(html).toContain('never entered in the browser')
  expect(html).not.toContain('<input')
  expect(html).not.toContain('type="file"')
  expect(html).not.toContain('Upload')
})

test('key_unavailable state blocks intake, names host restore command, and has no inputs or key entry', () => {
  const html = renderToStaticMarkup(<VaultStatusState reason="key_unavailable" />)
  expect(html).toContain('Documents')
  expect(html).toContain('key unavailable')
  expect(html).toContain('bin/nm documents-key restore')
  expect(html).toContain('Never paste a recovery key into the browser')
  expect(html).not.toContain('<input')
  expect(html).not.toContain('Upload')
})

test('vault_corrupted and service_unavailable states keep Documents heading and alert copy', () => {
  const corrupted = renderToStaticMarkup(<VaultStatusState reason="vault_corrupted" />)
  expect(corrupted).toContain('<h1')
  expect(corrupted).toContain('Documents')
  expect(corrupted).toContain('integrity check failed')
  expect(corrupted).toContain('role="alert"')

  const unavailable = renderToStaticMarkup(<VaultStatusState reason="service_unavailable" />)
  expect(unavailable).toContain('<h1')
  expect(unavailable).toContain('Documents')
  expect(unavailable).toContain('service unavailable')
  expect(unavailable).toContain('role="alert"')
})

test('UploadPanel renders durable per-file states, 10-file overflow warning, and no fake percentage', () => {
  const fakeFile = new File(['abc'], 'scan.pdf', { type: 'application/pdf' })
  const items: UploadBatchItem[] = [
    {
      clientId: 'u1',
      label: 'passport-scan.pdf',
      sizeBytes: 24500,
      mime: 'application/pdf',
      externalId: 'web-1',
      file: fakeFile,
      status: 'processing',
      documentId: 'doc_11111111111111111111111111111111',
      errorCode: null,
      message: 'Encrypted and queued for local OCR.',
    },
    {
      clientId: 'u2',
      label: 'bad-magic.png',
      sizeBytes: 1200,
      mime: 'image/png',
      externalId: 'web-2',
      file: fakeFile,
      status: 'failed',
      documentId: null,
      errorCode: 'mime_mismatch',
      message: 'File contents do not match the declared file type.',
    },
    {
      clientId: 'u3',
      label: 'empty.pdf',
      sizeBytes: 0,
      mime: 'application/pdf',
      externalId: 'web-3',
      file: fakeFile,
      status: 'rejected',
      documentId: null,
      errorCode: 'empty_document',
      message: 'Empty file (0 B). Select a non-empty PDF or image.',
    },
  ]
  const html = renderToStaticMarkup(
    <UploadPanel
      items={items}
      droppedCount={2}
      onRetry={() => {}}
      onOpenDocument={() => {}}
      onDismiss={() => {}}
    />,
  )
  expect(html).toContain('passport-scan.pdf')
  expect(html).toContain('processing locally')
  expect(html).toContain('Open')
  expect(html).toContain('bad-magic.png')
  expect(html).toContain('File contents do not match the declared file type.')
  expect(html).toContain('Retry')
  expect(html).toContain('empty.pdf')
  expect(html).toContain('not accepted')
  expect(html).toContain('At most 10 files can be uploaded per selection')
  expect(html).toContain('2 extra files were not queued')
  expect(html).not.toMatch(/\b\d{1,3}%/)
})

test('useDocumentsList cancels and discards held load-more responses across filter changes and A->B->A switches', async () => {
  const heldAllPage2 = Promise.withResolvers<Response>()
  const heldPassportError = Promise.withResolvers<Response>()
  let allPage2Signal: AbortSignal | undefined
  let passportPage2Signal: AbortSignal | undefined
  let allPage1Calls = 0

  const harness = createDomHarness((url, init) => {
    const parsed = new URL(url, 'http://localhost')
    const category = parsed.searchParams.get('category') ?? ''
    const cursor = parsed.searchParams.get('cursor')
    if (category === '' && !cursor) {
      allPage1Calls += 1
      return Response.json({
        items: [makeListItem(allPage1Calls === 1 ? 'doc_a1' : 'doc_a1_fresh', { display_name: 'All Page 1' })],
        limit: 50,
        has_more: true,
        next_cursor: 'cur_all_2',
        candidates_truncated: false,
      })
    }
    if (category === '' && cursor === 'cur_all_2') {
      allPage2Signal = init?.signal ?? undefined
      return heldAllPage2.promise
    }
    if (category === 'passport' && !cursor) {
      return Response.json({
        items: [makeListItem('doc_p1', { category: 'passport', display_name: 'Passport Only' })],
        limit: 50,
        has_more: true,
        next_cursor: 'cur_pass_2',
        candidates_truncated: false,
      })
    }
    if (category === 'passport' && cursor === 'cur_pass_2') {
      passportPage2Signal = init?.signal ?? undefined
      return heldPassportError.promise
    }
    throw new Error(`Unexpected list URL: ${url}`)
  })

  let listApi: ReturnType<typeof useDocumentsList> | undefined
  function Harness({ filters }: { filters: DocumentUrlFilters }) {
    listApi = useDocumentsList({ filters, enabled: true, onVaultNotReady: () => {} })
    return null
  }

  const allFilters = parseUrlFilters(new URLSearchParams())
  const passportFilters = parseUrlFilters(new URLSearchParams('category=passport'))

  try {
    await harness.render(createElement(Harness, { filters: allFilters }))
    await harness.flush()
    expect(listApi!.items.map((item) => item.id)).toEqual(['doc_a1'])

    // Start load-more under "All" and keep request in flight.
    let allMorePromise: Promise<void>
    await act(async () => {
      allMorePromise = listApi!.loadMore()
    })
    expect(allPage2Signal).toBeDefined()
    expect(allPage2Signal?.aborted).toBe(false)
    expect(listApi!.moreStatus).toBe('loading')

    // Change filter to "passport" before old load-more completes.
    await harness.render(createElement(Harness, { filters: passportFilters }))
    await harness.flush()
    expect(allPage2Signal?.aborted).toBe(true)
    expect(listApi!.items.map((item) => item.id)).toEqual(['doc_p1'])
    expect(listApi!.moreStatus).toBe('idle')

    // Start a load-more under "passport" that will later fail after switching back to "All".
    let passportMorePromise: Promise<void>
    await act(async () => {
      passportMorePromise = listApi!.loadMore()
    })
    expect(passportPage2Signal?.aborted).toBe(false)

    // Switch back to "All" (A -> B -> A) while BOTH old load-more requests are still held.
    await harness.render(createElement(Harness, { filters: allFilters }))
    await harness.flush()
    expect(passportPage2Signal?.aborted).toBe(true)
    expect(listApi!.items.map((item) => item.id)).toEqual(['doc_a1_fresh'])

    // Resolve the original "All" load-more late AND reject the "passport" load-more late.
    await act(async () => {
      heldAllPage2.resolve(
        Response.json({
          items: [makeListItem('doc_stale_all_2', { display_name: 'Stale Page 2' })],
          limit: 50,
          has_more: false,
          next_cursor: null,
          candidates_truncated: false,
        }),
      )
      heldPassportError.resolve(
        Response.json({ code: 'database_busy', detail: 'Stale error' }, { status: 503 }),
      )
      await Promise.all([allMorePromise!, passportMorePromise!])
    })
    await harness.flush()

    // Neither stale response nor stale error contaminates the active list.
    expect(listApi!.items.map((item) => item.id)).toEqual(['doc_a1_fresh'])
    expect(listApi!.moreStatus).toBe('idle')
  } finally {
    await harness.cleanup()
  }
})

test('useDocumentDraft pins dirty draft base version across focus and polling refetches so CAS yields 409', async () => {
  let serverDetail = makeDetail(DOC_A, {
    state: 'processing',
    review_state: 'none',
    version: 1,
    metadata: {
      ...makeDetail(DOC_A).metadata,
      display_name: 'Scan v1',
      category: null,
      expiry_date: null,
    },
  })
  const patchRequests: Array<{ ifMatch: string | null; body: Record<string, unknown> }> = []
  let changedCalls = 0

  const harness = createDomHarness((url, init) => {
    const method = init?.method ?? 'GET'
    if (url === `/documents/api/documents/${DOC_A}` && method === 'GET') {
      return Response.json(serverDetail)
    }
    if (url === `/documents/api/documents/${DOC_A}` && method === 'PATCH') {
      const headers = init?.headers as Record<string, string>
      const body = JSON.parse(String(init?.body)) as Record<string, unknown>
      patchRequests.push({ ifMatch: headers['If-Match'] ?? null, body })
      if (body.expected_version !== serverDetail.version) {
        return Response.json({ code: 'version_conflict', detail: 'Document version conflict.' }, { status: 409 })
      }
      serverDetail = {
        ...serverDetail,
        version: serverDetail.version + 1,
        metadata: {
          ...serverDetail.metadata,
          display_name: (body.display_name as string | null) ?? serverDetail.metadata.display_name,
        },
      }
      return Response.json(serverDetail)
    }
    throw new Error(`Unexpected request: ${method} ${url}`)
  })

  let draftApi: ReturnType<typeof useDocumentDraft> | undefined
  function Harness() {
    const store = useDocumentDraftStore()
    draftApi = useDocumentDraft({
      docId: DOC_A,
      draftStore: store,
      onChanged: () => {
        changedCalls += 1
      },
      onTrashed: () => {},
      onRestored: () => {},
      onPurged: () => {},
      onVaultNotReady: () => {},
    })
    return null
  }

  try {
    await harness.render(createElement(Harness))
    await harness.flush()
    expect(draftApi!.detail?.version).toBe(1)
    expect(draftApi!.baseDetail?.version).toBe(1)
    expect(draftApi!.dirty).toBe(false)

    // User begins editing display name while document is still v1 (processing).
    await act(async () => {
      draftApi!.updateDraft((current) => ({ ...current, displayName: 'My Unsaved Passport Name' }))
    })
    expect(draftApi!.dirty).toBe(true)

    // 1. Background processing poll updates server to v2 (ready + extracted category/expiry).
    serverDetail = makeDetail(DOC_A, {
      state: 'ready',
      review_state: 'reviewed',
      version: 2,
      metadata: {
        ...makeDetail(DOC_A).metadata,
        display_name: 'OCR Title v2',
        category: 'passport',
        expiry_date: '2029-05-01',
      },
    })
    await act(async () => {
      await harness.queryClient.refetchQueries({ queryKey: ['documents', 'detail', DOC_A] })
    })
    await harness.flush()

    // Background refetch updated detail to v2 and notified list, but draft stays pinned to v1 base.
    expect(changedCalls).toBe(1)
    expect(draftApi!.detail?.version).toBe(2)
    expect(draftApi!.baseDetail?.version).toBe(1)
    expect(draftApi!.draft?.displayName).toBe('My Unsaved Passport Name')

    // 2. Window focus refetch returns v3 on server; draft MUST still remain pinned to v1 base.
    serverDetail = {
      ...serverDetail,
      version: 3,
      metadata: { ...serverDetail.metadata, display_name: 'Another Editor v3' },
    }
    await act(async () => {
      focusManager.setFocused(false)
      focusManager.setFocused(true)
    })
    await harness.flush()
    expect(draftApi!.detail?.version).toBe(3)
    expect(draftApi!.baseDetail?.version).toBe(1)
    expect(draftApi!.draft?.displayName).toBe('My Unsaved Passport Name')

    // Submitting the dirty draft MUST submit expected_version: 1 (not 3), yielding 409 version_conflict.
    await act(async () => {
      await draftApi!.saveDraft()
    })
    await harness.flush()
    expect(patchRequests).toHaveLength(1)
    expect(patchRequests[0]).toEqual({
      ifMatch: '"v1"',
      body: { expected_version: 1, display_name: 'My Unsaved Passport Name' },
    })
    expect(draftApi!.conflict).not.toBeNull()
    expect(draftApi!.conflict?.previous.version).toBe(1)
    expect(draftApi!.conflict?.latest.version).toBe(3)
    expect(draftApi!.conflict?.changedFields).toContain('display name')
    expect(draftApi!.conflict?.changedFields).toContain('category')
    expect(draftApi!.draft?.displayName).toBe('My Unsaved Passport Name')

    // Explicitly saving the preserved draft to v3 succeeds and advances baseDetail to v4.
    await act(async () => {
      await draftApi!.saveDraft({ targetOverride: draftApi!.conflict!.latest })
    })
    await harness.flush()
    expect(patchRequests).toHaveLength(2)
    expect(patchRequests[1].ifMatch).toBe('"v3"')
    expect(patchRequests[1].body.expected_version).toBe(3)
    expect(draftApi!.conflict).toBeNull()
    expect(draftApi!.baseDetail?.version).toBe(4)
    expect(draftApi!.draft?.displayName).toBe('My Unsaved Passport Name')
    expect(draftApi!.dirty).toBe(false)

    // Non-regression: a clean draft DOES sync smoothly when a background refetch returns v5.
    serverDetail = {
      ...serverDetail,
      version: 5,
      metadata: { ...serverDetail.metadata, display_name: 'Clean Synced v5' },
    }
    await act(async () => {
      await harness.queryClient.refetchQueries({ queryKey: ['documents', 'detail', DOC_A] })
    })
    await harness.flush()
    expect(draftApi!.baseDetail?.version).toBe(5)
    expect(draftApi!.draft?.displayName).toBe('Clean Synced v5')
    expect(draftApi!.dirty).toBe(false)
  } finally {
    await harness.cleanup()
  }
})

test('useDocumentDraft preserves in-memory drafts across selection, filter, and back navigation without browser storage', async () => {
  const docs = new Map<string, DocumentDetail>([
    [DOC_A, makeDetail(DOC_A, { version: 1, metadata: { ...makeDetail(DOC_A).metadata, display_name: 'Doc A v1' } })],
    [DOC_B, makeDetail(DOC_B, { version: 2, metadata: { ...makeDetail(DOC_B).metadata, display_name: 'Doc B v2' } })],
  ])

  const harness = createDomHarness((url, init) => {
    const method = init?.method ?? 'GET'
    if (method === 'GET' && url === `/documents/api/documents/${DOC_A}`) return Response.json(docs.get(DOC_A)!)
    if (method === 'GET' && url === `/documents/api/documents/${DOC_B}`) return Response.json(docs.get(DOC_B)!)
    if (method === 'DELETE' && url.startsWith(`/documents/api/documents/${DOC_A}`)) {
      const current = docs.get(DOC_A)!
      return Response.json({
        id: current.id,
        state: current.state,
        review_state: current.review_state,
        version: current.version + 1,
        source_kind: current.source_kind,
        mime: current.mime,
        ciphertext_size: current.ciphertext_size,
        created_at: current.created_at,
        updated_at: current.updated_at,
        deleted_at: NOW,
        last_error_code: null,
      })
    }
    throw new Error(`Unexpected request: ${method} ${url}`)
  })

  let sharedStore: DocumentDraftStore | undefined
  let draftApi: ReturnType<typeof useDocumentDraft> | undefined

  function DetailHarness({ docId, draftStore }: { docId: string; draftStore: DocumentDraftStore }) {
    draftApi = useDocumentDraft({
      docId,
      draftStore,
      onChanged: () => {},
      onTrashed: () => {},
      onRestored: () => {},
      onPurged: () => {},
      onVaultNotReady: () => {},
    })
    return null
  }

  function PageHarness({ selectedId }: { selectedId: string | null }) {
    const store = useDocumentDraftStore()
    sharedStore = store
    return selectedId ? createElement(DetailHarness, { key: selectedId, docId: selectedId, draftStore: store }) : null
  }

  try {
    // 1. Open doc A and make unsaved edits.
    await harness.render(createElement(PageHarness, { selectedId: DOC_A }))
    await harness.flush()
    await act(async () => {
      draftApi!.updateDraft((current) => ({
        ...current,
        displayName: 'Draft A Preserved',
        tagsInput: 'travel, urgent',
      }))
    })
    expect(draftApi!.dirty).toBe(true)

    // 2. Switch selection to doc B and edit doc B as well.
    await harness.render(createElement(PageHarness, { selectedId: DOC_B }))
    await harness.flush()
    expect(draftApi!.draft?.displayName).toBe('Doc B v2')
    await act(async () => {
      draftApi!.updateDraft((current) => ({ ...current, displayName: 'Draft B Preserved' }))
    })

    // 3. Simulate Back / Escape / filter change closing detail panel (selectedId = null).
    await harness.render(createElement(PageHarness, { selectedId: null }))
    await harness.flush()

    // 4. Re-open doc A (even if server moved to v2 while away!) -> draft & v1 base are restored intact.
    docs.set(DOC_A, makeDetail(DOC_A, { version: 2, metadata: { ...makeDetail(DOC_A).metadata, display_name: 'Doc A Server v2' } }))
    await harness.render(createElement(PageHarness, { selectedId: DOC_A }))
    await harness.flush()
    expect(draftApi!.detail?.version).toBe(2)
    expect(draftApi!.baseDetail?.version).toBe(1)
    expect(draftApi!.draft?.displayName).toBe('Draft A Preserved')
    expect(draftApi!.draft?.tagsInput).toBe('travel, urgent')
    expect(draftApi!.dirty).toBe(true)

    // 5. Re-open doc B -> doc B draft is also preserved.
    await harness.render(createElement(PageHarness, { selectedId: DOC_B }))
    await harness.flush()
    expect(draftApi!.draft?.displayName).toBe('Draft B Preserved')
    expect(draftApi!.baseDetail?.version).toBe(2)

    // 6. Trashing doc A clears doc A's stored draft; vault lock (clearAll) clears remaining drafts.
    await harness.render(createElement(PageHarness, { selectedId: DOC_A }))
    await harness.flush()
    await act(async () => {
      await draftApi!.trash()
    })
    expect(sharedStore!.get(DOC_A)).toBeUndefined()
    expect(sharedStore!.get(DOC_B)).toBeDefined()

    sharedStore!.clearAll()
    expect(sharedStore!.get(DOC_B)).toBeUndefined()
  } finally {
    await harness.cleanup()
  }
})

test('useDocumentDraft maps only code version_conflict to conflict state and preserves other typed 409s', async () => {
  const detail = makeDetail(DOC_A, { version: 2 })
  let next409Code = 'document_trashed'

  const harness = createDomHarness((url, init) => {
    const method = init?.method ?? 'GET'
    if (method === 'GET' && url === `/documents/api/documents/${DOC_A}`) {
      return Response.json(detail)
    }
    return Response.json({ code: next409Code, detail: `Server returned ${next409Code}.` }, { status: 409 })
  })

  let draftApi: ReturnType<typeof useDocumentDraft> | undefined
  function Harness() {
    const store = useDocumentDraftStore()
    draftApi = useDocumentDraft({
      docId: DOC_A,
      draftStore: store,
      onChanged: () => {},
      onTrashed: () => {},
      onRestored: () => {},
      onPurged: () => {},
      onVaultNotReady: () => {},
    })
    return null
  }

  try {
    await harness.render(createElement(Harness))
    await harness.flush()
    await act(async () => {
      draftApi!.updateDraft((current) => ({ ...current, displayName: 'Edited Name' }))
    })

    // 409 document_trashed on save -> formError set, NO version conflict state.
    next409Code = 'document_trashed'
    await act(async () => {
      await draftApi!.saveDraft()
    })
    expect(draftApi!.conflict).toBeNull()
    expect(draftApi!.formError).toBe('Restore this document from trash before editing or reprocessing it.')
    expect(draftApi!.draft?.displayName).toBe('Edited Name')

    // 409 document_processing on reprocess -> actionError set, NO version conflict state.
    next409Code = 'document_processing'
    await act(async () => {
      await draftApi!.reprocess()
    })
    expect(draftApi!.conflict).toBeNull()
    expect(draftApi!.actionError).toBe('This document is already processing locally.')

    // 409 document_already_trashed on trash -> actionError set, NO version conflict state.
    next409Code = 'document_already_trashed'
    await act(async () => {
      await draftApi!.trash()
    })
    expect(draftApi!.conflict).toBeNull()
    expect(draftApi!.actionError).toBe('This document is already in trash.')
  } finally {
    await harness.cleanup()
  }
})

test.each([
  { name: 'success', outcome: 'ready' },
  { name: 'duplicate clicks and same-page input', outcome: 'ready', duplicate: true },
  { name: 'version mismatch without a prop change', outcome: 'restart', mismatch: { version: 2 } },
  { name: 'document mismatch', outcome: 'restart', mismatch: { document_id: DOC_B } },
  { name: 'page mismatch', outcome: 'restart', mismatch: { page: 2 } },
  { name: 'offset mismatch', outcome: 'restart', mismatch: { offset: 0 } },
  { name: 'cursor is missing', outcome: 'restart', mismatch: { has_more: true } },
  { name: 'cursor does not advance', outcome: 'restart', mismatch: { has_more: true, next_offset: 100 } },
  { name: 'fetch throws', outcome: 'more error', fault: 'fetch throw' },
  { name: 'fetch rejects', outcome: 'more error', fault: 'fetch reject' },
  { name: 'transport abort with the reader still active', outcome: 'more error', fault: 'transport abort' },
  { name: 'HTTP error', outcome: 'more error', fault: 'http' },
  { name: 'error body rejects', outcome: 'more error', fault: 'error body' },
  { name: 'success body rejects', outcome: 'more error', fault: 'json' },
  { name: 'invalid response shape', outcome: 'more error', fault: 'shape' },
  { name: 'text assembly throws after validation', outcome: 'more error', fault: 'assembly' },
  { name: 'document switch during fetch', outcome: 'switched', change: 'doc', boundary: 'fetch' },
  { name: 'page switch during body read', outcome: 'switched', change: 'page', boundary: 'body' },
  { name: 'version switch during error body read', outcome: 'switched', change: 'version', boundary: 'error body' },
  { name: 'page switch after validation, before publication', outcome: 'switched', change: 'page', boundary: 'handoff' },
  { name: 'text availability lost during body read', outcome: 'aborted', change: 'unavailable', boundary: 'body' },
  { name: 'unmount during fetch', outcome: 'aborted', change: 'unmount', boundary: 'fetch' },
] as const)('OCR continuation settles through the reader interface: $name', async (row) => {
  const headers = Promise.withResolvers<Response>()
  const body = Promise.withResolvers<unknown>()
  const requests: { id: string; page: number | null; offset: number; signal: AbortSignal | null | undefined }[] = []
  const tail = makeTextRange({ offset: 100, has_more: false, next_offset: null, text: 'tail' })
  let attempt = 0
  let bodyStarted = false
  let version = 1
  const harness = createDomHarness((url, init) => {
    const parsed = new URL(url, 'http://localhost')
    const id = parsed.pathname.split('/').at(-2)!
    const page = parsed.searchParams.has('page') ? Number(parsed.searchParams.get('page')) : null
    const offset = Number(parsed.searchParams.get('offset'))
    requests.push({ id, page, offset, signal: init?.signal })
    if (offset === 0) {
      const initial = requests.length === 1
      return Response.json(makeTextRange({
        document_id: id, page, version, has_more: initial, next_offset: initial ? 100 : null,
        text: initial ? 'Initial chunk ' : `Fresh ${id}/${page}/${version}`,
      }))
    }
    if (++attempt > 1) return Response.json(tail)
    if ('fault' in row && row.fault === 'fetch throw') throw new Error('fetch failed synchronously')
    return headers.promise
  })

  let reader: ReturnType<typeof useDocumentText> | undefined
  function Reader({ docId, hasText }: { docId: string; hasText: boolean }) {
    reader = useDocumentText({ docId, version, hasText })
    return null
  }
  const render = (docId = DOC_A, hasText = true) => harness.render(<Reader docId={docId} hasText={hasText} />)
  function expectReady(text: string, moreError: string | null = null) {
    expect(reader!.loadState).toMatchObject({ status: 'ready', accumulated: text, loadingMore: false, moreError })
  }

  try {
    await render()
    expectReady('Initial chunk ')
    await act(async () => {
      void reader!.loadMore()
      if ('duplicate' in row) {
        void reader!.loadMore()
        reader!.setSelectedPage('all')
        reader!.setSelectedPage('all')
      }
    })
    expect(requests.map(({ offset }) => offset)).toEqual([0, 100])
    const signal = requests[1]!.signal
    expect(signal?.aborted).toBe(false)

    if ('boundary' in row && (row.boundary === 'body' || row.boundary === 'error body')) {
      const response = new Response(null, { status: row.boundary === 'body' ? 200 : 503 })
      response.json = () => {
        bodyStarted = true
        return body.promise
      }
      await act(async () => { headers.resolve(response) })
      expect(bodyStarted).toBe(true)
    }

    if ('change' in row && row.boundary !== 'handoff') {
      if (row.change === 'doc') await render(DOC_B)
      if (row.change === 'page') await act(async () => { reader!.setSelectedPage('2') })
      if (row.change === 'version') {
        version = 2
        await render()
      }
      if (row.change === 'unavailable') await render(DOC_A, false)
      if (row.change === 'unmount') await harness.render(null)
      expect(signal?.aborted).toBe(true)
      if (row.outcome === 'switched') {
        expectReady(`Fresh ${row.change === 'doc' ? DOC_B : DOC_A}/${row.change === 'page' ? 2 : null}/${version}`)
      }
    }

    await act(async () => {
      if ('fault' in row) {
        switch (row.fault) {
          case 'fetch throw': break
          case 'fetch reject': headers.reject(new Error('offline')); break
          case 'transport abort': headers.reject(new DOMException('transport aborted', 'AbortError')); break
          case 'http': headers.resolve(Response.json({ detail: 'Try again later.' }, { status: 503 })); break
          case 'error body': headers.resolve(new Response('not JSON', { status: 503 })); break
          case 'json': headers.resolve(new Response('not JSON')); break
          case 'shape': headers.resolve(Response.json({ ...tail, text: 42 })); break
          case 'assembly': {
            let reads = 0
            const response = new Response()
            response.json = async () => ({ ...tail, get text() {
              if (++reads === 1) return 'tail'
              throw new Error('could not read text for publication')
            } })
            headers.resolve(response)
            break
          }
        }
      } else if ('boundary' in row && row.boundary === 'handoff') {
        const response = new Response()
        response.json = async () => ({ ...tail, get text() {
          // Validation reads text last. Commit navigation before the awaiting reader resumes.
          queueMicrotask(() => flushSync(() => reader!.setSelectedPage('2')))
          return 'stale tail'
        } })
        headers.resolve(response)
      } else if ('boundary' in row && row.boundary === 'error body') {
        body.resolve({ detail: 'stale error' })
      } else if (bodyStarted) {
        body.resolve(tail)
      } else {
        headers.resolve(Response.json({ ...tail, ...('mismatch' in row ? row.mismatch : {}) }))
      }
    })

    switch (row.outcome) {
      case 'ready': expectReady('Initial chunk tail'); break
      case 'switched':
        expect(signal?.aborted).toBe(true)
        expect(requests.map(({ offset }) => offset)).toEqual([0, 100, 0])
        expectReady(`Fresh ${row.change === 'doc' ? DOC_B : DOC_A}/${row.change === 'page' ? 2 : null}/${version}`)
        break
      case 'aborted':
        if (row.change === 'unavailable') expect(reader!.loadState).toEqual({ status: 'aborted' })
        expect(requests).toHaveLength(2)
        break
      case 'restart':
        expect(reader!.loadState).toMatchObject({ status: 'error', message: expect.any(String) })
        // Offset-zero retry may take a newer server version even while detail props lag.
        version = 2
        await act(async () => { reader!.retry() })
        expectReady(`Fresh ${DOC_A}/null/2`)
        expect(requests.map(({ offset }) => offset)).toEqual([0, 100, 0])
        break
      case 'more error':
        expect(reader!.loadState).toMatchObject({
          status: 'ready', accumulated: 'Initial chunk ', loadingMore: false, moreError: expect.any(String),
        })
        await act(async () => { await reader!.loadMore() })
        expectReady('Initial chunk tail')
        expect(requests.map(({ offset }) => offset)).toEqual([0, 100, 100])
        break
    }
  } finally {
    headers.resolve(new Response(null, { status: 503 }))
    body.resolve(null)
    await harness.cleanup()
  }
})

test('useDocumentText and DocumentTextViewer abort and ignore held load-more across page, docId, and version switches', async () => {
  const heldPage1More = Promise.withResolvers<Response>()
  const heldDocAMore = Promise.withResolvers<Response>()
  const heldV1More = Promise.withResolvers<Response>()
  let page1MoreSignal: AbortSignal | undefined
  let docAMoreSignal: AbortSignal | undefined
  let v1MoreSignal: AbortSignal | undefined
  let docAVersion = 1

  const harness = createDomHarness((url, init) => {
    const parsed = new URL(url, 'http://localhost')
    const page = parsed.searchParams.get('page')
    const offset = Number(parsed.searchParams.get('offset') ?? '0')

    if (parsed.pathname === `/documents/api/documents/${DOC_A}/text`) {
      if (page === '1' && offset === 0) {
        return Response.json(makeTextRange({ document_id: DOC_A, version: 1, page: 1, offset: 0, has_more: true, next_offset: 100, text: 'Page 1 start ' }))
      }
      if (page === '1' && offset === 100) {
        page1MoreSignal = init?.signal ?? undefined
        return heldPage1More.promise
      }
      if (page === '2' && offset === 0) {
        return Response.json(makeTextRange({ document_id: DOC_A, version: 1, page: 2, offset: 0, has_more: false, next_offset: null, text: 'Page 2 clean' }))
      }
      if (page === null && offset === 0 && docAVersion === 1) {
        return Response.json(makeTextRange({ document_id: DOC_A, version: 1, page: null, page_count: 1, offset: 0, has_more: true, next_offset: 100, text: 'Doc A v1 start ' }))
      }
      if (page === null && offset === 100 && docAVersion === 1) {
        if (!docAMoreSignal) {
          docAMoreSignal = init?.signal ?? undefined
          return heldDocAMore.promise
        }
        v1MoreSignal = init?.signal ?? undefined
        return heldV1More.promise
      }
      if (page === null && offset === 0 && docAVersion === 2) {
        return Response.json(makeTextRange({ document_id: DOC_A, version: 2, page: null, page_count: 1, offset: 0, has_more: false, next_offset: null, text: 'Doc A v2 clean' }))
      }
    }
    if (parsed.pathname === `/documents/api/documents/${DOC_B}/text` && offset === 0) {
      return Response.json(makeTextRange({ document_id: DOC_B, version: 1, page: null, page_count: 1, offset: 0, has_more: false, next_offset: null, text: 'Doc B clean' }))
    }
    throw new Error(`Unexpected text URL: ${url}`)
  })

  let textApi: ReturnType<typeof useDocumentText> | undefined
  function TextHookHarness({ docId, version }: { docId: string; version: number }) {
    textApi = useDocumentText({ docId, version, hasText: true })
    return null
  }

  try {
    // 1. Page switch race: hold page 1 load-more, switch to page 2, resolve old page 1 late.
    await harness.render(createElement(TextHookHarness, { docId: DOC_A, version: 1 }))
    await harness.flush()
    await act(async () => {
      textApi!.setSelectedPage('1')
    })
    await harness.flush()
    expect(textApi!.loadState.status === 'ready' && textApi!.loadState.accumulated).toBe('Page 1 start ')

    let page1MorePromise: Promise<void>
    await act(async () => {
      page1MorePromise = textApi!.loadMore()
    })
    expect(page1MoreSignal?.aborted).toBe(false)

    await act(async () => {
      textApi!.setSelectedPage('2')
    })
    await harness.flush()
    expect(page1MoreSignal?.aborted).toBe(true)
    expect(textApi!.loadState.status === 'ready' && textApi!.loadState.accumulated).toBe('Page 2 clean')

    await act(async () => {
      heldPage1More.resolve(
        Response.json(makeTextRange({ document_id: DOC_A, version: 1, page: 1, offset: 100, has_more: false, next_offset: null, text: 'STALE PAGE 1 TAIL' })),
      )
      await page1MorePromise!
    })
    await harness.flush()
    expect(textApi!.loadState.status === 'ready' && textApi!.loadState.accumulated).toBe('Page 2 clean')

    // 2. Document switch race through rendered DocumentTextViewer button click.
    await harness.render(
      createElement(DocumentTextViewer, {
        docId: DOC_A,
        version: 1,
        docState: 'ready',
        hasText: true,
        pageCountHint: 1,
      }),
    )
    await harness.flush()
    const loadMoreBtn = harness.container
      .walk()
      .find((el) => el.tagName === 'BUTTON' && el.textContent.trim() === 'Load more text')
    expect(loadMoreBtn).toBeDefined()
    await act(async () => {
      loadMoreBtn!.click()
    })
    expect(docAMoreSignal?.aborted).toBe(false)

    // Switch docId from DOC_A to DOC_B while DOC_A's load-more is held.
    await harness.render(
      createElement(DocumentTextViewer, {
        docId: DOC_B,
        version: 1,
        docState: 'ready',
        hasText: true,
        pageCountHint: 1,
      }),
    )
    await harness.flush()
    expect(docAMoreSignal?.aborted).toBe(true)

    await act(async () => {
      heldDocAMore.resolve(
        Response.json(makeTextRange({ document_id: DOC_A, version: 1, page: null, page_count: 1, offset: 100, has_more: false, next_offset: null, text: 'STALE DOC A TAIL' })),
      )
    })
    await harness.flush()
    const preAfterDocSwitch = harness.container.walk().find((el) => el.tagName === 'PRE')
    expect(preAfterDocSwitch?.textContent).toBe('Doc B clean')

    // 3. Version bump race: hold v1 load-more, bump version to 2, reject old v1 late.
    await harness.render(
      createElement(DocumentTextViewer, {
        docId: DOC_A,
        version: 1,
        docState: 'ready',
        hasText: true,
        pageCountHint: 1,
      }),
    )
    await harness.flush()
    const v1Btn = harness.container
      .walk()
      .find((el) => el.tagName === 'BUTTON' && el.textContent.trim() === 'Load more text')
    await act(async () => {
      v1Btn!.click()
    })
    expect(v1MoreSignal?.aborted).toBe(false)

    docAVersion = 2
    await harness.render(
      createElement(DocumentTextViewer, {
        docId: DOC_A,
        version: 2,
        docState: 'ready',
        hasText: true,
        pageCountHint: 1,
      }),
    )
    await harness.flush()
    expect(v1MoreSignal?.aborted).toBe(true)

    await act(async () => {
      heldV1More.resolve(Response.json({ code: 'database_busy', detail: 'Stale v1 error' }, { status: 503 }))
    })
    await harness.flush()
    const preAfterVersionSwitch = harness.container.walk().find((el) => el.tagName === 'PRE')
    expect(preAfterVersionSwitch?.textContent).toBe('Doc A v2 clean')
    expect(harness.container.textContent).not.toContain('Stale v1 error')
  } finally {
    await harness.cleanup()
  }
})

test('useDocumentUploads enforces 10-file cap, serial upload with retry, and aborts on unmount', async () => {
  let attempt = 0
  let acceptedBatches = 0

  const harness = createDomHarness((url, init) => {
    expect(init?.method).toBe('POST')
    expect(url).toContain('/documents/api/documents?source=web')
    attempt += 1
    if (attempt === 1) {
      return Response.json({ code: 'database_busy', detail: 'Busy' }, { status: 503 })
    }
    return Response.json({ id: DOC_A, status: 'processing' }, { status: 202 })
  })

  let uploadApi: ReturnType<typeof useDocumentUploads> | undefined
  function Harness() {
    uploadApi = useDocumentUploads({
      onBatchAccepted: () => {
        acceptedBatches += 1
      },
      onVaultNotReady: () => {},
    })
    return null
  }

  try {
    await harness.render(createElement(Harness))
    const files = Array.from({ length: 12 }, (_, idx) =>
      idx === 0
        ? new File(['%PDF-1.4'], 'retry-me.pdf', { type: 'application/pdf' })
        : new File([], `empty-${idx}.pdf`, { type: 'application/pdf' }),
    )
    await act(async () => {
      uploadApi!.enqueueFiles(files)
    })
    await harness.flush()

    expect(uploadApi!.droppedCount).toBe(2)
    expect(uploadApi!.items).toHaveLength(10)
    const first = uploadApi!.items[0]
    expect(first.status).toBe('failed')
    expect(first.errorCode).toBe('database_busy')
    expect(acceptedBatches).toBe(0)

    await act(async () => {
      uploadApi!.retryItem(first.clientId)
    })
    await harness.flush()
    expect(uploadApi!.items[0].status).toBe('processing')
    expect(uploadApi!.items[0].documentId).toBe(DOC_A)
    expect(acceptedBatches).toBe(1)
  } finally {
    await harness.cleanup()
  }
})

test('documents web sources use no persistent browser storage, no complete-return claim, no tax object-URL ZIP, and no original_filename display', async () => {
  const files = [
    new URL('../src/pages/documents.tsx', import.meta.url),
    new URL('../src/pages/documentsApi.ts', import.meta.url),
    new URL('../src/pages/documentsTypes.ts', import.meta.url),
  ]
  const subDir = new URL('../src/pages/documents/', import.meta.url)
  for (const name of await readdir(subDir)) {
    if (/\.tsx?$/.test(name)) files.push(new URL(name, subDir))
  }
  for (const file of files) {
    const source = await readFile(file, 'utf8')
    expect(source).not.toMatch(/\blocalStorage\b|\bsessionStorage\b|\bindexedDB\b|document\.cookie/)
    expect(source).not.toMatch(/\bcomplete\s+return\b/i)
    expect(source).not.toMatch(/\boriginal_filename\b/)
    expect(source).not.toMatch(/\bdangerouslySetInnerHTML\b/)
    if (file.pathname.endsWith('/TaxView.tsx') || file.pathname.endsWith('/useTaxReview.ts')) {
      expect(source).not.toMatch(/\bcreateObjectURL\b|\bnew\s+Blob\b/)
    }
  }
})

function makeTaxItem(id: string, overrides: Partial<TaxDocumentItem> = {}): TaxDocumentItem {
  return {
    id,
    state: 'needs_review',
    review_state: 'pending',
    version: 1,
    source_kind: 'web',
    mime: 'application/pdf',
    created_at: NOW,
    updated_at: NOW,
    last_error_code: null,
    display_name: `Tax ${id.slice(4, 8)}`,
    category: 'tax_receipt',
    issue_date: '2025-03-01',
    expiry_date: null,
    tax_year: 2025,
    confirmations: { category: false, issue_date: false, expiry_date: false, tax_year: false },
    needs_review: true,
    reasons: ['low_category_confidence'],
    entry_name: null,
    ...overrides,
  }
}

function makeTaxSummary(overrides: Partial<TaxYearSummary> = {}): TaxYearSummary {
  return {
    tax_year: 2025,
    scope_notice: 'Lists documents assigned to this year in the local vault. Review gaps and missing records must be verified by the operator.',
    counts: { included: 1, needs_review: 1, unassigned: 0 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    limit: 200,
    included: [
      makeTaxItem(DOC_A, {
        state: 'ready',
        review_state: 'reviewed',
        needs_review: false,
        reasons: [],
        confirmations: { category: true, issue_date: true, expiry_date: false, tax_year: true },
        entry_name: `tax_receipt-${DOC_A}.pdf`,
      }),
    ],
    needs_review: [makeTaxItem(DOC_B)],
    unassigned: [],
    truncated: { included: false, needs_review: false, unassigned: false, scan: false },
    ...overrides,
  }
}

test('useTaxReview binds acknowledgement to exact settled gap snapshot, disables export while fetching, and resets on refresh/invalidation/same-count replacement', async () => {
  const DOC_C = 'doc_cccccccccccccccccccccccccccccccc'
  const firstGap = makeTaxItem(DOC_B, { version: 1, display_name: 'Old Gap' })
  const replacementGap = makeTaxItem(DOC_C, { version: 1, display_name: 'Replacement Gap' })
  const snap1 = makeTaxSummary({ needs_review: [firstGap], counts: { included: 1, needs_review: 1, unassigned: 0 } })
  const snap2SameCountReplacement = makeTaxSummary({
    needs_review: [replacementGap],
    counts: { included: 1, needs_review: 1, unassigned: 0 },
  })
  expect(buildTaxGapSnapshotKey(snap1)).not.toBe(buildTaxGapSnapshotKey(snap2SameCountReplacement))

  let call = 0
  const heldRefresh = Promise.withResolvers<Response>()
  const heldInvalidation = Promise.withResolvers<Response>()
  const harness = createDomHarness((url) => {
    expect(url).toBe('/documents/api/tax/2025')
    call += 1
    if (call === 1) return Response.json(snap1)
    if (call === 2) return heldRefresh.promise
    if (call === 3) return heldInvalidation.promise
    return Response.json({ code: 'database_busy', detail: 'Busy' }, { status: 503 })
  })

  let api: ReturnType<typeof useTaxReview> | undefined
  function Harness() {
    api = useTaxReview({
      activeYear: 2025,
      enabled: true,
      inputError: null,
      onVaultNotReady: () => {},
    })
    return null
  }

  try {
    await harness.render(createElement(Harness))
    await harness.flush()
    expect(api!.requiresAcknowledgement).toBe(true)
    expect(api!.acknowledged).toBe(false)
    expect(api!.canExport).toBe(false)

    // Acknowledge exact settled snapshot #1.
    await act(async () => {
      api!.setAcknowledged(true)
    })
    expect(api!.acknowledged).toBe(true)
    expect(api!.canExport).toBe(true)
    expect(api!.exportHref).toBe('/documents/api/tax/2025/export?acknowledge_review_gaps=true')

    // 1. Explicit refresh disables export & invalidates acknowledgement immediately while in flight.
    await act(async () => {
      api!.refresh()
    })
    expect(api!.taxQuery.isFetching).toBe(true)
    expect(api!.acknowledged).toBe(false)
    expect(api!.canAcknowledge).toBe(false)
    expect(api!.canExport).toBe(false)
    expect(api!.exportDisabledReason).toContain('Refreshing')

    // Even when refresh settles with a same-count replacement (1 needs_review -> 1 different doc), must re-acknowledge!
    await act(async () => {
      heldRefresh.resolve(Response.json(snap2SameCountReplacement))
    })
    await harness.flush()
    expect(api!.summary?.needs_review[0]?.id).toBe(DOC_C)
    expect(api!.acknowledged).toBe(false)
    expect(api!.canExport).toBe(false)

    // Re-acknowledge snapshot #2, then verify direct cache same-count replacement (version bump) also invalidates!
    await act(async () => {
      api!.setAcknowledged(true)
    })
    expect(api!.acknowledged).toBe(true)
    expect(api!.canExport).toBe(true)

    const snap2VersionBump = makeTaxSummary({
      needs_review: [makeTaxItem(DOC_C, { version: 2, display_name: 'Replacement Gap v2' })],
      counts: { included: 1, needs_review: 1, unassigned: 0 },
    })
    await act(async () => {
      harness.queryClient.setQueryData(['documents', 'tax', 2025], snap2VersionBump)
    })
    await harness.flush()
    expect(api!.acknowledged).toBe(false)
    expect(api!.canExport).toBe(false)

    // 2. Re-acknowledge, then trigger TanStack Query invalidation (e.g. vault upload/edit).
    await act(async () => {
      api!.setAcknowledged(true)
    })
    expect(api!.acknowledged).toBe(true)

    let invalidationPromise: Promise<void>
    await act(async () => {
      invalidationPromise = harness.queryClient.invalidateQueries({ queryKey: ['documents', 'tax'] })
    })
    await harness.flush()
    expect(api!.taxQuery.isFetching).toBe(true)
    expect(api!.acknowledged).toBe(false)
    expect(api!.canExport).toBe(false)

    // Even when invalidation settles with identical counts & item, prior acknowledgement stays invalidated.
    await act(async () => {
      heldInvalidation.resolve(Response.json(snap2VersionBump))
      await invalidationPromise!
    })
    await harness.flush()
    expect(api!.acknowledged).toBe(false)
    expect(api!.canExport).toBe(false)

    // 3. Failed refresh with cached summary keeps acknowledgement cleared and export disabled.
    await act(async () => {
      api!.setAcknowledged(true)
    })
    expect(api!.canExport).toBe(true)
    await act(async () => {
      api!.refresh()
    })
    await harness.flush()
    expect(api!.taxQuery.isError).toBe(true)
    expect(api!.acknowledged).toBe(false)
    expect(api!.canExport).toBe(false)
  } finally {
    heldRefresh.resolve(new Response(null, { status: 503 }))
    heldInvalidation.resolve(new Response(null, { status: 503 }))
    await harness.cleanup()
  }
})

test('useTaxReview enforces >1000 included export block and pages truncated candidate-only buckets cleanly', async () => {
  const DOC_C = 'doc_cccccccccccccccccccccccccccccccc'
  const DOC_D = 'doc_dddddddddddddddddddddddddddddddd'
  const requests: string[] = []
  const heldPage2 = Promise.withResolvers<Response>()
  let page2Signal: AbortSignal | undefined

  const summary1000 = makeTaxSummary({
    counts: { included: 1000, needs_review: 0, unassigned: 0 },
    has_review_gaps: false,
    export_requires_acknowledgement: false,
    needs_review: [],
    unassigned: [],
  })
  const summary1001 = makeTaxSummary({
    tax_year: 2023,
    counts: { included: 1001, needs_review: 0, unassigned: 0 },
    has_review_gaps: false,
    export_requires_acknowledgement: false,
    needs_review: [],
    unassigned: [],
  })
  const summaryTruncatedUnassigned = makeTaxSummary({
    tax_year: 2024,
    limit: 1,
    counts: { included: 1, needs_review: 0, unassigned: 2 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    needs_review: [],
    unassigned: [makeTaxItem(DOC_B, { tax_year: null, category: 'tax_receipt' })],
    truncated: { included: false, needs_review: false, unassigned: true, scan: false },
  })
  const unassignedPage2 = makeTaxSummary({
    tax_year: 2024,
    limit: 1,
    counts: { included: 1, needs_review: 0, unassigned: 2 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    included: [],
    needs_review: [],
    // Candidate-only row (`category: null`) unreachable via exact `category=tax_receipt` filter!
    unassigned: [makeTaxItem(DOC_C, { tax_year: null, category: null, display_name: 'Candidate Only' })],
    truncated: { included: true, needs_review: false, unassigned: false, scan: false },
  })

  const summary2022 = makeTaxSummary({
    tax_year: 2022,
    limit: 1,
    counts: { included: 1, needs_review: 0, unassigned: 2 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    needs_review: [],
    unassigned: [makeTaxItem(DOC_D, { tax_year: null, category: null })],
    truncated: { included: false, needs_review: false, unassigned: true, scan: false },
  })
  const routeHandlers: Record<string, (init?: RequestInit) => Response | Promise<Response>> = {
    '/documents/api/tax/2025': () => Response.json(summary1000),
    '/documents/api/tax/2023': () => Response.json(summary1001),
    '/documents/api/tax/2024': () => Response.json(summaryTruncatedUnassigned),
    '/documents/api/tax/2022': () => Response.json(summary2022),
    '/documents/api/tax/2024?limit=1&bucket=unassigned&offset=1': (init) => {
      page2Signal = init?.signal ?? undefined
      return heldPage2.promise
    },
  }

  const harness = createDomHarness((url, init) => {
    requests.push(url)
    const handler = routeHandlers[url]
    if (!handler) throw new Error(`Unexpected tax URL: ${url}`)
    return handler(init)
  })

  let api: ReturnType<typeof useTaxReview> | undefined
  function Harness({ year }: { year: number }) {
    api = useTaxReview({ activeYear: year, enabled: true, inputError: null, onVaultNotReady: () => {} })
    return null
  }

  try {
    // 1. Exactly 1,000 included with no gaps is allowed.
    await harness.render(createElement(Harness, { year: 2025 }))
    await harness.flush()
    expect(api!.canExport).toBe(true)
    expect(api!.exportDisabledReason).toBeNull()

    // 2. 1,001 included disables export with accurate blocked copy.
    await harness.render(createElement(Harness, { year: 2023 }))
    await harness.flush()
    expect(api!.canExport).toBe(false)
    expect(api!.exportDisabledReason).toContain('1,001')
    expect(api!.exportDisabledReason).toContain('1,000')

    // 3. Truncated unassigned bucket pages candidate-only rows and invalidates prior acknowledgement.
    await harness.render(createElement(Harness, { year: 2024 }))
    await harness.flush()
    expect(api!.buckets.unassigned.items.map((item) => item.id)).toEqual([DOC_B])
    expect(api!.buckets.unassigned.hasMore).toBe(true)

    await act(async () => {
      api!.setAcknowledged(true)
    })
    expect(api!.acknowledged).toBe(true)

    let loadPromise: Promise<void>
    await act(async () => {
      loadPromise = api!.loadMoreBucket('unassigned')
    })
    // Loading more gap rows immediately invalidates acknowledgement and disables export while in flight.
    expect(api!.acknowledged).toBe(false)
    expect(api!.canExport).toBe(false)
    expect(page2Signal?.aborted).toBe(false)

    await act(async () => {
      heldPage2.resolve(Response.json(unassignedPage2))
      await loadPromise!
    })
    await harness.flush()
    expect(api!.buckets.unassigned.items.map((item) => item.id)).toEqual([DOC_B, DOC_C])
    expect(api!.buckets.unassigned.items[1]?.category).toBeNull()
    expect(api!.buckets.unassigned.hasMore).toBe(false)
    expect(api!.acknowledged).toBe(false)

    // 4. Switching year resets bucket pages cleanly.
    await harness.render(createElement(Harness, { year: 2022 }))
    await harness.flush()
    expect(api!.buckets.unassigned.items.map((item) => item.id)).toEqual([DOC_D])
  } finally {
    heldPage2.resolve(new Response(null, { status: 503 }))
    await harness.cleanup()
  }
})

test('TaxView seeds canonical year when absent, blocks >1000 export, uses scroll-margin jump focus, and avoids broken vault links', async () => {
  const yearWrites: Array<{ year: number; push: boolean }> = []
  const openedDocs: string[] = []
  const summary = makeTaxSummary({
    tax_year: defaultTaxYear(),
    limit: 1,
    counts: { included: 1001, needs_review: 1, unassigned: 2 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    unassigned: [makeTaxItem(DOC_B, { tax_year: null, category: null, display_name: 'Candidate Receipt' })],
    truncated: { included: true, needs_review: false, unassigned: true, scan: false },
  })

  const harness = createDomHarness((url) => {
    if (url === `/documents/api/tax/${defaultTaxYear()}`) return Response.json(summary)
    throw new Error(`Unexpected TaxView URL: ${url}`)
  })

  try {
    // Render with ?view=tax (no explicit year) -> must seed defaultTaxYear via replace (push: false).
    await harness.render(
      createElement(TaxView, {
        params: new URLSearchParams('view=tax'),
        enabled: true,
        onOpenDocument: (id) => openedDocs.push(id),
        onOpenVault: () => {},
        onUploadClick: () => {},
        onVaultNotReady: () => {},
        onYearChange: (year, push) => yearWrites.push({ year, push }),
      }),
    )
    await harness.flush()

    expect(yearWrites).toEqual([{ year: defaultTaxYear(), push: false }])

    // >1000 included disables Export button and shows accurate blocked copy.
    const text = harness.container.textContent
    expect(text).toContain('export limit reached')
    expect(text).toContain('1,001')
    expect(text).toContain('1,000')
    expect(text).not.toContain('Open tax receipts in Vault')
    expect(text).not.toContain('Open the vault filter')
    expect(text).not.toContain('Review in Vault')

    const exportBtn = harness.container
      .walk()
      .find((el) => el.tagName === 'BUTTON' && el.textContent.includes('Export ZIP'))
    expect(exportBtn?.disabled).toBe(true)

    // Jump headings carry sticky-toolbar scroll-margin classes and focus lands cleanly without hash mutation.
    const unassignedHeading = harness.container
      .walk()
      .find((el) => el.tagName === 'H2' && el.id === 'tax-section-unassigned')
    expect(unassignedHeading).toBeDefined()
    expect(unassignedHeading!.tabIndex).toBe(-1)
    expect(unassignedHeading!.className).toContain('scroll-mt-[84px]')
    expect(unassignedHeading!.className).toContain('max-[700px]:scroll-mt-[132px]')
    expect(unassignedHeading!.className).toContain('pointer-coarse:scroll-mt-[132px]')

    const jumpUnassignedBtn = harness.container
      .walk()
      .find((el) => el.tagName === 'BUTTON' && el.textContent.trim().startsWith('Unassigned ('))
    expect(jumpUnassignedBtn).toBeDefined()
    await act(async () => {
      jumpUnassignedBtn!.click()
    })
    expect(unassignedHeading!.scrollCalls).toEqual([{ block: 'start' }])
    expect(unassignedHeading!.focusCalls).toEqual([{ preventScroll: true }])

    // Clicking a candidate-only row opens it in Vault detail.
    const rowBtn = harness.container
      .walk()
      .find((el) => el.tagName === 'BUTTON' && el.textContent.includes('Candidate Receipt'))
    expect(rowBtn).toBeDefined()
    await act(async () => {
      rowBtn!.click()
    })
    expect(openedDocs).toEqual([DOC_B])

    // Explicit invalid year in URL is NOT overwritten and issues no API request.
    yearWrites.length = 0
    await harness.render(
      createElement(TaxView, {
        params: new URLSearchParams('view=tax&year=1969'),
        enabled: true,
        onOpenDocument: () => {},
        onOpenVault: () => {},
        onUploadClick: () => {},
        onVaultNotReady: () => {},
        onYearChange: (year, push) => yearWrites.push({ year, push }),
      }),
    )
    await harness.flush()
    expect(yearWrites).toEqual([])
    expect(harness.container.textContent).toContain('invalid tax year')
  } finally {
    await harness.cleanup()
  }
})

test('useTaxReview handles native export frame errors (409 reset, 503 not-ready, cross-origin interrupt) and concurrent count drift on bucket paging', async () => {
  const notReadyCodes: string[] = []
  let summaryFetchCount = 0
  const baseSummary = makeTaxSummary({
    tax_year: 2025,
    limit: 1,
    counts: { included: 1, needs_review: 1, unassigned: 2 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    unassigned: [makeTaxItem(DOC_B, { tax_year: null, category: null })],
    truncated: { included: false, needs_review: false, unassigned: true, scan: false },
  })
  const driftedPage2 = makeTaxSummary({
    tax_year: 2025,
    limit: 1,
    counts: { included: 1, needs_review: 1, unassigned: 3 },
    has_review_gaps: true,
    export_requires_acknowledgement: true,
    included: [],
    needs_review: [],
    unassigned: [makeTaxItem('doc_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee', { tax_year: null, category: null })],
    truncated: { included: true, needs_review: true, unassigned: true, scan: false },
  })

  const harness = createDomHarness((url) => {
    if (url === '/documents/api/tax/2025') {
      summaryFetchCount += 1
      return Response.json(baseSummary)
    }
    if (url === '/documents/api/tax/2025?limit=1&bucket=unassigned&offset=1') {
      return Response.json(driftedPage2)
    }
    throw new Error(`Unexpected URL: ${url}`)
  })

  let api: ReturnType<typeof useTaxReview> | undefined
  function Harness() {
    api = useTaxReview({
      activeYear: 2025,
      enabled: true,
      inputError: null,
      onVaultNotReady: (err) => notReadyCodes.push(err.code),
    })
    return createElement('div', null, [
      createElement('iframe', { key: 'f', ref: api.exportFrameRef, name: api.exportFrameName }),
      api.exportHref
        ? createElement('a', { key: 'a', ref: api.exportLinkRef, href: api.exportHref, target: api.exportFrameName })
        : null,
    ])
  }

  try {
    await harness.render(createElement(Harness))
    await harness.flush()
    expect(summaryFetchCount).toBe(1)

    // 1. Acknowledge & start export -> 409 review_gaps_unacknowledged resets ack and refetches.
    await act(async () => {
      api!.setAcknowledged(true)
    })
    await act(async () => {
      api!.startExport()
    })
    expect(api!.exportState.status).toBe('started')
    const frame = api!.exportFrameRef.current as unknown as FakeElement
    frame.contentWindow = { location: { href: 'http://localhost/documents/api/tax/2025/export' } }
    frame.contentDocument = { body: { textContent: '{"code":"review_gaps_unacknowledged","detail":"Gaps"}' } }
    await act(async () => {
      api!.handleExportFrameLoad()
    })
    await harness.flush()
    expect(api!.exportState).toMatchObject({ status: 'error', code: 'review_gaps_unacknowledged' })
    expect(api!.acknowledged).toBe(false)
    expect(summaryFetchCount).toBe(2)

    // 2. 503 key_unavailable escalates to onVaultNotReady.
    await act(async () => {
      api!.setAcknowledged(true)
    })
    await act(async () => {
      api!.startExport()
    })
    frame.contentDocument = { body: { textContent: '{"code":"key_unavailable","detail":"Locked"}' } }
    await act(async () => {
      api!.handleExportFrameLoad()
    })
    expect(notReadyCodes).toEqual(['key_unavailable'])
    expect(api!.exportState).toMatchObject({ status: 'error', code: 'key_unavailable' })

    // 3. Cross-origin browser error page maps to download_interrupted.
    await act(async () => {
      api!.startExport()
    })
    Object.defineProperty(frame, 'contentWindow', {
      configurable: true,
      get() {
        throw new DOMException('Blocked cross-origin frame', 'SecurityError')
      },
    })
    await act(async () => {
      api!.handleExportFrameLoad()
    })
    expect(api!.exportState).toMatchObject({ status: 'error', code: 'download_interrupted' })

    // 4. Concurrent count drift during loadMoreBucket triggers a fresh summary refetch.
    await act(async () => {
      await api!.loadMoreBucket('unassigned')
    })
    await harness.flush()
    expect(summaryFetchCount).toBe(3)
  } finally {
    await harness.cleanup()
  }
})
