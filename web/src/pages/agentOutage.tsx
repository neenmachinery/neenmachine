// The one owner of problem announcements on an agent surface (the /agent page with its panels, the dock, the accounts
// dialog). No other agent component renders an alert (check/agent-alerts.test.ts fails if one does): a reader whose
// read failed calls `useReadFailure`, a write or field the server refused calls `useRefusal`, and the surface's one
// `SurfaceAlert`, placed once by the surface, lists every current problem in one line: failed reads first, then refused
// actions. Its one retry calls only the rereads (GET) of what failed; it never replays a write. Text next to a control
// stays plain, tied to the control with `aria-describedby`.
import { createContext, type ReactNode, useContext, useId, useLayoutEffect, useRef, useSyncExternalStore } from 'react'
import { Button } from '../ui'

// `retry` reads again (GET only); `read`: a read failed, rather than a write or field refused.
type Entry = { text: string; read: boolean; retry?: () => void }

class Owner {
  private entries = new Map<string, Entry>()
  private listeners = new Set<() => void>()
  private version = 0
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener) } }
  snapshot = () => this.version
  set(key: string, entry: Entry | undefined) {
    const old = this.entries.get(key)
    if (!entry) { if (!old) return; this.entries.delete(key) }
    else if (old && old.text === entry.text && old.read === entry.read) { old.retry = entry.retry; return }
    else this.entries.set(key, entry)
    this.version++
    for (const listener of this.listeners) listener()
  }
  line() {
    const entries = [...this.entries.values()]
    const ordered = [...entries.filter((entry) => entry.read), ...entries.filter((entry) => !entry.read)]
    return {
      // Two readers that failed the same way (two step details) are one sentence.
      text: [...new Set(ordered.map((entry) => entry.text))].join(' '),
      retries: entries.filter((entry) => entry.retry).map((entry) => entry.retry!),
    }
  }
}

const Surface = createContext<Owner | null>(null)

export function OutageSurface({ children }: { children: ReactNode }) {
  const owner = useRef<Owner>(null)
  owner.current ??= new Owner()
  return <Surface value={owner.current}>{children}</Surface>
}

function useOwner() {
  const owner = useContext(Surface)
  if (!owner) throw new Error('an agent problem reported outside an OutageSurface')
  return owner
}

function useProblem(entry: Entry | undefined) {
  const owner = useOwner()
  const key = useId()
  useLayoutEffect(() => { owner.set(key, entry) }, [owner, key, entry?.text, entry?.read, entry?.retry])
  useLayoutEffect(() => () => owner.set(key, undefined), [owner, key])
}

// A read that failed (`text`, or nothing while it is fine); `retry` reads it again.
export function useReadFailure(text: string | false | null | undefined, retry?: () => void) {
  useProblem(text ? { text, read: true, retry } : undefined)
}

// A write or field the server refused; `retry`, when given, only reads again what the write left unknown.
export function useRefusal(text: string | false | null | undefined, retry?: () => void) {
  useProblem(text ? { text, read: false, retry } : undefined)
}

// `useRefusal` where a hook cannot go (inside a modal's own surface).
export function Refused({ text }: { text: string | undefined }) {
  useRefusal(text)
  return null
}

// A panel read that failed: reported to the surface; `children` (content still shown, such as the last loaded list or a
// way back from a record that is gone) stay. No `retry`: reading again cannot help (not found, unsupported).
export function ReadFailed({ text, retry, children }: { text: string; retry?: () => void; children?: ReactNode }) {
  useReadFailure(text, retry)
  return children
}

export const lineText = 'm-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))] outline-none focus-visible:focus-indicator'

// The surface's one alert region: always mounted, shown only while there is a problem (a role=alert that appears is
// announced), so an empty region takes no space and is not in the accessibility tree.
export function SurfaceAlert({ className = 'px-gutter py-2' }: { className?: string }) {
  const owner = useOwner()
  useSyncExternalStore(owner.subscribe, owner.snapshot)
  const { text, retries } = owner.line()
  return <div className={`agent-alert ${text ? 'flex' : 'hidden'} flex-wrap items-baseline gap-x-[12px] gap-y-[6px] ${className}`}>
    <p role="alert" className={lineText}>{text}</p>
    {retries.length > 0 && <Button onClick={() => { for (const retry of retries) retry() }}>retry</Button>}
  </div>
}
