import { useSyncExternalStore } from 'react'

export const date = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
})

export function Time({ iso }: { iso: string }) {
  return <time dateTime={iso}>{date.format(new Date(iso))}</time>
}

const day = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short' })
const dayOfYear = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' })

// One clock for all visible relative times. Wake on a visible tab after a suspended timer.
const listeners = new Set<() => void>()
let now = Date.now()
let timer: ReturnType<typeof setInterval> | undefined

function refresh() {
  now = Date.now()
  for (const notify of listeners) notify()
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') refresh()
}

function subscribe(listener: () => void) {
  if (!listeners.size) {
    now = Date.now()
    timer = setInterval(refresh, 30_000)
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibilityChange)
  }
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
    if (!listeners.size) {
      if (timer !== undefined) clearInterval(timer)
      timer = undefined
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }
}

function snapshot() {
  // A route render after a clock jump should not wait for the next interval.
  const current = Date.now()
  if (Math.abs(current - now) >= 1000) now = current
  return now
}

// "just now", "4 min ago", "3 h ago", "6 d ago", then "Dec 4" ("Dec 4, 2025" in another year): short, with no time
// zone, and the same in every engine. The full time is also in the accessible name.
export function Ago({ iso }: { iso: string }) {
  const at = new Date(iso)
  const current = useSyncExternalStore(subscribe, snapshot, snapshot)
  const minutes = Math.floor((current - at.getTime()) / 60_000)
  const text = minutes < 1 ? 'just now' : minutes < 60 ? `${minutes} min ago` : minutes < 24 * 60 ? `${Math.floor(minutes / 60)} h ago`
    : minutes < 7 * 24 * 60 ? `${Math.floor(minutes / (24 * 60))} d ago`
    : (at.getFullYear() === new Date().getFullYear() ? day : dayOfYear).format(at)
  const exact = date.format(at)
  return <time dateTime={iso} title={exact} aria-label={`${text}; ${exact}`}>{text}</time>
}
