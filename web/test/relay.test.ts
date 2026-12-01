import { expect, test } from 'bun:test'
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
