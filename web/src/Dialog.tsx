import { Dialog as Base } from '@base-ui/react/dialog'
import { type KeyboardEvent, type MouseEvent, type ReactNode, type SyntheticEvent, type RefObject, useCallback, useLayoutEffect, useRef, useState } from 'react'
import { actsOnOnePress, isSecondPress } from './onePress'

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

// A multi-step dialog keeps, as its minimum height (on a desktop, style.css), the height it had when its step last
// changed: a shorter next step leaves the spot of the button just pressed inside the dialog, so a second press there does
// not land on the backdrop and close it. Within a step the dialog fits its content. A window resize drops the minimum.
function useStepFloor(step: number | undefined) {
  const popup = useRef<HTMLElement>(null)
  // The height on screen before this render: the observer runs after layout, this effect before it.
  const height = useRef(0)
  useLayoutEffect(() => { popup.current?.style.setProperty('--dialog-step-floor', `${height.current}px`) }, [step])
  const observe = useCallback((node: HTMLElement) => {
    popup.current = node
    const observer = new ResizeObserver(() => { height.current = node.offsetHeight })
    observer.observe(node)
    const reset = () => node.style.removeProperty('--dialog-step-floor')
    window.addEventListener('resize', reset)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', reset)
      popup.current = null
    }
  }, [])
  return step === undefined ? undefined : observe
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
  // The current step of a dialog whose content changes height between steps (publish: choose the source, then name the page).
  step?: number
  closeLabel?: string
  closeIcon?: ReactNode
  className?: string
  children: (cancel: ReactNode, complete: (afterClose?: () => void) => void) => ReactNode
}

export function Dialog({ open, onOpenChange, title, description, intent, initialFocus = 'first', finalFocus,
  busy = false, step, closeLabel = 'cancel', closeIcon, className = '', children }: Props) {
  const cancel = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const [closing, setClosing] = useState(false)
  // Set at once, before the closing state renders: a press can arrive in between. With onePress on the submit buttons
  // (a double press, and a press before a mutation's busy state renders), it makes a dialog's primary action run once.
  const ending = useRef(false)
  const afterClose = useRef<(() => void) | undefined>(undefined)
  const stepFloor = useStepFloor(step)
  // The title is the popup's child: its ref reaches the popup without a second ref on the popup.
  const titleRef = useCallback((node: HTMLHeadingElement | null) => {
    heading.current = node
    return node?.parentElement ? stepFloor?.(node.parentElement) : undefined
  }, [stepFloor])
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
    if (busy || details.reason === 'outside-press' && isSecondPress(details.event)) details.cancel()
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
      <Base.Backdrop className="dialog-backdrop" forceRender />
      <Base.Popup ref={actsOnOnePress} className={`dialog ${className}`} aria-modal="true" aria-busy={busy || undefined} onKeyDown={containTab}
        // A closing dialog takes no press.
        onClickCapture={(event) => { if (ending.current) ignore(event) }}
        onSubmitCapture={(event) => { if (ending.current) ignore(event) }}
        onFocus={(event) => {
          // Native media controls can consume keyboard events before they reach the popup.
          const popup = event.currentTarget
          if (popup.contains(event.target)) setEdges(popup, popup.ownerDocument.activeElement?.matches(mediaControls) ? 0 : -1)
        }}
        onKeyUp={(event) => {
          if (event.key === 'Tab' && !event.currentTarget.ownerDocument.activeElement?.matches(mediaControls)) setEdges(event.currentTarget, -1)
        }}
        data-step={step}
        initialFocus={intent === 'danger' || initialFocus === 'cancel' ? cancel : initialFocus === 'title' ? heading : initialFocus === 'first' ? true : initialFocus} finalFocus={finalFocus}>
        {edge(true)}
        <Base.Title ref={titleRef} className="dialog-title" tabIndex={initialFocus === 'title' ? -1 : undefined}>{title}</Base.Title>
        {description && <Base.Description render={<div />}>{description}</Base.Description>}
        {children(<Base.Close ref={cancel} className={closeIcon ? 'icon-button' : 'button ghost dialog-close'}
          aria-label={closeIcon ? closeLabel : undefined} disabled={busy}>{closeIcon ?? closeLabel}</Base.Close>, complete)}
        {edge(false)}
      </Base.Popup>
    </Base.Portal>
  </Base.Root>
}
