import { Dialog as Base } from '@base-ui/react/dialog'
import { type KeyboardEvent, type MouseEvent, type ReactNode, type SyntheticEvent, type RefObject, useEffect, useRef, useState } from 'react'
import { doublePress } from './onePress'

// WebKit does not focus buttons on pointer activation. Give Base UI the real opener.
export function openDialog(event: MouseEvent<HTMLButtonElement>, open: () => void) {
  event.currentTarget.focus({ preventScroll: true })
  open()
}

export const modalSelector = '.dialog[data-open]'
// Focus is in an open dialog: one took it from a closing popup (the palette, opened over it with ⌘K).
export const focusInModal = () => !!document.activeElement?.closest(modalSelector)

const mediaControls = 'audio[controls], video[controls]'
const nativeStops = `${mediaControls}, details > summary:first-of-type, [contenteditable]:not([contenteditable="false"])`

function ignore(event: SyntheticEvent) {
  event.preventDefault()
  event.stopPropagation()
}

const onSubmitButton = (target: EventTarget) => target instanceof Element && !!target.closest('[type="submit"]')

function tabOrder(node: HTMLElement) {
  return node.tabIndex > 0 ? node.tabIndex : Infinity
}

function isSequentialStop(node: HTMLElement) {
  // WebKit can Tab to native controls whose implicit tabIndex is -1.
  return node.tabIndex >= 0 || !node.hasAttribute('tabindex') && node.matches(nativeStops)
}

function tabStops(popup: HTMLElement) {
  return [...popup.querySelectorAll<HTMLElement>(`input, button, select, textarea, a[href], [tabindex], ${nativeStops}`)]
    .filter(node => isSequentialStop(node) && !node.matches(':disabled, input[type="hidden"], [data-dialog-edge]') &&
      !node.closest('[hidden], [inert]') && node.getClientRects().length && getComputedStyle(node).visibility === 'visible')
    .sort((a, b) => tabOrder(a) - tabOrder(b))
}

function setEdges(popup: HTMLElement, tabIndex: number) {
  popup.querySelectorAll<HTMLElement>(':scope > [data-dialog-edge]').forEach(edge => { edge.tabIndex = tabIndex })
}

function containTab(event: KeyboardEvent<HTMLElement>) {
  const popup = event.currentTarget
  const target = event.target
  if (event.key !== 'Tab' || event.defaultPrevented || event.ctrlKey || event.metaKey ||
      !popup.matches(modalSelector) || !(target instanceof Element) || target.closest('.dialog') !== popup) return

  const stops = tabStops(popup)
  const first = stops[0]
  const last = stops.at(-1)
  const atEdge = target === (event.shiftKey ? first : last)
  // The host remains the active element while Tab moves through its native media controls.
  const wrap = !first ? popup : atEdge && !target.matches(mediaControls) ? (event.shiftKey ? last : first) : null
  if (wrap) {
    event.preventDefault()
    wrap.focus()
  } else {
    // Native Tab can skip controls (e.g. Safari keyboard settings). Catch that edge before Base UI's async guards.
    setEdges(popup, 0)
  }
}

type Props = {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: string
  description?: ReactNode
  intent?: 'default' | 'danger'
  // 'title': the dialog's title, the same target on every open, whatever the content holds yet.
  initialFocus?: 'first' | 'cancel' | 'title' | RefObject<HTMLElement | null>
  // Default: Base UI returns focus to the element focused before open. A function names the element, or false for none.
  finalFocus?: () => HTMLElement | false
  busy?: boolean
  closeLabel?: string
  closeIcon?: ReactNode
  className?: string
  children: (cancel: ReactNode, complete: (afterClose?: () => void) => void) => ReactNode
}

