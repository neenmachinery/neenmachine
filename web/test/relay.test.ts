import { afterEach, expect, test } from 'bun:test'
import { mergeMessages, type Message } from '../src/pages/relayConversations'
import { denied, issueToken, readPage, revokeCredential } from '../src/pages/relayApi'
import { UnknownWrite } from '../src/api'

const id = (n: number) => n.toString(16).padStart(32, '0')
const a = 'desk/project-a/phoebe'
const b = 'laptop/project-b/laptop'
const message = (n: number, time: number, from = a, to = b): Message => ({
  id: id(n), from, to, title: `message ${n}`, body: '', kind: 'info', in_reply_to: null,
  from_session_id: id(1), to_session_id: id(2), delivery_state: 'pending import', acknowledged_at: null,
  created_at: new Date(time).toISOString(), expires_at: new Date(1000).toISOString(),
})

test('out-of-order deltas and duplicate pages preserve stable pair and unaffected row objects', () => {
  const first = message(1, 2)
  const reply = message(2, 3, b, 'desk/another-project/phoebe')
  const lookalike = message(3, 4, 'other-desk/project-a/phoebe', b)
  const head = mergeMessages(undefined, [reply, lookalike, first], false, 0)
  const [other, pair] = head.pairs
  expect(pair.label).toBe('phoebe (desk) ↔ laptop')
  expect(other.label).toBe('laptop ↔ phoebe (other-desk)')
  const older = message(4, 1, b, a)
  const ack: Message = { ...reply, acknowledged_at: reply.created_at, delivery_state: 'acknowledged' }
  const next = mergeMessages(head, [older, ack, reply, older, first], false, 0)
  expect(next.pairs[0]).toBe(other)
  expect(next.pairs[1].id).toBe(pair.id)
  expect(next.pairs[1].bubbles.map(bubble => bubble.message)).toEqual([older, first, ack])
  expect(next.pairs[1].bubbles[1]).toBe(pair.bubbles[0])
  expect(mergeMessages(next, [reply], false, 0)).toBe(next)
  expect(mergeMessages(next, [reply], true, 0).pairs).toHaveLength(1)
  expect(mergeMessages(next, [], false, 1000).pairs).toEqual([])
})

const fetchBefore = globalThis.fetch
afterEach(() => { globalThis.fetch = fetchBefore })
function respond(body: unknown, status = 200, check?: (path: string, init: RequestInit) => void) {
  globalThis.fetch = (async (path: string, init: RequestInit) => {
    check?.(path, init)
    return Response.json(body, { status })
  }) as typeof fetch
}
const token = { id: id(1), created_at: new Date(0).toISOString(), expires_at: new Date(1000).toISOString(), token: 'A'.repeat(43) }
const signal = new AbortController().signal

test('rejects malformed/moving-forward cursor and projects only enrollment metadata from reads', async () => {
  respond({ items: [token], next_cursor: '9' })
  const page = await readPage('enrollment-tokens', '10', signal)
  expect(page.items[0]).toEqual({ id: token.id, created_at: token.created_at, expires_at: token.expires_at })
  await expect(readPage('enrollment-tokens', '9', signal)).rejects.toThrow('unexpected response')
  await expect(readPage('enrollment-tokens', '10&limit=999', signal)).rejects.toThrow('invalid relay cursor')
})

test('validates one-time tokens without leaking malformed values; writes are same-origin and non-cacheable', async () => {
  respond(token, 201, (path, init) => {
    expect(path).toBe('/relay/api/admin/enrollment-tokens')
    expect(init).toEqual({ method: 'POST', cache: 'no-store', mode: 'same-origin', redirect: 'error', referrerPolicy: 'origin' })
  })
  expect(await issueToken()).toEqual(token)
  respond({ ...token, token: "unsafe'" }, 201)
  await expect(issueToken()).rejects.toBeInstanceOf(UnknownWrite)
})

test('revoke cannot escape the admin path and requires explicit success; a lost response is not a refusal', async () => {
  let calls = 0
  respond({}, 403, () => calls++)
  expect(() => revokeCredential('machines', '../machines/other')).toThrow('invalid credential id')
  expect(calls).toBe(0)
  expect(await revokeCredential('machines', id(2)).catch(denied)).toBe(true)
  respond({}, 409)
  await expect(revokeCredential('machines', id(2))).rejects.toMatchObject({ status: 409 })
  for (const status of [200, 408, 500]) {
    respond({}, status)
    await expect(revokeCredential('machines', id(2))).rejects.toBeInstanceOf(UnknownWrite)
  }
  respond({ ok: true }, 200, (path, init) => {
    expect(path).toBe(`/relay/api/admin/machines/${id(2)}`)
    expect(init.method).toBe('DELETE')
  })
  expect(await revokeCredential('machines', id(2))).toEqual({ ok: true })
})
