import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { Dialog } from '../Dialog'
import { Button, Facts, Glyph, Icon, Meter, StatusBadge } from '../ui'
import { type Account, type Accounts, AgentRefusal, changeAccount, type EngineDetails, holdAccounts, readEngine } from './agentApi'
import { useAgentLogin, AgentLogin } from './AgentLogin'
import { SurfaceAlert, useOwnedRead, useOwnedWrite } from './agentOutage'
import type { MainThread } from './useMainThread'

const date = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
export function AgentTime({ at }: { at: string }) {
  const timestamp = new Date(at)
  return <time dateTime={at}>{Number.isNaN(timestamp.valueOf()) ? at : date.format(timestamp)}</time>
}

// zeta account ids carry the engine provider name; the login routes use the agent provider id.
const accountProvider: Record<string, string> = { anthropic: 'claude', codex: 'codex' }

const modelLabel: Record<string, string> = { seven_day_opus: 'Opus', seven_day_sonnet: 'Sonnet' }

function windowLabel(minutes: number, kind?: string): string {
  const model = kind && modelLabel[kind]
  if (model) return `${model} ${windowLabel(minutes)}`
  if (minutes >= 2880 && minutes % 1440 === 0) return `${minutes / 1440}-day usage window`
  if (minutes % 60 === 0) return `${minutes / 60}-hour usage window`
  return `${minutes}-minute usage window`
}

function EngineFacts({ details, engine }: { details?: Partial<EngineDetails>; engine?: string }) {
  const resident = details?.resident
  return <>
    <details className="border-t border-line-soft py-[12px] [&_p]:my-[6px] [&_dt]:text-muted">
      <summary className="flex min-h-target-pointer cursor-pointer list-none items-center gap-[6px] font-medium pointer-coarse:min-h-target-coarse [&::-webkit-details-marker]:hidden [&>.glyph]:size-[13px] [&>.glyph]:flex-none [details[open]>&>.glyph]:rotate-90 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph]:transition-transform motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph]:duration-150 motion-safe:[@media(hover:hover)_and_(pointer:fine)]:[&:hover:not(:focus-visible)>.glyph]:ease-out"><Glyph name="chevron" /> Engine diagnostics {engine !== 'ready' && <StatusBadge tone="warn">{engine}</StatusBadge>}</summary>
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
    {usage.freshness !== 'now' && <div className="text-2xs/normal text-muted">{usage.freshness === 'stale' ? 'Usage stale' : 'Usage unknown'}{usage.snapshot && <> · updated <AgentTime at={usage.snapshot.captured_at} /></>}</div>}
    {usage.error && <div className="text-2xs/normal text-muted">latest usage refresh failed; showing last known usage if available.</div>}
  </div>
}

type Confirmation = { action: 'switch' | 'logout'; account: Account }

const faultText = (cause: unknown) => cause instanceof AgentRefusal ? cause.message : 'change not confirmed. check the account list before trying again.'

