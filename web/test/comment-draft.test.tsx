import { beforeAll, beforeEach, expect, test } from 'bun:test'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import type { Comment } from '../src/pages/tasksApi'
import { replaceGlobals, useGlobals } from './globals'

// The module listens for page unload when it loads.
useGlobals({ window: { addEventListener() {}, removeEventListener() {}, clearTimeout() {}, setTimeout() {} } })
let commentDraft: typeof import('../src/pages/commentDraft')
beforeAll(async () => { commentDraft = await import('../src/pages/commentDraft') })
const key = 'nm:task:["/tasks","comment:NM-1"]'
beforeEach(() => {
  const entries = new Map<string, string>()
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: (k: string) => entries.get(k) ?? null, setItem: entries.set.bind(entries), removeItem: entries.delete.bind(entries),
  } })
})

// One render of the form's draft; with no open form, every change lands in sessionStorage.
function draft() {
  let api: ReturnType<typeof commentDraft.useCommentDraft> | undefined
  function Form() { api = commentDraft.useCommentDraft('NM-1'); return null }
  renderToStaticMarkup(<MemoryRouter initialEntries={['/tasks']}><Form /></MemoryRouter>)
  return api!
}
const author = { name: 'fixture', login: null }
const listed = [{ id: 'c1', body: 'same', author, created_at: '2026-01-01T00:00:00Z' } as Comment]

test('unconfirmed() confirms only one of two unknown sends when one server comment matches', () => {
  const unknownA = { id: 1, key: 'a'.repeat(32), page: '', body: 'same', listed: [], state: 'checking' as const, error: '' }
  const unknownB = { id: 2, key: 'b'.repeat(32), page: '', body: 'same', listed: [], state: 'checking' as const, error: '' }
  const remaining = commentDraft.unconfirmed([unknownA, unknownB], listed)
  expect(remaining.map(item => item.id)).toEqual([2])
})

test('confirm() records the server comment id on remaining outbox sends so one match never confirms two', () => {
  draft().change('same')
  const a = draft().send([])
  expect(a).not.toBeNull()
  draft().change('same')
  expect(draft().send([])).not.toBeNull()
  a!.confirm('c1')
  const after = draft()
  expect(after.outbox).toHaveLength(1)
  expect(after.outbox[0].listed).toContain('c1')
  expect(commentDraft.unconfirmed(after.outbox, listed)).toHaveLength(1)
})

test('send() assigns distinct bounded idempotency keys and flushes synchronously to sessionStorage', () => {
  draft().change('same')
  const first = draft().send([])
  expect(first).not.toBeNull()
  const rawAfterFirst = sessionStorage.getItem(key)
  expect(rawAfterFirst).not.toBeNull()
  const storedFirst = JSON.parse(rawAfterFirst!)
  expect(storedFirst.outbox).toHaveLength(1)
  expect(storedFirst.outbox[0].key).toMatch(/^[A-Za-z0-9_-]{1,128}$/)
  expect(first!.key).toBe(storedFirst.outbox[0].key)

  draft().change('same')
  const second = draft().send([])
  expect(second).not.toBeNull()
  const storedSecond = JSON.parse(sessionStorage.getItem(key)!)
  expect(storedSecond.outbox).toHaveLength(2)
  expect(second!.key).toMatch(/^[A-Za-z0-9_-]{1,128}$/)
  expect(storedSecond.outbox[1].key).not.toBe(storedFirst.outbox[0].key)
})

test('unknown send keeps the exact idempotency key across reload/retry and never leaks cannot-reach error into draft.error', () => {
  draft().change('lost reply')
  const sent = draft().send([])
  expect(sent).not.toBeNull()
  const originalKey = sent!.key
  expect(originalKey).toMatch(/^[A-Za-z0-9_-]{1,128}$/)

  sent!.unknown()
  const checking = draft()
  expect(checking.error).toBe('')
  expect(checking.outbox).toHaveLength(1)
  expect(checking.outbox[0].key).toBe(originalKey)
  expect(checking.outbox[0].state).toBe('checking')
  expect(commentDraft.sendStatus(checking.outbox[0])).toBe('checking whether this comment was saved…')

  // Retry check fails offline -> stays in outbox with same key and honest retry state, still no form error.
  const handle = checking.beginCheck(checking.outbox[0].id)
  handle.retryLater('could not confirm whether this comment was saved. check the connection and retry.')
  const retrying = draft()
  expect(retrying.error).toBe('')
  expect(retrying.outbox).toHaveLength(1)
  expect(retrying.outbox[0].key).toBe(originalKey)
  expect(retrying.outbox[0].state).toBe('retry')
  expect(commentDraft.sendStatus(retrying.outbox[0])).toContain('retry')

  // Authoritative replay confirms -> clears outbox and leaves zero error.
  retrying.beginCheck(retrying.outbox[0].id).confirm('c-saved')
  const settled = draft()
  expect(settled.outbox).toHaveLength(0)
  expect(settled.error).toBe('')
  expect(sessionStorage.getItem(key)).toBeNull()
})

test('discardText() clears only editable draft body and error while preserving pending outbox sends', () => {
  draft().change('in flight')
  const sent = draft().send([])
  expect(sent).not.toBeNull()
  const sentKey = sent!.key
  draft().change('failed draft')
  const failed = draft().send([])
  expect(failed).not.toBeNull()
  failed!.fail('fixture refused the save')
  expect(draft().body).toBe('failed draft')
  expect(draft().error).toBe('fixture refused the save')
  expect(draft().outbox).toHaveLength(1)

  draft().discardText()
  const after = draft()
  expect(after.body).toBe('')
  expect(after.error).toBe('')
  expect(after.outbox).toHaveLength(1)
  expect(after.outbox[0].key).toBe(sentKey)
  expect(after.outbox[0].body).toBe('in flight')
})

