// The status polling of one pending sign-in attempt (agent accounts and MCP tools). It reads every second while the
// attempt is pending. A read that fails (the agent API answered an error, or nothing answered) is a transport failure:
// polling stops and `unavailable` is set until `retry`, which only reads again (GET). A read that answers is the
// attempt's real state: `onRead` applies it and says whether the attempt is still pending. The attempt and its
// callback and cancel controls are the caller's: an outage never ends or restarts one.
import { useEffect, useRef, useState } from 'react'
import { Button } from '../ui'

export function usePendingStatus<T>(attempt: string | undefined, paused: boolean,
  read: (attempt: string, signal: AbortSignal) => Promise<T>, onRead: (value: T, attempt: string) => boolean) {
  // The attempt whose last read failed: a new attempt starts with a clean slate.
  const [failed, setFailed] = useState<string>()
  const latest = useRef({ read, onRead })
  latest.current = { read, onRead }
  const unavailable = !!attempt && failed === attempt

  useEffect(() => {
    if (!attempt || paused || unavailable) return
    const ctrl = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll(key: string) {
      let value: T
      try { value = await latest.current.read(key, ctrl.signal) }
      catch { if (!ctrl.signal.aborted) setFailed(key); return }
      if (ctrl.signal.aborted || !latest.current.onRead(value, key)) return
      timer = setTimeout(() => void poll(key), 1_000)
    }
    void poll(attempt)
    return () => { ctrl.abort(); clearTimeout(timer) }
  }, [attempt, paused, unavailable])

  return { unavailable, retry: () => setFailed(undefined) }
}

// The one inline outage line of a pending attempt: what cannot be checked, and a retry that only reads.
export function PendingStatusError({ children, retry }: { children: string; retry: () => void }) {
  return <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]">
    <p role="alert" className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{children}</p>
    <Button onClick={retry}>retry</Button>
  </div>
}
