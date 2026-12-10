import { beforeAll, beforeEach, expect, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router'
import type { Comment } from '../src/pages/tasksApi'
import { useGlobals } from './globals'

// The module listens for page unload when it loads.
useGlobals({ window: { addEventListener() {}, removeEventListener() {}, clearTimeout() {}, setTimeout() {} } })
let useCommentDraft: typeof import('../src/pages/commentDraft').useCommentDraft
beforeAll(async () => { ({ useCommentDraft } = await import('../src/pages/commentDraft')) })
const key = 'nm:task:["/tasks","comment:NM-1"]'
beforeEach(() => {
  const entries = new Map<string, string>()
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: (key: string) => entries.get(key) ?? null, setItem: entries.set.bind(entries), removeItem: entries.delete.bind(entries),
  } })
})

// One render of the form's draft; with no open form, every change lands in sessionStorage.
function draft() {
  let api: ReturnType<typeof useCommentDraft> | undefined
  function Form() { api = useCommentDraft('NM-1'); return null }
  renderToStaticMarkup(<MemoryRouter initialEntries={['/tasks']}><Form /></MemoryRouter>)
  return api!
}
const author = { name: 'fixture', login: null }
const listed = [{ id: 'c1', body: 'same', author, created_at: '2026-01-01T00:00:00Z' } as Comment]

test('one listed comment confirms exactly one of two sends with the same text', () => {
  draft().change('same')
  const a = draft().send([])
  draft().change('same')
  const b = draft().send([])
  // A gets no answer and the list confirms it while B still sends; then B also gets no answer.
  a.unknown('network')
  draft().reconcile(listed)
  b.unknown('network')
  draft().reconcile(listed)
  const after = draft()
  expect({ body: after.body, outbox: after.outbox.length }).toEqual({ body: 'same', outbox: 0 })
  expect(JSON.parse(sessionStorage.getItem(key)!).error).toBe('a comment was not saved. its text is back in the box.')
})
