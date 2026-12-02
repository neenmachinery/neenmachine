import { type CSSProperties, Fragment, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router'
import { ListDetail } from '../ListDetail'
import { Markdown } from '../Markdown'
import { toast } from '../Toast'
import { Ago, Time } from '../Time'
import { readJson } from '../api'
import { CutStart, Menu, PageHeader, StateMessage } from '../ui'
import { CopyButton, shellQuote } from './artifacts'

// Admin view of the agent relay: who is enrolled, who is joined, and what was sent. It only watches,
// enrolls and revokes: there is no composer, by design.

type Page<T> = { items: T[]; next_cursor: string | null }
type Machine = { id: string; slug: string; created_at: string; revoked_at: string | null }
type Token = { id: string; created_at: string; expires_at: string }
type Join = { id: string; machine_id: string; address: string; session_id: string; lease_expires_at: string; state: 'active' | 'stale' }
type Message = {
  id: string; from: string; from_session_id: string; to: string; to_session_id: string; kind: string; title: string; body: string
  in_reply_to: string | null; created_at: string; expires_at: string; delivery_state: 'pending import' | 'acknowledged'; acknowledged_at: string | null
}
type NewToken = Token & { token: string }

const api = '/relay/api/admin'
const views = ['messages', 'joins', 'machines'] as const
type View = typeof views[number]
const slugPattern = /^[a-z0-9]+(-[a-z0-9]+)*$/
const kindLabels: Record<string, string> = { bug_report: 'bug report', change_request: 'change request', question: 'question', info: 'info', reply: 'reply' }

const text = (value: unknown) => typeof value === 'string'
const when = (value: unknown) => text(value) && Number.isFinite(Date.parse(value as string))
const id = (value: unknown) => text(value) && /^[0-9a-f]{32}$/.test(value as string)
const validMachine = (m: any) => id(m?.id) && text(m.slug) && when(m.created_at) && (m.revoked_at === null || when(m.revoked_at))
const validToken = (t: any) => id(t?.id) && when(t.created_at) && when(t.expires_at)
const validJoin = (j: any) => id(j?.id) && text(j.address) && text(j.session_id) && when(j.lease_expires_at) && ['active', 'stale'].includes(j.state)
const validMessage = (m: any) => id(m?.id) && text(m.from) && text(m.to) && text(m.kind) && text(m.title) && text(m.body) &&
  (m.in_reply_to === null || text(m.in_reply_to)) && when(m.created_at) && when(m.expires_at) &&
  ['pending import', 'acknowledged'].includes(m.delivery_state) && (m.acknowledged_at === null || when(m.acknowledged_at))
export const validPage = (item: (value: any) => boolean) => (body: any) =>
  Array.isArray(body?.items) && body.items.every(item) && (body.next_cursor === null || (text(body.next_cursor) && body.next_cursor.length > 0))

// The admin identity (the Tailscale login that Serve adds) is not the relay admin, or the request guard said no.
export class Forbidden extends Error {}

async function call<T>(path: string, valid: (body: any) => boolean, init?: RequestInit & { method?: 'POST' | 'DELETE' }) {
  const response = await fetch(`${api}/${path}`, { cache: 'no-store', ...init })
  if (response.status === 403) throw new Forbidden('not authorized')
  return readJson<T>(response, valid)
}

const listPage = <T,>(path: string, valid: (item: any) => boolean, signal?: AbortSignal, cursor?: string | null) =>
  call<Page<T>>(`${path}${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`, validPage(valid), { signal })

// A fresh first page in front of the loaded rows (newest first). The loaded rows after the fresh page's
// last row stay, with their cursor; when the fresh page does not reach them, they are dropped.
export function mergeFirst<T extends { id: string }>(fresh: Page<T>, loaded: Page<T>): Page<T> {
  const last = fresh.items.at(-1)
  const at = last && fresh.next_cursor ? loaded.items.findIndex(item => item.id === last.id) : -1
  return at < 0 ? fresh : { items: [...fresh.items, ...loaded.items.slice(at + 1)], next_cursor: loaded.next_cursor }
}

// Run `run` now and then `every` ms after each run ends, so two runs never overlap. `now()` runs at once,
// or right after the current run. While the tab is hidden the runs wait; showing it runs at once.
export function startPolling(run: (signal: AbortSignal) => Promise<unknown>, every = 4000) {
  const controller = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined
  let running = false
  let again = false
  const tick = () => {
    if (globalThis.document?.hidden) timer = setTimeout(tick, every)
    else now()
  }
  const now = () => {
    if (controller.signal.aborted) return
    if (running) {
      again = true
      return
    }
    clearTimeout(timer)
    running = true
    void run(controller.signal).catch(() => {}).finally(() => {
      running = false
      if (controller.signal.aborted) return
      if (again) {
        again = false
        now()
      } else timer = setTimeout(tick, every)
    })
  }
  const onVisible = () => { if (!globalThis.document?.hidden) now() }
  globalThis.document?.addEventListener('visibilitychange', onVisible)
  now()
  return {
    now,
    stop() {
      controller.abort()
      clearTimeout(timer)
      globalThis.document?.removeEventListener('visibilitychange', onVisible)
    },
  }
}

// One paged admin list: `refresh` reloads the first page into the loaded rows, `more` appends the next page.
function usePaged<T extends { id: string }>(path: string, valid: (item: any) => boolean) {
  const [page, setPage] = useState<Page<T> | null>(null)
  const [older, setOlder] = useState<'idle' | 'loading' | 'failed'>('idle')
  const refresh = useCallback(async (signal: AbortSignal) => {
    const fresh = await listPage<T>(path, valid, signal)
    if (!signal.aborted) setPage(loaded => loaded ? mergeFirst(fresh, loaded) : fresh)
  }, [path, valid])
  const more = async () => {
    if (!page?.next_cursor) return
    setOlder('loading')
    try {
      const next = await listPage<T>(path, valid, undefined, page.next_cursor)
      setPage(loaded => {
        const seen = new Set(loaded?.items.map(item => item.id))
        return { items: [...loaded?.items ?? [], ...next.items.filter(item => !seen.has(item.id))], next_cursor: next.next_cursor }
      })
      setOlder('idle')
    } catch {
      setOlder('failed')
    }
  }
  // Change loaded rows in place, so a row past the first page shows a revoke before the next poll.
  const patch = (change: (items: T[]) => T[]) => setPage(loaded => loaded && { ...loaded, items: change(loaded.items) })
  return { page, refresh, more, older, patch }
}

// "in 45 s", "in 4 min", "12 s ago": leases last 90 s and tokens 5 min, so seconds matter. The full time is on hover.
function Countdown({ iso }: { iso: string }) {
  const seconds = Math.round((Date.parse(iso) - Date.now()) / 1000)
  const span = Math.abs(seconds) < 120 ? `${Math.abs(seconds)} s` : `${Math.round(Math.abs(seconds) / 60)} min`
  return <time dateTime={iso} title={new Date(iso).toLocaleString()}>{seconds >= 0 ? `in ${span}` : `${span} ago`}</time>
}

const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' })
const seconds = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit' })
// Rows redraw only when their item changes, so a row shows a fixed time, not a countdown.
const Clock = ({ iso }: { iso: string }) => <time dateTime={iso}>{seconds.format(new Date(iso))}</time>
// A shell word as is when it is plain, else quoted.
const word = (value: string) => /^[\w.:/~-]+$/.test(value) ? value : shellQuote(value)

function Facts({ rows }: { rows: [string, ReactNode][] }) {
  return <dl className="facts">{rows.filter(([, value]) => value !== null).map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
}

// Revoke with a confirm step; focus starts on cancel, so enter does not revoke.
function Revoke({ what, run }: { what: string; run: () => Promise<void> }) {
  const [mode, setMode] = useState<'idle' | 'confirm' | 'busy'>('idle')
  const [error, setError] = useState('')
  if (mode === 'idle') return <p><button type="button" className="button" onClick={() => setMode('confirm')}>revoke</button></p>
  return <>
    <p className="confirm">
      <span>revoke this {what}?</span>
      <button type="button" className="button danger" disabled={mode === 'busy'} onClick={() => {
        setMode('busy')
        setError('')
        run().then(() => setMode('idle'), error => {
          setError(error instanceof Forbidden ? 'not authorized to revoke.' : 'cannot revoke now. try again.')
          setMode('confirm')
        })
      }}>{mode === 'busy' ? 'revoking…' : 'revoke'}</button>
      <button type="button" className="button ghost" autoFocus disabled={mode === 'busy'} onClick={() => { setMode('idle'); setError('') }}>cancel</button>
    </p>
    <p className="form-error" role="alert">{error}</p>
  </>
}

// Break at route boundaries before wrapping a long individual segment.
function Address({ value }: { value: string }) {
  return <code>{value.split('/').map((segment, index) => <Fragment key={index}>{index > 0 && <>/<wbr /></>}{segment}</Fragment>)}</code>
}

function MessagePanel({ message }: { message?: Message }) {
  if (!message) return <p className="muted">this message is not in the loaded list. it may have expired.</p>
  return <article className="event-detail">
    <p className="event-kind">{kindLabels[message.kind] ?? message.kind}</p>
    <h2>{message.title}</h2>
    <Facts rows={[
      ['from', <Address value={message.from} />], ['to', <Address value={message.to} />],
      ['state', message.delivery_state === 'acknowledged' && message.acknowledged_at
        ? <>acknowledged · <Time iso={message.acknowledged_at} /></> : message.delivery_state],
      ['sent', <Time iso={message.created_at} />], ['expires', <Time iso={message.expires_at} />],
      ['reply to', message.in_reply_to && <code>{message.in_reply_to}</code>], ['id', <code>{message.id}</code>],
    ]} />
    {message.body ? <Markdown text={message.body} /> : <p className="muted">no body.</p>}
  </article>
}

function JoinPanel({ join }: { join?: Join }) {
  if (!join) return <p className="muted">this join is not in the loaded list.</p>
  return <article className="event-detail">
    <p className="event-kind">{join.state === 'active' ? 'active join' : 'stale join'}</p>
    <h2><code>{join.address}</code></h2>
    <Facts rows={[
      ['state', join.state], ['lease', <>{join.state === 'active' ? 'ends ' : 'ended '}<Countdown iso={join.lease_expires_at} /></>],
      ['session', <code>{join.session_id}</code>], ['machine id', <code>{join.machine_id}</code>],
    ]} />
  </article>
}

type MachineRow = { id: string; machine?: Machine; token?: Token }

function MachinePanel({ row, revoke }: { row?: MachineRow; revoke: (row: MachineRow) => Promise<void> }) {
  if (!row) return <p className="muted">this row is gone: the token was used, revoked or expired, or the machine is not in the loaded list.</p>
  const { machine, token } = row
  if (token) return <article className="event-detail">
    <p className="event-kind">pending enrollment</p>
    <h2>enrollment token</h2>
    <Facts rows={[['created', <Time iso={token.created_at} />], ['expires', <Countdown iso={token.expires_at} />], ['id', <code>{token.id}</code>]]} />
    <p className="muted">a machine can use this token once, until it expires. revoke it if it was shared by mistake.</p>
    <Revoke key={row.id} what="enrollment token" run={() => revoke(row)} />
  </article>
  if (!machine) return null
  return <article className="event-detail">
    <p className="event-kind">{machine.revoked_at ? 'revoked machine' : 'machine'}</p>
    <h2>{machine.slug}</h2>
    <Facts rows={[
      ['enrolled', <Time iso={machine.created_at} />], ['revoked', machine.revoked_at && <Time iso={machine.revoked_at} />], ['id', <code>{machine.id}</code>],
    ]} />
    {machine.revoked_at ? <p className="muted">this machine and its joins can no longer reach the relay. to bring it back, enroll it again with a new token: the same name gets a fresh credential.</p>
      : <>
        <p className="muted">revoking ends this machine's credential and makes all its joins stale.</p>
        <Revoke key={row.id} what="machine" run={() => revoke(row)} />
      </>}
  </article>
}

// The one-time token, shown once after create. It lives only in this page's state: never in storage,
// the URL or a log, and it goes away on navigation.
function TokenNotice({ token, slug, onDone }: { token: NewToken; slug: string; onDone: () => void }) {
  const heading = useRef<HTMLHeadingElement>(null)
  // The enroll menu closes without refocus, so a screen reader moves here and reads the notice.
  useEffect(() => heading.current?.focus(), [token.id])
  const expired = Date.parse(token.expires_at) <= Date.now()
  const command = `zeta relay enroll --server ${word(window.location.origin)} --machine ${slug} --token ${word(token.token)}`
  return <section className="token-notice" aria-labelledby="token-title">
    <h2 id="token-title" ref={heading} tabIndex={-1}>enroll {slug}</h2>
    {expired ? <p role="alert">this token expired. create a new one.</p> : <>
      <p className="muted">run this on {slug}. it expires <Countdown iso={token.expires_at} />. the token is shown only once and works once.</p>
      <pre><code>{command}</code></pre>
      <CopyButton text={command} />
    </>}
    <button type="button" className="button ghost copy" onClick={onDone}>done</button>
  </section>
}

function Enroll({ onCreated }: { onCreated: (token: NewToken, slug: string) => void }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  return <Menu label="enroll a machine" icon="terminal" text="enroll machine">
    {close => <form className="menu-form" onSubmit={async event => {
      event.preventDefault()
      const slug = (new FormData(event.currentTarget).get('slug') as string).trim()
      if (!slugPattern.test(slug) || slug.length > 32) {
        setError('use 1-32 lowercase letters or digits, with single hyphens between groups.')
        return
      }
      setBusy(true)
      setError('')
      try {
        const token = await call<NewToken>('enrollment-tokens', body => validToken(body) && text(body.token), { method: 'POST' })
        close(false)
        onCreated(token, slug)
      } catch (error) {
        setError(error instanceof Forbidden ? 'not authorized to enroll machines.' : 'cannot create a token now. try again.')
      }
      setBusy(false)
    }}>
      <label htmlFor="relay-slug">machine name</label>
      <input id="relay-slug" name="slug" className="input" required maxLength={32} autoComplete="off" autoCapitalize="none" spellCheck={false}
        placeholder="e.g. laptop" aria-invalid={!!error} aria-describedby="relay-slug-error" />
      <p id="relay-slug-error" className="form-error" role="alert">{error}</p>
      <p className="muted">creates a one-time token that expires in 5 minutes.</p>
      <button type="submit" className="button primary" disabled={busy}>{busy ? 'creating…' : 'create token'}</button>
    </form>}
  </Menu>
}

function Older({ what, list }: { what: string; list: { page: Page<unknown> | null; more: () => void; older: string } }) {
  if (list.older === 'failed') return <p className="list-note" role="alert">older {what} are unavailable.{' '}
    <button type="button" className="text-action" onClick={list.more}>retry</button></p>
  return list.page?.next_cursor ? <p className="list-note"><button type="button" className="button ghost" disabled={list.older === 'loading'} onClick={list.more}>
    {list.older === 'loading' ? `loading older ${what}…` : `show older ${what}`}
  </button></p> : null
}

// Sender → recipient, in the row link (on a phone, a second line under the title). Each address keeps its
// end (the agent) when cut; the full route is in the tooltip and the accessible name.
function Route({ message: { from, to } }: { message: Message }) {
  return <span className="relay-route" title={`from ${from} to ${to}`}>
    <span className="sr-only">, from </span><CutStart className="address">{from}</CutStart><span aria-hidden="true">→</span>
    <span className="sr-only"> to </span><CutStart className="address">{to}</CutStart>
  </span>
}

export function Component() {
  const [params, setParams] = useSearchParams()
  const view: View = views.find(name => name === params.get('view')) ?? 'messages'
  const messages = usePaged<Message>('messages', validMessage)
  const joins = usePaged<Join>('joins', validJoin)
  const machines = usePaged<Machine>('machines', validMachine)
  const tokens = usePaged<Token>('enrollment-tokens', validToken)
  const [status, setStatus] = useState<'loading' | 'ok' | 'failed' | 'forbidden'>('loading')
  const [checked, setChecked] = useState<string | null>(null)
  const [shown, setShown] = useState<{ token: NewToken; slug: string } | null>(null)
  const poller = useRef<ReturnType<typeof startPolling>>(null)

  const refresh = { messages: [messages.refresh], joins: [joins.refresh], machines: [machines.refresh, tokens.refresh] }[view]
  const [first, second] = refresh
  useEffect(() => {
    const poll = startPolling(async signal => {
      try {
        await Promise.all([first(signal), second?.(signal)])
        if (signal.aborted) return
        setStatus('ok')
        setChecked(new Date().toISOString())
      } catch (error) {
        if (!signal.aborted) setStatus(error instanceof Forbidden ? 'forbidden' : 'failed')
      }
    })
    poller.current = poll
    return poll.stop
  }, [first, second])

  const show = (next: View) => setParams(previous => {
    const params = new URLSearchParams(previous)
    if (next === 'messages') params.delete('view')
    else params.set('view', next)
    params.delete('id')
    params.delete('history')
    return params
  }, { replace: true, preventScrollReset: true })

  const revoke = async (row: MachineRow) => {
    await call(row.token ? `enrollment-tokens/${row.token.id}` : `machines/${row.machine!.id}`, body => body?.ok === true, { method: 'DELETE' })
    const revokedAt = new Date().toISOString()
    if (row.token) tokens.patch(items => items.filter(token => token.id !== row.token!.id))
    else machines.patch(items => items.map(machine => machine.id === row.machine!.id ? { ...machine, revoked_at: revokedAt } : machine))
    toast(row.token ? 'enrollment token revoked.' : `revoked ${row.machine!.slug}.`)
    if (row.token && shown?.token.id === row.token.id) setShown(null)
    poller.current?.now()
  }

  const messageRows = messages.page?.items
  const joinRows = joins.page?.items
  const machineRows = useMemo<MachineRow[] | undefined>(() => !machines.page || !tokens.page ? undefined : [
    ...tokens.page.items.map(token => ({ id: `t-${token.id}`, token })),
    ...machines.page.items.map(machine => ({ id: `m-${machine.id}`, machine })),
  ], [machines.page, tokens.page])
  const history = params.get('history') === '1' || !!machineRows?.find(row => row.id === params.get('id'))?.machine?.revoked_at
  const visibleMachines = machineRows?.filter(row => !!row.machine?.revoked_at === history)
  const toggleHistory = () => setParams(previous => {
    const next = new URLSearchParams(previous)
    if (history) next.delete('history')
    else next.set('history', '1')
    next.delete('id')
    return next
  }, { preventScrollReset: true })
  const loaded = { messages: messageRows, joins: joinRows, machines: machineRows }[view]

  let body: ReactNode
  if (status === 'forbidden') body = <div className="page-body" role="alert">
    <h2>not authorized</h2>
    <p>the relay admin page is only for the relay admin. open it from the admin's tailnet login, through the tailnet address, not localhost.</p>
  </div>
  else if (!loaded) body = status === 'failed'
    ? <StateMessage role="alert" message="cannot reach the relay. check the connection, then retry."
      action={<button type="button" className="button" onClick={() => poller.current?.now()}>retry</button>} />
    : <p className="list-note muted" role="status">loading {view}…</p>
  else if (view === 'messages') body = messageRows!.length === 0
    ? <p className="list-note muted">no messages in the last 24 hours. messages appear here when a joined agent sends one.</p>
    : <ListDetail items={messageRows!} href={() => null}
      title={m => <><span className="sr-only">{kindLabels[m.kind] ?? m.kind}: </span><span className="row-title">{m.title}</span><Route message={m} /></>}
      meta={m => <>
        <span className={`cell state ${m.delivery_state === 'acknowledged' ? '' : 'pending'}`}>{m.delivery_state}</span>
        <time className="cell time" dateTime={m.created_at}>{clock.format(new Date(m.created_at))}</time>
      </>}
      panel={(_, m) => <MessagePanel message={m} />}><Older what="messages" list={messages} /></ListDetail>
  else if (view === 'joins') body = joinRows!.length === 0
    ? <p className="list-note muted">no joins. an agent appears here after it runs <code>zeta relay join</code>.</p>
    : <ListDetail items={joinRows!} href={() => null}
      title={j => <span className="row-title">{j.address}</span>}
      meta={j => <>
        <span className={`cell state ${j.state}`}>{j.state}</span>
        <span className="cell scope">lease {j.state === 'active' ? 'until' : 'ended'} <Clock iso={j.lease_expires_at} /></span>
      </>}
      panel={(_, j) => <JoinPanel join={j} />}><Older what="joins" list={joins} /></ListDetail>
  else body = <ListDetail items={visibleMachines!} href={() => null}
      // Groups only beside pending tokens: under the machines tab, a lone "machines" heading repeats it.
      group={visibleMachines!.some(row => row.token) ? row => row.token ? 'pending enrollment' : 'machines' : undefined}
      title={row => <span className="row-title">{row.machine?.slug ?? 'enrollment token'}</span>}
      meta={row => row.token
        ? <span className="cell state">expires <Clock iso={row.token.expires_at} /></span>
        : <span className={`cell state ${row.machine!.revoked_at ? 'stale' : ''}`}>{row.machine!.revoked_at ? 'revoked' : 'enrolled'}</span>}
      panel={(_, row) => <MachinePanel row={row} revoke={revoke} />}>
      {!visibleMachines!.length && <p className="list-note muted">{history ? 'no revoked machines in the loaded results.' : 'no enrolled machines or pending tokens in the loaded results.'}</p>}
      {!history && <Older what="tokens" list={tokens} />}<Older what="machines" list={machines} />
    </ListDetail>

  // The sender column fits the longest loaded sender (up to half the route, style.css), so arrows still line up.
  const sender = { '--sender': `${Math.max(0, ...(messageRows ?? []).map(m => m.from.length))}ch` } as CSSProperties
  return <main className="relay" style={sender}>
    <title>relay · neenmachine</title>
    <PageHeader title="relay">
      {status === 'failed' && loaded ? <span className="checked failed" role="alert">cannot reach the relay, retrying</span>
        : checked && <span className="checked">updated <Ago iso={checked} /></span>}
      {status !== 'forbidden' && <Enroll onCreated={(token, slug) => {
        setShown({ token, slug })
        poller.current?.now()
      }} />}
    </PageHeader>
    {shown && status !== 'forbidden' && <TokenNotice token={shown.token} slug={shown.slug} onDone={() => setShown(null)} />}
    {status !== 'forbidden' && <nav className="filter-bar" aria-label="relay views">
      {views.map(name => <button key={name} type="button" className="button ghost toggle" aria-pressed={view === name} onClick={() => show(name)}>{name}</button>)}
      {view === 'machines' && <button type="button" className="button ghost toggle" aria-pressed={history} onClick={toggleHistory}>revocation history</button>}
    </nav>}
    {body}
  </main>
}
