import { afterEach, expect, test } from 'bun:test'
import { actsOnOnePress } from '../src/onePress'

// A press is a pointerdown on `on` at `at` ms, then (unless `on` is disabled or elsewhere) a click on `at`. The rows
// count how many presses act (the click reaches the button's own handlers).
type Target = { disabled: boolean; click?: (event: object) => void; contains: (node: unknown) => boolean }
const pointerdown = new Set<(event: object) => void>()
Object.defineProperty(globalThis, 'window', { configurable: true, value: {
  addEventListener: (_: string, listener: (event: object) => void) => pointerdown.add(listener),
  removeEventListener: (_: string, listener: (event: object) => void) => pointerdown.delete(listener),
} })

function button(): Target {
  const target: Target = { disabled: false, contains: node => node === target }
  Object.assign(target, { addEventListener: (_: string, listener: (event: object) => void) => { target.click = listener.bind(target) }, removeEventListener: () => {} })
  return target
}
const cleanups: (() => void)[] = []
afterEach(() => cleanups.splice(0).forEach(cleanup => cleanup()))

type Step = { down?: 'a' | 'b' | 'elsewhere'; click?: 'a' | 'b'; at: number; detail?: number; disable?: boolean; enable?: boolean }
const press = (on: 'a' | 'b', at: number): Step => ({ down: on, click: on, at })

// Event time only grows: each row starts long after the one before.
let clock = 0
function acts(steps: Step[]) {
  clock += 100_000
  const a = button()
  const b = button()
  for (const target of [a, b]) cleanups.push(actsOnOnePress(target as unknown as HTMLButtonElement)!)
  const targets = { a, b, elsewhere: { disabled: false } }
  let count = 0
  for (const step of steps) {
    if (step.disable) a.disabled = true
    if (step.enable) a.disabled = false
    const noop = () => {}
    if (step.down) for (const listener of pointerdown) listener({ target: targets[step.down], timeStamp: clock + step.at, preventDefault: noop, stopPropagation: noop })
    // A browser fires no click on a disabled button.
    const clicked = step.click && targets[step.click]
    if (!clicked || clicked.disabled) continue
    let stopped = false
    clicked.click!({ detail: step.detail ?? 1, timeStamp: clock + step.at, preventDefault: noop, stopImmediatePropagation: () => { stopped = true } })
    if (!stopped) count += 1
  }
  return count
}

test.each<[string, Step[], number]>([
  ['two presses 60 ms apart', [press('a', 1000), press('a', 1060)], 1],
  ['two presses 120 ms apart', [press('a', 1000), press('a', 1120)], 1],
  ['two presses 299 ms apart', [press('a', 1000), press('a', 1299)], 1],
  ['two presses 300 ms apart', [press('a', 1000), press('a', 1300)], 2],
  ['two presses 450 ms apart', [press('a', 1000), press('a', 1450)], 2],
  // The first press changed what is under the pointer: a list refetched and another row's restore moved there.
  ['a double press whose second press lands on another write button', [press('a', 1000), press('b', 1100)], 1],
  ['a press that starts elsewhere', [{ down: 'elsewhere', click: 'a', at: 1000 }], 0],
  ['a press elsewhere between two presses', [press('a', 1000), { down: 'elsewhere', at: 1100 }, press('a', 1200)], 2],
  ['a press on the disabled button, then on the enabled one', [{ ...press('a', 1000), disable: true }, { ...press('a', 1100), enable: true }], 1],
  ['keyboard activation twice', [{ click: 'a', at: 1000, detail: 0 }, { click: 'a', at: 1060, detail: 0 }], 2],
])('%s', (_, steps, expected) => {
  expect(acts(steps)).toBe(expected)
})
