import { type FormEvent, useEffect, useRef, useState } from 'react'
import { Button, Input } from '../ui'
import { AgentRefusal, cancelLogin, type LoginState, type Provider, readLogin, startLogin, submitLogin } from './agentApi'

export function useAgentLogin(open: boolean, refresh: () => void) {
  const [attempt, setAttempt] = useState<{ provider: Provider; state: LoginState }>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const writing = useRef(false)
  const pending = attempt?.state === 'pending' ? attempt.provider : undefined

  useEffect(() => {
    if (!open || !pending || busy) return
    const ctrl = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function poll(provider: Provider) {
      try {
        const { state } = await readLogin(provider, ctrl.signal)
        if (ctrl.signal.aborted) return
        if (state !== 'pending') {
          setAttempt({ provider, state })
          if (state === 'succeeded') refresh()
          return
        }
      } catch {
        if (ctrl.signal.aborted) return
        setError('cannot check sign-in. still trying…')
      }
      timer = setTimeout(() => void poll(provider), 1_000)
    }
    void poll(pending)
    return () => { ctrl.abort(); clearTimeout(timer) }
  }, [open, pending, busy])

  async function run(action: () => Promise<void>, failure: string) {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    setError('')
    try { await action() }
    catch { setError(failure) }
    finally { writing.current = false; setBusy(false) }
  }

  function start(provider: Provider, account?: string) {
    if (writing.current || pending) return
    const tab = window.open('about:blank', '_blank')
    if (!tab) { setError('allow pop-ups for this site, then start sign-in again.'); return }
    tab.opener = null
    void run(async () => {
      setAttempt({ provider, state: 'pending' })
      try {
        const { state, authorization_url } = await startLogin(provider, account)
        setAttempt({ provider, state })
        if (state !== 'pending' || !authorization_url) { tab.close(); return }
        const url = new URL(authorization_url)
        if (url.protocol !== 'https:' || url.username || url.password || tab.closed) throw new Error()
        tab.location.assign(url.href)
      } catch (cause) {
        tab.close()
        if (cause instanceof AgentRefusal && cause.code !== 'login_in_progress') setAttempt(undefined)
        throw cause
      }
    }, 'could not open sign-in. cancel any pending attempt before trying again.')
  }

  function callback(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const field = event.currentTarget.querySelector('input')!
    const value = field.value.trim()
    field.value = ''
    if (!pending || !value) return
    void run(() => submitLogin(pending, value), 'address not accepted. check the full address and try again if sign-in is still pending.')
  }

  return { attempt, pending, error, busy, start, callback, cancel: () => {
    if (!pending) return
    void run(async () => {
      const { state } = await cancelLogin(pending)
      setAttempt({ provider: pending, state })
      if (state === 'succeeded') refresh()
    }, 'could not cancel. check the sign-in status before trying again.')
  } }
}

export function AgentLogin({ login, canPaste, providers, enabled }: {
  login: ReturnType<typeof useAgentLogin>; canPaste: boolean; providers: Provider[]; enabled: boolean
}) {
  const { attempt, pending, error, busy, start, callback, cancel } = login
  return <section className="agent-settings-section">
    <h3>sign in</h3>
    {!canPaste && <p className="agent-status">open sign-in in a browser on the agent host, or run <code>bin/nm agent-login &lt;provider&gt;</code> there.</p>}
    {pending ? <>
      <p role="status">waiting for {pending} sign-in…</p>
      {canPaste && <form className="agent-login-form" autoComplete="off" onSubmit={callback}>
        <label>finished the login on another device? paste the address it ended on
          <Input aria-label="callback address" type="password" inputMode="url" autoComplete="off" spellCheck={false} maxLength={4096} required readOnly={busy} />
        </label>
        <Button type="submit" busy={busy}>submit address</Button>
      </form>}
      <Button disabled={busy} onClick={cancel}>cancel sign-in</Button>
    </> : <div className="agent-actions">
      {providers.map((provider) => <Button key={provider} disabled={!enabled || busy} onClick={() => start(provider)}>sign in to {provider}</Button>)}
    </div>}
    {attempt?.state === 'succeeded' && <p role="status">signed in to {attempt.provider}.</p>}
    {attempt?.state === 'cancelled' && <p role="status">sign-in cancelled.</p>}
    {attempt?.state === 'failed' && <p role="alert" className="agent-error">sign-in failed. start again or use the host command.</p>}
    {error && <p className="agent-error" role="alert">{error}</p>}
  </section>
}
