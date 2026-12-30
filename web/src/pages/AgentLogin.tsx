import { type FormEvent, useRef, useState } from 'react'
import { Button, Input, Note } from '../ui'
import { usePendingStatus, PendingStatusError } from './usePendingStatus'
import { AgentRefusal, cancelLogin, type LoginState, type Provider, readLogin, startLogin, submitLogin } from './agentApi'

const expired = 'this sign-in expired or is no longer pending. start sign-in again.'

export function useAgentLogin(open: boolean, refresh: () => void) {
  const [attempt, setAttempt] = useState<{ provider: Provider; state: LoginState; submitted?: boolean }>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const writing = useRef(false)
  const pending = attempt?.state === 'pending' ? attempt.provider : undefined
  const status = usePendingStatus(open ? pending : undefined, busy, (provider, signal) => readLogin(provider as Provider, signal), ({ state, error }, provider) => {
    if (state === 'pending') return true
    setAttempt({ provider: provider as Provider, state })
    if (state === 'succeeded') refresh()
    if (state === 'idle' || error?.code === 'login_timeout') setError(expired)
    else if (state === 'failed') setError(error?.code === 'login_callback_error'
      ? 'the provider did not complete sign-in. start sign-in again.'
      : 'sign-in failed. start again or use the host command.')
    else setError('')
    return false
  })

  async function run(action: () => Promise<void>, failure: string) {
    if (writing.current) return
    writing.current = true
    setBusy(true)
    setError('')
    // A write the engine answered means it is reachable again: polling resumes.
    try { await action(); status.retry() }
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
    void run(async () => {
      try {
        await submitLogin(pending, value)
      } catch (cause) {
        if (!(cause instanceof AgentRefusal)) throw cause
        switch (cause.code) {
          case 'login_not_pending':
            setAttempt(undefined)
            setError(expired)
            return
          case 'state_mismatch':
            setError('this URL is from a different sign-in. paste the URL from this attempt.')
            return
          case 'callback_url_invalid':
          case 'invalid':
            setError('URL not accepted. paste the full URL from your browser’s address bar.')
            return
          case 'login_callback_already_submitted':
            break
          default:
            throw cause
        }
      }
      setAttempt({ provider: pending, state: 'pending', submitted: true })
    }, 'could not confirm submission. check the sign-in status or try again.')
  }

  return { attempt, pending, unavailable: status.unavailable, retry: status.retry, error, busy, start, callback, cancel: () => {
    if (!pending) return
    void run(async () => {
      const { state } = await cancelLogin(pending)
      setAttempt({ provider: pending, state })
      if (state === 'succeeded') refresh()
    }, 'could not cancel. check the sign-in status before trying again.')
  } }
}

// `outage`: the dialog already shows one engine outage line for both of its reads, so this section adds none.
export function AgentLogin({ login, canPaste, providers, enabled, outage }: {
  login: ReturnType<typeof useAgentLogin>; canPaste?: boolean; providers: Provider[]; enabled: boolean; outage?: boolean
}) {
  const { attempt, pending, unavailable, retry, error, busy, start, callback, cancel } = login
  return <section className="border-t border-line-soft py-[12px] [&_p]:my-[6px]">
    <h3 className="mx-0 mt-0 mb-[6px] text-(length:--text-xs)">sign in</h3>
    {canPaste === false && <p className="text-2xs/normal text-muted">open sign-in in a browser on the agent host, or run <code>bin/nm agent-login &lt;provider&gt;</code> there.</p>}
    {canPaste === true && !pending && <p className="text-2xs/normal text-muted">open sign-in, then paste the URL your browser shows.</p>}
    {pending ? <>
      {unavailable ? !outage && <PendingStatusError retry={retry}>{`cannot check the ${pending} sign-in: the agent engine is unavailable.`}</PendingStatusError>
        : <p role="status">{attempt?.submitted ? `finishing ${pending} sign-in…` : `waiting for ${pending} sign-in…`}</p>}
      {canPaste && !attempt?.submitted && <form className="my-[8px] grid justify-items-start gap-[6px]" autoComplete="off" onSubmit={callback}>
        <label className="w-full">after sign-in, paste the full URL from your browser’s address bar, even if the page did not load.
          <Input className="mt-[4px] w-full" aria-label="sign-in callback URL" type="password" inputMode="url" autoComplete="off" spellCheck={false} maxLength={4096} required readOnly={busy} />
        </label>
        <Button type="submit" busy={busy} failed={!!error}>submit URL</Button>
      </form>}
      <Button disabled={busy} onClick={cancel}>cancel sign-in</Button>
    </> : <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]">
      {providers.map((provider) => <Button key={provider} disabled={!enabled || busy} onClick={() => start(provider)}>sign in to {provider}</Button>)}
    </div>}
    {attempt?.state === 'succeeded' && <p role="status">signed in to {attempt.provider}.</p>}
    {attempt?.state === 'cancelled' && <p role="status">sign-in cancelled.</p>}
    {attempt?.state === 'failed' && !error && <Note tone="danger" role="alert" className="my-2! text-xs!">sign-in failed. start again or use the host command.</Note>}
    {error && <Note tone="danger" role="alert" className="my-2! text-xs!">{error}</Note>}
  </section>
}
