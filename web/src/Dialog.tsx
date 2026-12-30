import { Dialog as Base } from '@base-ui/react/dialog'
import { type KeyboardEvent, type MouseEvent, type ReactNode, type SyntheticEvent, type RefObject, useRef, useState } from 'react'
import { buttonStyle, expandedTrigger, iconButtonStyle } from './ui'
import { actsOnOnePress, isSecondPress } from './onePress'

// WebKit does not focus buttons on pointer activation. Give Dialog the real opener.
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

type Props = {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: string
  description?: ReactNode
  intent?: 'default' | 'danger'
  // 'title': the dialog's title, the same target on every open, whatever the content holds yet.
  initialFocus?: 'first' | 'cancel' | 'title' | RefObject<HTMLElement | null> | (() => HTMLElement | null)
  // Override the captured opener, or return false to leave focus alone.
  finalFocus?: (opener: HTMLElement | null) => HTMLElement | false
  // Set (true or false) by a dialog that waits on a write: it can show a write error, so its footer keeps a row for it (this popup).
  busy?: boolean
  closeLabel?: string
  closeIcon?: ReactNode
  className?: string
  children: (cancel: ReactNode, complete: (afterClose?: () => void) => void) => ReactNode
}

const transition = 'fixed z-(--layer-dialog) opacity-100 duration-160 ease-out data-[starting-style]:opacity-0 data-[ending-style]:opacity-0 data-[ending-style]:duration-120 motion-reduce:data-[open]:[transition:none] motion-reduce:data-[closed]:[transition:none]'
// Phone filter and account targets must stay full-size throughout the fade.
const popupStyle = `${transition} [:where(&)]:box-border [:where(&)]:inset-0 [:where(&)]:m-auto [:where(&)]:w-[min(560px,calc(100%-32px))] [:where(&)]:h-fit [:where(&)]:max-h-[calc(100dvh-32px)] [:where(&)]:overflow-auto [:where(&)]:overscroll-contain [:where(&)]:p-5 text-(length:--text-xs) wrap-anywhere [&_p]:mt-0 [&_p]:mb-2.5 [&_fieldset]:m-0 [&_fieldset]:border-0 [&_fieldset]:p-0 [&_form_.input]:box-border [&_form_.input]:w-full [--error-gap:6px] [--error-row:30px] data-[error-row]:[&>:is(.actions,form>.actions):has(.primary,.danger)]:mt-0 data-[error-row]:[&>:is(.actions,form>.actions):has(.primary,.danger)]:pt-(--error-row) [&>:is(.form-error,form>.form-error):has(+.actions)]:box-border [&>:is(.form-error,form>.form-error):has(+.actions)]:min-h-(--error-row) [&>:is(.form-error,form>.form-error):has(+.actions)]:m-0 [&>:is(.form-error,form>.form-error):has(+.actions)]:py-(--error-gap) [&>:is(.form-error,form>.form-error):has(+.actions)]:leading-[18px] [&_.form-error+.actions]:[--error-row:0px] [@media(max-width:700px)]:[:where(&)]:inset-[auto_0_0] [@media(max-width:700px)]:[:where(&)]:w-full [@media(max-width:700px)]:[:where(&)]:max-h-[calc(100dvh-max(12px,env(safe-area-inset-top)))] [@media(max-width:700px)]:[:where(&)]:p-[16px_max(16px,env(safe-area-inset-right))_max(16px,env(safe-area-inset-bottom))_max(16px,env(safe-area-inset-left))] [@media(max-width:700px)]:[:where(&)]:origin-bottom [@media(max-width:700px)]:[&_:is(.button,.input)]:min-h-target-coarse [@media(max-width:700px)]:[&_:is(.button,.input)]:min-w-target-coarse transition-[opacity,scale] rounded-float border-0 [box-shadow:var(--shadow-pop)] focus:outline-none [&:not(.viewer)]:bg-canvas [&:not(.viewer)]:text-fg motion-safe:[@media(min-width:701px)]:[&:not(.viewer):is([data-starting-style],[data-ending-style])]:scale-[.97] motion-safe:[@media(max-width:700px)]:[&:not(.viewer,.agent-settings):is([data-starting-style],[data-ending-style])]:scale-[.97] [&.palette]:[transition:none]`

