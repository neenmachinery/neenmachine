import { type ReactNode, type RefObject, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { Dialog, openDialog } from '../Dialog'
import { Button, Glyph, Icon } from '../ui'
import { type Account, accountExhausted, AgentRefusal, changeAccount, type EngineDetails } from './agentApi'
import { AgentLogin } from './AgentLogin'
import { useAgentSession } from './AgentSession'

const date = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
export function AgentTime({ at }: { at: string }) {
  const timestamp = new Date(at)
  return <time dateTime={at}>{Number.isNaN(timestamp.valueOf()) ? at : date.format(timestamp)}</time>
}

// zeta account ids carry the engine provider name; the login routes use the agent provider id.
const accountProvider: Record<string, string> = { anthropic: 'claude', codex: 'codex' }

const utc = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC', timeZoneName: 'short' })
const count = (n: number) => n.toLocaleString()

function Meter({ percent }: { percent: number }) {
  return <span className="agent-meter" aria-hidden="true" data-level={percent >= 95 ? 'red' : percent >= 80 ? 'amber' : undefined}>
    <span style={{ width: `${Math.max(0, Math.min(100, percent))}%` }} />
  </span>
}

function windowLabel(minutes: number) {
  if (minutes >= 2880 && minutes % 1440 === 0) return `${minutes / 1440}-day usage window`
  if (minutes % 60 === 0) return `${minutes / 60}-hour usage window`
  return `${minutes}-minute usage window`
}

function Limit({ label, used, max, suffix }: { label: string; used?: number; max?: number; suffix?: string }) {
  return <div className="agent-limit">
    <dt>{label}</dt><dd>{used !== undefined && max !== undefined ? `${count(used)} of ${count(max)}${suffix ?? ''}` : 'unknown'}</dd>
    {used !== undefined && max !== undefined && max > 0 && <Meter percent={100 * used / max} />}
  </div>
}

function EngineFacts({ details, engine }: { details?: Partial<EngineDetails>; engine?: string }) {
  const { resident, limits } = details ?? {}
  const { rate, daily } = limits ?? {}
  return <>
    <section className="agent-settings-section">
      <h3>Local guardrails</h3>
      <dl className="agent-limits">
        <Limit label="Daily messages" used={daily?.requests} max={daily?.request_limit} />
        <Limit label="Daily tokens" used={daily?.tokens} max={daily?.token_limit} />
        <Limit label="Burst rate" used={rate?.used} max={rate?.limit} suffix=" this minute" />
      </dl>
      {daily && <p className="agent-status">Daily reset · <time dateTime={daily.reset_at}>{utc.format(new Date(daily.reset_at))}</time></p>}
      {daily?.blocked && <p className="agent-error">daily ceiling reached. send again after the reset.</p>}
    </section>
    <details className="agent-settings-section agent-diagnostics">
      <summary><Glyph name="chevron" /> Engine diagnostics <span className="agent-status">· {engine ?? 'checking'}</span></summary>
      <dl className="agent-settings-facts">
        {details?.degraded_cause && <><dt>degraded cause</dt><dd>{details.degraded_cause.replaceAll('_', ' ')}</dd></>}
        <dt>revision / protocol</dt><dd><code title={details?.zeta_revision ?? undefined}>{details?.zeta_revision?.slice(0, 8) ?? 'unknown'}</code> · {details?.protocol_version ?? 'unknown'}</dd>
        <dt>controllers / sessions</dt><dd>{resident ? `${resident.controllers}/${resident.controller_limit} controllers · ${resident.sessions}/${resident.session_limit} sessions` : 'unknown'}</dd>
        <dt>last reconnect</dt><dd>{details?.last_reconnect_at ? <AgentTime at={details.last_reconnect_at} /> : 'unknown'}</dd>
        <dt>capabilities</dt><dd>{details?.capabilities?.join(', ') || 'none reported'}</dd>
      </dl>
    </details>
  </>
}

function Usage({ usage }: { usage: Account['usage'] }) {
  return <div className="agent-usage">
    {usage.snapshot?.windows.map((window) => <div className="agent-limit" key={window.kind}>
      <span>{windowLabel(window.window_minutes)}</span><strong>{window.used_percent}% used</strong>
      <Meter percent={window.used_percent} />
      {window.resets_at && <span className="agent-status">Resets <AgentTime at={window.resets_at} /></span>}
    </div>)}
    <div className="agent-status">{usage.freshness === 'now' ? 'Usage up to date' : usage.freshness === 'stale' ? 'Usage stale' : 'Usage unknown'}{usage.snapshot && <> · updated <AgentTime at={usage.snapshot.captured_at} /></>}</div>
    {usage.error && <div className="agent-status">latest usage refresh failed; showing last known usage if available.</div>}
  </div>
}

type Confirmation = { action: 'switch' | 'logout'; account: Account; conversationId: string; title: string }

export function AgentAccounts({ menu, dock }: { dock?: boolean; menu?: { opener: RefObject<HTMLButtonElement | null>; render: (open: () => void) => ReactNode } }) {
  const { id, details, engine, thread, draft, accounts, accountsError, checkAccounts, acceptAccounts, check, archived, login, setLoginVisible } = useAgentSession()
  const conversation = thread.conversation?.id === id ? thread.conversation : undefined
  const [open, setOpen] = useState(false)
  const [confirmation, confirm] = useState<Confirmation>()
  const [busy, setBusy] = useState(false)
  const [fault, setFault] = useState('')
  const [notice, setNotice] = useState('')
  const writing = useRef(false)
  const safe = useRef<HTMLButtonElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const fromPill = useRef(false)
  const confirmationHeading = useId()
  const accountsHeading = useRef<HTMLHeadingElement>(null)
  useEffect(() => { setLoginVisible(open); return () => setLoginVisible(false) }, [open, setLoginVisible])
  const current = id && accounts?.resident_conversation_id === id ? accounts.accounts.find((account) => account.current) : undefined
  const locked = !conversation || archived || engine !== 'ready' || thread.running || !!draft.sending
  const exhausted = thread.error === accountExhausted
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

  const summary = current ?? accounts?.accounts.find((account) => account.default)
  const provider = summary && accountProvider[summary.id.split(':', 1)[0]]
  // With more than one window, surface the one closest to its limit.
  const percent = summary?.usage.snapshot?.windows.reduce<number | undefined>((max, window) =>
    Math.max(max ?? 0, window.used_percent), undefined)
  const usageLabel = provider && (percent === undefined ? `${provider}, usage unknown` :
    `${provider}, ${percent}% used${summary.usage.freshness === 'stale' ? ', stale' : ''}`)
  const openAccounts = (pill: boolean) => { fromPill.current = pill; setOpen(true); check(); checkAccounts() }

  return <>
    {(!menu || !dock) && <Button ref={button} className={`ghost agent-usage-trigger${menu ? ' agent-usage-wide' : ''}`} aria-haspopup="dialog"
      aria-label={usageLabel ? `accounts and limits: ${usageLabel}` : 'accounts and limits'} title="accounts and limits"
      onClick={(event) => openDialog(event, () => openAccounts(true))}>
      {provider ? <span className="agent-usage-pill">{provider}
        {percent !== undefined && <Meter percent={percent} />}<span>{percent === undefined ? '—' : `${percent}%`}</span>
      </span> : <Glyph name="account" />}
    </Button>}
    {menu?.render(() => openAccounts(false))}
    <Dialog open={open} onOpenChange={(next) => {
      setOpen(next)
      if (!next) { confirm(undefined); setFault(''); setNotice('') }
    }} title="accounts and limits" className="agent-settings" initialFocus="title"
      finalFocus={() => (fromPill.current && button.current?.getClientRects().length ? button.current : menu?.opener.current) ?? false}
      closeLabel="Close" closeIcon={<Icon name="close" />} busy={busy || login.busy}>
      {(close) => <>
        <div className="agent-settings-close">{close}</div>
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
            return <div key={account.id} className="agent-account-row" data-featured={account.id === summary?.id || undefined}>
              <strong>{account.label}</strong>
              <div className="agent-status">{provider}{isCurrent && ' · active'}{account.default && ' · default'} · {account.available ? 'available' : 'unavailable'}</div>
              <Usage usage={account.usage} />
              <div className="agent-actions">
                {account.available && !isCurrent && <Button {...rowActions} aria-label={`switch to ${account.label}`} onClick={() => {
                  if (conversation) confirm({ action: 'switch', account, conversationId: conversation.id, title: conversation.title })
                }}>switch</Button>}
                {providerId && <Button disabled={engine !== 'ready' || login.busy || !!login.pending || !!confirmation} aria-label={`sign in again to ${account.label}`}
                  onClick={() => login.start(providerId, account.id)}>sign in again</Button>}
                <Button {...rowActions} className="ghost agent-account-remove" aria-label={`remove ${account.label} locally`} onClick={() => {
                  if (conversation) confirm({ action: 'logout', account, conversationId: conversation.id, title: conversation.title })
                }}>remove locally</Button>
              </div>
              {confirmation?.account.id === account.id && <form className="agent-account-confirm" aria-labelledby={confirmationHeading} onSubmit={(event) => {
                event.preventDefault(); void change(confirmation.action)
              }}>
                <p id={confirmationHeading}>{confirmation.action === 'switch' ? <>switch <strong>{confirmation.title}</strong> to <strong>{account.label}</strong>? no message will be resent.</>
                  : <>remove <strong>{account.label}</strong> from this zeta installation using <strong>{confirmation.title}</strong>? this does not revoke access at the provider.</>}</p>
                <div className="agent-actions"><Button ref={safe} onClick={back} disabled={busy}>back</Button>
                  <Button type="submit" className={confirmation.action === 'logout' ? 'danger' : 'primary'} disabled={locked || conversation?.id !== confirmation.conversationId} busy={busy} failed={!!fault}>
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
      </>}
    </Dialog>
  </>
}