// Opened from the agent settings menu; focus goes back to `returnFocus` when it closes.
export function AgentAccounts({ thread, open, onOpenChange, returnFocus }: {
  thread: MainThread; open: boolean; onOpenChange: (open: boolean) => void; returnFocus: () => HTMLElement | null
}) {
  const { conversationId: id } = thread
  const [accounts, setAccounts] = useState<Accounts>()
  // Whether a sign-in callback can be pasted here, as last read: a failed accounts read keeps it for the pending
  // attempt, so its paste field stays (account writes stay off until the list is read again).
  const [canPaste, setCanPaste] = useState<boolean>()
  const [details, setDetails] = useState<Partial<EngineDetails>>()
  const engine = thread.kind === 'ready' && id ? 'ready' : 'unavailable'
  const [confirmation, confirm] = useState<Confirmation>()
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const writing = useRef(false)
  const safe = useRef<HTMLButtonElement>(null)
  const confirmationHeading = useId()
  const accountsHeading = useRef<HTMLHeadingElement>(null)
  // The accounts list and the engine details are two reads: each has its own failure on the dialog's one alert and its
  // own retry, which reads only that one again.
  const accountsRead = useOwnedRead<Accounts>(() => open && `cannot read accounts${engine === 'ready' ? '' : ': the agent engine is unavailable'}.`)
  const engineRead = useOwnedRead<{ details?: Partial<EngineDetails> }>(() => open && 'cannot read the engine diagnostics.')
  const changing = useOwnedWrite((cause) => open && faultText(cause))
  const fault = changing.failed ? faultText(changing.cause) : ''
  // Set before the reads below run: effects run in order.
  const hold = useRef<ReturnType<typeof holdAccounts>>(undefined)
  useEffect(() => {
    const claim = holdAccounts()
    hold.current = claim
    return () => {
      claim.release()
      hold.current = undefined
    }
  }, [])
  const { run: runAccounts, abort: stopAccounts } = accountsRead
  const { run: runEngine, abort: stopEngine } = engineRead
  const readList = () => void runAccounts((signal) => hold.current!.read(id ?? null, signal), {
    value: (value) => { setAccounts(value); setCanPaste(value.login_callback === true) }, error: () => setAccounts(undefined) })
  const readDetails = () => void runEngine(readEngine, { value: ({ details }) => setDetails(details) })
  // Sign-in and account changes alter both what the list and the diagnostics say: read both again.
  const refresh = () => { readList(); readDetails() }
  const login = useAgentLogin(open, refresh)
  const faultId = useId()
  useEffect(() => {
    if (!open) return
    refresh()
    return () => { stopAccounts(); stopEngine() }
  }, [open, id])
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
    setNotice('')
    try {
      const result = await changing.run(() => changeAccount(action, confirmation?.account.id))
      setAccounts((old) => old && { ...old, accounts: result.accounts })
      if (confirmation) back()
      setNotice(action === 'switch' ? 'account switched. send again when ready.' : action === 'logout' ? 'account removed locally.' : 'usage checked.')
    } catch { /* the write's own outcome, at the control and on the dialog's alert */ }
    finally { refresh(); writing.current = false; setBusy(false) }
  }

  const summary = current ?? accounts?.accounts.find((account) => account.default)

  return <>
    <Dialog open={open} onOpenChange={(next) => {
      onOpenChange(next)
      if (!next) { confirm(undefined); changing.clear(); setNotice('') }
    }} title="accounts and limits" className="agent-settings [box-shadow:none] [&>.dialog-title]:pe-[48px] [&>.dialog-title]:text-(length:--text-lg) [&>.dialog-title]:capitalize" initialFocus="title"
      finalFocus={() => { const target = returnFocus(); return target?.getClientRects().length ? target : false }}
      closeLabel="Close" closeIcon={<Icon name="close" />} busy={busy || login.busy}>
      {(close) => <>
        <div className="absolute end-[max(4px,env(safe-area-inset-right))] top-[4px]">{close}</div>
        <SurfaceAlert className="pb-[12px]" />
        <section className="border-t border-line-soft py-[12px] [&_p]:my-[6px]">
          <div className="flex items-baseline justify-between gap-[8px]"><h3 className="mx-0 mt-0 mb-[6px] text-(length:--text-xs)" ref={accountsHeading} tabIndex={-1}>accounts</h3>{!!accounts?.accounts.length && <Button disabled={locked || !!confirmation} busy={busy && !confirmation} aria-describedby={fault ? faultId : undefined} onClick={() => void change('usage/refresh')}>refresh usage</Button>}</div>
          {/* A failed read is the dialog's alert with one read-only retry: no sign-in or refresh until the list is known. */}
          {accountsRead.failed ? null
            : !accounts ? <p role="status">loading accounts…</p> : !accounts.accounts.length && <p>no accounts. sign in below.</p>}
          {locked && !!accounts?.accounts.length && <p className="text-2xs/normal text-muted">wait for the main thread to be idle to switch, remove, or refresh accounts.</p>}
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
                  <Button type="submit" className={confirmation.action === 'logout' ? 'danger' : 'primary'} disabled={locked} busy={busy} failed={!!fault} aria-describedby={fault ? faultId : undefined}>
                    {confirmation.action === 'switch' ? 'confirm switch' : 'confirm removal'}</Button></div>
                {fault && <p id={faultId} className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{fault}</p>}
              </form>}
            </div>
          })}
          {!confirmation && fault && <p id={faultId} className="m-0 wrap-anywhere text-[color:color-mix(in_srgb,var(--color-fg)_70%,var(--color-danger))]">{fault}</p>}
          {notice && <p role="status">{notice}</p>}
        </section>
        {(accounts || login.attempt) && <AgentLogin login={login} canPaste={accounts || login.pending ? canPaste : undefined}
          providers={accounts?.providers.map((item) => item.id) ?? []} enabled={engine === 'ready' && !confirmation} />}
        <EngineFacts details={details} engine={engine} />
      </>}
    </Dialog>
  </>
}
