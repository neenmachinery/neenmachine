import { afterEach, expect, test } from 'bun:test'
import { useGlobals } from './globals'
import { busyEnds, dispatch, pressGlobals } from './press-window'
import { actsOnOnePress, isSecondPress } from '../src/onePress'

// A press is a pointerdown on `on` at `at` ms and `x` px (default 0: the buttons sit at one spot), then (unless `on` is disabled or elsewhere) a pointerup and a click on
// it. A key is a click with detail 0 and no pointerdown. An Enter is a keydown, then (unless prevented) the click it
// makes: on the button, or from a field on the form's submit button (a). The rows count how many clicks act (reach
// the button's own handlers). The fake DOM runs the window's capture listeners, as a browser does. A settle is the
// button leaving its busy state (`aria-disabled` "true" to none), as the browser's MutationObserver reports it; a failed
// one is marked `data-failed` by its caller. `alert` puts an alert on the page that is not this write's. `opener` is a
// plain button, as the view menu's trigger that gets focus back after a save.
type Target = { disabled: boolean; type: string; form: object | null; localName: string; contains: (node: unknown) => boolean
  getAttribute: (name: string) => string | null; advances: boolean; failed: boolean; textContent: string; getBoundingClientRect: () => object }

const form = {}
function target(localName = 'button'): Target {
  // A 44 px button around the spot x 0, y 0.
  const node: Target = { disabled: false, type: 'submit', form, localName, contains: other => other === node,
    getAttribute: name => name === 'data-advances' && node.advances || name === 'data-failed' && node.failed ? '' : null, advances: false, failed: false, textContent: 'continue', getBoundingClientRect: () => ({ left: -22, right: 22, top: -22, bottom: 22 }) }
  return node
}
// The page's alerts, none of them a write's outcome. Only for this file's tests: a page module reads a real document at import.
const alerts: { textContent: string }[] = []
useGlobals({ ...pressGlobals, document: { querySelectorAll: () => alerts } })
const cleanups: (() => void)[] = []
afterEach(() => cleanups.splice(0).forEach(cleanup => cleanup()))

type On = 'a' | 'b'
type Step = {
  down?: On | 'elsewhere'; up?: boolean; click?: On | 'elsewhere'; enter?: On | 'field' | 'opener'; repeat?: boolean; keyup?: boolean
  contextmenu?: boolean; at: number; x?: number; pointer?: string; detail?: number; disable?: boolean; enable?: boolean; settle?: On; fail?: boolean; alert?: boolean
  // Button a advances a flow (`data-advances`), from this step on; its new label, before this step.
  advances?: boolean; label?: string
}
const press = (on: On, at: number, x = 0, pointer = 'mouse'): Step => ({ down: on, up: true, click: on, at, x, pointer })
const key = (on: On, at: number): Step => ({ click: on, at, detail: 0 })
const enter = (on: On | 'field' | 'opener', at: number, repeat = false): Step => ({ enter: on, repeat, at })
// A held Enter: the first keydown, then repeats from 500 ms every 30 ms to 1 s.
const held = (on: On | 'field' | 'opener') => [enter(on, 1000), ...Array.from({ length: 17 }, (_, n) => enter(on, 1500 + n * 30, true))]

