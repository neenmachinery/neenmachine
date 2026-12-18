import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { Dialog, openDialog } from '../Dialog'
import { Button, Facts, Glyph, Icon, Meter, Note, StatusBadge } from '../ui'
import { type Account, type Accounts, AgentRefusal, changeAccount, type EngineDetails, readAccounts, readEngine } from './agentApi'
import { useAgentLogin, AgentLogin } from './AgentLogin'
import type { MainThread } from './useMainThread'

const date = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
export function AgentTime({ at }: { at: string }) {
  const timestamp = new Date(at)
  return <time dateTime={at}>{Number.isNaN(timestamp.valueOf()) ? at : date.format(timestamp)}</time>
}

// zeta account ids carry the engine provider name; the login routes use the agent provider id.
const accountProvider: Record<string, string> = { anthropic: 'claude', codex: 'codex' }

const utc = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC', timeZoneName: 'short' })
const count = (n: number) => n.toLocaleString()

const modelLabel: Record<string, string> = { seven_day_opus: 'Opus', seven_day_sonnet: 'Sonnet' }

function windowLabel(minutes: number, kind?: string): string {
  const model = kind && modelLabel[kind]
  if (model) return `${model} ${windowLabel(minutes)}`
  if (minutes >= 2880 && minutes % 1440 === 0) return `${minutes / 1440}-day usage window`
  if (minutes % 60 === 0) return `${minutes / 60}-hour usage window`
  return `${minutes}-minute usage window`
}

function Limit({ label, used, max, suffix }: { label: string; used?: number; max?: number; suffix?: string }) {
  return <div className="agent-limit grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-[8px] gap-y-[4px]">
    <dt>{label}</dt><dd className="m-0 tabular-nums">{used !== undefined && max !== undefined ? `${count(used)} of ${count(max)}${suffix ?? ''}` : 'unknown'}</dd>
    {used !== undefined && max !== undefined && max > 0 && <div className="col-span-full"><Meter value={used} max={max} warn={max * .8} danger={max * .95} label={label} /></div>}
  </div>
}

function EngineFacts({ details, engine }: { details?: Partial<EngineDetails>; engine?: string }) {
  const { resident, limits } = details ?? {}
  const { rate, daily } = limits ?? {}
  return <>
    <section className="border-t border-line-soft py-[12px] [&_p]:my-[6px]">
      <h3 className="mx-0 mt-0 mb-[6px] text-(length:--text-xs)">Local guardrails</h3>
      <dl className="m-0 grid gap-[10px]">
        <Limit label="Daily messages" used={daily?.requests} max={daily?.request_limit} />
        <Limit label="Daily tokens" used={daily?.tokens} max={daily?.token_limit} />
        <Limit label="Burst rate" used={rate?.used} max={rate?.limit} suffix=" this minute" />
      </dl>
      {daily && <p className="text-2xs/normal text-muted">Daily reset · <time dateTime={daily.reset_at}>{utc.format(new Date(daily.reset_at))}</time></p>}
      {daily?.blocked && <Note tone="warn" className="my-2! text-xs!">daily ceiling reached. send again after the reset.</Note>}
    </section>
    <details className="border-t border-line-soft py-[12px] [&_p]:my-[6px] [&_dt]:text-muted">
      <summary className="flex min-h-target-pointer cursor-pointer list-none items-center gap-[6px] font-medium pointer-coarse:min-h-target-coarse [&::-webkit-details-marker]:hidden [&>.glyph]:size-[13px] [&>.glyph]:flex-none [details[open]>&>.glyph]:rotate-90 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph]:transition-transform motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph]:duration-150 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph]:ease-out"><Glyph name="chevron" /> Engine diagnostics <StatusBadge>{engine ?? 'checking'}</StatusBadge></summary>
      <Facts className="my-0! mt-2! tabular-nums" rows={[
        ['degraded cause', details?.degraded_cause?.replaceAll('_', ' ')],
        ['revision / protocol', <><code title={details?.zeta_revision ?? undefined}>{details?.zeta_revision?.slice(0, 8) ?? 'unknown'}</code> · {details?.protocol_version ?? 'unknown'}</>],
        ['controllers / sessions', resident ? `${resident.controllers}/${resident.controller_limit} controllers · ${resident.sessions}/${resident.session_limit} sessions` : 'unknown'],
        ['last reconnect', details?.last_reconnect_at ? <AgentTime at={details.last_reconnect_at} /> : 'unknown'],
        ['capabilities', details?.capabilities?.join(', ') || 'none reported'],
      ]} />
    </details>
  </>
}