// The trigger outside every popup that owns the popup holding node: its expanded trigger controls the popup (or a list
// inside it), and a submenu's trigger sits in its parent popup, so walk out until the trigger is outside them all.
function popupTrigger(node: Element | null) {
  for (let popup = node?.closest('.choice-popup'); popup;) {
    const trigger = [...document.querySelectorAll<HTMLElement>(expandedTrigger)].find(candidate => {
      const controls = candidate.getAttribute('aria-controls')
      const target = controls ? document.getElementById(controls) : null
      return !!target && popup!.contains(target)
    })
    if (!trigger) return null
    const next = trigger.closest('.choice-popup')
    if (!next) return trigger
    if (next === popup) return null
    popup = next
  }
  return null
}

export function Dialog({ open, onOpenChange, title, description, intent, initialFocus = 'first', finalFocus,
  busy, closeLabel = 'cancel', closeIcon, className = '', children }: Props) {
  // Take the snapshot before the popup can move initial focus. Keep it through exit.
  const [cycle, setCycle] = useState<{ open: boolean; opener: HTMLElement | null; popup: boolean }>({ open: false, opener: null, popup: false })
  if (open !== cycle.open) {
    if (open) {
      const active = document.activeElement
      // A menu item goes away when its command opens the dialog. Let Base UI restore its trigger, and give a
      // finalFocus that trigger as the opener: the one that owns the popup (still marked expanded in this render).
      const popup = !!active?.closest('.choice-popup')
      const opener = popup
        ? popupTrigger(active)
        : active instanceof HTMLElement && active !== document.body && active.isConnected ? active : null
      setCycle({ open, popup, opener })
    } else setCycle({ ...cycle, open })
  }
  const restoreFocus = finalFocus || !cycle.popup ? () => {
    const opener = cycle.opener?.isConnected ? cycle.opener : null
    const target = finalFocus ? finalFocus(opener) : opener
    return target && target.isConnected ? target : false
  } : undefined
  const cancel = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const [closing, setClosing] = useState(false)
  // Set at once, before the closing state renders: a press can arrive in between. With onePress on the submit buttons
  // (a double press, and a press before a mutation's busy state renders), it makes a dialog's primary action run once.
  const ending = useRef(false)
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
      <Base.Backdrop className={`dialog-backdrop ${transition} inset-0 bg-scrim transition-opacity [&:has(~.dialog.palette)]:[transition:none]`} forceRender />
      <Base.Popup ref={actsOnOnePress} data-primitive="" className={`dialog ${popupStyle} ${className}`} aria-modal="true" aria-busy={busy || undefined} data-error-row={busy === undefined ? undefined : ''} onKeyDown={containTab}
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
        initialFocus={intent === 'danger' || initialFocus === 'cancel' ? cancel : initialFocus === 'title' ? heading : initialFocus === 'first' ? true : initialFocus} finalFocus={restoreFocus}>
        {edge(true)}
        <Base.Title ref={heading} className="dialog-title mt-0 mb-3.5 text-lg [:is(.palette,.viewer)>&]:sr-only" tabIndex={initialFocus === 'title' ? -1 : undefined}>{title}</Base.Title>
        {description && <Base.Description render={<div />}>{description}</Base.Description>}
        {children(<Base.Close ref={cancel} data-primitive="" className={closeIcon ? `icon-button ${iconButtonStyle}` : `button ghost dialog-close ${buttonStyle} min-h-target-pointer pointer-coarse:min-h-target-coarse [@media(max-width:700px)]:min-h-target-coarse [.viewer_&]:text-[#e4e5e9] [.viewer_&]:hover:bg-[rgb(255_255_255_/_0.12)]`}
          aria-label={closeIcon ? closeLabel : undefined} disabled={busy}>{closeIcon ?? closeLabel}</Base.Close>, complete)}
        {edge(false)}
      </Base.Popup>
    </Base.Portal>
  </Base.Root>
}
