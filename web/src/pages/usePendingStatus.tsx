// The status of one pending sign-in attempt (agent accounts and MCP tools) and its one error line, an owned helper: it
// reads every second while the attempt is pending, through `useOwnedRead`. A read that fails (the agent API answered an
// error, or nothing answered) is a transport failure: polling stops, `unavailable` is set and `outage` is on the
// surface's alert until `retry`, which only reads again (GET). A read that answers is the attempt's real state:
// `onRead` applies it and says whether the attempt is still pending. Every write on the attempt (start, paste, cancel)
// runs through `write`: one that failed on a pending attempt is `unconfirmed`, and a paste the server refused is
// `refused`; `PendingStatusLine` registers both as the attempt's one outcome, so the attempt never has two. A refusal's reason stays at its field as plain
// text that describes the input; the line only announces it. The attempt and its callback and cancel controls are the
// caller's: an outage never ends or restarts one.
import { type Ref, useEffect, useRef, useState } from 'react'
import { lineText, useOwnedRead, useOwnedWrite } from './agentOutage'

// `outage` names the attempt whose status cannot be read; `answered` says a failed write still got the engine's answer.
export function useOwnedStatus<T>(attempt: string | undefined, paused: boolean,
  read: (attempt: string, signal: AbortSignal) => Promise<T>, onRead: (value: T, attempt: string) => boolean,
  { outage, answered }: { outage: (attempt: string) => string; answered: (cause: unknown) => boolean }) {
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

  // Read again (GET only); an engine that answered a write is reachable again, so `write` uses it then too.
  const retry = () => { checking.current = true; setFailed(undefined) }
  const poll = useOwnedRead<T>(() => unavailable && outage(attempt), { again: retry })
  const { run, abort } = poll
  useEffect(() => {
    if (!attempt || paused || unavailable) return
    let timer: ReturnType<typeof setTimeout>
    const next = (key: string) => void run((signal) => latest.current.read(key, signal), {
      value: (value) => {
        if (checking.current) { checking.current = false; setWrite(undefined) }
        if (latest.current.onRead(value, key)) timer = setTimeout(() => next(key), 1_000)
      },
      error: () => setFailed(key),
    })
    next(attempt)
    return () => { abort(); clearTimeout(timer) }
  }, [attempt, paused, unavailable, run, abort])

  return {
    unavailable, unconfirmed, refused, retry,
    // One write on the attempt. A write the engine answered means it is reachable again: polling resumes. A failure
    // while `pending` names a pending attempt is `unconfirmed` there (`text`); any other failure is returned, for the
    // caller's own line once no attempt is pending.
    write: async (action: () => Promise<void>, pending: () => string | undefined, text: (cause: unknown) => string) => {
      setRefusal(undefined)
      try { await action(); retry(); return undefined }
      catch (cause) {
        if (answered(cause)) retry()
        const now = pending()
        if (now === undefined) return cause
        checking.current = false
        setWrite({ attempt: now, text: text(cause) })
        return undefined
      }
    },
    // The server refused a paste on `attempt` (`why`: the field's text); no arguments clears it, as a new write does.
    refuse: (attempt?: string, why?: string) => setRefusal(attempt && why ? { attempt, text: why } : undefined),
  }
}

export type PendingStatus = ReturnType<typeof useOwnedStatus>

// The sign-in's line, the outcome of the attempt's writes: while an attempt is pending, any unconfirmed write and a
// refused paste (`refused`: the announcement; the reason is at the field); once none is pending, how it ended (`ended`).
// It goes to the surface's one alert (after the status read's outage, with a retry that only reads again) and stays
// here as plain text. `line` takes focus where the caller moves it.
export function PendingStatusLine({ status, refused, ended, line }: {
  status: PendingStatus; refused?: string; ended?: string; line?: Ref<HTMLParagraphElement>
}) {
  const { unconfirmed, retry } = status
  const text = [unconfirmed, status.refused && refused, ended].filter(Boolean).join(' ')
  useOwnedWrite(() => false, { outcome: text, retry: unconfirmed ? retry : undefined })
  return text ? <p ref={line} tabIndex={-1} className={lineText}>{text}</p> : null
}
