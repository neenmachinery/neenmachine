import { afterEach, expect, test } from 'bun:test'
import { holdAccounts, preloadAccounts } from '../src/pages/agentApi'

const realFetch = globalThis.fetch
// A failed assertion still releases its holds, so the next test can preload.
const holds: ReturnType<typeof holdAccounts>[] = []
afterEach(() => {
  globalThis.fetch = realFetch
  holds.splice(0).forEach((hold) => hold.release())
})
const hold = () => { const held = holdAccounts(); holds.push(held); return held }

const accounts = (conversation: string | null) => ({ resident_conversation_id: conversation, accounts: [], providers: [] })
// Each fetch answers with the next reply: a body, or a failed response.
function serve(...replies: (ReturnType<typeof accounts> | 'down')[]) {
  const calls: AbortSignal[] = []
  globalThis.fetch = (async (_input: RequestInfo | URL, init?: RequestInit) => {
    calls.push(init!.signal!)
    const reply = replies[Math.min(calls.length, replies.length) - 1]
    return reply === 'down' ? Response.json({ detail: 'engine unavailable' }, { status: 503 }) : Response.json(reply)
  }) as typeof fetch
  return calls
}
const signal = () => new AbortController().signal

test('the loader read is taken once by the next account control, and none starts while one is mounted', async () => {
  const calls = serve(accounts('c1'))
  preloadAccounts(signal())
  const first = hold()
  preloadAccounts(signal())
  expect(calls.length).toBe(1)
  expect(await first.read('c1', signal())).toEqual(accounts('c1'))
  expect(calls.length).toBe(1)
  await first.read('c1', signal())
  expect(calls.length).toBe(2)
})

test('a held read that failed is read again', async () => {
  const calls = serve('down', accounts('c1'))
  preloadAccounts(signal())
  const held = hold()
  expect(await held.read('c1', signal())).toEqual(accounts('c1'))
  expect(calls.length).toBe(2)
})

test('a held read for another conversation is read again', async () => {
  const calls = serve(accounts(null), accounts('c1'))
  preloadAccounts(signal())
  const held = hold()
  expect(await held.read('c1', signal())).toEqual(accounts('c1'))
  expect(calls.length).toBe(2)
})

test('a newer navigation replaces an unclaimed read, and an aborted one drops it', async () => {
  const calls = serve(accounts('c1'))
  preloadAccounts(signal())
  preloadAccounts(signal())
  expect(calls.length).toBe(2)
  expect(calls[0].aborted).toBe(true)
  const navigation = new AbortController()
  preloadAccounts(navigation.signal)
  navigation.abort()
  expect(calls[2].aborted).toBe(true)
  const held = hold()
  await held.read('c1', signal())
  expect(calls.length).toBe(4)
})
