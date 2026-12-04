import assert from 'node:assert/strict'
import { test } from 'node:test'
import { intentPrefetch, lazyRoute } from '../src/intentPrefetch'

test('last observer to leave before 80 ms clears the pending timer', ({ mock }) => {
  mock.timers.enable({ apis: ['setTimeout'] })
  let starts = 0
  const observe = intentPrefetch(() => { starts++ })
  const leave = observe()
  mock.timers.tick(79)
  assert.equal(starts, 0)
  leave()
  mock.timers.tick(80)
  assert.equal(starts, 0)
})

test('hover and focus share the 80 ms deadline and leaving does not cancel started work', async ({ mock }) => {
  mock.timers.enable({ apis: ['setTimeout'] })
  const module = { Component: () => null }
  let finish!: (value: typeof module) => void
  let starts = 0
  const route = lazyRoute(() => {
    starts++
    return new Promise<typeof module>((resolve) => { finish = resolve })
  })
  const leave = route.observe()
  mock.timers.tick(30)
  const blur = route.observe()
  leave()
  mock.timers.tick(49)
  assert.equal(starts, 0)
  mock.timers.tick(1)
  assert.equal(starts, 1)
  const navigation = route.load()
  blur()
  finish(module)
  assert.equal(await navigation, module)
  const unmount = route.observe()
  mock.timers.tick(80)
  unmount()
  assert.equal(route.load(), navigation)
  assert.equal(starts, 1)
})

test('speculative rejection is handled and the next load can retry', async ({ mock }) => {
  mock.timers.enable({ apis: ['setTimeout'] })
  let starts = 0
  const route = lazyRoute(async () => {
    if (++starts === 1) throw new Error('offline')
    return 'module'
  })
  const leave = route.observe()
  mock.timers.tick(80)
  leave()
  // Give the speculative rejection a full turn; an unhandled rejection fails the test runner.
  await new Promise<void>((resolve) => setImmediate(resolve))
  assert.equal(await route.load(), 'module')
  assert.equal(starts, 2)
})
