import { expect, test } from 'bun:test'
import { hostEvent, hostLine } from '../src/pages/hostEvent'

const stored = (kind: string, payload: unknown) => `host event ${kind}: ${JSON.stringify({ kind, payload })}`

test('a watch hit reads as its watcher and event title; the payload stays whole', () => {
  const payload = { event: { id: 7, title: 'doctor passes again', source: 'neenmachine' }, watcher: { id: 2, name: 'failure-alerts' }, judge: null }
  const event = hostEvent(stored('watch_hit', payload))
  expect(event?.line).toBe('watcher failure-alerts: doctor passes again')
  expect(JSON.parse(event!.payload)).toEqual(payload)
})

test('the reply reminder and unknown kinds get a short line', () => {
  expect(hostEvent(stored('host_notice', { event_id: 'e1', notice: 'x' }))?.line).toBe('reminder: the last text turn sent no message')
  expect(hostEvent(stored('personal_reminder', {}))?.line).toBe('personal reminder')
})

test('anything that is not exactly a stored host event stays ordinary text', () => {
  for (const text of [
    'host event watch_hit: not json',
    'host event watch_hit: {"kind":"other","payload":{}}',
    'host event watch_hit: {"kind":"watch_hit","payload":[]}',
    'host event Watch: {"kind":"Watch","payload":{}}',
    'please say host event watch_hit: {"kind":"watch_hit","payload":{}}',
  ]) expect(hostEvent(text)).toBeNull()
})

test('hostile titles are cut short and never multi-line', () => {
  const event = hostEvent(stored('watch_hit', { event: { title: `a\n\nb ${'x'.repeat(500)}` }, watcher: { name: 7 } }))
  expect(event?.line.startsWith('watcher: a b x')).toBe(true)
  expect(event!.line.length).toBeLessThanOrEqual('watcher: '.length + 120)
})

test('a cut-short or whole host event has one safe line; other text has none', () => {
  const whole = stored('watch_hit', { event: { title: 'doctor fails' }, watcher: { name: 'failure-alerts' } })
  expect(hostLine(whole)).toBe('watcher failure-alerts: doctor fails')
  expect(hostLine(whole.slice(0, 40))).toBe('watcher')
  expect(hostLine(stored('host_notice', {}).slice(0, 30))).toBe('reminder: the last text turn sent no message')
  expect(hostLine('hello host event watch_hit: {')).toBeNull()
})
