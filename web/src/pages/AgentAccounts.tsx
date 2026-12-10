import { type MouseEvent, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { Dialog, openDialog } from '../Dialog'
import { Button, Glyph, IconButton } from '../ui'
import { type Account, accountExhausted, AgentRefusal, changeAccount, type EngineDetails } from './agentApi'
import { AgentTime } from './AgentHeader'
import { AgentLogin } from './AgentLogin'
import { useAgentSession } from './AgentSession'

// zeta account ids carry the engine provider name; the login routes use the agent provider id.
const accountProvider: Record<string, string> = { anthropic: 'claude', codex: 'codex' }

const utc = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC', timeZoneName: 'short' })
const count = (n: number) => n.toLocaleString()

function EngineFacts({ details, engine }: { details?: Partial<EngineDetails>; engine?: string }) {
  const { resident, limits } = details ?? {}
  const { rate, daily } = limits ?? {}
  return <>
    <section className="agent-settings-section">
      <h3>limits</h3>
      <dl className="agent-settings-facts">
        <dt>request rate</dt><dd>{rate ? `${count(rate.used)} of ${count(rate.limit)} this minute` : 'unknown'}</dd>
        <dt>daily requests</dt><dd>{daily ? `${count(daily.requests)} of ${count(daily.request_limit)}` : 'unknown'}</dd>
        <dt>daily tokens</dt><dd>{daily ? `${count(daily.tokens)} of ${count(daily.token_limit)}` : 'unknown'}</dd>
        {daily && <><dt>daily reset</dt><dd><time dateTime={daily.reset_at}>{utc.format(new Date(daily.reset_at))}</time></dd></>}
        <dt>controllers / sessions</dt><dd>{resident ? `${resident.controllers}/${resident.controller_limit} controllers · ${resident.sessions}/${resident.session_limit} sessions` : 'unknown'}</dd>
      </dl>
      {daily?.blocked && <p className="agent-error">daily ceiling reached. send again after the reset.</p>}
    </section>
    <section className="agent-settings-section">
      <h3>engine</h3>
      <dl className="agent-settings-facts">
        <dt>status</dt><dd>{engine ?? 'checking'}</dd>
        {details?.degraded_cause && <><dt>degraded cause</dt><dd>{details.degraded_cause.replaceAll('_', ' ')}</dd></>}
        <dt>revision / protocol</dt><dd><code title={details?.zeta_revision ?? undefined}>{details?.zeta_revision?.slice(0, 8) ?? 'unknown'}</code> · {details?.protocol_version ?? 'unknown'}</dd>
        <dt>last reconnect</dt><dd>{details?.last_reconnect_at ? <AgentTime at={details.last_reconnect_at} /> : 'unknown'}</dd>
        <dt>capabilities</dt><dd>{details?.capabilities?.join(', ') || 'none reported'}</dd>
      </dl>
    </section>
  </>
}

function Usage({ usage }: { usage: Account['usage'] }) {
  return <div className="agent-status agent-usage">
    <div>{usage.freshness === 'now' ? 'usage up to date' : usage.freshness === 'stale' ? 'usage stale' : 'usage unknown'}{usage.snapshot && <> · updated <AgentTime at={usage.snapshot.captured_at} /></>}</div>
    {usage.error && <div>latest usage refresh failed; showing last known usage if available.</div>}
    {usage.snapshot?.windows.map((window) => <div key={window.kind}>
      {window.window_minutes % 60 ? `${window.window_minutes} min` : `${window.window_minutes / 60} hr`}: {window.used_percent}% used
      {window.resets_at && <> · resets <AgentTime at={window.resets_at} /></>}
    </div>)}
  </div>
}

type Confirmation = { action: 'switch' | 'logout'; account: Account; conversationId: string; title: string }

export function AgentAccounts({ compact = false }: { compact?: boolean }) {
  const { id, details, engine, thread, draft, accounts, accountsError, checkAccounts, acceptAccounts, check, archived, login, setLoginVisible } = useAgentSession()
  const conversation = thread.conversation?.id === id ? thread.conversation : undefined
  const [open, setOpen] = useState(false)
  const [confirmation, confirm] = useState<Confirmation>()
  const [busy, setBusy] = useState(false)
  const [fault, setFault] = useState('')
  const [notice, setNotice] = useState('')
  const writing = useRef(false)
  const safe = useRef<HTMLButtonElement>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const confirmationHeading = useId()
  const accountsHeading = useRef<HTMLHeadingElement>(null)
  useEffect(() => { setLoginVisible(open); return () => setLoginVisible(false) }, [open, setLoginVisible])
  const current = id && accounts?.resident_conversation_id === id ? accounts.accounts.find((account) => account.current) : undefined
  const locked = !conversation || archived || engine !== 'ready' || thread.running || !!draft.sending
  const exhausted = thread.error === accountExhausted
  const currentUsage = current?.usage.snapshot?.windows[0]
  useLayoutEffect(() => { if (confirmation) safe.current?.focus() }, [confirmation])

  function back() {
    confirm(undefined)
    accountsHeading.current?.focus()
  }
  async function change(action: 'switch' | 'logout' | 'usage/refresh') {
    if (locked || !conversation || writing.current || (confirmation && confirmation.conversationId !== conversation.id)) return
    writing.current = true
    setBusy(true)
    setFault('')
    setNotice('')
    try {
      const result = await changeAccount(conversation.id, action, confirmation?.account.id)
      acceptAccounts(conversation.id, result.accounts)
      if (confirmation) back()
      if (action === 'switch' && exhausted) thread.dispatch({ error: '' })
      setNotice(action === 'switch' ? 'account switched. send again when ready.' : action === 'logout' ? 'account removed locally.' : 'usage checked.')
    } catch (cause) {
      setFault(cause instanceof AgentRefusal ? cause.message : 'change not confirmed. check the account list before trying again.')
    } finally { checkAccounts(); check(); writing.current = false; setBusy(false) }
  }

  const openAccounts = (event: MouseEvent<HTMLButtonElement>) => openDialog(event, () => { setOpen(true); check(); checkAccounts() })

  // The summary names the resident session's account; with no resident session, the next one uses the default account.
  const resident = accounts?.accounts.find((account) => account.current)
  const idle = resident ? undefined : accounts?.accounts.find((account) => account.default)
  const idleProvider = idle && (accountProvider[idle.id.split(':')[0]] ?? idle.id.split(':')[0])
  return <>
    {!compact && accounts && !accountsError && <span className="agent-status agent-account-summary" title={(current ?? resident)?.label ?? idle?.id}>
      {current ? `${current.label}${currentUsage ? ` · ${currentUsage.used_percent}% used${current.usage.freshness === 'now' ? '' : ' (last known)'}` : ''}`
        : resident ? resident.label : idle ? `${idle.label} (${idleProvider})` : accounts.accounts.length ? 'current account unknown' : 'no account'}
    </span>}
    {compact ? <IconButton ref={opener} aria-haspopup="dialog" aria-label="accounts and limits" title="accounts and limits" onClick={openAccounts}><Glyph name="account" /></IconButton>
      : <Button ref={opener} aria-haspopup="dialog" onClick={openAccounts}>accounts and limits</Button>}
    <Dialog open={open} onOpenChange={(next) => {
      setOpen(next)
      if (!next) { confirm(undefined); setFault(''); setNotice('') }
    }} title="accounts and limits" className="agent-settings" initialFocus="title" finalFocus={() => opener.current ?? false}
      closeLabel="close" busy={busy || login.busy}>
      {(close) => <>
        <section className="agent-settings-section">
          <div className="agent-settings-bar"><h3 ref={accountsHeading} tabIndex={-1}>accounts</h3><Button disabled={locked || !accounts?.accounts.length || !!confirmation} busy={busy && !confirmation} onClick={() => void change('usage/refresh')}>refresh usage</Button></div>
          {accountsError ? <div className="agent-actions"><p role="alert" className="agent-error">could not read accounts.</p><Button onClick={checkAccounts}>retry list</Button></div>
            : !accounts ? <p role="status">loading accounts…</p> : !accounts.accounts.length ? <p>no accounts. sign in below.</p>
            : !current && <p className="agent-status">current account is shown after this conversation becomes resident.</p>}
          {locked && <p className="agent-status">select an active, idle conversation to switch, remove, or refresh accounts.</p>}
          {exhausted && !notice && <p className="agent-error">{accountExhausted}</p>}
          {accounts?.accounts.map((account) => {
            const provider = accountProvider[account.id.split(':', 1)[0]] ?? ''
            const providerId = accounts.providers.find((item) => item.id === provider)?.id
            const isCurrent = account.id === current?.id
            const rowActions = { disabled: locked || busy || !!confirmation }
            return <div key={account.id} className="agent-account-row">
              <strong>{account.label}</strong>
              <div className="agent-status">{provider}{isCurrent && ' · current'}{account.default && ' · default'} · {account.available ? 'available' : 'unavailable'}</div>
              <Usage usage={account.usage} />
              <div className="agent-actions">
                {account.available && !isCurrent && <Button {...rowActions} aria-label={`switch to ${account.label}`} onClick={() => {
                  if (conversation) confirm({ action: 'switch', account, conversationId: conversation.id, title: conversation.title })
                }}>switch</Button>}
                {providerId && <Button disabled={engine !== 'ready' || login.busy || !!login.pending || !!confirmation} aria-label={`sign in again to ${account.label}`}
                  onClick={() => login.start(providerId, account.id)}>sign in again</Button>}
                <Button {...rowActions} aria-label={`remove ${account.label} locally`} onClick={() => {
                  if (conversation) confirm({ action: 'logout', account, conversationId: conversation.id, title: conversation.title })
                }}>remove locally</Button>
              </div>
              {confirmation?.account.id === account.id && <form className="agent-account-confirm" aria-labelledby={confirmationHeading} onSubmit={(event) => {
                event.preventDefault(); void change(confirmation.action)
              }}>
                <p id={confirmationHeading}>{confirmation.action === 'switch' ? <>switch <strong>{confirmation.title}</strong> to <strong>{account.label}</strong>? no message will be resent.</>
                  : <>remove <strong>{account.label}</strong> from this zeta installation using <strong>{confirmation.title}</strong>? this does not revoke access at the provider.</>}</p>
                <div className="agent-actions"><Button ref={safe} onClick={back} disabled={busy}>back</Button>
                  <Button type="submit" className={confirmation.action === 'logout' ? 'danger' : 'primary'} disabled={locked || conversation?.id !== confirmation.conversationId} busy={busy}>
                    {confirmation.action === 'switch' ? 'confirm switch' : 'confirm removal'}</Button></div>
                {fault && <p role="alert" className="agent-error">{fault}</p>}
              </form>}
            </div>
          })}
          {!confirmation && fault && <p role="alert" className="agent-error">{fault}</p>}
          {notice && <p role="status">{notice}</p>}
        </section>
        <AgentLogin login={login} canPaste={details?.login_callback === true} providers={accounts?.providers.map((item) => item.id) ?? []} enabled={engine === 'ready' && !confirmation} />
        <EngineFacts details={details} engine={engine} />
        <div className="dialog-actions">{close}</div>
      </>}
    </Dialog>
  </>
}
