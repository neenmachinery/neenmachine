import { expect, test } from 'bun:test'

// closeOnOutsidePress listens on window: a plain EventTarget stands in for it.
const target = new EventTarget()
;(globalThis as { window?: unknown }).window = target
const { closeOnOutsidePress } = await import('../src/ui')

const fire = (type: string, eventTarget: unknown = null) => {
  const event = new Event(type, { cancelable: true })
  if (eventTarget) Object.defineProperty(event, 'target', { value: eventTarget })
  target.dispatchEvent(event)
  return event.defaultPrevented
}
const menu = { contains: () => false } as unknown as Node

test('an outside press closes the menu and swallows only the next click', () => {
  let closed = 0
  const release = closeOnOutsidePress(() => menu, () => closed++)
  expect(fire('pointerdown')).toBe(false)
  expect(closed).toBe(1)
  expect(fire('click')).toBe(true)
  expect(fire('click')).toBe(false)
  release()
  fire('pointerdown')
  expect(closed).toBe(1)
})

test('a pointercancel (a scroll) disarms the swallow', () => {
  const release = closeOnOutsidePress(() => menu, () => {})
  fire('pointerdown')
  release()
  fire('pointercancel')
  expect(fire('click')).toBe(false)
})

test('a modal over the menu closes it on focus, and its presses and clicks are its own', () => {
  let closed = 0
  const modal = { contains: () => false }
  const inModal = { closest: (selector: string) => (selector === '.dialog[data-open]' ? modal : null) }
  const release = closeOnOutsidePress(() => menu, () => closed++)
  expect(fire('pointerdown', inModal)).toBe(false)
  expect(closed).toBe(0)
  expect(fire('click', inModal)).toBe(false)
  fire('focusin', inModal)
  expect(closed).toBe(1)
  release()
})
