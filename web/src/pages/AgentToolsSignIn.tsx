// NM-260 M3: OAuth sign-in for one MCP server at a time. The provider URL goes straight into a tab opened before the
// request (so no pop-up blocker); it is never shown as text or kept in state. On another device the provider's
// redirect to the engine's loopback address fails, so the operator pastes the address the browser shows.
import { type FormEvent, useEffect, useId, useRef, useState } from 'react'
import { Button, Input } from '../ui'
import { PendingStatusLine, useOwnedStatus } from './usePendingStatus'
import { useOwnedRead } from './agentOutage'
import { cancelMcpSignIn, MainRefusal, type McpSignIn, type McpSignInState, readMcpSignIn, startMcpSignIn, submitMcpSignIn } from './agentMainApi'

export type SignInAttempt = { name: string; state: McpSignInState; submitted?: boolean; provider?: string; closed?: true }

const live = (state?: McpSignInState) => state === 'starting' || state === 'pending'
// The same text as the server's `callback_url_invalid` refusal (mcp_servers._CALLBACK).
const invalid = 'address not accepted: paste the address the sign-in sent your browser to. it starts with http://127.0.0.1.'
const loopback = new Set(['127.0.0.1', 'localhost', '[::1]'])
// The server's rule: https, or http only on the loopback address.
const openable = (url: URL) => !url.username && !url.password
  && (url.protocol === 'https:' || (url.protocol === 'http:' && loopback.has(url.hostname)))
// An attempt the server reports: a live one wherever it runs, else this row's own outcome.
const adopt = (found: McpSignIn | undefined, name: string): SignInAttempt | undefined => !found?.name ? undefined
  : live(found.state) ? { name: found.name, state: found.state, submitted: found.submitted }
  : found.name === name ? { name, state: found.state } : undefined

export function useMcpSignIn(refresh: () => void) {
  const [attempt, setAttempt] = useState<SignInAttempt>()
  // The attempt as last set, read when a write fails before the next render.
  const current = useRef(attempt)
  current.current = attempt
  const set = (next?: SignInAttempt) => { current.current = next; setAttempt(next) }
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const writing = useRef(false)
  const polled = live(attempt?.state) ? attempt!.name : undefined

  // A sign-in started in another tab, or before a reload, is shown on its row so it can be finished or cancelled. A
  // failed lookup says nothing: no attempt is known, and every row can start one.
  const { run: discover, abort: stopDiscovery } = useOwnedRead<McpSignIn>(() => false)
  useEffect(() => {
    void discover(readMcpSignIn, { value: (found) => {
      if (found.name && live(found.state)) setAttempt((current) => current ?? { name: found.name!, state: found.state, submitted: found.submitted })
    } })
    return stopDiscovery
  }, [discover, stopDiscovery])

  // A new state makes any earlier error stale, so the poll clears it whenever the attempt moves.
  const status = useOwnedStatus(polled, busy, (_, signal) => readMcpSignIn(signal), (found, name) => {
    if (found.name !== name || !live(found.state)) {
      setError('')
      set({ name, state: found.name === name ? found.state : 'ended' })
      if (found.name === name && found.state === 'succeeded') refresh()
      return false
    }
    setAttempt((current) => {
      if (!current || (current.state === found.state && current.submitted === found.submitted)) return current
      setError('')
      return { ...current, state: found.state, submitted: found.submitted }
    })
    return true
  }, { outage: () => 'cannot check this sign-in: the agent engine is unavailable.',
    answered: (cause) => cause instanceof MainRefusal && cause.status < 500 })

  // One write at a time. `send` runs it through the attempt's status (`status.write`): a failure on a still pending
  // attempt joins the attempt's one status line (the server's reason when it answered); otherwise it is the panel's
  // error. A paste the server refused is answered inside `callback`: its reason at the field, announced by the line.
  async function run(failure: string, send: (pending: () => string | undefined, text: (cause: unknown) => string) => Promise<unknown>) {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    setError('')
    try {
      const cause = await send(() => current.current?.state === 'pending' ? current.current.name : undefined,
        (cause) => cause instanceof MainRefusal && cause.status < 500 ? cause.message : failure)
      if (cause) setError(cause instanceof MainRefusal ? cause.message : failure)
    }
    finally { writing.current = false; setBusy(false) }
  }

  function start(name: string, revision: string) {
    if (writing.current || live(attempt?.state)) return
    const opened = window.open('about:blank', '_blank')
    if (!opened) { set({ name, state: 'idle' }); setError('allow pop-ups for this site, then sign in again.'); return }
    opened.opener = null
    try { opened.document.title = 'sign-in'; opened.document.body.textContent = 'opening sign-in…' } catch { /* not ours to write */ }
    set({ name, state: 'starting' })
    void run('could not open sign-in. reload the list and try again.', (attemptOf, text) => status.write(async () => {
      try {
        const { provider, authorization_url } = await startMcpSignIn(revision, name)
        const url = new URL(authorization_url)
        if (!openable(url) || opened.closed) {
          opened.close()
          await cancelMcpSignIn(name).catch(() => undefined)
          set({ name, state: 'cancelled', ...(opened.closed && { closed: true }) })
          return
        }
        opened.location.assign(url.href)
        set({ name, state: 'pending', provider })
      } catch (cause) {
        opened.close()
        if (cause instanceof MainRefusal && cause.code === 'sign_in_failed') set({ name, state: 'failed' })
        else if (cause instanceof MainRefusal && cause.code !== 'sign_in_pending') set({ name, state: 'idle' })
        else {
          // Another tab started one, or the reply never came: show what the server holds where it belongs.
          const found = await readMcpSignIn(new AbortController().signal).catch(() => undefined)
          set(adopt(found, name) ?? { name, state: 'idle' })
        }
        throw cause
      }
    }, attemptOf, text))
  }

  function callback(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const field = event.currentTarget.querySelector('input')!
    const value = field.value.trim()
    field.value = ''
    const name = attempt?.state === 'pending' ? attempt.name : undefined
    if (!name || !value) return
    void run('address not confirmed.', (attemptOf, text) => status.write(async () => {
      try {
        const found = await submitMcpSignIn(name, value)
        setAttempt((current) => current && { ...current, submitted: found.submitted })
      } catch (cause) {
        if (cause instanceof MainRefusal && (cause.code === 'sign_in_expired' || cause.code === 'sign_in_ended' || cause.code === 'sign_in_not_pending')) {
          set({ name, state: 'expired' })
          return
        }
        if (!(cause instanceof MainRefusal) || cause.status >= 500) throw cause
        status.refuse(name, cause.code === 'invalid' ? invalid : cause.message)
      }
    }, attemptOf, text))
  }

  function cancel() {
    const name = attempt?.state === 'pending' ? attempt.name : undefined
    if (!name) return
    void run('cancel not confirmed.', (attemptOf, text) => status.write(async () => {
      try {
        const { state } = await cancelMcpSignIn(name)
        set({ name, state })
        if (state === 'succeeded') refresh()
      } catch (cause) {
        if (cause instanceof MainRefusal && cause.code === 'sign_in_not_pending') { set({ name, state: 'ended' }); return }
        throw cause
      }
    }, attemptOf, text))
  }

  // Any other write on the row makes its old sign-in result stale.
  function clear(name: string) {
    if (attempt?.name !== name || live(attempt.state)) return
    set(undefined)
    setError('')
  }

  return { attempt, error, busy, active: live(attempt?.state), status, start, callback, cancel, clear }
}

