// NM-260 E2: read-only view of the hosted agent's relay inbox items and open attention items.
// Origin and authority labels come from zeta serve and are shown as data; message bodies are rendered as plain text.
import { type ReactNode, useId, useRef, useState } from 'react'
import { Ago } from '../Time'
import { Button, Note, StateMessage, StatusBadge } from '../ui'
import { useRead } from './AgentHistory'
import {
  type InboxAuthority, type InboxStatus, MainRefusal, readRequestInboxDetail, readRequests,
  type RequestAttentionItem, type RequestInboxDetail, type RequestInboxItem, type RequestsOverview,
} from './agentMainApi'
import { usePanelLanding } from './agentPanels'

const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code ? error.message : fallback
const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''
const label = (value: string) => value.replace(/_/g, ' ')
const quote = (text: string) => `“${text.length > 60 ? `${text.slice(0, 60)}…` : text}”`

const statusTone: Record<InboxStatus, 'warn' | 'neutral' | 'good'> = { new: 'warn', claimed: 'neutral', done: 'good' }
const authorityLabel = (authority: InboxAuthority) =>
  authority === 'trusted_assignment' ? 'authority: trusted assignment' : 'authority: information'
const authorityTone = (authority: InboxAuthority) => authority === 'trusted_assignment' ? 'good' : 'warn'

function ReadFailure({ error, what, retry, focus, retryLabel }: {
  error: unknown; what: string; retry: () => void; focus: () => void; retryLabel?: string
}) {
  const unsupported = code(error) === 'requests_unsupported'
  return <StateMessage role="alert" message={failure(error, `cannot load ${what}.`)}
    action={unsupported ? undefined : <Button aria-label={retryLabel} onClick={() => { focus(); retry() }}>retry</Button>} />
}

function InboxDetail({ id, about, focus }: { id: string; about: string; focus: () => void }) {
  const { value, error, retry, cause } = useRead<RequestInboxDetail>((signal) => readRequestInboxDetail(id, signal), id)
  if (error) return <ReadFailure error={cause} what="this message" retry={retry} focus={focus} retryLabel={`retry message for ${about}`} />
  if (!value) return <p className="m-0 text-2xs text-muted">loading message…</p>
  return <div className="grid gap-1 border-s border-line-soft ps-3">
    <pre className="m-0 whitespace-pre-wrap bg-stripe p-2 font-mono text-xs/[18px] wrap-anywhere [font-variant-ligatures:none]">{value.body || '(empty message)'}</pre>
    {value.truncated && <p className="m-0 text-2xs text-muted">message body shortened to 64 KiB.</p>}
  </div>
}

function InboxRow({ item }: { item: RequestInboxItem }) {
  const [open, setOpen] = useState(false)
  const detail = useId()
  const toggle = useRef<HTMLButtonElement>(null)
  const about = `${label(item.kind)} ${quote(item.title || 'untitled')} from ${item.sender || 'unknown sender'}`
  return <li className="grid gap-1.5 px-gutter py-2 odd:bg-stripe">
    <p className="m-0 font-mono text-sm/[20px] wrap-anywhere">{item.title || <span className="text-muted">(no title)</span>}</p>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <StatusBadge tone={statusTone[item.status]}>{item.status}</StatusBadge>
      <StatusBadge tone="neutral">{label(item.kind)}</StatusBadge>
      <StatusBadge tone="neutral">origin: {item.origin}</StatusBadge>
      <StatusBadge tone={authorityTone(item.authority)}>{authorityLabel(item.authority)}</StatusBadge>
      {item.sender && <span className="min-w-0 wrap-anywhere">from {item.sender}</span>}
      {item.created_at && <span>created <Ago iso={item.created_at} /></span>}
    </div>
    {item.has_body && <div className="flex flex-wrap items-center gap-1">
      <Button ref={toggle} aria-expanded={open} aria-controls={open ? detail : undefined}
        aria-label={`${open ? 'hide message' : 'show message'} for ${about}`}
        onClick={() => setOpen((shown) => !shown)}>{open ? 'hide message' : 'show message'}</Button>
    </div>}
    {open && <div id={detail}><InboxDetail id={item.id} about={about} focus={() => toggle.current?.focus()} /></div>}
  </li>
}

