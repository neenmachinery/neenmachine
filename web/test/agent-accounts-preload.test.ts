import { afterEach, expect, test } from 'bun:test'
import { holdAccounts, preloadAccounts } from '../src/pages/agentApi'

const realFetch = globalThis.fetch
afterEach(() => { globalThis.fetch = realFetch })

const body = { resident_conversation_id: null, accounts: [], providers: [] }
function countFetches() {
  const calls: AbortSignal[] = []
  globalThis.fetch = (async (_input: RequestInfo | URL, init?: RequestInit) => {
    calls.push(init!.signal!)
    return Response.json(body)
  }) as typeof fetch
  return calls
}

test('the loader read is taken once by the next account control, and none starts while one is mounted', async () => {
  const calls = countFetches()
  preloadAccounts(new AbortController().signal)
  preloadAccounts(new AbortController().signal)
  expect(calls.length).toBe(1)
  const first = holdAccounts()
  expect(await first.hit!.promise).toEqual(body)
  preloadAccounts(new AbortController().signal)
  expect(calls.length).toBe(1)
  const second = holdAccounts()
  expect(second.hit).toBeUndefined()
  first.release()
  second.release()
})

test('an aborted navigation drops and aborts its unclaimed read', () => {
  const calls = countFetches()
  const navigation = new AbortController()
  preloadAccounts(navigation.signal)
  expect(calls.length).toBe(1)
  navigation.abort()
  expect(calls[0].aborted).toBe(true)
  const { hit, release } = holdAccounts()
  release()
  expect(hit).toBeUndefined()
})