export type SignIn = ReturnType<typeof useMcpSignIn>

const ended: Partial<Record<McpSignInState, string>> = {
  failed: 'sign-in failed. check the server’s sign-in settings, then sign in again.',
  expired: 'this sign-in expired or ended. sign in again.',
  ended: 'this sign-in expired or ended. sign in again.',
}

// The row's own panel: where the attempt stands, the paste field while it waits, and how it ended. The row's
// `sign in` is the one retry control; at an end, focus that fell with the panel's controls goes to the status line.
export function SignInPanel({ signIn }: { signIn: SignIn }) {
  const { attempt, error, busy, status, callback, cancel } = signIn
  const paste = useRef<HTMLInputElement>(null)
  const line = useRef<HTMLParagraphElement>(null)
  const reason = useId()
  const [shown, setShown] = useState(false)
  const state = attempt?.state
  const waiting = state === 'pending' && !attempt!.submitted
  useEffect(() => { if (waiting) paste.current?.focus() }, [waiting])
  // A refused paste: the field is empty again and takes focus for the next try.
  useEffect(() => { if (waiting && status.refused) paste.current?.focus() }, [waiting, status.refused])
  useEffect(() => {
    if (!state || live(state) || state === 'idle') return
    const active = document.activeElement
    if (!active || active === document.body || active === line.current?.closest('li')) line.current?.focus({ preventScroll: true })
  }, [state])
  if (!attempt) return null
  const { provider, submitted } = attempt
  const failure = ended[attempt.state]
  return <div className="grid min-w-0 gap-2 border-l-[3px] border-line-soft bg-toolbar p-[8px] font-mono text-xs">
    {state === 'starting' && <p role="status" className="m-0">opening sign-in…</p>}
    {state === 'pending' && !status.unavailable && (submitted ? <p role="status" className="m-0">finishing sign-in…</p>
      : <p role="status" className="m-0 wrap-anywhere">{provider
        ? <>sign in at <strong className="font-normal">{provider}</strong>. expires in about 5 minutes.</>
        : 'sign-in is pending. it expires about 5 minutes after it started.'}</p>)}
    {state === 'pending' && <PendingStatusLine status={status} refused="the sign-in address was refused." />}
    {state === 'pending' && <form className="grid min-w-0 gap-[6px]" autoComplete="off" onSubmit={callback}>
      {!submitted && <label className="w-full">after you sign in, paste the full address from the browser’s address bar, even if the page did not load.
        <Input ref={paste} className="mt-[4px] w-full bg-canvas!" aria-label="sign-in address" type={shown ? 'text' : 'password'} inputMode="url"
          autoComplete="off" spellCheck={false} maxLength={4096} required readOnly={busy}
          aria-invalid={!!status.refused || undefined} aria-describedby={status.refused ? reason : undefined} />
      </label>}
      {status.refused && <p id={reason} className="m-0 wrap-anywhere text-danger">{status.refused}</p>}
      <div className="flex flex-wrap items-center gap-1">
        {!submitted && <Button type="submit" busy={busy} failed={!!status.refused}>submit address</Button>}
        {!submitted && <Button aria-pressed={shown} onClick={() => setShown((value) => !value)}>show address</Button>}
        <Button disabled={busy} onClick={cancel}>cancel sign-in</Button>
      </div>
    </form>}
    {state === 'succeeded' && <p ref={line} tabIndex={-1} role="status" className="m-0 wrap-anywhere outline-none focus-visible:focus-indicator">
      signed in. the main agent uses it after <code>bin/nm up agent</code>.</p>}
    {state === 'cancelled' && <p ref={line} tabIndex={-1} role="status" className="m-0 wrap-anywhere outline-none focus-visible:focus-indicator">
      {attempt.closed ? 'sign-in cancelled: the sign-in tab was closed.' : 'sign-in cancelled.'}</p>}
    {state !== 'pending' && <PendingStatusLine status={status} line={line}
      ended={state === 'failed' && error ? error : [failure, error].filter(Boolean).join(' ')} />}
  </div>
}