function mountCommentDraft(ticket = 'NM-1') {
  class FakeNode {}
  class FakeElement extends FakeNode {}
  class FakeIFrame extends FakeElement {}
  const view = {
    ...globalThis.window,
    Node: FakeNode,
    Element: FakeElement,
    HTMLElement: FakeElement,
    HTMLIFrameElement: FakeIFrame,
  }
  const doc = {
    nodeType: 9,
    defaultView: view,
    documentElement: null as unknown,
    addEventListener() {},
    removeEventListener() {},
  }
  const container = Object.assign(new FakeElement(), {
    nodeType: 1,
    tagName: 'DIV',
    nodeName: 'DIV',
    ownerDocument: doc,
    childNodes: [] as unknown[],
    firstChild: null,
    lastChild: null,
    addEventListener() {},
    removeEventListener() {},
    appendChild() {},
    removeChild() {},
    insertBefore() {},
  })
  doc.documentElement = container
  const restore = replaceGlobals({
    document: doc,
    Node: FakeNode,
    Element: FakeElement,
    HTMLElement: FakeElement,
    HTMLIFrameElement: FakeIFrame,
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  let api: ReturnType<typeof commentDraft.useCommentDraft> | undefined
  function Form() { api = commentDraft.useCommentDraft(ticket); return null }
  const root = createRoot(container as unknown as Element)
  try {
    act(() => { root.render(<MemoryRouter initialEntries={['/tasks']}><Form /></MemoryRouter>) })
  } catch (error) {
    restore()
    throw error
  }
  return {
    get: () => api!,
    unmount() {
      try { act(() => { root.unmount() }) } finally { restore() }
    },
  }
}

test('send() refuses dispatch, preserves text, exposes storage error, and leaves no outbox ghost when sessionStorage.setItem fails', () => {
  const entries = new Map<string, string>()
  let failSetItem = false
  Object.defineProperty(globalThis, 'sessionStorage', {
    configurable: true,
    value: {
      getItem: (k: string) => entries.get(k) ?? null,
      setItem: (k: string, v: string) => {
        if (failSetItem) throw new DOMException('QuotaExceededError', 'QuotaExceededError')
        entries.set(k, v)
      },
      removeItem: (k: string) => { entries.delete(k) },
    },
  })

  const mounted = mountCommentDraft()
  try {
    // First send succeeds and stays persisted as an existing outbox entry.
    act(() => { mounted.get().change('already in flight') })
    let existing: ReturnType<ReturnType<typeof commentDraft.useCommentDraft>['send']> = null
    act(() => { existing = mounted.get().send([]) })
    expect(existing).not.toBeNull()
    expect(mounted.get().outbox).toHaveLength(1)

    // Now sessionStorage.setItem fails permanently (quota / disabled storage).
    failSetItem = true
    act(() => { mounted.get().change('cannot persist this send') })
    let blocked: ReturnType<ReturnType<typeof commentDraft.useCommentDraft>['send']> = null
    act(() => { blocked = mounted.get().send([]) })

    // Zero dispatch eligibility: send() returns null (no send handle).
    expect(blocked).toBeNull()
    // Editable text is preserved and honest storage error is exposed.
    expect(mounted.get().body).toBe('cannot persist this send')
    expect(mounted.get().error).toMatch(/storage/i)
    // No outbox ghost in React state or in sessionStorage; prior durable send stays intact.
    expect(mounted.get().outbox).toHaveLength(1)
    expect(mounted.get().outbox[0].body).toBe('already in flight')
    const persisted = JSON.parse(entries.get(key)!)
    expect(persisted.outbox).toHaveLength(1)
    expect(persisted.outbox[0].body).toBe('already in flight')

    // Once storage becomes writable again, the preserved draft can be sent cleanly.
    failSetItem = false
    let retried: ReturnType<ReturnType<typeof commentDraft.useCommentDraft>['send']> = null
    act(() => { retried = mounted.get().send([]) })
    expect(retried).not.toBeNull()
    expect(mounted.get().body).toBe('')
    expect(mounted.get().error).toBe('')
    expect(mounted.get().outbox).toHaveLength(2)
    expect(JSON.parse(entries.get(key)!).outbox).toHaveLength(2)
  } finally {
    mounted.unmount()
  }
})

test('send() refuses dispatch when sessionStorage is unreadable or silently drops writes', () => {
  Object.defineProperty(globalThis, 'sessionStorage', {
    configurable: true,
    value: {
      getItem: () => { throw new DOMException('SecurityError', 'SecurityError') },
      setItem: () => {},
      removeItem: () => {},
    },
  })

  const mounted = mountCommentDraft('NM-2')
  try {
    act(() => { mounted.get().change('unreadable storage text') })
    let blocked: ReturnType<ReturnType<typeof commentDraft.useCommentDraft>['send']> = null
    act(() => { blocked = mounted.get().send([]) })

    expect(blocked).toBeNull()
    expect(mounted.get().body).toBe('unreadable storage text')
    expect(mounted.get().error).toMatch(/storage/i)
    expect(mounted.get().outbox).toHaveLength(0)
  } finally {
    mounted.unmount()
  }
})
