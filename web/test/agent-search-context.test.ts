import { afterEach, expect, test } from 'bun:test'
import { readSearchContext } from '../src/pages/agentMainApi'

const realFetch = globalThis.fetch
afterEach(() => { globalThis.fetch = realFetch })

const signal = new AbortController().signal
const target = { id: 'older-hit', role: 'assistant', text: 'the matching message', tool: null, delivery_id: null, state: null }

function respond(body: unknown, check?: (path: string, init: RequestInit) => void) {
  globalThis.fetch = (async (path: string, init: RequestInit) => {
    check?.(path, init)
    return Response.json(body)
  }) as typeof fetch
}

test('loads a search hit with surrounding messages from the context endpoint', async () => {
  const body = { target_id: target.id, messages: [
    { ...target, id: 'before', role: 'user', text: 'earlier' }, target,
    { ...target, id: 'after', text: 'later' },
  ], has_before: true, has_after: false }
  respond(body, (path, init) => {
    expect(path).toBe('/agent/api/main/search/older-hit/context')
    expect(init.cache).toBe('no-store')
  })
  expect(await readSearchContext(target.id, signal)).toEqual(body)
})

test('rejects a context that does not contain the selected message', async () => {
  respond({ target_id: target.id, messages: [{ ...target, id: 'another' }], has_before: false, has_after: false })
  await expect(readSearchContext(target.id, signal)).rejects.toThrow()
})

test('rejects a context with invalid boundary flags', async () => {
  respond({ target_id: target.id, messages: [target], has_before: 'no', has_after: false })
  await expect(readSearchContext(target.id, signal)).rejects.toThrow()
})
