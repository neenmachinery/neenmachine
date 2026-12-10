// The one owner of double-press timing. Nothing else compares event times for a press (test/press-owner.test.ts).
//
// One press acts once, for a button whose press writes (publish, restore, delete): use `actsOnOnePress` as the ref of the
// button, or of a container (a dialog) whose submit buttons write. After a guarded button acts, a second press of the
// same kind within `doublePress` ms on any guarded button does nothing. One window for all of them, because the first
// press can change what sits under the pointer or the focus (a list refetches, a dialog closes, continue becomes
// publish), so the second press of a double press lands on another write button.
// - pointer: a press acts only if it began on this button while enabled, and is not the second press of a double press
//   (a guarded button acted, by pointer or key, within the window). A pointerdown anywhere else ends a double press.
// - keyboard (detail 0), or a click with no pointerdown before it (some assistive tech): acts unless a guarded button
//   acted by key within the window, even with a pointerdown elsewhere in between (Enter pressed twice while a dialog
//   closes). A key after a pointer press is a new press. A pointer press after a key press is still a double press.
// - a held key: its repeats never act. Enter on a guarded button, or in a field of a form whose submit is guarded, acts on
//   the first keydown only (a held Enter on continue would otherwise publish from the name field once the window ends).
//   Once a key press acted, its repeats do nothing anywhere until its keyup: the write can move focus to another control
//   (save view gives it back to the view menu's trigger), and the repeats would press it.
// - a failed write ends the double press: once the button that acted is no longer busy (`aria-disabled`) and the page
//   shows an error (an alert, or an error notice), its next press is a retry and acts. A write that succeeded keeps the
//   window. Another write button stays in the window.
// A press on a disabled button does nothing at all: it keeps focus where it was, so a popup it would close stays open.
// `isSecondPress` tells a dialog that a press outside it is the second press of a double press (on its opener, or inside
// it when the first press shrank it), so the dialog stays open.
// A double press is two presses within the platform's default double-click time (500 ms on macOS and Windows).
// The checks in check/*.mjs that press twice mirror this value.
const doublePress = 500

const guards = new Set<Element>()
// When a guarded button last acted by key; when the current double press began: the pointerdown of the press that
// acted, or the click of a key (a pointerdown elsewhere ends it); when the last pointerdown began.
let keyed = -Infinity
let pressed = -Infinity
let lastDown = -Infinity
// The guarded button whose write settled since it last acted.
let settled: Element | undefined
// The Enter or Space that is down; the one whose press acted, until its keyup.
let keyDown: string | undefined
let held: string | undefined
// The pointerdown since the last click: on which guarded button (null: elsewhere), whether it may act, and whether it
// came within the window of the pointerdown before it. A pointerdown whose click never came (a drag released off the
// window) stops counting `doublePress` ms after its pointerup, so it cannot swallow a later click with no pointerdown.
let down: { on: Element | null; acts: boolean; second: boolean; at: number; until?: number } | undefined
// Clicks that are the second press of a double press.
const seconds = new WeakSet<Event>()

// The guarded button at `node`: a guarded button, or a submit button inside a guarded container.
function guarded(node: unknown) {
  for (const guard of guards) {
    if (!guard.contains(node as Node | null)) continue
    if (guard.localName === 'button') return guard as HTMLButtonElement
    const submit = (node as Element).closest?.('[type="submit"]')
    if (submit && guard.contains(submit)) return submit as HTMLButtonElement
  }
}

// All on the window, in capture: before a popup's outside-press handler, React's handlers, and a form's submit.
function onDown(event: PointerEvent) {
  const second = event.timeStamp - lastDown < doublePress
  lastDown = event.timeStamp
  const button = guarded(event.target)
  if (!button) {
    pressed = -Infinity
    down = { on: null, acts: false, second, at: event.timeStamp }
    return
  }
  if (button.disabled) {
    event.preventDefault()
    event.stopPropagation()
  }
  down = { on: button, acts: !button.disabled && (event.timeStamp - pressed >= doublePress || retry(button)), second, at: event.timeStamp }
}

// A press on the button whose write failed is a retry. The failure shows as an alert, or an error notice.
const retry = (button: Element) => button === settled && [...document.querySelectorAll('[role="alert"], [data-sonner-toast][data-type="error"]')]
  .some(node => node.textContent?.trim())

function onClick(event: MouseEvent) {
  const button = guarded(event.target)
  const press = down && (down.until === undefined || event.timeStamp <= down.until) ? down : undefined
  down = undefined
  if (event.detail && press?.second) seconds.add(event)
  if (!button) return
  const byKey = !(event.detail && press)
  const acts = byKey ? event.timeStamp - keyed >= doublePress || retry(button) : press.on === button && press.acts
  if (acts) {
    // Pointerdown to pointerdown: WebKit fires a tap's click up to 9 ms after its pointerdown.
    pressed = byKey ? event.timeStamp : press.at
    if (byKey) {
      keyed = event.timeStamp
      held = keyDown
    }
    settled = undefined
  } else {
    event.preventDefault()
    event.stopImmediatePropagation()
  }
}

function onUp(event: PointerEvent) {
  if (down) down.until = event.timeStamp + doublePress
}

// A touch that turns into a scroll, or a press that opens a context menu, has a pointerdown and no click.
const onCancel = () => { down = undefined }

// Enter activates a button, and submits a form from its fields, on keydown. Space activates on keyup, so its repeats
// never press a guarded button.
function onKey(event: KeyboardEvent) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  if (!event.repeat) {
    keyDown = event.key
    held = undefined
  } else if (event.key === held) {
    event.preventDefault()
    event.stopPropagation()
  }
  if (!event.repeat || event.key !== 'Enter') return
  const target = event.target as HTMLInputElement
  const form = target.localName === 'input' ? target.form : null
  if (guarded(target) || form && [...guards].some(guard => guard.localName === 'button'
    ? (guard as HTMLButtonElement).type === 'submit' && (guard as HTMLButtonElement).form === form : guard.contains(form))) event.preventDefault()
}

function onKeyUp(event: KeyboardEvent) {
  if (event.key === keyDown) keyDown = undefined
  if (event.key === held) held = undefined
}

// A busy button is `aria-disabled` (ui.tsx Button): leaving that state ends its write.
function onBusy(records: MutationRecord[]) {
  for (const { target, oldValue } of records) {
    if (oldValue === 'true' && (target as Element).getAttribute('aria-disabled') !== 'true' && guarded(target) === target) settled = target as Element
  }
}

const listeners = [['pointerdown', onDown], ['pointerup', onUp], ['click', onClick], ['pointercancel', onCancel],
  ['contextmenu', onCancel], ['keydown', onKey], ['keyup', onKeyUp]] as const
let busy: MutationObserver | undefined
// Once, for good, at import: `isSecondPress` needs the press that opened a dialog, before the dialog's guard. A module
// loaded with no window (a unit test that imports a page before its fake window exists) listens at its first guard.
function listen() {
  if (busy) return
  busy = new MutationObserver(onBusy)
  for (const [type, listener] of listeners) window.addEventListener(type, listener as EventListener, true)
}
if (typeof window !== 'undefined' && typeof MutationObserver !== 'undefined') listen()

export function actsOnOnePress(element: Element | null) {
  if (!element) return
  listen()
  guards.add(element)
  busy!.observe(element, { subtree: true, attributeFilter: ['aria-disabled'], attributeOldValue: true })
  return () => { guards.delete(element) }
}

// A pointer click that began within the window of the press before it.
export const isSecondPress = (event: Event) => seconds.has(event)
