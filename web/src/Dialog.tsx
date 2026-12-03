import { Dialog as Base } from '@base-ui/react/dialog'
import { type MouseEvent, type ReactNode, type RefObject, useRef, useState } from 'react'

// WebKit does not focus buttons on pointer activation. Give Base UI the real opener.
export function openDialog(event: MouseEvent<HTMLButtonElement>, open: () => void) {
  event.currentTarget.focus({ preventScroll: true })
  open()
}

export const modalSelector = '.dialog[data-open]'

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
      <Base.Popup className={`dialog ${className}`} aria-modal="true" aria-busy={busy || undefined}
        initialFocus={intent === 'danger' || initialFocus === 'cancel' ? cancel : initialFocus === 'first' ? true : initialFocus}>
        <Base.Title className="dialog-title">{title}</Base.Title>
        {description && <Base.Description render={<div />}>{description}</Base.Description>}
        {children(<Base.Close ref={cancel} className="button ghost dialog-close" disabled={busy}>{closeLabel}</Base.Close>, complete)}
      </Base.Popup>
    </Base.Portal>
  </Base.Root>
}