function Usage({ usage }: { usage: Account['usage'] }) {
  return <div className="my-[8px] grid gap-[8px] tabular-nums">
    {usage.snapshot && [...usage.snapshot.windows, ...usage.snapshot.model_windows].map((window) => <div className="agent-limit grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-[8px] gap-y-[4px]" key={window.kind}>
      <span>{windowLabel(window.window_minutes, window.kind)}</span><strong>{window.used_percent}% used</strong>
      <div className="col-span-full"><Meter value={window.used_percent} warn={80} danger={95} label={windowLabel(window.window_minutes, window.kind)} /></div>
      {window.resets_at && <span className="col-span-full text-2xs/normal text-muted">Resets <AgentTime at={window.resets_at} /></span>}
    </div>)}
    <div className="text-2xs/normal text-muted">{usage.freshness === 'now' ? 'Usage up to date' : usage.freshness === 'stale' ? 'Usage stale' : 'Usage unknown'}{usage.snapshot && <> · updated <AgentTime at={usage.snapshot.captured_at} /></>}</div>
    {usage.error && <div className="text-2xs/normal text-muted">latest usage refresh failed; showing last known usage if available.</div>}
  </div>
}

type Confirmation = { action: 'switch' | 'logout'; account: Account }

export function AgentAccounts({ thread }: { thread: MainThread }) {
  const { conversationId: id } = thread
  const [accounts, setAccounts] = useState<Accounts>()
  const [accountsError, setAccountsError] = useState(false)
  const [details, setDetails] = useState<Partial<EngineDetails>>()
  const [attempt, retry] = useState(0)
  const checkAccounts = () => retry((n) => n + 1)
  const engine = thread.kind === 'ready' && id ? 'ready' : 'unavailable'
  const [open, setOpen] = useState(false)
  const [confirmation, confirm] = useState<Confirmation>()
  const [busy, setBusy] = useState(false)
  const [fault, setFault] = useState('')
  const [notice, setNotice] = useState('')
  const writing = useRef(false)
  const safe = useRef<HTMLButtonElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const confirmationHeading = useId()
  const accountsHeading = useRef<HTMLHeadingElement>(null)
  const login = useAgentLogin(open, checkAccounts)
  useEffect(() => {
    if (!open && !id) return
    const ctrl = new AbortController()
    void readAccounts(ctrl.signal).then((value) => {
      if (!ctrl.signal.aborted) { setAccounts(value); setAccountsError(false) }
    }, () => { if (!ctrl.signal.aborted) setAccountsError(true) })
    if (open) void readEngine(ctrl.signal).then(({ details }) => { if (!ctrl.signal.aborted) setDetails(details) }, () => {})
    return () => ctrl.abort()
  }, [open, id, attempt])
  const current = id && accounts?.resident_conversation_id === id ? accounts.accounts.find((account) => account.current) : undefined
  const locked = !id || engine !== 'ready' || !!thread.active || !!thread.delivery.outgoing
  useLayoutEffect(() => { if (confirmation) safe.current?.focus() }, [confirmation])

  function back() {
    confirm(undefined)
    accountsHeading.current?.focus()
  }
  async function change(action: 'switch' | 'logout' | 'usage/refresh') {
    if (locked || writing.current) return
    writing.current = true
    setBusy(true)
    setFault('')
    setNotice('')
    try {
      const result = await changeAccount(action, confirmation?.account.id)
      setAccounts((old) => old && { ...old, accounts: result.accounts })
      if (confirmation) back()
      setNotice(action === 'switch' ? 'account switched. send again when ready.' : action === 'logout' ? 'account removed locally.' : 'usage checked.')
    } catch (cause) {
      setFault(cause instanceof AgentRefusal ? cause.message : 'change not confirmed. check the account list before trying again.')
    } finally { checkAccounts(); writing.current = false; setBusy(false) }
  }

  const summary = current ?? accounts?.accounts.find((account) => account.default)
  const provider = summary && accountProvider[summary.id.split(':', 1)[0]]
  // With more than one window, surface the one closest to its limit.
  const percent = summary?.usage.snapshot?.windows.reduce<number | undefined>((max, window) =>
    Math.max(max ?? 0, window.used_percent), undefined)
  const usageLabel = provider && (percent === undefined ? `${provider}, usage unknown` :
    `${provider}, ${percent}% used${summary.usage.freshness === 'stale' ? ', stale' : ''}`)

  return <>
    <Button ref={button} className="ghost flex-none px-[2px]" aria-haspopup="dialog"
      aria-label={usageLabel ? `accounts and limits: ${usageLabel}` : 'accounts and limits'} title="accounts and limits"
      onClick={(event) => openDialog(event, () => setOpen(true))}>
      {provider ? <span className="agent-usage-pill inline-flex items-center gap-[5px] whitespace-nowrap rounded-control bg-canvas px-[7px] py-[3px] text-2xs/normal tabular-nums">{provider}
        {percent !== undefined && <span className="w-7 [&>span]:h-1" aria-hidden="true"><Meter value={percent} warn={80} danger={95} label="usage" /></span>}<span>{percent === undefined ? '—' : `${percent}%`}</span>
      </span> : <Glyph name="account" />}
    </Button>
    <Dialog open={open} onOpenChange={(next) => {
      setOpen(next)
      if (!next) { confirm(undefined); setFault(''); setNotice('') }
    }} title="accounts and limits" className="agent-settings [box-shadow:none] [&>.dialog-title]:pe-[48px] [&>.dialog-title]:text-(length:--text-lg) [&>.dialog-title]:capitalize" initialFocus="title"
      finalFocus={() => (button.current?.getClientRects().length ? button.current : false) ?? false}
      closeLabel="Close" closeIcon={<Icon name="close" />} busy={busy || login.busy}>
      {(close) => <>
        <div className="absolute end-[max(4px,env(safe-area-inset-right))] top-[4px]">{close}</div>
        <section className="border-t border-line-soft py-[12px] [&_p]:my-[6px]">
          <div className="flex items-baseline justify-between gap-[8px]"><h3 className="mx-0 mt-0 mb-[6px] text-(length:--text-xs)" ref={accountsHeading} tabIndex={-1}>accounts</h3><Button disabled={locked || !accounts?.accounts.length || !!confirmation} busy={busy && !confirmation} onClick={() => void change('usage/refresh')}>refresh usage</Button></div>
          {accountsError ? <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]"><p role="alert" className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">could not read accounts.</p><Button onClick={checkAccounts}>retry list</Button></div>
            : !accounts ? <p role="status">loading accounts…</p> : !accounts.accounts.length ? <p>no accounts. sign in below.</p>
            : !current && <p className="text-2xs/normal text-muted">current account is shown when the main thread is connected.</p>}
          {locked && <p className="text-2xs/normal text-muted">wait for the main thread to be idle to switch, remove, or refresh accounts.</p>}
          {accounts?.accounts.map((account) => {
            const provider = accountProvider[account.id.split(':', 1)[0]] ?? ''
            const providerId = accounts.providers.find((item) => item.id === provider)?.id
            const isCurrent = account.id === current?.id
            const rowActions = { disabled: locked || busy || !!confirmation }
            return <div key={account.id} className="py-[10px] data-featured:rounded-panel data-featured:bg-canvas data-featured:px-[12px] [&+&]:border-t [&+&]:border-line-soft" data-featured={account.id === summary?.id || undefined}>
              <strong>{account.label}</strong>
              <div className="text-2xs/normal text-muted">{provider}{isCurrent && ' · active'}{account.default && ' · default'} · {account.available ? 'available' : 'unavailable'}</div>
              <Usage usage={account.usage} />
              <div className="flex flex-wrap items-baseline gap-[6px]">
                {account.available && !isCurrent && <Button {...rowActions} aria-label={`switch to ${account.label}`} onClick={() => {
                  confirm({ action: 'switch', account })
                }}>switch</Button>}
                {providerId && <Button disabled={engine !== 'ready' || login.busy || !!login.pending || !!confirmation} aria-label={`sign in again to ${account.label}`}
                  onClick={() => login.start(providerId, account.id)}>sign in again</Button>}
                <Button {...rowActions} className="ghost agent-account-remove ms-auto" aria-label={`remove ${account.label} locally`} onClick={() => {
                  confirm({ action: 'logout', account })
                }}>remove locally</Button>
              </div>
              {confirmation?.account.id === account.id && <form className="mt-[8px] rounded-panel border border-line-soft p-[8px]" aria-labelledby={confirmationHeading} onSubmit={(event) => {
                event.preventDefault(); void change(confirmation.action)
              }}>
                <p id={confirmationHeading}>{confirmation.action === 'switch' ? <>switch <strong>main agent</strong> to <strong>{account.label}</strong>? no message will be resent.</>
                  : <>remove <strong>{account.label}</strong> from this zeta installation using <strong>main agent</strong>? this does not revoke access at the provider.</>}</p>
                <div className="flex flex-wrap items-baseline gap-x-[12px] gap-y-[6px]"><Button ref={safe} onClick={back} disabled={busy}>back</Button>
                  <Button type="submit" className={confirmation.action === 'logout' ? 'danger' : 'primary'} disabled={locked} busy={busy} failed={!!fault}>
                    {confirmation.action === 'switch' ? 'confirm switch' : 'confirm removal'}</Button></div>
                {fault && <p role="alert" className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{fault}</p>}
              </form>}
            </div>
          })}
          {!confirmation && fault && <p role="alert" className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{fault}</p>}
          {notice && <p role="status">{notice}</p>}
        </section>
        <AgentLogin login={login} canPaste={accounts?.login_callback === true} providers={accounts?.providers.map((item) => item.id) ?? []} enabled={engine === 'ready' && !confirmation} />
        <EngineFacts details={details} engine={engine} />
      </>}
    </Dialog>
  </>
}
