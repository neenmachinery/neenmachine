// The one owner of engine-outage announcements on an agent surface (the /agent page with its panels, the dock, the
// accounts dialog). One outage is one announcement per surface: every reader there whose read failed reports it here
// instead of showing an alert of its own, and the first reader to report shows the surface's one alert line. The line
// holds each failed read's sentence, any error that came up during the outage, and one retry that reads again only what
// failed (GET). An error that is not an outage (a write or a field the server refused) stays inline text next to its
// control: an alert of its own while the surface is up, plain text the line mentions while it is down.
import { createContext, type ReactNode, type Ref, useContext, useId, useLayoutEffect, useRef, useSyncExternalStore } from 'react'
import { Button, StateMessage } from '../ui'

// `retry` reads again (GET only); `outage`: a read failed, rather than a write or field refused.
export type Report = { text: string; outage: boolean; retry?: () => void }
type Entry = Report & { during: boolean }

class Owner {
  private entries = new Map<string, Entry>()
  private listeners = new Set<() => void>()
  private version = 0
  subscribe = (listener: () => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener) } }
  snapshot = () => this.version
  // The reader that shows the line: the first whose read is still failing.
  head() { for (const [key, entry] of this.entries) if (entry.outage) return key }
  set(key: string, report: Report | undefined) {
    const old = this.entries.get(key)
    if (!report) { if (!old) return; this.entries.delete(key) }
    else if (old && old.text === report.text && old.outage === report.outage) { old.retry = report.retry; return }
    // A non-outage error joins the line only if it came up while the surface was down.
    else this.entries.set(key, { ...report, during: old?.text === report.text ? old.during : !!this.head() })
    this.version++
    for (const listener of this.listeners) listener()
  }
  line() {
    const entries = [...this.entries.values()]
    return {
      text: [...entries.filter((entry) => entry.outage), ...entries.filter((entry) => !entry.outage && entry.during)].map((entry) => entry.text).join(' '),
      retry: () => { for (const entry of entries) if (entry.outage) entry.retry?.() },
      retries: entries.some((entry) => entry.outage && entry.retry),
    }
  }
}

const Surface = createContext<Owner | null>(null)

export function OutageSurface({ children }: { children: ReactNode }) {
  const owner = useRef<Owner>(null)
  owner.current ??= new Owner()
  return <Surface value={owner.current}>{children}</Surface>
}

// Reports what this reader cannot do now (`undefined`: nothing). `line` is the surface's alert when this reader shows it,
// else null; `down` says whether the surface has an outage, so an inline error knows whether to be an alert itself.
export function useOutage(report: Report | undefined, focus?: Ref<HTMLParagraphElement>) {
  const owner = useContext(Surface)
  if (!owner) throw new Error('useOutage outside an OutageSurface')
  const key = useId()
  useSyncExternalStore(owner.subscribe, owner.snapshot)
  useLayoutEffect(() => { owner.set(key, report) }, [owner, key, report?.text, report?.outage, report?.retry])
  useLayoutEffect(() => () => owner.set(key, undefined), [owner, key])
  const head = owner.head()
  if (head !== key) return { line: null, down: !!head }
  const { text, retry, retries } = owner.line()
  return { line: <AlertLine retry={retries ? retry : undefined} line={focus}>{text}</AlertLine>, down: true }
}

// An inline error that is not an outage: its own alert while the surface is up, plain text while it is down.
export function useInlineError(text: string | undefined) {
  return useOutage(text ? { text, outage: false } : undefined).down ? undefined : 'alert' as const
}

export const lineText = 'm-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))] outline-none focus-visible:focus-indicator'

export function AlertLine({ children, retry, line }: { children: string; retry?: () => void; line?: Ref<HTMLParagraphElement> }) {
  return <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]">
    <p ref={line} tabIndex={-1} role="alert" className={lineText}>{children}</p>
    {retry && <Button onClick={retry}>retry</Button>}
  </div>
}

// A panel read that failed, where its content goes: the surface's line when this reader shows it, else `children` (by
// default its sentence as plain text). `compact`: a strip above content that is still shown.
export function ReadFailed({ text, retry, compact, children }: { text: string; retry: () => void; compact?: boolean; children?: ReactNode }) {
  const { line } = useOutage({ text, outage: true, retry })
  if (line) return <div className={compact ? 'px-gutter py-2' : 'page-body page-state box-border max-w-reading px-gutter pt-7 pb-16'}>{line}</div>
  return children === undefined ? <StateMessage message={text} /> : children
}
