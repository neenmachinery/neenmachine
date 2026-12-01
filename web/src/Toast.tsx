import { useSyncExternalStore } from 'react'
import { Icon } from './AppShell'

type Action = { label: string; run: () => void }
type Item = { id: number; text: string; action?: Action }

// Small notes after an action (deleted, moved, copied), bottom left. Module state, so a note
// outlives the page that showed it (a delete that navigates away).
let items: Item[] = []
let nextId = 0
const listeners = new Set<() => void>()
const emit = () => listeners.forEach((listener) => listener())

function dismiss(id: number) {
  items = items.filter((item) => item.id !== id)
  emit()
}

// Show a note for a few seconds; one with an action (undo) stays longer.
export function toast(text: string, action?: Action) {
  const id = nextId++
  // Three at most: the oldest goes first.
  items = [...items.slice(-2), { id, text, action }]
  emit()
  setTimeout(() => dismiss(id), action ? 8000 : 4000)
}

export function Toaster() {
  const shown = useSyncExternalStore((listener) => {
    listeners.add(listener)
    return () => listeners.delete(listener)
  }, () => items)
  return (
    <div className="toasts" role="status" aria-live="polite">
      {shown.map(({ id, text, action }) => (
        <div key={id} className="toast">
          <span>{text}</span>
          {action && <button type="button" className="button ghost" onClick={() => { dismiss(id); action.run() }}>{action.label}</button>}
          <button type="button" className="icon-button" aria-label="dismiss" onClick={() => dismiss(id)}><Icon name="close" /></button>
        </div>
      ))}
    </div>
  )
}
