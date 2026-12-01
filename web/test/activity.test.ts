import { expect, test } from 'bun:test'
import { mergeNewest } from '../src/pages/activity'

const event = (id: number, minute: number) => ({
  id, source: 'github' as const, kind: 'push', title: `e${id}`, url: null, scope: null, actor: null,
  occurred_at: `2026-12-01T10:${String(minute).padStart(2, '0')}:00Z`,
})
const ids = (page: { events: { id: number }[] }) => page.events.map(({ id }) => id)

test('mergeNewest puts new rows in front and keeps the older loaded rows', () => {
  const loaded = { events: [event(5, 50), event(4, 40), event(3, 30), event(2, 20)], next: '2' }
  const fresh = { events: [event(6, 55), event(5, 50), event(4, 40)], next: '4' }
  expect(mergeNewest(fresh, loaded)).toEqual({ events: [...fresh.events, event(3, 30), event(2, 20)], next: '2' })
})

test('mergeNewest drops loaded rows it cannot connect to, and takes a complete fresh page as is', () => {
  const loaded = { events: [event(2, 20), event(1, 10)], next: '1' }
  // More new events than one page: the rows between are unknown, so the older ones go.
  expect(ids(mergeNewest({ events: [event(9, 59), event(8, 58)], next: '8' }, loaded))).toEqual([9, 8])
  expect(mergeNewest({ events: [event(3, 30), event(2, 20), event(1, 10)], next: null }, loaded).next).toBeNull()
})
