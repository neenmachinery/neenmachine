// NM-260 E2: read-only view of the hosted agent's relay inbox items and open attention items.
// Origin and authority labels come from zeta serve and are shown as data; message bodies are rendered as plain text.
import { type Failure, useOwnedValue } from './agentOutage'
import { type ReactNode, useId, useRef, useState } from 'react'
import { Ago } from '../Time'
import { Button, StateMessage, StatusBadge } from '../ui'
import { AgentDetails } from './AgentDetails'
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

// Unsupported: reading again cannot help, so no retry; the message also stays where the content goes.
const unsupportedRead = (error: unknown) => code(error) === 'requests_unsupported'
const describe = (what: string) => (error: unknown): Failure => {
  const text = failure(error, `cannot load ${what}.`)
  return unsupportedRead(error) ? { text, retry: false } : text
}
function ReadFailure({ error, what }: { error: unknown; what: string }) {
  return unsupportedRead(error) ? <StateMessage message={failure(error, `cannot load ${what}.`)} /> : null
}

function InboxDetail({ id, focus }: { id: string; focus: () => void }) {
  const { value, error, cause } = useOwnedValue<RequestInboxDetail>((signal) => readRequestInboxDetail(id, signal), id,
    describe('this message'), { land: focus })
  if (error) return <ReadFailure error={cause} what="this message" />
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
    {/* Who sent it and whether it may assign work decide how to read it: they stay on the row. */}
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      {item.status === 'new' && <StatusBadge tone={statusTone[item.status]}>{item.status}</StatusBadge>}
      {item.authority === 'trusted_assignment' && <StatusBadge tone="good">trusted assignment</StatusBadge>}
      {item.sender && <span className="min-w-0 wrap-anywhere">from {item.sender}</span>}
      {item.created_at && <Ago iso={item.created_at} />}
    </div>
    {item.has_body && <div className="flex flex-wrap items-center gap-1">
      <Button ref={toggle} aria-expanded={open} aria-controls={open ? detail : undefined}
        aria-label={`${open ? 'hide message' : 'show message'} for ${about}`}
        onClick={() => setOpen((shown) => !shown)}>{open ? 'hide message' : 'show message'}</Button>
    </div>}
    {open && <div id={detail}><InboxDetail id={item.id} focus={() => toggle.current?.focus()} /></div>}
    <AgentDetails>
      <span>{authorityLabel(item.authority)}</span>
      <span>status: {item.status} · kind: {label(item.kind)} · origin: {item.origin}</span>
    </AgentDetails>
  </li>
}

function AttentionRow({ item }: { item: RequestAttentionItem }) {
  return <li className="grid gap-1 px-gutter py-2 odd:bg-stripe">
    <p className="m-0 font-mono text-sm/[20px] wrap-anywhere">{item.title || <span className="text-muted">(no title)</span>}</p>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      {item.requires_action && <StatusBadge tone="warn">action needed</StatusBadge>}
      {item.created_at && <Ago iso={item.created_at} />}
    </div>
    <AgentDetails>
      <span>kind: {label(item.kind)}{item.session_id && ` · session ${item.session_id}`}</span>
    </AgentDetails>
  </li>
}

function Group({ title, children }: { title: string; children: ReactNode }) {
  const heading = useId()
  return <section aria-labelledby={heading} className="grid gap-0">
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 bg-toolbar px-gutter py-1.5">
      <h3 id={heading} className="m-0 font-mono text-sm font-medium">{title}</h3>
    </div>
    <ul className="m-0 list-none p-0">{children}</ul>
  </section>
}

export function AgentRequests({ onClose }: { onClose: () => void }) {
  const [attempt, setAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const heading = useRef<HTMLHeadingElement>(null)
  const home = () => heading.current?.focus({ preventScroll: true })
  const { value, latest: overview, error, cause } = useOwnedValue<RequestsOverview>(readRequests, `requests-${attempt}`,
    describe('requests'), { land: home })
  usePanelLanding(home)
  const unsupported = error && code(cause) === 'requests_unsupported'
  const total = overview ? overview.inbox.length + overview.attention.length : 0
  let body: ReactNode
  if (error) body = <ReadFailure error={cause} what="requests" />
  else if (!overview) body = <StateMessage message="loading requests…" />
  else if (!total) body = <StateMessage message="no relay requests or open attention items." />
  // A group with no items is left out; the empty state above covers both.
  else body = <div className="grid gap-3 pb-4">
    {overview.attention.length > 0 && <Group title="open attention">
      {overview.attention.map((item) => <AttentionRow key={item.id} item={item} />)}
    </Group>}
    {overview.inbox.length > 0 && <Group title="relay inbox">
      {overview.inbox.map((item) => <InboxRow key={item.id} item={item} />)}
    </Group>}
  </div>
  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-requests-title">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
      <h2 id="agent-requests-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        requests
      </h2>
      <div className="flex flex-wrap items-center gap-1">
        {!unsupported && <Button onClick={reread} busy={!error && !value && !!overview}>refresh</Button>}
        <Button onClick={onClose}>back to main agent</Button>
      </div>
    </div>
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={!error && !value} aria-label="requests" tabIndex={0}>{body}</div>
  </section>
}
