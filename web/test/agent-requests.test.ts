import { afterEach, expect, test } from 'bun:test'
import { MainRefusal, readRequestInboxDetail, readRequests } from '../src/pages/agentMainApi'

const realFetch = globalThis.fetch
afterEach(() => { globalThis.fetch = realFetch })

const id = 'a'.repeat(32)
const signal = new AbortController().signal

const inboxItem = {
  id,
  origin: 'relay' as const,
  sender: 'desk/p_other/worker',
  kind: 'question' as const,
  title: 'deploy this slice?',
  created_at: '2026-12-19T08:00:00+00:00',
  updated_at: '2026-12-19T08:00:00+00:00',
  status: 'new' as const,
  authority: 'information' as const,
  has_body: true,
}

const attentionItem = {
  id: 'att-1',
  kind: 'decision' as const,
  title: 'choose backup window',
  requires_action: true,
  session_id: 's1',
  created_at: '2026-12-19T08:00:00+00:00',
  updated_at: '2026-12-19T08:00:00+00:00',
}

function respond(body: unknown, status = 200, check?: (path: string, init: RequestInit) => void) {
  globalThis.fetch = (async (path: string, init: RequestInit) => {
    check?.(path, init)
    return Response.json(body, { status })
  }) as typeof fetch
}

test('readRequests validates overview payload and uses no-store', async () => {
  const payload = { project_id: 'p_1', inbox: [inboxItem], attention: [attentionItem] }
  respond(payload, 200, (path, init) => {
    expect(path).toBe('/agent/api/requests')
    expect(init.cache).toBe('no-store')
  })
  expect(await readRequests(signal)).toEqual(payload)
})

test('readRequests maps typed 503 refusals to MainRefusal', async () => {
  respond({ code: 'requests_unsupported', detail: 'this engine cannot show requests.', retryable: false }, 503)
  let caught: unknown
  try { await readRequests(signal) } catch (error) { caught = error }
  expect(caught).toBeInstanceOf(MainRefusal)
  expect(caught).toMatchObject({ status: 503, code: 'requests_unsupported', retryable: false, message: 'this engine cannot show requests.' })
})

test('readRequests rejects malformed origin, authority, or attention kind', async () => {
  for (const bad of [
    { project_id: 'p_1', inbox: [{ ...inboxItem, origin: 'local' }], attention: [] },
    { project_id: 'p_1', inbox: [{ ...inboxItem, authority: 'admin' }], attention: [] },
    { project_id: 'p_1', inbox: [], attention: [{ ...attentionItem, kind: 'bogus' }] },
  ]) {
    respond(bad, 200)
    await expect(readRequests(signal)).rejects.toThrow()
  }
})

test('readRequestInboxDetail validates body, truncated flag, and matching id', async () => {
  const detail = { ...inboxItem, body: '<script>alert(1)</script>', truncated: false }
  respond(detail, 200, (path) => expect(path).toBe(`/agent/api/requests/inbox/${id}`))
  expect(await readRequestInboxDetail(id, signal)).toEqual(detail)

  respond({ ...detail, id: 'b'.repeat(32) }, 200)
  await expect(readRequestInboxDetail(id, signal)).rejects.toThrow()
})
