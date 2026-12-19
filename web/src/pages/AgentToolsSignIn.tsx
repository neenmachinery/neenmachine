// NM-260 M3: OAuth sign-in for one MCP server at a time. The provider URL goes straight into a tab opened before the
// request (so no pop-up blocker); it is never shown as text or kept in state. On another device the provider's
// redirect to the engine's loopback address fails, so the operator pastes the address the browser shows.
import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Button, Input } from '../ui'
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
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const writing = useRef(false)
  // The provider tab this view opened, so cancel can close it.
  const tab = useRef<Window | null>(null)
  const polled = live(attempt?.state) ? attempt!.name : undefined

  // A sign-in started in another tab, or before a reload, is shown on its row so it can be finished or cancelled.
  useEffect(() => {
    const ctrl = new AbortController()
    void readMcpSignIn(ctrl.signal).then((found) => {
      if (!ctrl.signal.aborted && found.name && live(found.state)) {
        setAttempt((current) => current ?? { name: found.name!, state: found.state, submitted: found.submitted })
      }
    }, () => undefined)
    return () => ctrl.abort()
  }, [])

  // A new state makes any earlier error stale, so the poll clears it whenever the attempt moves.
  useEffect(() => {
    if (!polled || busy) return
    const ctrl = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll(name: string) {
      try {
        const found = await readMcpSignIn(ctrl.signal)
        if (ctrl.signal.aborted) return
        if (found.name !== name || !live(found.state)) {
          setError('')
          setAttempt({ name, state: found.name === name ? found.state : 'ended' })
          if (found.name === name && found.state === 'succeeded') refresh()
          return
        }
        setAttempt((current) => {
          if (!current || (current.state === found.state && current.submitted === found.submitted)) return current
          setError('')
          return { ...current, state: found.state, submitted: found.submitted }
        })
      } catch {
        if (ctrl.signal.aborted) return
      }
      timer = setTimeout(() => void poll(name), 1_000)
    }
    timer = setTimeout(() => void poll(polled), 1_000)
    return () => { ctrl.abort(); clearTimeout(timer) }
  }, [polled, busy])

  async function run(action: () => Promise<void>, failure: string) {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    setError('')
    try { await action() }
    catch (cause) { setError(cause instanceof MainRefusal ? cause.message : failure) }
    finally { writing.current = false; setBusy(false) }
  }

  function start(name: string, revision: string) {
    if (writing.current || live(attempt?.state)) return
    const opened = window.open('about:blank', '_blank')
    if (!opened) { setAttempt({ name, state: 'idle' }); setError('allow pop-ups for this site, then sign in again.'); return }
    opened.opener = null
    try { opened.document.title = 'sign-in'; opened.document.body.textContent = 'opening sign-in…' } catch { /* not ours to write */ }
    tab.current = opened
    setAttempt({ name, state: 'starting' })
    void run(async () => {
      try {
        const { provider, authorization_url } = await startMcpSignIn(revision, name)
        const url = new URL(authorization_url)
        if (!openable(url) || opened.closed) {
          opened.close()
          await cancelMcpSignIn(name).catch(() => undefined)
          setAttempt({ name, state: 'cancelled', ...(opened.closed && { closed: true }) })
          return
        }
        opened.location.assign(url.href)
        setAttempt({ name, state: 'pending', provider })
      } catch (cause) {
        opened.close()
        if (cause instanceof MainRefusal && cause.code === 'sign_in_failed') setAttempt({ name, state: 'failed' })
        else if (cause instanceof MainRefusal && cause.code !== 'sign_in_pending') setAttempt({ name, state: 'idle' })
        else {
          // Another tab started one, or the reply never came: show what the server holds where it belongs.
          const found = await readMcpSignIn(new AbortController().signal).catch(() => undefined)
          setAttempt(adopt(found, name) ?? { name, state: 'idle' })
        }
        throw cause
      }
    }, 'could not open sign-in. reload the list and try again.')
  }

  function callback(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const field = event.currentTarget.querySelector('input')!
    const value = field.value.trim()
    field.value = ''
    const name = attempt?.state === 'pending' ? attempt.name : undefined
    if (!name || !value) return
    void run(async () => {
      try {
        const found = await submitMcpSignIn(name, value)
        setAttempt((current) => current && { ...current, submitted: found.submitted })
      } catch (cause) {
        if (cause instanceof MainRefusal && (cause.code === 'sign_in_expired' || cause.code === 'sign_in_ended' || cause.code === 'sign_in_not_pending')) {
          setAttempt({ name, state: 'expired' })
          return
        }
        if (cause instanceof MainRefusal && cause.code === 'invalid') throw new MainRefusal(422, 'invalid', false, invalid)
        throw cause
      }
    }, 'could not confirm the address. sign-in is still pending; check it or try again.')
  }

  function cancel() {
    const name = attempt?.state === 'pending' ? attempt.name : undefined
    if (!name) return
    void run(async () => {
      try {
        const { state } = await cancelMcpSignIn(name)
        setAttempt({ name, state })
        if (state === 'succeeded') refresh()
        else tab.current?.close()
      } catch (cause) {
        if (cause instanceof MainRefusal && cause.code === 'sign_in_not_pending') { setAttempt({ name, state: 'ended' }); return }
        throw cause
      }
    }, 'could not cancel. check the sign-in before trying again.')
  }

  // Any other write on the row makes its old sign-in result stale.
  function clear(name: string) {
    if (attempt?.name !== name || live(attempt.state)) return
    setAttempt(undefined)
    setError('')
  }

  return { attempt, error, busy, active: live(attempt?.state), start, callback, cancel, clear }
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
  const { attempt, error, busy, callback, cancel } = signIn
  const paste = useRef<HTMLInputElement>(null)
  const line = useRef<HTMLParagraphElement>(null)
  const [shown, setShown] = useState(false)
  const state = attempt?.state
  const waiting = state === 'pending' && !attempt!.submitted
  useEffect(() => { if (waiting) paste.current?.focus() }, [waiting])
  // A refused paste: the field is empty again and takes focus for the next try.
  useEffect(() => { if (waiting && error) paste.current?.focus() }, [waiting, error])
  useEffect(() => {
    if (!state || live(state) || state === 'idle') return
    const active = document.activeElement
    if (!active || active === document.body || active === line.current?.closest('li')) line.current?.focus({ preventScroll: true })
  }, [state])
  if (!attempt) return null
  const { provider, submitted } = attempt
  const failure = ended[attempt.state]
  const alert = error && <p role="alert" className="m-0 wrap-anywhere text-danger">{error}</p>
  return <div className="grid min-w-0 gap-2 border-l-[3px] border-line-soft bg-toolbar p-[8px] font-mono text-xs">
    {state === 'starting' && <p role="status" className="m-0">opening sign-in…</p>}
    {state === 'pending' && (submitted
      ? <p role="status" className="m-0">finishing sign-in…</p>
      : <p role="status" className="m-0 wrap-anywhere">{provider
        ? <>sign in at <strong className="font-normal">{provider}</strong>. expires in about 5 minutes.</>
        : 'sign-in is pending. it expires about 5 minutes after it started.'}</p>)}
    {state === 'pending' && <form className="grid min-w-0 gap-[6px]" autoComplete="off" onSubmit={callback}>
      {!submitted && <label className="w-full">after you sign in, paste the full address from the browser’s address bar, even if the page did not load.
        <Input ref={paste} className="mt-[4px] w-full bg-canvas!" aria-label="sign-in address" type={shown ? 'text' : 'password'} inputMode="url"
          autoComplete="off" spellCheck={false} maxLength={4096} required readOnly={busy} />
      </label>}
      {alert}
      <div className="flex flex-wrap items-center gap-1">
        {!submitted && <Button type="submit" busy={busy} failed={!!error}>submit address</Button>}
        {!submitted && <Button aria-pressed={shown} onClick={() => setShown((value) => !value)}>show address</Button>}
        <Button disabled={busy} onClick={cancel}>cancel sign-in</Button>
      </div>
    </form>}
    {state === 'succeeded' && <p ref={line} tabIndex={-1} role="status" className="m-0 wrap-anywhere outline-none focus-visible:focus-indicator">
      signed in. the main agent uses it after <code>bin/nm up agent</code>.</p>}
    {state === 'cancelled' && <p ref={line} tabIndex={-1} role="status" className="m-0 wrap-anywhere outline-none focus-visible:focus-indicator">
      {attempt.closed ? 'sign-in cancelled: the sign-in tab was closed.' : 'sign-in cancelled.'}</p>}
    {failure && <p ref={line} tabIndex={-1} role="alert" className="m-0 wrap-anywhere text-danger outline-none focus-visible:focus-indicator">
      {state === 'failed' && error || failure}</p>}
    {state !== 'pending' && !(state === 'failed' && error) && alert}
  </div>
}
