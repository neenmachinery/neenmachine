// One press acts once, for a button whose press writes (publish, restore, delete). Use it as the button's ref.
// After a guarded button acts, a second press within `doublePress` ms on any guarded button does nothing. One window for
// all of them, because the first press can change what sits under the pointer or the focus (a list refetches, a dialog
// closes, continue becomes publish), so the second press of a double press lands on another write button.
// - pointer: a press acts only if it began on this button while enabled, and is not the second press of a double press.
//   A pointerdown anywhere else ends a double press.
// - keyboard (detail 0), or a click with no pointerdown before it (some assistive tech): acts unless a guarded button
//   acted within the window, even with a pointerdown elsewhere in between (Enter pressed twice while a dialog closes).
// A press on a disabled button does nothing at all: it keeps focus where it was, so a popup it would close stays open.
// A double press is two presses within the platform's default double-click time (500 ms on macOS and Windows).
// check/interaction-sweep.mjs and check/dialog-double-press.mjs mirror this value.
export const doublePress = 500

const buttons = new Set<HTMLButtonElement>()
// When a guarded button last acted; when the current double press began (a pointerdown elsewhere ends it).
let acted = -Infinity
let pressed = -Infinity
// The pointerdown since the last click: on which guarded button (null: elsewhere), and whether it may act.
let down: { on: HTMLButtonElement | null; acts: boolean } | undefined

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
  const press = down
  down = undefined
  if (!button) return
  const acts = event.detail && press ? press.on === button && press.acts : event.timeStamp - acted >= doublePress
  if (acts) acted = pressed = event.timeStamp
  else {
    event.preventDefault()
    event.stopImmediatePropagation()
  }
}

// A touch that turns into a scroll has a pointerdown and no click.
const onCancel = () => { down = undefined }
const listeners = [['pointerdown', onDown], ['click', onClick], ['pointercancel', onCancel]] as const

export function actsOnOnePress(button: HTMLButtonElement | null) {
  if (!button) return
  if (!buttons.size) for (const [type, listener] of listeners) window.addEventListener(type, listener as EventListener, true)
  buttons.add(button)
  return () => {
    buttons.delete(button)
    if (!buttons.size) for (const [type, listener] of listeners) window.removeEventListener(type, listener as EventListener, true)
  }
}
