import { useEffect, useRef } from 'react'
import { toast, Toaster } from 'sonner'

const noticeAction = 'button ghost flex-none min-h-target-pointer [@media(any-pointer:coarse)]:min-h-target-coarse [@media(any-pointer:coarse)]:min-w-target-coarse'

export function Notices() {
  // Sonner injects unlayered CSS; its container's stacking and font still use its style prop.
  return <Toaster style={{ zIndex: 'var(--layer-notice)', fontFamily: 'inherit' }} position="bottom-right" visibleToasts={2} gap={8} offset={16}
    mobileOffset={{ left: 8, right: 8, bottom: 'calc(8px + env(safe-area-inset-bottom))' }}
    className="notices" containerAriaLabel="notifications" hotkey={['altKey', 'KeyN']}
    toastOptions={{ unstyled: true, classNames: {
      toast: 'notice flex items-center gap-[8px] w-(--width) max-w-[calc(100vw-16px)] px-[12px] py-[10px] bg-canvas text-fg border-0 rounded-control [box-shadow:var(--shadow-pop)] text-(length:--text-xs) data-[visible=false]:invisible data-[visible=false]:pointer-events-none',
      content: 'flex-1 min-w-0 wrap-anywhere', icon: 'flex-none flex [&_svg]:size-[16px]', actionButton: noticeAction,
    } }} />
}

type Id = { id?: string }

// The last focus outside the notices: where focus goes back when an undo removes its notice.
let beforeNotices: HTMLElement | null = null
if (typeof globalThis.document?.addEventListener === 'function') document.addEventListener('focusin', ({ target }) => {
  if (target instanceof HTMLElement && !target.closest('[data-sonner-toaster]')) beforeNotices = target
}, true)
const focusBack = () => (beforeNotices?.isConnected ? beforeNotices : document.querySelector<HTMLElement>('main .list-column, main .finder-rows'))?.focus()
// Focus that an undo left with nothing: the page itself, or the leaving notice (WebKit does not focus a clicked button,
// and a second click lands on the notice as it animates out).
export const focusLost = () => !document.activeElement || document.activeElement === document.body || !!document.activeElement.closest('[data-sonner-toaster]')

export const notice = {
  success(message: string, { id, duration = 2500, action }: Id & { duration?: number; action?: { label: string; run: () => void } } = {}) {
    toast.success(message, { id, duration, action: action && { label: action.label, onClick: action.run } })
  },
  loading(message: string, { id }: { id: string }) {
    toast.loading(message, { id, action: undefined })
  },
  error(message: string, { id, action }: Id & { action?: { label: 'retry'; run: () => void } } = {}) {
    toast.error(message, { id, duration: 6000, action: action && { label: action.label, onClick: action.run } })
  },
  pending<T>(promise: Promise<T>, options: { id: string; loading: string; success: string; error: string }) {
    const { id, loading, success, error } = options
    notice.loading(loading, { id })
    void promise.then(() => notice.success(success, { id }), () => notice.error(error, { id }))
  },
  undo(message: string, { id, undo, duration }: { id: string; undo: () => void; duration: 6000 }) {
    const instance = crypto.randomUUID()
    toast.custom(() => <Undo key={instance} id={id} message={message} undo={undo} duration={duration} />,
      // icon: null drops a spinner left by a loading notice with this id.
      { id, duration: Infinity, action: undefined, icon: null })
  },
  dismiss(id: string) { toast.dismiss(id) },
}

// Sonner pauses on pointer hover, but its keyboard timer can resume while the
// action still has focus. The undo deadline belongs to the mounted action.
function Undo({ id, message, undo, duration }: { id: string; message: string; undo: () => void; duration: number }) {
  const button = useRef<HTMLButtonElement>(null)
  // One undo: a second click, or a click while Sonner animates the notice out, does nothing.
  const used = useRef(false)
  useEffect(() => {
    const row = button.current!.closest<HTMLElement>('[data-sonner-toast]')!
    let active = true
    let left = duration
    let started = 0
    let timer: ReturnType<typeof setTimeout> | undefined
    const sync = () => {
      if (timer !== undefined) {
        clearTimeout(timer)
        timer = undefined
        left -= performance.now() - started
      }
      if (document.hidden || row.matches(':hover') || row.contains(document.activeElement)) return
      started = performance.now()
      timer = setTimeout(() => notice.dismiss(id), Math.max(0, left))
    }
    const focusChanged = () => queueMicrotask(() => { if (active) sync() })
    for (const event of ['pointerenter', 'pointerleave']) row.addEventListener(event, sync)
    for (const event of ['focusin', 'focusout']) row.addEventListener(event, focusChanged)
    document.addEventListener('visibilitychange', sync)
    sync()
    return () => {
      active = false
      if (used.current) requestAnimationFrame(() => { if (focusLost()) focusBack() })
      row.removeEventListener('pointerenter', sync)
      row.removeEventListener('pointerleave', sync)
      row.removeEventListener('focusin', focusChanged)
      row.removeEventListener('focusout', focusChanged)
      document.removeEventListener('visibilitychange', sync)
      clearTimeout(timer)
    }
  }, [id, duration])
  return <><span className="flex-1 min-w-0 wrap-anywhere" data-content>{message}</span><button ref={button} type="button" className={noticeAction} onClick={() => {
    if (used.current) return
    used.current = true
    if (focusLost()) focusBack()
    notice.dismiss(id)
    undo()
  }}>undo</button></>
}
