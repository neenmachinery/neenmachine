import { afterEach, beforeEach, expect, test } from 'bun:test'
import { MutationObserver, QueryClient } from '@tanstack/react-query'
import type { PageNote } from '../src/pages/pagesApi'
import { noteDraft, noteWrites, setNoteDraft, type NoteWrite, type ShownNote } from '../src/pages/pagesQuery'

const page = 'p1'
const key = ['page-notes', page]
const note = (id: number, status: 'open' | 'resolved' = 'open'): PageNote => ({
  id, page_id: page, version: 1, section: null, media: null, at: null, body: `note ${id}`, author: null, created_at: '2026-12-09T00:00:00Z',
  status, resolved_at: status === 'resolved' ? '2026-12-09T00:00:00Z' : null, resolved_by: null, resolved_version: null,
})

let onLine: PropertyDescriptor | undefined
beforeEach(() => {
  onLine = Object.getOwnPropertyDescriptor(navigator, 'onLine')
  Object.defineProperty(navigator, 'onLine', { configurable: true, value: true })
  setNoteDraft(page, { text: '', error: '' })
})
afterEach(() => {
  if (onLine) Object.defineProperty(navigator, 'onLine', onLine)
  else Reflect.deleteProperty(navigator, 'onLine')
})

// A server that answers every request with `status` and `body`; the list read after a write fails, so the cache
// shows only what the write itself left.
function serve(status: number, body: unknown, gate: Promise<unknown> = Promise.resolve()) {
  globalThis.fetch = (async (_input: string, init?: RequestInit) => {
    if (!init?.method) return new Response('down', { status: 503 })
    await gate
    return status === 204 ? new Response(null, { status }) : Response.json(body, { status })
  }) as unknown as typeof fetch
}

function setup(notes: PageNote[]) {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } })
  client.setQueryData<ShownNote[]>(key, notes)
  const write = (change: NoteWrite) => new MutationObserver(client, noteWrites(client, page)).mutate(change).catch(() => {})
  return { client, write, shown: () => client.getQueryData<ShownNote[]>(key)!.map(row => `${row.id} ${row.status}`) }
}

test('a refused add leaves the list as it was and puts its text back before what was typed meanwhile', async () => {
  let answer = () => {}
  serve(409, { detail: 'this page has 500 notes; resolve and delete some first' }, new Promise<void>(resolve => { answer = resolve }))
  const { write, shown } = setup([note(1)])
  const sent = write({ add: { body: 'first', anchor: { section: 's', media: null }, version: 1 } })
  for (let tries = 0; shown().length < 2 && tries < 1000; tries++) await new Promise(resolve => setTimeout(resolve, 1))
  expect(shown()[0]).toMatch(/^-\d+ open$/)
  setNoteDraft(page, { text: 'second', error: '' })
  answer()
  await sent
  expect(shown()).toEqual(['1 open'])
  expect(noteDraft(page)).toEqual({ text: 'first\n\nsecond', error: 'not saved: this page has 500 notes; resolve and delete some first.' })
})

test('a saved add replaces its pending row with the server note', async () => {
  serve(201, note(7))
  const { write, shown } = setup([note(1)])
  await write({ add: { body: 'note 7', anchor: { section: null, media: null }, version: 1 } })
  expect(shown()).toEqual(['7 open', '1 open'])
  expect(noteDraft(page).text).toBe('')
})

test('a failed resolve puts only that note back; one deleted meanwhile leaves the list', async () => {
  serve(500, {})
  const { write, shown } = setup([note(2), note(1, 'resolved')])
  await write({ resolve: note(2), resolved: true })
  expect(shown()).toEqual(['2 open', '1 resolved'])
  serve(404, { detail: 'Note not found' })
  await write({ resolve: note(1, 'resolved'), resolved: false })
  expect(shown()).toEqual(['2 open'])
})

test('a delete waits for the server; one already deleted is gone all the same; a failed one keeps its row', async () => {
  serve(500, {})
  const { write, shown } = setup([note(2), note(1)])
  await write({ remove: note(2) })
  expect(shown()).toEqual(['2 open', '1 open'])
  serve(404, { detail: 'Note not found' })
  await write({ remove: note(2) })
  expect(shown()).toEqual(['1 open'])
})