function AttentionRow({ item }: { item: RequestAttentionItem }) {
  return <li className="grid gap-1 px-gutter py-2 odd:bg-stripe">
    <p className="m-0 font-mono text-sm/[20px] wrap-anywhere">{item.title || <span className="text-muted">(no title)</span>}</p>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <StatusBadge tone={item.requires_action ? 'warn' : 'neutral'}>{label(item.kind)}</StatusBadge>
      <StatusBadge tone={item.requires_action ? 'warn' : 'neutral'}>{item.requires_action ? 'action needed' : 'fyi'}</StatusBadge>
      {item.session_id && <span className="min-w-0 wrap-anywhere">session {item.session_id}</span>}
      {item.created_at && <span>created <Ago iso={item.created_at} /></span>}
    </div>
  </li>
}

function Group({ title, count, empty, children }: { title: string; count: number; empty: string; children: ReactNode }) {
  const heading = useId()
  return <section aria-labelledby={heading} className="grid gap-0">
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 bg-toolbar px-gutter py-1.5">
      <h3 id={heading} className="m-0 font-mono text-sm font-medium">{title} <span className="font-normal text-muted tabular-nums">{count}</span></h3>
    </div>
    {count ? <ul className="m-0 list-none p-0">{children}</ul> : <p className="m-0 px-gutter py-2 text-xs text-muted">{empty}</p>}
  </section>
}

export function AgentRequests({ onClose }: { onClose: () => void }) {
  const [attempt, setAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const { value, latest: overview, error, retry, cause } = useRead<RequestsOverview>(readRequests, `requests-${attempt}`)
  const heading = useRef<HTMLHeadingElement>(null)
  const home = () => heading.current?.focus({ preventScroll: true })
  usePanelLanding(home)
  const unsupported = error && code(cause) === 'requests_unsupported'
  const total = overview ? overview.inbox.length + overview.attention.length : 0
  let body: ReactNode
  if (error) body = <ReadFailure error={cause} what="requests" retry={retry} focus={home} retryLabel="retry loading requests" />
  else if (!overview) body = <StateMessage message="loading requests…" />
  else if (!total) body = <div className="grid gap-3 pb-4">
    <Note className="mx-gutter! my-2! max-w-none! text-xs!">
      relay inbox items and open attention items for the hosted agent. read-only; origin and authority labels come from the engine, and message content is shown as plain text.
    </Note>
    <StateMessage message="no relay requests or open attention items." />
  </div>
  else body = <div className="grid gap-3 pb-4">
    <Note className="mx-gutter! my-2! max-w-none! text-xs!">
      relay inbox items and open attention items for the hosted agent. read-only; origin and authority labels come from the engine, and message content is shown as plain text.
    </Note>
    <Group title="open attention" count={overview.attention.length} empty="no open attention items.">
      {overview.attention.map((item) => <AttentionRow key={item.id} item={item} />)}
    </Group>
    <Group title="relay inbox" count={overview.inbox.length} empty="no relay inbox items.">
      {overview.inbox.map((item) => <InboxRow key={item.id} item={item} />)}
    </Group>
  </div>
  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-requests-title">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
      <h2 id="agent-requests-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        requests <span className="text-(length:--text-2xs) text-muted">read-only</span>
      </h2>
      <div className="flex flex-wrap items-center gap-1">
        {!unsupported && <Button onClick={reread} busy={!error && !value && !!overview}>refresh</Button>}
        <Button onClick={onClose}>back to main agent</Button>
      </div>
    </div>
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={!error && !value} aria-label="requests" tabIndex={0}>{body}</div>
  </section>
}
