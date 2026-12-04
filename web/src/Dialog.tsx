import { Dialog as Base } from '@base-ui/react/dialog'
import { type KeyboardEvent, type MouseEvent, type ReactNode, type RefObject, useRef, useState } from 'react'

// WebKit does not focus buttons on pointer activation. Give Base UI the real opener.
export function openDialog(event: MouseEvent<HTMLButtonElement>, open: () => void) {
  event.currentTarget.focus({ preventScroll: true })
  open()
}

export const modalSelector = '.dialog[data-open]'

function tabStops(popup: HTMLElement) {
  return [...popup.querySelectorAll<HTMLElement>('input, button, select, textarea, a[href], [tabindex]')]
    .filter(node => node.tabIndex >= 0 && !node.matches(':disabled, input[type="hidden"], [data-dialog-edge]') &&
      !node.closest('[hidden], [inert]') && node.getClientRects().length && getComputedStyle(node).visibility === 'visible')
    .sort((a, b) => (a.tabIndex || Infinity) - (b.tabIndex || Infinity))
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
  const wrap = !first ? popup : target === (event.shiftKey ? first : last) ? (event.shiftKey ? last : first) : null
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
  initialFocus?: 'first' | 'cancel' | RefObject<HTMLElement | null>
  busy?: boolean
  closeLabel?: string
  className?: string
  children: (cancel: ReactNode, complete: (afterClose?: () => void) => void) => ReactNode
}

export function Dialog({ open, onOpenChange, title, description, intent, initialFocus = 'first',
  busy = false, closeLabel = 'cancel', className = '', children }: Props) {
  const cancel = useRef<HTMLButtonElement>(null)
  const [closing, setClosing] = useState(false)
  const afterClose = useRef<(() => void) | undefined>(undefined)
  const complete = (action?: () => void) => {
    afterClose.current = action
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
    if (busy) details.cancel()
    else if (!next) complete()
  }} onOpenChangeComplete={(next) => {
    if (next) return
    // Keep session callers mounted through Base UI's exit transition.
    onOpenChange(false)
    setClosing(false)
    const action = afterClose.current
    afterClose.current = undefined
    action?.()
  }}>
    <Base.Portal>
      <Base.Backdrop className="dialog-backdrop" />
      <Base.Popup className={`dialog ${className}`} aria-modal="true" aria-busy={busy || undefined} onKeyDown={containTab}
        onKeyUp={(event) => { if (event.key === 'Tab') setEdges(event.currentTarget, -1) }}
        initialFocus={intent === 'danger' || initialFocus === 'cancel' ? cancel : initialFocus === 'first' ? true : initialFocus}>
        {edge(true)}
        <Base.Title className="dialog-title">{title}</Base.Title>
        {description && <Base.Description render={<div />}>{description}</Base.Description>}
        {children(<Base.Close ref={cancel} className="button ghost dialog-close" disabled={busy}>{closeLabel}</Base.Close>, complete)}
        {edge(false)}
      </Base.Popup>
    </Base.Portal>
  </Base.Root>
}
