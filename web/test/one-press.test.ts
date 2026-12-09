import { afterEach, expect, test } from 'bun:test'
import { actsOnOnePress } from '../src/onePress'

// A press is a pointerdown on `on` at `at` ms, then (unless `on` is disabled or elsewhere) a click on it. A key is a
// click with detail 0 and no pointerdown. The rows count how many clicks act (reach the button's own handlers).
// The fake DOM runs the window's capture listeners, then the button's own, as a browser does.
type Listener = (event: object) => void
type Target = { disabled: boolean; listeners: Listener[]; contains: (node: unknown) => boolean }
const windowListeners = new Map<string, Set<Listener>>()
Object.defineProperty(globalThis, 'window', { configurable: true, value: {
  addEventListener: (type: string, listener: Listener) => windowListeners.set(type, (windowListeners.get(type) ?? new Set()).add(listener)),
  removeEventListener: (type: string, listener: Listener) => windowListeners.get(type)?.delete(listener),
} })

function button(): Target {
  const target: Target = { disabled: false, listeners: [], contains: node => node === target }
  Object.assign(target, {
    addEventListener: (_: string, listener: Listener) => target.listeners.push(listener.bind(target)),
    removeEventListener: () => { target.listeners = [] },
  })
  return target
}
const cleanups: (() => void)[] = []
afterEach(() => cleanups.splice(0).forEach(cleanup => cleanup()))

type On = 'a' | 'b'
type Step = { down?: On | 'elsewhere'; click?: On | 'elsewhere'; at: number; detail?: number; disable?: boolean; enable?: boolean }
const press = (on: On, at: number): Step => ({ down: on, click: on, at })
const key = (on: On, at: number): Step => ({ click: on, at, detail: 0 })

// Event time only grows: each row starts long after the one before.
let clock = 0
function acts(steps: Step[]) {
  clock += 100_000
  const a = button()
  const b = button()
  for (const target of [a, b]) cleanups.push(actsOnOnePress(target as unknown as HTMLButtonElement)!)
  const targets = { a, b, elsewhere: button() }
  let count = 0
  for (const step of steps) {
    if (step.disable) a.disabled = true
    if (step.enable) a.disabled = false
    const noop = () => {}
    if (step.down) for (const listener of windowListeners.get('pointerdown') ?? []) listener({ target: targets[step.down], timeStamp: clock + step.at, preventDefault: noop, stopPropagation: noop })
    // A browser fires no click on a disabled button.
    const clicked = step.click && targets[step.click]
    if (!clicked || clicked.disabled) continue
    let stopped = false
    const event = { target: clicked, detail: step.detail ?? 1, timeStamp: clock + step.at, preventDefault: noop, stopImmediatePropagation: () => { stopped = true } }
    for (const listener of [...windowListeners.get('click') ?? [], ...clicked.listeners]) if (!stopped) listener(event)
    if (!stopped && clicked !== targets.elsewhere) count += 1
  }
  return count
}

test.each<[string, Step[], number]>([
  ['two presses 60 ms apart', [press('a', 1000), press('a', 1060)], 1],
  ['two presses 299 ms apart', [press('a', 1000), press('a', 1299)], 1],
  // A slow double click: macOS accepts up to 500 ms.
  ['two presses 350 ms apart', [press('a', 1000), press('a', 1350)], 1],
  ['two presses 450 ms apart', [press('a', 1000), press('a', 1450)], 1],
  ['two presses 550 ms apart', [press('a', 1000), press('a', 1550)], 2],
  // The first press changed what is under the pointer: a list refetched and another row's restore moved there.
  ['a double press whose second press lands on another write button', [press('a', 1000), press('b', 1100)], 1],
  ['a press that starts elsewhere', [{ down: 'elsewhere', click: 'a', at: 1000 }], 0],
  ['a press elsewhere between two presses', [press('a', 1000), { down: 'elsewhere', at: 1100 }, press('a', 1200)], 2],
  ['a press on the disabled button, then on the enabled one', [{ ...press('a', 1000), disable: true }, { ...press('a', 1100), enable: true }], 1],
  // Enter pressed twice while the dialog closes, its focus still on a write button.
  ['two keys 30 ms apart', [key('a', 1000), key('a', 1030)], 1],
  ['two keys 150 ms apart', [key('a', 1000), key('a', 1150)], 1],
  ['two keys 600 ms apart', [key('a', 1000), key('a', 1600)], 2],
  ['a press, then a key on another write button 200 ms later', [press('a', 1000), key('b', 1200)], 1],
  ['a press, a press elsewhere, then a key 200 ms later', [press('a', 1000), { down: 'elsewhere', at: 1100 }, key('a', 1200)], 1],
  ['a key, then a press 200 ms later', [key('a', 1000), press('a', 1200)], 1],
  // Some assistive tech clicks with a detail but no pointerdown: it acts like a key, never swallowed for good.
  ['a click with no pointerdown', [{ click: 'a', at: 1000 }], 1],
  ['two clicks with no pointerdown 100 ms apart', [{ click: 'a', at: 1000 }, { click: 'a', at: 1100 }], 1],
  ['a click with no pointerdown after a click elsewhere', [{ down: 'elsewhere', click: 'elsewhere', at: 1000 }, { click: 'a', at: 2000 }], 1],
])('%s', (_, steps, expected) => {
  expect(acts(steps)).toBe(expected)
})
