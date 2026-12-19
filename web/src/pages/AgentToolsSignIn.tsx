// NM-260 M3: OAuth sign-in for one MCP server at a time. The provider URL goes straight into a tab opened before the
// request (so no pop-up blocker); it is never shown as text or kept in state. On another device the provider's
// redirect to the engine's loopback address fails, so the operator pastes the address the browser shows.
import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Button, Input, Note } from '../ui'
import { cancelMcpSignIn, MainRefusal, type McpSignInState, readMcpSignIn, startMcpSignIn, submitMcpSignIn } from './agentMainApi'

export type SignInAttempt = { name: string; state: McpSignInState; submitted?: boolean; provider?: string }

const live = (state?: McpSignInState) => state === 'starting' || state === 'pending'
const invalid = 'address not accepted. paste the full address from the browser’s address bar, even if the page did not load.'
const loopback = new Set(['127.0.0.1', 'localhost', '[::1]'])
// The server's rule: https, or http only on the loopback address.
const openable = (url: URL) => !url.username && !url.password
  && (url.protocol === 'https:' || (url.protocol === 'http:' && loopback.has(url.hostname)))

export function useMcpSignIn(refresh: () => void) {
  const [attempt, setAttempt] = useState<SignInAttempt>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const writing = useRef(false)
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

  useEffect(() => {
    if (!polled || busy) return
    const ctrl = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll(name: string) {
      try {
        const found = await readMcpSignIn(ctrl.signal)
        if (ctrl.signal.aborted) return
        if (found.name !== name || !live(found.state)) {
          const state = found.name === name ? found.state : 'ended'
          setAttempt({ name, state })
          if (state === 'succeeded') refresh()
          return
        }
        setAttempt((current) => current && { ...current, state: found.state, submitted: found.submitted })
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
    const tab = window.open('about:blank', '_blank')
    if (!tab) { setAttempt({ name, state: 'idle' }); setError('allow pop-ups for this site, then sign in again.'); return }
    tab.opener = null
    setAttempt({ name, state: 'starting' })
    void run(async () => {
      try {
        const { provider, authorization_url } = await startMcpSignIn(revision, name)
        const url = new URL(authorization_url)
        if (!openable(url) || tab.closed) {
          tab.close()
          await cancelMcpSignIn(name).catch(() => undefined)
          setAttempt({ name, state: 'cancelled' })
          return
        }
        tab.location.assign(url.href)
        setAttempt({ name, state: 'pending', provider })
      } catch (cause) {
        tab.close()
        if (cause instanceof MainRefusal && cause.code === 'sign_in_pending') {
          // Another tab started one: show it where it belongs.
          const found = await readMcpSignIn(new AbortController().signal).catch(() => undefined)
          setAttempt(found?.name && live(found.state) ? { name: found.name, state: found.state, submitted: found.submitted } : undefined)
        } else setAttempt({ name, state: cause instanceof MainRefusal && cause.code === 'sign_in_failed' ? 'failed' : 'idle' })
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
      } catch (cause) {
        if (cause instanceof MainRefusal && cause.code === 'sign_in_not_pending') { setAttempt({ name, state: 'ended' }); return }
        throw cause
      }
    }, 'could not cancel. check the sign-in before trying again.')
  }

  return { attempt, error, busy, active: live(attempt?.state), start, callback, cancel }
}

export type SignIn = ReturnType<typeof useMcpSignIn>

// The row's own panel: where the attempt stands, the paste field while it waits, and how it ended.
export function SignInPanel({ signIn, restartText, onRetry }: { signIn: SignIn; restartText: string; onRetry: () => void }) {
  const { attempt, error, busy, callback, cancel } = signIn
  const paste = useRef<HTMLInputElement>(null)
  const waiting = attempt?.state === 'pending' && !attempt.submitted
  useEffect(() => { if (waiting) paste.current?.focus() }, [waiting])
  if (!attempt) return null
  const { state, provider, submitted } = attempt
  return <div className="grid min-w-0 gap-2 border-l-[3px] border-line-soft bg-toolbar p-[8px] font-mono text-xs">
    {state === 'starting' && <p role="status" className="m-0">opening sign-in…</p>}
    {state === 'pending' && (submitted
      ? <p role="status" className="m-0">finishing sign-in…</p>
      : <>
        <p role="status" className="m-0 wrap-anywhere">{provider
          ? <>sign in at <strong className="font-normal">{provider}</strong>, then paste the address your browser shows. expires in about 5 minutes.</>
          : 'sign-in is pending. after you sign in, paste the address your browser shows. expires about 5 minutes after it started.'}</p>
        <form className="grid min-w-0 justify-items-start gap-[6px]" autoComplete="off" onSubmit={callback}>
          <label className="w-full">paste the full address from the browser’s address bar, even if the page did not load.
            <Input ref={paste} className="mt-[4px] w-full" aria-label="sign-in address" type="password" inputMode="url" autoComplete="off"
              spellCheck={false} maxLength={4096} required readOnly={busy} />
          </label>
          <Button type="submit" busy={busy} failed={!!error}>submit address</Button>
        </form>
      </>)}
    {state === 'pending' && <div><Button disabled={busy} onClick={cancel}>cancel sign-in</Button></div>}
    {state === 'succeeded' && <p role="status" className="m-0 wrap-anywhere">signed in. {restartText}</p>}
    {state === 'cancelled' && <p role="status" className="m-0">sign-in cancelled.</p>}
    {state === 'failed' && <div role="alert" className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
      <p className="m-0 wrap-anywhere text-danger">{error || 'sign-in failed. check the server’s sign-in settings and try again.'}</p>
      <Button onClick={onRetry}>try again</Button></div>}
    {(state === 'expired' || state === 'ended') && <div role="alert" className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
      <p className="m-0 wrap-anywhere text-danger">this sign-in expired or ended. start again.</p>
      <Button onClick={onRetry}>start again</Button></div>}
    {error && state !== 'failed' && <Note tone="danger" role="alert" className="my-0! text-xs!">{error}</Note>}
  </div>
}
