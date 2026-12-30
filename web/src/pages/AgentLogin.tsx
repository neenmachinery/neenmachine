import { type FormEvent, useId, useRef, useState } from 'react'
import { Button, Input } from '../ui'
import { PendingStatusLine, usePendingStatus } from './usePendingStatus'
import { AgentRefusal, cancelLogin, type LoginState, type Provider, readLogin, startLogin, submitLogin } from './agentApi'

type Attempt = { provider: Provider; state: LoginState; submitted?: boolean }

// The attempt's line announces a refused paste; its reason stays at the field.
export const urlRefused = 'the sign-in URL was refused.'

const expired = 'this sign-in expired or is no longer pending. start sign-in again.'

export function useAgentLogin(open: boolean, refresh: () => void) {
  const [attempt, setAttempt] = useState<Attempt>()
  // The attempt as last set, read when a write fails before the next render.
  const current = useRef(attempt)
  current.current = attempt
  const set = (next?: Attempt) => { current.current = next; setAttempt(next) }
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const writing = useRef(false)
  const pending = attempt?.state === 'pending' ? attempt.provider : undefined
  const status = usePendingStatus(open ? pending : undefined, busy, (provider, signal) => readLogin(provider as Provider, signal), ({ state, error }, provider) => {
    if (state === 'pending') return true
    set({ provider: provider as Provider, state })
    if (state === 'succeeded') refresh()
    if (state === 'idle' || error?.code === 'login_timeout') setError(expired)
    else if (state === 'failed') setError(error?.code === 'login_callback_error'
      ? 'the provider did not complete sign-in. start sign-in again.'
      : 'sign-in failed. start again or use the host command.')
    else setError('')
    return false
  })

  // A failed write on a still pending attempt joins the attempt's one status line; once no attempt is pending it is
  // this section's own error. A refused paste is answered inside `callback`: its reason at the field, announced by the line.
  async function run(action: () => Promise<void>, failure: string) {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    setError('')
    status.refuse()
    // A write the engine answered means it is reachable again: polling resumes.
    try { await action(); status.retry() }
    catch (cause) {
      const now = current.current
      if (cause instanceof AgentRefusal && cause.code !== 'engine_unavailable') status.retry()
      if (now?.state === 'pending') status.unconfirm(now.provider, failure)
      else setError(failure)
    }
    finally { writing.current = false; setBusy(false) }
  }

  function start(provider: Provider, account?: string) {
    if (writing.current || pending) return
    const tab = window.open('about:blank', '_blank')
    if (!tab) { setError('allow pop-ups for this site, then start sign-in again.'); return }
    tab.opener = null
    void run(async () => {
      set({ provider, state: 'pending' })
      try {
        const { state, authorization_url } = await startLogin(provider, account)
        set({ provider, state })
        if (state !== 'pending' || !authorization_url) { tab.close(); return }
        const url = new URL(authorization_url)
        if (url.protocol !== 'https:' || url.username || url.password || tab.closed) throw new Error()
        tab.location.assign(url.href)
      } catch (cause) {
        tab.close()
        if (cause instanceof AgentRefusal && cause.code !== 'login_in_progress') set(undefined)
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
    void run(async () => {
      try {
        await submitLogin(pending, value)
      } catch (cause) {
        if (!(cause instanceof AgentRefusal)) throw cause
        switch (cause.code) {
          case 'login_not_pending':
            set(undefined)
            setError(expired)
            return
          case 'state_mismatch':
            status.refuse(pending, 'this URL is from a different sign-in. paste the URL from this attempt.')
            return
          case 'callback_url_invalid':
          case 'invalid':
            status.refuse(pending, 'URL not accepted. paste the full URL from your browser’s address bar.')
            return
          case 'login_callback_already_submitted':
            break
          default:
            throw cause
        }
      }
      set({ provider: pending, state: 'pending', submitted: true })
    }, 'URL not confirmed.')
  }

  return { attempt, pending, status, error, busy, start, callback, cancel: () => {
    if (!pending) return
    void run(async () => {
      const { state } = await cancelLogin(pending)
      set({ provider: pending, state })
      if (state === 'succeeded') refresh()
    }, 'cancel not confirmed.')
  } }
}

// `outage`: the dialog already shows the attempt's one status line with its own read failure, so this section adds none.
// The section's one live region is the status line: the attempt's state while it is pending, else how it ended.
export function AgentLogin({ login, canPaste, providers, enabled, outage }: {
  login: ReturnType<typeof useAgentLogin>; canPaste?: boolean; providers: Provider[]; enabled: boolean; outage?: boolean
}) {
  const { attempt, pending, status, error, busy, start, callback, cancel } = login
  const reason = useId()
  const ended = error || (attempt?.state === 'failed' ? 'sign-in failed. start again or use the host command.' : '')
  return <section className="border-t border-line-soft py-[12px] [&_p]:my-[6px]">
    <h3 className="mx-0 mt-0 mb-[6px] text-(length:--text-xs)">sign in</h3>
    {canPaste === false && <p className="text-2xs/normal text-muted">open sign-in in a browser on the agent host, or run <code>bin/nm agent-login &lt;provider&gt;</code> there.</p>}
    {canPaste === true && !pending && <p className="text-2xs/normal text-muted">open sign-in, then paste the URL your browser shows.</p>}
    {pending ? <>
      {!status.unavailable && <p role="status">{attempt?.submitted ? `finishing ${pending} sign-in…` : `waiting for ${pending} sign-in…`}</p>}
      {!outage && <PendingStatusLine status={status} outage={`cannot check the ${pending} sign-in: the agent engine is unavailable.`} refused={urlRefused} />}
      {canPaste && !attempt?.submitted && <form className="my-[8px] grid justify-items-start gap-[6px]" autoComplete="off" onSubmit={callback}>
        <label className="w-full">after sign-in, paste the full URL from your browser’s address bar, even if the page did not load.
          <Input className="mt-[4px] w-full" aria-label="sign-in callback URL" type="password" inputMode="url" autoComplete="off" spellCheck={false} maxLength={4096} required readOnly={busy}
            aria-invalid={!!status.refused || undefined} aria-describedby={status.refused ? reason : undefined} />
        </label>
        {status.refused && <p id={reason} className="m-0 text-xs wrap-anywhere text-danger">{status.refused}</p>}
        <Button type="submit" busy={busy} failed={!!status.refused}>submit URL</Button>
      </form>}
      <Button disabled={busy} onClick={cancel}>cancel sign-in</Button>
    </> : <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]">
      {providers.map((provider) => <Button key={provider} disabled={!enabled || busy} onClick={() => start(provider)}>sign in to {provider}</Button>)}
    </div>}
    {attempt?.state === 'succeeded' && <p role="status">signed in to {attempt.provider}.</p>}
    {attempt?.state === 'cancelled' && <p role="status">sign-in cancelled.</p>}
    {!pending && <PendingStatusLine status={status} ended={ended} />}
  </section>
}
