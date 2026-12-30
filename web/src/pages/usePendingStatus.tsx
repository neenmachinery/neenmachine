// The status of one pending sign-in attempt (agent accounts and MCP tools) and its one error line. It reads
// every second while the attempt is pending. A read that fails (the agent API answered an error, or nothing answered) is
// a transport failure: polling stops and `unavailable` is set until `retry`, which only reads again (GET). A read that
// answers is the attempt's real state: `onRead` applies it and says whether the attempt is still pending. A write on
// the attempt (start, paste, cancel) that failed is `unconfirmed`, and a paste the server refused is `refused`: both join
// the same line, so the attempt has one live region and never two errors. A refusal's reason stays at its field as plain
// text that describes the input; the line only announces it. The attempt and its callback and cancel controls are the
// caller's: an outage never ends or restarts one.
import { type Ref, useEffect, useRef, useState } from 'react'
import { lineText, AlertLine, useOutage } from './agentOutage'

export function usePendingStatus<T>(attempt: string | undefined, paused: boolean,
  read: (attempt: string, signal: AbortSignal) => Promise<T>, onRead: (value: T, attempt: string) => boolean) {
  // The attempt whose last read failed, and the last write on an attempt that got no answer: a new attempt starts
  // with a clean slate.
  const [failed, setFailed] = useState<string>()
  const [write, setWrite] = useState<{ attempt: string; text: string }>()
  const [refusal, setRefusal] = useState<{ attempt: string; text: string }>()
  // Set by `retry`: the next read that answers settles an unconfirmed write. Ordinary polling leaves its line up.
  const checking = useRef(false)
  const latest = useRef({ read, onRead })
  latest.current = { read, onRead }
  // An attempt that ended takes its notes with it, so a later attempt with the same key starts clean.
  useEffect(() => { if (!attempt) { setWrite(undefined); setRefusal(undefined) } }, [attempt])
  const unavailable = !!attempt && failed === attempt
  const unconfirmed = attempt && write?.attempt === attempt ? write.text : undefined
  const refused = attempt && refusal?.attempt === attempt ? refusal.text : undefined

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
    unavailable, unconfirmed, refused,
    // Read again (GET only); an engine that answered a write is reachable again, so callers use it then too.
    retry: () => { checking.current = true; setFailed(undefined) },
    // A write on `attempt` failed, so what the attempt holds is not known until a read answers (`what`: `cancel not
    // confirmed.`).
    unconfirm: (attempt: string, what: string) => { checking.current = false; setWrite({ attempt, text: what }) },
    // The server refused a paste on `attempt` (`why`: the field's text); no arguments clears it, as a new write does.
    refuse: (attempt?: string, why?: string) => setRefusal(attempt && why ? { attempt, text: why } : undefined),
  }
}

export type PendingStatus = ReturnType<typeof usePendingStatus>

// The sign-in's line: while an attempt is pending, its outage (`outage`), any unconfirmed write, and a refused paste
// (`refused`: the announcement; the reason is at the field); once none is pending, how it ended (`ended`). A failed read
// goes to the surface's one outage line; anything else is this attempt's own alert, plain text while the surface is
// down. Its retry only reads again. `line` takes focus where the caller moves it.
export function PendingStatusLine({ status, outage, refused, ended, line }: {
  status: PendingStatus; outage?: string; refused?: string; ended?: string; line?: Ref<HTMLParagraphElement>
}) {
  const { unavailable, unconfirmed, retry } = status
  const text = [unavailable && outage, unconfirmed, status.refused && refused, ended].filter(Boolean).join(' ')
  const report = useOutage(text ? { text, outage: unavailable, retry: unavailable || unconfirmed ? retry : undefined } : undefined, line)
  if (!text || unavailable) return report.line
  if (report.down) return <p ref={line} tabIndex={-1} className={lineText}>{text}</p>
  return <AlertLine retry={unconfirmed ? retry : undefined} line={line}>{text}</AlertLine>
}
