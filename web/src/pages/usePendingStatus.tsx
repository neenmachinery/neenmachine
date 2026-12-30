// The status of one pending sign-in attempt (agent accounts and MCP tools) and its one inline error line. It reads
// every second while the attempt is pending. A read that fails (the agent API answered an error, or nothing answered) is
// a transport failure: polling stops and `unavailable` is set until `retry`, which only reads again (GET). A read that
// answers is the attempt's real state: `onRead` applies it and says whether the attempt is still pending. A write on
// the attempt (start, paste, cancel) that failed is `unconfirmed` and joins the same line, so an outage and a failed
// write are never two errors. The attempt and its callback and cancel controls are the caller's: an outage never ends
// or restarts one.
import { useEffect, useRef, useState } from 'react'
import { Button } from '../ui'

export function usePendingStatus<T>(attempt: string | undefined, paused: boolean,
  read: (attempt: string, signal: AbortSignal) => Promise<T>, onRead: (value: T, attempt: string) => boolean) {
  // The attempt whose last read failed, and the last write on an attempt that got no answer: a new attempt starts
  // with a clean slate.
  const [failed, setFailed] = useState<string>()
  const [write, setWrite] = useState<{ attempt: string; text: string }>()
  // Set by `retry`: the next read that answers settles an unconfirmed write. Ordinary polling leaves its line up.
  const checking = useRef(false)
  const latest = useRef({ read, onRead })
  latest.current = { read, onRead }
  const unavailable = !!attempt && failed === attempt
  const unconfirmed = attempt && write?.attempt === attempt ? write.text : undefined

  useEffect(() => {
    if (!attempt || paused || unavailable) return
    const ctrl = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll(key: string) {
      let value: T
      try { value = await latest.current.read(key, ctrl.signal) }
      catch { if (!ctrl.signal.aborted) setFailed(key); return }
      if (ctrl.signal.aborted) return
      if (checking.current) { checking.current = false; setWrite(undefined) }
      if (!latest.current.onRead(value, key)) return
      timer = setTimeout(() => void poll(key), 1_000)
    }
    void poll(attempt)
    return () => { ctrl.abort(); clearTimeout(timer) }
  }, [attempt, paused, unavailable])

  return {
    unavailable, unconfirmed,
    // Read again (GET only); an engine that answered a write is reachable again, so callers use it then too.
    retry: () => { checking.current = true; setFailed(undefined) },
    // A write on `attempt` failed, so what the attempt holds is not known until a read answers (`what`: `cancel not
    // confirmed.`).
    unconfirm: (attempt: string, what: string) => { checking.current = false; setWrite({ attempt, text: what }) },
  }
}

export type PendingStatus = ReturnType<typeof usePendingStatus>

// The attempt's one line: the outage (`outage`) and any unconfirmed write, with a retry that only reads.
export function PendingStatusLine({ status, outage }: { status: PendingStatus; outage: string }) {
  const { unavailable, unconfirmed, retry } = status
  if (!unavailable && !unconfirmed) return null
  return <PendingStatusError retry={retry}>{[unavailable && outage, unconfirmed].filter(Boolean).join(' ')}</PendingStatusError>
}

export function PendingStatusError({ children, retry }: { children: string; retry: () => void }) {
  return <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]">
    <p role="alert" className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{children}</p>
    <Button onClick={retry}>retry</Button>
  </div>
}
