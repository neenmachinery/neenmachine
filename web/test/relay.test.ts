import { expect, test } from 'bun:test'
import { conversations, type Message } from '../src/pages/relayConversations'
import { mergeFirst, startPolling, validPage } from '../src/pages/relay'

const page = (ids: string[], next_cursor: string | null) => ({ items: ids.map(id => ({ id })), next_cursor })
const wait = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

test('startPolling never overlaps runs, and now() during a run queues one run after it', async () => {
  let active = 0
  let most = 0
  let runs = 0
  // A long interval, so every run after the first comes from now().
  const poll = startPolling(async () => {
    runs++
    active++
    most = Math.max(most, active)
    await wait(30)
    active--
  }, 10_000)
  try {
    poll.now()
    poll.now()
    await wait(100)
  } finally {
    poll.stop()
  }
  expect(most).toBe(1)
  // The first run, then one queued run for both now() calls.
  expect(runs).toBe(2)
})

test('startPolling keeps polling after a failed run, and stop() ends it', async () => {
  let runs = 0
  const poll = startPolling(async () => {
    runs++
    throw new Error('down')
  }, 5)
  try {
    await wait(50)
  } finally {
    poll.stop()
  }
  expect(runs).toBeGreaterThan(2)
  const stopped = runs
  await wait(30)
  expect(runs).toBe(stopped)
})

test('mergeFirst keeps loaded older rows behind a fresh first page, and drops them when it cannot connect', () => {
  const loaded = page(['d', 'c', 'b', 'a'], 'cur-a')
  expect(mergeFirst(page(['e', 'd', 'c'], 'cur-c'), loaded)).toEqual(page(['e', 'd', 'c', 'b', 'a'], 'cur-a'))
  expect(mergeFirst(page(['g', 'f'], 'cur-f'), loaded)).toEqual(page(['g', 'f'], 'cur-f'))
  expect(mergeFirst(page(['e', 'd'], null), loaded)).toEqual(page(['e', 'd'], null))
})

test('validPage checks items and the cursor', () => {
  const valid = validPage(item => typeof item?.id === 'string')
  expect(valid(page(['a'], null))).toBe(true)
  expect(valid(page(['a'], 'next'))).toBe(true)
  expect(valid({ items: [{ id: 1 }], next_cursor: null })).toBe(false)
  expect(valid({ items: [], next_cursor: '' })).toBe(false)
  expect(valid({ detail: 'forbidden' })).toBe(false)
})

const message = (id: string, from: string, to: string, minute: number, replyTo: string | null = null): Message => ({
  id, from, to, title: id, body: '', kind: replyTo ? 'reply' : 'info', in_reply_to: replyTo,
  from_session_id: 'a'.repeat(32), to_session_id: 'b'.repeat(32), delivery_state: 'pending import', acknowledged_at: null,
  created_at: `2026-12-02T00:0${minute}:00Z`, expires_at: '2026-12-03T00:00:00Z',
})

test('relay pair mapping keeps reverse replies together across pages without merging lookalike agents', () => {
  const a = 'desk/project-a/phoebe'
  const b = 'laptop/project-b/laptop'
  const other = 'other-desk/project-a/phoebe'
  const first = [message('reply', b, a, 4, 'start'), message('lookalike', other, b, 3), message('later tie', a, b, 2)]
  const older = [message('earlier tie', b, a, 2), message('start', a, b, 1)]
  const [pair, separate] = conversations([...first, first[0], ...older])
  expect([pair.latest.title, separate.latest.title]).toEqual(['reply', 'lookalike'])
  expect(pair.label).toBe('phoebe (desk) ↔ laptop')
  expect(separate.label).toBe('laptop ↔ phoebe (other-desk)')
  expect(separate.id).not.toBe(pair.id)
  expect(conversations(older)[0].id).toBe(pair.id)
  expect(pair.bubbles.map(({ message, sender, side }) => [message.id, sender, side])).toEqual([
    ['start', 'phoebe (desk)', 'left'], ['earlier tie', 'laptop', 'right'],
    ['later tie', 'phoebe (desk)', 'left'], ['reply', 'laptop', 'right'],
  ])
})

test('opposite directions with different projects share one chronological conversation', () => {
  const received = message('start', 'air/p_client/relay', 'mini/p_server/mini', 1)
  const sent = message('reply', 'mini/p_reply/mini', 'air/p_other/relay', 2, received.id)
  const chats = conversations([sent, received])
  expect(chats).toHaveLength(1)
  expect(chats[0].bubbles.map(({ message, side }) => [message.id, side])).toEqual([
    ['start', 'left'], ['reply', 'right'],
  ])
  expect(conversations([received])[0].id).toBe(chats[0].id)
  expect(conversations([sent])[0].id).toBe(chats[0].id)
})

test('relay endpoint labels fall back to known names without showing projects', () => {
  const [chat] = conversations([message('fallback', 'desk/private-project/', '/private-project/relay', 1)])
  expect(chat.label).toBe('relay ↔ desk')
  expect(chat.bubbles[0].sender).toBe('desk')
})
