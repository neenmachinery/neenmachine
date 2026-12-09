// One press acts once, for a button whose press writes (publish, restore, delete). Use it as the button's ref.
// After a guarded button acts, a second press within `doublePress` ms on any guarded button does nothing. One window for
// all of them, because the first press can change what sits under the pointer or the focus (a list refetches, a dialog
// closes, continue becomes publish), so the second press of a double press lands on another write button.
// - pointer: a press acts only if it began on this button while enabled, and is not the second press of a double press.
//   A pointerdown anywhere else ends a double press.
// - keyboard (detail 0), or a click with no pointerdown before it (some assistive tech): acts unless a guarded button
//   acted within the window, even with a pointerdown elsewhere in between (Enter pressed twice while a dialog closes).
// - a held key: its repeats never act. Enter on a guarded button, or in a field of a form whose submit is guarded, acts on
//   the first keydown only (a held Enter on continue would otherwise publish from the name field once the window ends).
// A press on a disabled button does nothing at all: it keeps focus where it was, so a popup it would close stays open.
// A double press is two presses within the platform's default double-click time (500 ms on macOS and Windows).
// check/interaction-sweep.mjs, check/dialog-double-press.mjs, and check/pages-file-search.mjs mirror this value.
export const doublePress = 500

const buttons = new Set<HTMLButtonElement>()
// When a guarded button last acted; when the current double press began (a pointerdown elsewhere ends it).
let acted = -Infinity
let pressed = -Infinity
// The pointerdown since the last click: on which guarded button (null: elsewhere), and whether it may act. A pointerdown
// whose click never came (a drag released off the window) stops counting `doublePress` ms after its pointerup, so it
// cannot swallow a later click with no pointerdown (some assistive tech).
let down: { on: HTMLButtonElement | null; acts: boolean; until?: number } | undefined

const guarded = (event: Event) => [...buttons].find(button => button.contains(event.target as Node | null))

// Both on the window, in capture: before a popup's outside-press handler, React's handlers, and a form's submit.
function onDown(event: PointerEvent) {
  const button = guarded(event)
  if (!button) {
    pressed = -Infinity
    down = { on: null, acts: false }
    return
  }
  if (button.disabled) {
    event.preventDefault()
    event.stopPropagation()
  }
  down = { on: button, acts: !button.disabled && event.timeStamp - pressed >= doublePress }
}

function onClick(event: MouseEvent) {
  const button = guarded(event)
  const press = down && (down.until === undefined || event.timeStamp <= down.until) ? down : undefined
  down = undefined
  if (!button) return
  const acts = event.detail && press ? press.on === button && press.acts : event.timeStamp - acted >= doublePress
  if (acts) acted = pressed = event.timeStamp
  else {
    event.preventDefault()
    event.stopImmediatePropagation()
  }
}

function onUp(event: PointerEvent) {
  if (down) down.until = event.timeStamp + doublePress
}

// A touch that turns into a scroll, or a press that opens a context menu, has a pointerdown and no click.
const onCancel = () => { down = undefined }

// Enter activates a button, and submits a form from its fields, on keydown; Space activates on keyup, so it never repeats.
function onKey(event: KeyboardEvent) {
  if (!event.repeat || event.key !== 'Enter') return
  const target = event.target as HTMLInputElement
  const form = target.localName === 'input' ? target.form : null
  if (guarded(event) || form && [...buttons].some(button => button.type === 'submit' && button.form === form)) event.preventDefault()
}

const listeners = [['pointerdown', onDown], ['pointerup', onUp], ['click', onClick], ['pointercancel', onCancel],
  ['contextmenu', onCancel], ['keydown', onKey]] as const

export function actsOnOnePress(button: HTMLButtonElement | null) {
  if (!button) return
  if (!buttons.size) for (const [type, listener] of listeners) window.addEventListener(type, listener as EventListener, true)
  buttons.add(button)
  return () => {
    buttons.delete(button)
    if (!buttons.size) for (const [type, listener] of listeners) window.removeEventListener(type, listener as EventListener, true)
  }
}