// Event time only grows: each row starts long after the one before.
let clock = 0
function acts(steps: Step[]) {
  clock += 100_000
  const a = target()
  const b = target()
  for (const button of [a, b]) cleanups.push(actsOnOnePress(button as unknown as HTMLButtonElement)!)
  const targets = { a, b, elsewhere: target(), field: target('input'), opener: target() }
  alerts.length = 0
  let count = 0
  for (const step of steps) {
    if (step.advances) a.advances = true
    if (step.label) a.textContent = step.label
    if (step.disable) a.disabled = true
    if (step.enable) a.disabled = false
    if (step.alert) alerts.push({ textContent: 'could not load the versions.' })
    if (step.settle) {
      targets[step.settle].failed = !!step.fail
      busyEnds([{ target: targets[step.settle], oldValue: 'true' }])
    }
    const timeStamp = clock + step.at
    const noop = () => {}
    if (step.keyup) dispatch('keyup', { target: targets.opener, key: 'Enter', timeStamp })
    if (step.down) dispatch('pointerdown', { target: targets[step.down], timeStamp, clientX: step.x ?? 0, clientY: 0, pointerType: step.pointer ?? 'mouse', preventDefault: noop, stopPropagation: noop })
    if (step.contextmenu) dispatch('contextmenu', { target: targets[step.down ?? 'elsewhere'], timeStamp })
    if (step.up) dispatch('pointerup', { target: targets[step.down ?? 'elsewhere'], timeStamp })
    let clicked = step.click && targets[step.click]
    if (step.enter) {
      let prevented = false
      dispatch('keydown', { target: targets[step.enter], key: 'Enter', repeat: !!step.repeat, timeStamp, preventDefault: () => { prevented = true }, stopPropagation: noop })
      if (prevented) continue
      clicked = step.enter === 'field' ? a : targets[step.enter]
    }
    // A browser fires no click on a disabled button.
    if (!clicked || clicked.disabled) continue
    let stopped = false
    dispatch('click', { target: clicked, detail: step.enter ? 0 : step.detail ?? 1, timeStamp, preventDefault: noop, stopImmediatePropagation: () => { stopped = true } })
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
  // The window runs pointerdown to pointerdown: a WebKit tap fires its click up to 9 ms after its pointerdown.
  ['two taps 505 ms apart, each click 8 ms after its pointerdown', [{ down: 'a', at: 1000 }, { up: true, click: 'a', at: 1008 },
    { down: 'a', at: 1505 }, { up: true, click: 'a', at: 1513 }], 2],
  // The first press changed what is under the pointer: a list refetched and another row's restore moved there.
  ['a double press whose second press lands on another write button', [press('a', 1000), press('b', 1100)], 1],
  ['a different write button at the same spot 300 ms later (the layout moved)', [press('a', 1000), press('b', 1300)], 1],
  ['the same button twice 300 ms apart', [press('a', 1000, 0), press('a', 1300, 6)], 1],
  // Resolving one note, then the next one down: each press acts (NM-196).
  ['two write buttons at different spots, 250 ms apart', [press('a', 1000, 0), press('b', 1250, 40)], 2],
  ['two write buttons at different spots, 400 ms apart', [press('a', 1000, 0), press('b', 1400, 40)], 2],
  ['three presses on two write buttons at different spots, 300 ms apart', [press('a', 1000, 0), press('b', 1300, 40), press('a', 1600, 0)], 3],
  // A finger's double tap lands apart: after row a left, its second tap 15 px off hits row b (board trash, notes).
  ['touch: a second tap 15 px off on another button after the first row left', [press('a', 1000, 0, 'touch'), { settle: 'a', at: 1100 }, press('b', 1200, 15, 'touch')], 1],
  ['mouse: a press 15 px off on another button 200 ms later', [press('a', 1000, 0), press('b', 1200, 15)], 2],
  ['touch: a tap 40 px off on another button 200 ms later', [press('a', 1000, 0, 'touch'), press('b', 1200, 40, 'touch')], 2],
  ['a press that starts elsewhere', [{ down: 'elsewhere', click: 'a', at: 1000 }], 0],
  ['a press elsewhere between two presses', [press('a', 1000), { down: 'elsewhere', at: 1100 }, press('a', 1200)], 2],
  ['a press on the disabled button, then on the enabled one', [{ ...press('a', 1000), disable: true }, { ...press('a', 1100), enable: true }], 1],
  // The button is enabled between the pointerdown and the click: the press began on a disabled button.
  ['a press that begins on the disabled button and ends on the enabled one', [{ down: 'a', at: 1000, disable: true }, { up: true, click: 'a', at: 1100, enable: true }], 0],
  // continue advances the flow: publish page took its spot, and a later press there waits for the new step to be seen (NM-210).
  ['touch: continue, then its spot 700 ms later', [{ ...press('a', 1000, 0, 'touch'), advances: true }, press('a', 1700, 0, 'touch')], 1],
  ['touch: continue, then its spot 990 ms later, on another write button', [{ ...press('a', 1000, 0, 'touch'), advances: true }, press('b', 1990, 0, 'touch')], 1],
  ['touch: continue, then its spot 1010 ms later', [{ ...press('a', 1000, 0, 'touch'), advances: true }, press('a', 2010, 0, 'touch')], 2],
  ['mouse: continue, then 30 px away (out of its rect) 700 ms later', [{ ...press('a', 1000, 0), advances: true }, press('a', 1700, 30)], 2],
  ['touch: continue, a tap elsewhere, then its spot', [{ ...press('a', 1000, 0, 'touch'), advances: true }, { down: 'elsewhere', at: 1400 }, press('a', 1700, 0, 'touch')], 2],
  ['touch: continue, a key on another write button, then its spot', [{ ...press('a', 1000, 0, 'touch'), advances: true }, key('b', 1400), press('a', 1700, 0, 'touch')], 3],
  ['a key on continue, then its spot by pointer 700 ms later', [{ ...key('a', 1000), advances: true }, press('a', 1700, 0, 'touch')], 2],
  ['touch: continue fails, then a retry at its spot 700 ms later', [{ ...press('a', 1000, 0, 'touch'), advances: true }, { settle: 'a', fail: true, at: 1300 }, press('a', 1700, 0, 'touch')], 2],
  // A toggle (resolve becomes reopen) does not advance a flow: a deliberate press on its new label acts.
  ['a button that does not advance, relabelled under the pointer, 700 ms later', [press('a', 1000, 0, 'touch'), { ...press('a', 1700, 0, 'touch'), label: 'reopen' }], 2],
  // Enter pressed twice while the dialog closes, its focus still on a write button.
  ['two keys 30 ms apart', [key('a', 1000), key('a', 1030)], 1],
  ['two keys 150 ms apart', [key('a', 1000), key('a', 1150)], 1],
  ['two keys 600 ms apart', [key('a', 1000), key('a', 1600)], 2],
  // A key after a pointer press is a new press (Enter on publish just after a click on continue, the same button).
  ['a press, then a key on another write button 200 ms later', [press('a', 1000), key('b', 1200)], 2],
  ['a press, then a key on the same button 200 ms later', [press('a', 1000), key('a', 1200)], 2],
  ['a key, then a key on another write button 200 ms later', [key('a', 1000), key('b', 1200)], 2],
  ['a key, a press elsewhere, then a key 200 ms later', [key('a', 1000), { down: 'elsewhere', at: 1100 }, key('a', 1200)], 1],
  ['a key, then a press 200 ms later', [key('a', 1000), press('a', 1200)], 1],
  // A held key repeats past the window: only its first keydown acts.
  ['a held Enter on a write button', held('a'), 1],
  // continue moved focus to the name field: the repeats would submit the form (publish page) once the window ends.
  ['a held Enter on continue, then on the field of its form', [enter('a', 1000), ...held('field').slice(1)], 1],
  // save view gave focus back to the view menu's trigger: the repeats would open the menu.
  ['a held Enter on a write button, then on a plain button', [enter('a', 1000), ...held('opener').slice(1)], 1],
  ['a held Enter on a write button, its keyup, then Enter on a plain button', [enter('a', 1000), ...held('opener').slice(1),
    { keyup: true, at: 2100 }, enter('opener', 2200)], 2],
  ['a repeated Enter in a field of a form with a guarded submit', [enter('field', 1000, true)], 0],
  ['two Enters in a field 600 ms apart', [enter('field', 1000), enter('field', 1600)], 2],
  // Some assistive tech clicks with a detail but no pointerdown: it acts like a key, never swallowed for good.
  ['a click with no pointerdown', [{ click: 'a', at: 1000 }], 1],
  ['two clicks with no pointerdown 100 ms apart', [{ click: 'a', at: 1000 }, { click: 'a', at: 1100 }], 1],
  ['a click with no pointerdown after a click elsewhere', [{ down: 'elsewhere', click: 'elsewhere', at: 1000 }, { click: 'a', at: 2000 }], 1],
  // A pointerdown with no click: a right click (context menu), or a drag released off the window.
  ['a click with no pointerdown after a context menu', [{ down: 'elsewhere', contextmenu: true, at: 1000 }, { click: 'a', at: 2000 }], 1],
  ['a click with no pointerdown after a drag off the window', [{ down: 'elsewhere', up: true, at: 1000 }, { click: 'a', at: 2000 }], 1],
  // A failed write ends the double press for its own button: the next press is a retry. Only the caller knows the
  // outcome (NM-194): a failure that shows no alert is still a failure.
  ['a press, its write fails (no alert), a press 300 ms later', [press('a', 1000), { settle: 'a', fail: true, at: 1100 }, press('a', 1300)], 2],
  ['a key, its write fails, a key 300 ms later', [key('a', 1000), { settle: 'a', fail: true, at: 1100 }, key('a', 1300)], 2],
  ['a press, its write fails, a press on another write button 300 ms later', [press('a', 1000), { settle: 'a', fail: true, at: 1100 }, press('b', 1300)], 1],
  ['a double press on the retry after a failure', [press('a', 1000), { settle: 'a', fail: true, at: 1100 }, press('a', 1300), press('a', 1400)], 2],
  ['a press fails, the retry succeeds, a press 150 ms after the retry', [press('a', 1000), { settle: 'a', fail: true, at: 1100 }, press('a', 1300),
    { settle: 'a', at: 1400 }, press('a', 1450)], 2],
  // A write that succeeded keeps the window: a restore whose strip outlives it would send a second, stale restore.
  ['a press, its write succeeds, a press 300 ms later', [press('a', 1000), { settle: 'a', at: 1100 }, press('a', 1300)], 1],
  ['a key, its write succeeds, a key 300 ms later', [key('a', 1000), { settle: 'a', at: 1100 }, key('a', 1300)], 1],
  // An alert that is not this write's (a list that could not load, an old error) does not make a success a failure.
  ['an old alert on the page, a press, its write succeeds, a press 300 ms later', [{ alert: true, at: 900 }, press('a', 1000), { settle: 'a', at: 1100 }, press('a', 1300)], 1],
  ['an old alert on the page, a key, its write succeeds, a key 300 ms later', [{ alert: true, at: 900 }, key('a', 1000), { settle: 'a', at: 1100 }, key('a', 1300)], 1],
])('%s', (_, steps, expected) => {
  expect(acts(steps)).toBe(expected)
})

