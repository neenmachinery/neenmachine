// One press acts once, for a button whose press writes (publish, restore, delete). Use it as the button's ref.
// A pointer press acts only if it began on this button while enabled, and is not the second press of a double press:
// a press within `doublePress` ms after any such button acted. One window for all of them, because the first press can
// change what sits under the pointer (a list refetches, a dialog closes, continue becomes publish), so the second press
// of a double press lands on another write button. A press on a disabled button does nothing at all: it keeps focus
// where it was, so a popup it would close stays open. A keyboard click (detail 0) has no press and acts as usual.
export const doublePress = 300

const buttons = new Set<HTMLButtonElement>()
// When a guarded button last acted, and the button whose current press may act.
let acted = -Infinity
let armed: HTMLButtonElement | undefined

// Capture on the window: it runs before a popup's outside-press handler.
function down(event: PointerEvent) {
  const button = [...buttons].find(button => button.contains(event.target as Node | null))
  // A double press is two presses in a row on write buttons; a press elsewhere ends it.
  if (!button) {
    acted = -Infinity
    armed = undefined
    return
  }
  if (button.disabled) {
    event.preventDefault()
    event.stopPropagation()
  }
  armed = !button.disabled && event.timeStamp - acted >= doublePress ? button : undefined
}

// On the button, so it runs before React's handlers on the root and before a form's submit.
function click(this: HTMLButtonElement, event: MouseEvent) {
  if (!event.detail) return
  if (armed === this) acted = event.timeStamp
  else {
    event.preventDefault()
    event.stopImmediatePropagation()
  }
  armed = undefined
}

export function actsOnOnePress(button: HTMLButtonElement | null) {
  if (!button) return
  if (!buttons.size) window.addEventListener('pointerdown', down, true)
  buttons.add(button)
  button.addEventListener('click', click)
  return () => {
    buttons.delete(button)
    button.removeEventListener('click', click)
    if (!buttons.size) window.removeEventListener('pointerdown', down, true)
  }
}
