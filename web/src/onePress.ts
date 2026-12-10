// The one owner of double-press timing. Nothing else compares event times for a press (test/press-owner.test.ts).
//
// One press acts once, for a button whose press writes (publish, restore, delete): use `actsOnOnePress` as the ref of the
// button, or of a container (a dialog) whose submit buttons write. After a guarded button acts, a second press within
// `doublePress` ms does nothing if it is the second half of a double press: on the same button, or (pointer only) on the
// same screen spot, because the first press moved another write button under the pointer (a dialog's continue becomes
// publish, a row leaves and the next row moves up). A press on another button at another spot is a new press and acts
// (resolving one note, then the next, 300 ms apart).
// - pointer: a press acts only if it began on this button while enabled, and is not the second half of a double press
//   (by pointer or key). A pointerdown anywhere else ends a double press.
// - keyboard (detail 0), or a click with no pointerdown before it (some assistive tech): acts unless the same key acted on
//   the same button within the window, even with a pointerdown elsewhere in between (Enter pressed twice while a dialog
//   closes). A key after a pointer press is a new press. A pointer press after a key press on the same button is still a
//   double press.
// - a held key: its repeats never act. Enter on a guarded button, or in a field of a form whose submit is guarded, acts on
//   the first keydown only (a held Enter on continue would otherwise publish from the name field once the window ends).
//   Once a key press acted, its repeats do nothing anywhere until its keyup: the write can move focus to another control
//   (save view gives it back to the view menu's trigger), and the repeats would press it.
//   Escape acts on its keydown (closes a dialog, list or menu, asks to leave a draft, goes back), so its repeats never
//   act, anywhere: each would act again on what the press revealed (the layer below, the next step back, NM-207, NM-211).
// - a failed write ends the double press: once the button that acted is no longer busy (`aria-disabled`) and the page
//   shows an error (an alert, or an error notice), its next press is a retry and acts. A write that succeeded keeps the
//   window. Another write button at the same spot stays in the window.
// - a relabelled button: a pointer press within `settle` ms of the press that acted, inside the rect of the button that
//   acted, does nothing on a guarded button that now reads otherwise. The first press put a new step there (a phone
//   sheet's continue becomes publish page at the same spot): the user has not seen it yet. The same label is the same
//   action (the next row's delete), and a press elsewhere on the new step ends this, as it ends a double press.
// A press on a disabled button does nothing at all: it keeps focus where it was, so a popup it would close stays open.
// `isSecondPress` tells a dialog that a press outside it is the second half of a double press (on its opener, or inside
// it when the first press shrank it: the same spot), so the dialog stays open.
// A double press is two presses within the platform's default double-click time (500 ms on macOS and Windows), at most
// `spot` px apart unless on the same target. The checks in check/*.mjs that press twice mirror the mouse value.
const doublePress = 500
// Long enough to see that a step changed; a deliberate press on the new step comes later.
const settle = 1000
// A mouse or pen does not move between the halves; a finger's two taps land apart. Touch stays under the 44 px row pitch.
const spot = (pointer?: string) => pointer === 'touch' ? 24 : 8

// A press: when it began (pointerdown, or a key's click), on what, and where (a key press has no spot). A pointer press
// on a guarded button also keeps that button's label and rect.
type Press = { at: number; on: EventTarget | null; x?: number; y?: number; pointer?: string; label?: string | null; rect?: DOMRect }
// Whether `event` is the second half of a double press that began with `first`.
const doubles = (first: Press | undefined, event: Event, on: EventTarget | null) => !!first && event.timeStamp - first.at < doublePress
  && (first.on === on || first.x !== undefined && first.y !== undefined
    && Math.hypot((event as PointerEvent).clientX - first.x, (event as PointerEvent).clientY - first.y) <= spot(first.pointer))

// Whether `event` is a pointer press, within `settle` ms of `first` and inside its button's rect, on a button that now
// reads otherwise.
const relabelled = (first: Press | undefined, event: PointerEvent, button: Element) => !!first?.rect && event.timeStamp - first.at < settle
  && first.label !== button.textContent && event.clientX >= first.rect.left && event.clientX <= first.rect.right
  && event.clientY >= first.rect.top && event.clientY <= first.rect.bottom

const guards = new Set<Element>()
// The last key press that acted, and which key; the press that began the current double press: the pointerdown of the
// press that acted, or the click of a key (a pointerdown elsewhere ends it); the last pointerdown.
let keyed: (Press & { key?: string }) | undefined
let pressed: Press | undefined
let lastDown: Press | undefined
// The guarded button whose write settled since it last acted.
let settled: Element | undefined
// The Enter or Space that is down; the one whose press acted, until its keyup; the last one pressed.
let keyDown: string | undefined
let held: string | undefined
let lastKey: string | undefined
// The pointerdown since the last click: on which guarded button (null: elsewhere), whether it may act, whether it is the
// second half of a double press with the pointerdown before it, and the press it begins. A pointerdown whose click
// never came (a drag released off the window) stops counting `doublePress` ms after its pointerup, so it cannot swallow
// a later click with no pointerdown.
let down: { on: Element | null; acts: boolean; second: boolean; press?: Press; until?: number } | undefined
// Clicks that are the second half of a double press.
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
  const second = doubles(lastDown, event, event.target)
  lastDown = { at: event.timeStamp, on: event.target, x: event.clientX, y: event.clientY, pointer: event.pointerType }
  const button = guarded(event.target)
  if (!button) {
    pressed = undefined
    down = { on: null, acts: false, second }
    return
  }
  if (button.disabled) {
    event.preventDefault()
    event.stopPropagation()
  }
  down = { on: button, acts: !button.disabled && (!doubles(pressed, event, button) && !relabelled(pressed, event, button) || retry(button)), second,
    press: { ...lastDown, on: button, label: button.textContent, rect: button.getBoundingClientRect() } }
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
  const acts = byKey ? !(doubles(keyed, event, button) && keyed?.key === lastKey) || retry(button) : press.on === button && press.acts
  if (acts) {
    // Pointerdown to pointerdown: WebKit fires a tap's click up to 9 ms after its pointerdown.
    pressed = byKey ? { at: event.timeStamp, on: button } : press.press
    if (byKey) {
      keyed = { at: event.timeStamp, on: button, key: lastKey }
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
  if (event.key === 'Escape' && event.repeat) {
    event.preventDefault()
    event.stopPropagation()
  }
  if (event.key !== 'Enter' && event.key !== ' ') return
  if (!event.repeat) {
    keyDown = lastKey = event.key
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

// A pointer click that began within the window of the press before it, on the same target or the same spot.
export const isSecondPress = (event: Event) => seconds.has(event)