// A dialog stays open for a press outside it that is the second press of a double press.
// `apart`: the second press is on another target, that many px away (0: the dialog's backdrop under the opener).
test.each<[string, number, number | undefined, boolean]>([
  ['a press 200 ms after the press before it is a second press', 200, undefined, true],
  ['a press 600 ms after the press before it is not', 600, undefined, false],
  ['a press on another target at the same spot 200 ms later is a second press', 200, 0, true],
  ['a press on another target 40 px away 200 ms later is not', 200, 40, false],
])('%s', (_, gap, apart, expected) => {
  cleanups.push(actsOnOnePress(target() as unknown as HTMLButtonElement)!)
  clock += 100_000
  const first = target()
  const second = apart === undefined ? first : target()
  const noop = () => {}
  let click = {}
  for (const [at, on, x] of [[1000, first, 0], [1000 + gap, second, apart ?? 0]] as const) {
    dispatch('pointerdown', { target: on, timeStamp: clock + at, clientX: x, clientY: 0, preventDefault: noop, stopPropagation: noop })
    dispatch('pointerup', { target: on, timeStamp: clock + at })
    click = { target: on, detail: 1, timeStamp: clock + at, preventDefault: noop, stopImmediatePropagation: noop }
    dispatch('click', click)
  }
  expect(isSecondPress(click as Event)).toBe(expected)
})
