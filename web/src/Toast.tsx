import { type FocusEvent, useLayoutEffect, useRef, useSyncExternalStore } from 'react'
import { Icon } from './AppShell'

type Action = { label: string; run: () => void }
type Item = { id: number; text: string; action?: Action }

// Small notes after an action (deleted, moved, copied), bottom left. Module state, so a note
// outlives the page that showed it (a delete that navigates away).
let items: Item[] = []
let nextId = 0
const listeners = new Set<() => void>()
const emit = () => listeners.forEach((listener) => listener())
const timers = new Map<number, ReturnType<typeof setTimeout>>()

function dismiss(id: number) {
  clearTimeout(timers.get(id))
  timers.delete(id)
  items = items.filter((item) => item.id !== id)
  emit()
}

// A note closes after a few seconds; one with an action (undo) stays longer.
function schedule({ id, action }: Item) {
  clearTimeout(timers.get(id))
  timers.set(id, setTimeout(() => dismiss(id), action ? 8000 : 4000))
}

export function toast(text: string, action?: Action) {
  const item = { id: nextId++, text, action }
  // Three at most: the oldest goes first.
  items.slice(0, -2).forEach(({ id }) => dismiss(id))
  items = [...items, item]
  emit()
  schedule(item)
}

export function Toaster() {
  const shown = useSyncExternalStore((listener) => {
    listeners.add(listener)
    return () => listeners.delete(listener)
  }, () => items)
  return (
    <div className="toasts" role="status" aria-live="polite">
      {shown.map((item) => <Note key={item.id} item={item} />)}
    </div>
  )
}

// The timer waits while the pointer is on the note or focus is in it, so its action stays reachable.
// When the note closes with focus in it (dismissed, or pushed out by a fourth note), focus goes back to
// where it came from, else to the next note.
let returnFocus: HTMLElement | null = null
function Note({ item }: { item: Item }) {
  const { id, text, action } = item
  const note = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const element = note.current!
    // Runs before the note leaves the DOM, so focus is still in it.
    return () => {
      if (!element.contains(document.activeElement)) return
      const next = [...element.parentElement?.children ?? []].find((other) => other !== element)
      ;(returnFocus?.isConnected ? returnFocus : next?.querySelector<HTMLElement>('.icon-button'))?.focus()
    }
  }, [])
  const resume = (note: HTMLElement) => {
    if (!note.matches(':hover') && !note.contains(document.activeElement)) schedule(item)
  }
  const close = (run?: () => void) => {
    dismiss(id)
    run?.()
  }
  return (
    <div ref={note} className="toast"
      onPointerEnter={() => clearTimeout(timers.get(id))}
      onPointerLeave={(event) => resume(event.currentTarget)}
      onFocus={(event: FocusEvent<HTMLElement>) => {
        clearTimeout(timers.get(id))
        if (!event.currentTarget.contains(event.relatedTarget)) returnFocus = event.relatedTarget as HTMLElement | null
      }}
      onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) resume(event.currentTarget) }}>
      <span>{text}</span>
      {action && <button type="button" className="button ghost" onClick={() => close(action.run)}>{action.label}</button>}
      <button type="button" className="icon-button" aria-label="dismiss" onClick={() => close()}><Icon name="close" /></button>
    </div>
  )
}