export function Dialog({ open, onOpenChange, title, description, intent, initialFocus = 'first', finalFocus,
  busy = false, closeLabel = 'cancel', closeIcon, className = '', children }: Props) {
  const cancel = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const [closing, setClosing] = useState(false)
  // The last press that may start a double press: the one that opened the dialog, or one inside it.
  const lastPress = useRef(-Infinity)
  // The last submit. With `ending`, it makes a dialog's primary action run once: see the popup's handlers.
  const lastSubmit = useRef(-Infinity)
  // Set at once, before the closing state renders: a press can arrive in between.
  const ending = useRef(false)
  useEffect(() => {
    if (!open) return
    lastPress.current = performance.now()
    lastSubmit.current = -Infinity
  }, [open])
  // A settled write (done or failed) ends the double press: the next press is a retry and acts.
  const wasBusy = useRef(busy)
  useEffect(() => {
    if (wasBusy.current && !busy) lastSubmit.current = -Infinity
    wasBusy.current = busy
  }, [busy])
  const afterClose = useRef<(() => void) | undefined>(undefined)
  const complete = (action?: () => void) => {
    afterClose.current = action
    ending.current = true
    setClosing(true)
  }

  const edge = (start: boolean) => <span aria-hidden="true" className="sr-only" data-dialog-edge="" tabIndex={-1}
    style={{ pointerEvents: 'none' }} onFocus={(event) => {
      const popup = event.currentTarget.parentElement!
      setEdges(popup, -1)
      const stops = tabStops(popup)
      const target = (start ? stops.at(-1) : stops[0]) ?? popup
      target.focus()
    }} />

  return <Base.Root open={open && !closing} onOpenChange={(next, details) => {
    // The second press of a double press can land on the backdrop: on the opener, or inside when the first one shrank the dialog.
    if (busy || details.reason === 'outside-press' && details.event.timeStamp - lastPress.current < doublePress) details.cancel()
    else if (!next) complete()
  }} onOpenChangeComplete={(next) => {
    if (next) return
    // Keep session callers mounted through Base UI's exit transition.
    onOpenChange(false)
    setClosing(false)
    ending.current = false
    const action = afterClose.current
    afterClose.current = undefined
    action?.()
  }}>
    <Base.Portal>
      {/* A dialog opened from another one dims it too: Base UI leaves a nested dialog's backdrop out unless forced. */}
      <Base.Backdrop className="dialog-backdrop" forceRender />
      <Base.Popup className={`dialog ${className}`} aria-modal="true" aria-busy={busy || undefined} onKeyDown={containTab}
        onPointerDown={(event) => {
          lastPress.current = event.timeStamp
          // A double press is two presses in a row on the submit button.
          if (!onSubmitButton(event.target)) lastSubmit.current = -Infinity
        }}
        // A closing dialog takes no press. A pointer press on a submit button does nothing as the second press of a
        // double press: a mutation's busy state renders a task after its press, and a step's submit (continue) becomes
        // the next step's. A keyboard click (detail 0) is not a double press.
        onClickCapture={(event) => {
          if (ending.current || event.detail && onSubmitButton(event.target) && event.timeStamp - lastSubmit.current < doublePress) ignore(event)
        }}
        onSubmitCapture={(event) => {
          if (ending.current) ignore(event)
          else lastSubmit.current = event.timeStamp
        }}
        onFocus={(event) => {
          // Native media controls can consume keyboard events before they reach the popup.
          const popup = event.currentTarget
          if (popup.contains(event.target)) setEdges(popup, popup.ownerDocument.activeElement?.matches(mediaControls) ? 0 : -1)
        }}
        onKeyUp={(event) => {
          if (event.key === 'Tab' && !event.currentTarget.ownerDocument.activeElement?.matches(mediaControls)) setEdges(event.currentTarget, -1)
        }}
        initialFocus={intent === 'danger' || initialFocus === 'cancel' ? cancel : initialFocus === 'title' ? heading : initialFocus === 'first' ? true : initialFocus} finalFocus={finalFocus}>
        {edge(true)}
        <Base.Title ref={heading} className="dialog-title" tabIndex={initialFocus === 'title' ? -1 : undefined}>{title}</Base.Title>
        {description && <Base.Description render={<div />}>{description}</Base.Description>}
        {children(<Base.Close ref={cancel} className={closeIcon ? 'icon-button' : 'button ghost dialog-close'}
          aria-label={closeIcon ? closeLabel : undefined} disabled={busy}>{closeIcon ?? closeLabel}</Base.Close>, complete)}
        {edge(false)}
      </Base.Popup>
    </Base.Portal>
  </Base.Root>
}
