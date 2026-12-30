import { type ComponentProps, type ReactNode, useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'
import { Dialog, openDialog } from './Dialog'
import { ariaKeys, shortcuts } from './shortcuts'
import { Button, holdsFocus, ignoreHotkey, Popover, SearchField } from './ui'

const sheetQuery = () => window.matchMedia('(max-width: 700px), (pointer: coarse)')
const watchSheet = (change: () => void) => {
  const media = sheetQuery()
  media.addEventListener('change', change)
  return () => media.removeEventListener('change', change)
}

// `name` is the trigger's text (default `filters`); `label` names its popup.
export function FilterDisclosure({ label, name = 'filters', activeCount, search, resultTarget, children }: {
  label: string; name?: string; activeCount: number; search?: Omit<ComponentProps<typeof SearchField>, 'id'>; resultTarget?: () => HTMLElement | null | undefined; children: ReactNode
}) {
  const sheet = useSyncExternalStore(watchSheet, () => sheetQuery().matches)
  const [phoneOpen, setPhoneOpen] = useState(false)
  const returnTo = useRef<HTMLElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const id = useId()
  const shortcut = shortcuts.everywhere.search
  const hasSearch = !!search
  if (!sheet && phoneOpen) setPhoneOpen(false)

  useEffect(() => {
    if (!hasSearch) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (!shortcut.keys.includes(event.key) || ignoreHotkey(event) || holdsFocus()) return
      event.preventDefault()
      trigger.current?.focus({ preventScroll: true })
      trigger.current?.click()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [hasSearch, shortcut])

  const button = <Button ref={trigger} aria-label={activeCount ? `${name}, ${activeCount} active` : name}
    aria-keyshortcuts={search ? ariaKeys(shortcut) : undefined}
    className={`${activeCount > 0 ? 'text-fg' : 'ghost'} shrink-0 [@media(max-width:700px)]:min-h-target-coarse`} {...(sheet && { 'aria-haspopup': 'dialog', 'aria-expanded': phoneOpen,
      onClick: (event: React.MouseEvent<HTMLButtonElement>) => openDialog(event, () => {
        returnTo.current = null
        setPhoneOpen(true)
      }) })}>
    {name}{activeCount > 0 && ` · ${activeCount}`}
  </Button>
  // ArrowDown still takes search to its first result, but only after the overlay releases focus.
  const content = (goTo: (target: HTMLElement) => void) => <div onKeyDown={event => {
    if (event.key !== 'ArrowDown' || event.target !== document.getElementById(id) || event.altKey || event.ctrlKey || event.metaKey || event.nativeEvent.isComposing) return
    const target = resultTarget?.()
    if (!target) return
    event.preventDefault()
    goTo(target)
  }} role={search ? 'search' : undefined} aria-label={search?.label}
    className="flex w-[min(20rem,calc(100vw-36px))] max-w-full flex-col gap-2 [&_.search-field]:w-full [@media(max-width:700px)]:[--spacing-target-pointer:var(--spacing-target-coarse)]">
    {search && <SearchField {...search} id={id} />}
    {children}
  </div>
  if (!sheet) return <Popover label={label} trigger={button} initialFocusId={search ? id : undefined}>{(close) => <>
    {content(target => close(() => target.isConnected ? target : null))}<div className="mt-2"><Button className="ghost" onClick={() => close()}>done</Button></div>
  </>}</Popover>
  return <>{button}<Dialog open={phoneOpen} onOpenChange={setPhoneOpen} title={label} closeLabel="done"
    initialFocus={search ? () => document.getElementById(id) : undefined} finalFocus={() => returnTo.current?.isConnected ? returnTo.current : trigger.current ?? false}>
    {(done, close) => <>{content(target => { returnTo.current = target; close() })}<div className="mt-2">{done}</div></>}
  </Dialog></>
}
