import { Component as ReactComponent, memo, type RefObject, type ReactNode, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useLocation } from 'react-router'
import { Dialog, modalSelector, openDialog } from '../Dialog'
import { useUnknownResult } from '../formWrite'
import { ListDetail, ListMore, ListRows } from '../ListDetail'
import { SkeletonBody } from '../Skeleton'
import { codeSurface } from '../Markdown'
import { Time } from '../Time'
import { Input, Button, focusLanding, PageHeader, Facts, Note, readingStyle, StatusBadge } from '../ui'
import { CopyButton, shellQuote } from './artifactCommands'
import { slugPattern, type Collection, type Join, type Machine, type Token } from './relayApi'
import type { Bubble, Conversation } from './relayConversations'
import { relayUnavailable, useRelay } from './relayQuery'
import { selectRow, setUrlParams, useUrlParams } from '../urlParams'

const views = ['conversations', 'joins', 'machines'] as const
const groupHeading = (fallback: string) => (name: string, rows: readonly unknown[]) =>
  <h2 tabIndex={-1} className="group-label sticky top-0 z-[2] m-0 flex min-h-11 items-center gap-2 bg-toolbar px-gutter font-mono text-sm font-semibold capitalize focus-visible:-outline-offset-2">{name || fallback} <span className="text-2xs/[15px] font-normal text-muted">{rows.length} shown</span></h2>
type Relay = ReturnType<typeof useRelay>
type Credential = { name: 'machines' | 'enrollment-tokens'; id: string; label: string }
const listHref = () => null
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' })
const ChatTime = ({ iso }: { iso: string }) => <time dateTime={iso} title={new Date(iso).toLocaleString()}>{clock.format(new Date(iso))}</time>


function JoinPanel({ join }: { join?: Join }) {
  if (!join) return <div className="wrap-anywhere">
    <h2 tabIndex={-1}>join unavailable</h2>
    <p className="text-muted">this join is not in the loaded list. an absent join is not reachable now and does not queue work for later.</p>
  </div>
  const active = join.state === 'active'
  return <article className="event-detail wrap-anywhere">
    <h2 tabIndex={-1}><code>{join.address}</code></h2>
    <StatusBadge tone={active ? 'good' : 'neutral'}>{active ? 'active join · reachable now' : 'stale join · not reachable'}</StatusBadge>
    <Note tone={active ? 'tip' : 'neutral'} className="my-3! max-w-none! text-xs!">
      {active
        ? 'live lease: this node is reachable now. if it goes offline or its lease expires, relay fails fast instead of queueing work for later.'
        : 'stale lease: this node is offline or revoked. relay does not queue work for stale or absent joins.'}
    </Note>
    <Facts rows={[
      ['state', join.state],
      ['reachability', active ? 'reachable now' : 'offline · not queued'],
      ['lease', <>{active ? 'ends ' : 'ended '}<Time iso={join.lease_expires_at} /></>],
      ['session', <code>{join.session_id}</code>], ['machine id', <code>{join.machine_id}</code>],
    ]} />
    <p className="mt-2 mb-0 font-mono text-2xs text-muted">use the session id to inspect full execution transcripts on this node; relay records transport presence and 24-hour delivery state only.</p>
  </article>
}

const MessageBubble = memo(function MessageBubble({ bubble }: { bubble: Bubble }) {
  const { message: m, sender, side } = bubble
  const acknowledged = m.delivery_state === 'acknowledged'
  return <li className={`chat-bubble box-border max-w-[min(88%,68ch)] min-w-[min(100%,12rem)] px-4 py-3 wrap-anywhere text-wrap ${side === 'right' ? 'self-end bg-selected' : 'self-start bg-stripe'}`} data-message={m.id}>
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 font-mono text-2xs"><strong className="font-normal text-muted">{sender}</strong><ChatTime iso={m.created_at} /></div>
          <p className="mt-1.5 mb-0 whitespace-pre-wrap font-mono text-md font-normal text-fg">{m.title}</p>
          {m.body && <p className={`mt-1.5 mb-0 whitespace-pre-wrap ${readingStyle}`}>{m.body}</p>}
          <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
            <StatusBadge tone={acknowledged ? 'good' : 'warn'}>{m.delivery_state}</StatusBadge>
            <span>{m.kind.replaceAll('_', ' ')}</span>
            {m.in_reply_to && <span>reply</span>}
          </div>
          <details className="group mt-1">
            <summary className="w-fit list-none content-center cursor-pointer font-mono text-2xs text-muted [&::-webkit-details-marker]:hidden before:me-[6px] before:inline-block before:content-['›'] group-open:before:rotate-90">transport &amp; audit</summary>
            <Facts className="mt-[6px]! mb-0!" rows={[
              ['delivery', <StatusBadge tone={acknowledged ? 'good' : 'warn'}>{m.delivery_state}</StatusBadge>], ['acknowledged', m.acknowledged_at && <Time iso={m.acknowledged_at} />],
              ['kind', <code>{m.kind}</code>], ['message id', <code>{m.id}</code>], ['in reply to', m.in_reply_to && <code>{m.in_reply_to}</code>],
              ['sent', <Time iso={m.created_at} />], ['retained until', <Time iso={m.expires_at} />],
              ['from', <code>{m.from}</code>], ['to', <code>{m.to}</code>],
              ['sender session', <code>{m.from_session_id}</code>], ['recipient session', <code>{m.to_session_id}</code>],
            ]} />
            <p className="mt-2 mb-0 font-mono text-2xs text-muted">transport record only (retained 24h). inspect the sender or recipient session transcript on its machine for full execution details and command output.</p>
          </details>
  </li>
})

// A collection's older-page state for ListMore. `left`: a page is left to load; without one, only a failed load shows.
const olderMore = (relay: Relay, name: Collection, left: boolean) => {
  const failed = relay.data?.olderError === name
  return !failed && !left ? 'done' : relay.loadingOlder === name ? 'loading'
    : failed ? `could not load older ${name === 'enrollment-tokens' ? 'tokens' : name}.` : 'idle'
}

function DetailStatus({ relay }: { relay: Relay }) {
  return (!relay.online || relay.failed) && <Note className="hidden [@media(max-width:700px)]:block m-0! shrink-0 text-xs!" tone="warn" role="status">{relayUnavailable} showing saved results.</Note>
}

function Thread({ pair, relay }: { pair: Conversation; relay: Relay }) {
  const scroll = useRef<HTMLDivElement>(null)
  const top = useRef<HTMLDivElement>(null)
  const canLoad = !!relay.data?.messages && relay.canWrite && !relay.fetching && relay.data.olderError !== 'messages'
  useEffect(() => {
    if (!canLoad) return
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) relay.older('messages')
    }, { root: scroll.current, rootMargin: '80px 0px 0px' })
    observer.observe(top.current!)
    return () => observer.disconnect()
  }, [canLoad, relay.data?.messages, relay.older])

  return <>
    <div className="flex-none border-b border-line-soft bg-toolbar px-gutter pt-3 pb-2.5">
      <h2 className="chat-heading m-0! wrap-anywhere font-mono text-xl font-normal" tabIndex={-1}>{pair.label}</h2>
      <p className="mt-1 mb-0 font-mono text-2xs text-muted wrap-anywhere">24-hour transport record · expand transport &amp; audit on any message for delivery state, correlation ids, and local session ids (full execution transcripts stay on each node).</p>
    </div>
    <DetailStatus relay={relay} />
    <ChatHistory box={scroll} latest={pair.latest.id}>
      <div ref={top} className="min-h-px flex-none"><ListRows value={() => scroll.current ? [scroll.current] : []}>
        {/* Older messages load as the start scrolls into view; only a failed load shows, as a retry. */}
        <ListMore more={olderMore(relay, 'messages', false)} label="retry" onLoad={() => relay.older('messages')} />
      </ListRows></div>
      <ol className="box-border mx-auto mt-auto mb-0 flex w-full max-w-[66rem] flex-none list-none flex-col gap-[12px] px-gutter py-[16px]">{pair.bubbles.map(bubble => <MessageBubble key={bubble.message.id} bubble={bubble} />)}</ol>
    </ChatHistory>
  </>
}

// Capture against the old DOM, even if a scroll event is still queued when the read settles.
class ChatHistory extends ReactComponent<{ box: RefObject<HTMLDivElement | null>; latest: string; children: ReactNode }> {
  componentDidMount() {
    const box = this.props.box.current!
    box.scrollTop = box.scrollHeight
  }

  getSnapshotBeforeUpdate(previous: typeof this.props) {
    const box = this.props.box.current!
    if (previous.latest !== this.props.latest && box.scrollHeight - box.clientHeight - box.scrollTop < 24) return 'bottom' as const
    const top = box.getBoundingClientRect().top
    const row = [...box.querySelectorAll<HTMLElement>('[data-message]')].find(row => row.getBoundingClientRect().bottom > top)
    return row ? { row, offset: row.getBoundingClientRect().top - top } : null
  }

  componentDidUpdate(_: typeof this.props, _state: unknown, anchor: ReturnType<ChatHistory['getSnapshotBeforeUpdate']>) {
    const box = this.props.box.current!
    if (anchor === 'bottom') box.scrollTop = box.scrollHeight
    else if (anchor?.row.isConnected) box.scrollTop += anchor.row.getBoundingClientRect().top - box.getBoundingClientRect().top - anchor.offset
  }

  render() {
    return <div className="relative flex flex-1 flex-col overflow-auto overscroll-contain [overflow-anchor:none] focus-visible:outline-offset-[-2px]" ref={this.props.box} role="region" aria-label="message history" tabIndex={0}>{this.props.children}</div>
  }
}

const pairTitle = (pair: Conversation) => <><span className="min-w-0 wrap-anywhere font-mono text-md">{pair.label}</span><span className="wrap-anywhere text-xs font-normal text-muted">{pair.latest.title}</span></>
const pairMeta = (pair: Conversation) => <span className="grid gap-[2px] text-right font-mono text-2xs text-muted"><span>{pair.latest.kind.replaceAll('_', ' ')}</span><span className={pair.latest.delivery_state === 'acknowledged' ? 'text-positive' : 'text-orange'}>{pair.latest.delivery_state}</span><ChatTime iso={pair.latest.created_at} /></span>
const noConversations = 'no conversations yet. add a machine to enroll it, then join and send a message from an agent.'

function Conversations({ relay }: { relay: Relay }) {
  const data = relay.data!
  return <div className={`relay-chats flex min-h-0 flex-1 flex-col
    [&_.list-detail]:grid-rows-[minmax(0,1fr)]
    [&_.row>a]:flex-col [&_.row>a]:items-stretch [&_.row>a]:justify-center [&_.row>a]:gap-[2px] [&_.row>a]:py-[10px]
    [&_time]:whitespace-nowrap [&_time]:text-(length:--text-2xs) [&_time]:text-muted [&_time]:tabular-nums
    [&_.resize-handle]:hidden [&_.detail-panel]:flex [&_.detail-panel]:flex-col [&_.detail-panel]:overflow-hidden
    [&_.panel-bar]:flex-none [&_.panel-bar]:px-[calc(var(--spacing-gutter)-10px)] [&_.panel-bar]:py-0
    [@media(min-width:701px)]:[&_.panel-bar]:justify-start [@media(max-width:700px)]:[&_.panel-bar:not(:has(.agent-shell-trigger))]:justify-start
    [&_.panel-body]:flex [&_.panel-body]:min-h-0 [&_.panel-body]:flex-1 [&_.panel-body]:flex-col [&_.panel-body]:p-0
    [@media(min-width:701px)]:[&_.list-detail.open]:grid-cols-[minmax(0,min(36%,24rem))_minmax(0,1fr)]
    [@media(min-width:701px)]:[&_.list-detail.open>.list-column]:[grid-area:1/1] [@media(min-width:701px)]:[&_.list-detail.open>.list-column]:p-0
    [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:[grid-area:1/2] [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:w-full
    [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:shadow-none [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:[border-left:1px_solid_var(--color-line-soft)]
    [@media(max-width:700px)]:[&_.panel-bar]:static [@media(max-width:700px)]:[&_.panel-bar]:h-auto [@media(max-width:700px)]:[&_.panel-bar]:min-h-target-coarse`}>
    <ListDetail items={data.threads.pairs} group={() => "Conversations"} renderGroupHeader={groupHeading('Conversations')} href={listHref} backLabel="back to conversations" title={pairTitle} meta={pairMeta}
      toolbar={<Note className="mx-0! mt-0! mb-2! max-w-none! text-xs!">bounded 24-hour transport record (delivery state and correlation ids). full execution transcripts and command output stay on each node, not in relay.</Note>}
      panel={(_, pair) => <ListRows value={() => document.querySelectorAll<HTMLElement>('.relay-chats :is(.chat-heading, .chat-missing h2)')}>
        {pair ? <Thread key={pair.id} pair={pair} relay={relay} /> : <div className="chat-missing wrap-anywhere px-gutter pt-[8px] pb-[12px]">
          <h2 tabIndex={-1}>conversation unavailable</h2><DetailStatus relay={relay} />
          <p className="text-muted">{data.messages ? 'this conversation is not in the loaded messages.' : 'this conversation has no retained messages (relay retains transport history for 24 hours).'}</p>
        </div>}
        {/* After the search, focus lands on the panel's heading: the conversation it found, else still unavailable. */}
        <ListMore more={pair ? 'done' : olderMore(relay, 'messages', !!data.messages)} label="search older messages" onLoad={() => relay.older('messages')} />
      </ListRows>}>
      {!data.threads.pairs.length && <div className="empty-state max-w-[36rem] px-gutter py-8">
        <p className="m-0 text-fg">{noConversations}</p>
        <p className="mt-2 mb-0 font-mono text-2xs text-muted">1. add machine · 2. run <code>zeta relay enroll</code> · 3. run <code>zeta relay join</code></p>
      </div>}
    </ListDetail>
  </div>
}

function Joins({ relay }: { relay: Relay }) {
  const { joins } = relay.data!
  return <ListDetail items={joins.items} group={() => "Joins"} renderGroupHeader={groupHeading('Joins')} href={listHref} backLabel="back to joins"
    toolbar={<Note className="mx-0! mt-0! mb-2! max-w-none! text-xs!">an active join holds a live lease and is reachable now. stale or absent joins do not queue work for later.</Note>}
    title={j => <span className="min-w-0 wrap-anywhere font-mono text-md">{j.address}</span>}
    meta={j => <span className="shrink-0"><StatusBadge tone={j.state === 'active' ? 'good' : 'neutral'}>{j.state === 'active' ? 'active · live' : 'stale · offline'}</StatusBadge></span>}
    panel={(_, join) => <><DetailStatus relay={relay} /><JoinPanel join={join} /></>}>
    {!joins.items.length && <div className="empty-state max-w-[36rem] px-gutter py-8">
      <p className="m-0 text-fg">no joins yet. a node appears here after it runs <code>zeta relay join</code>.</p>
      <p className="mt-2 mb-0 font-mono text-2xs text-muted">live leases stay listed here while connected; offline nodes never queue work.</p>
    </div>}
    <ListMore more={olderMore(relay, 'joins', !!joins.next_cursor)} label="load older joins" onLoad={() => relay.older('joins')} />
  </ListDetail>
}

type MachineRow = ({ machine: Machine } | { token: Token }) & { id: string; group: string }
function machineRows(data: NonNullable<Relay['data']>): MachineRow[] {
  const { machines, 'enrollment-tokens': tokens } = data
  const rows = (revoked: boolean): MachineRow[] => machines.items.filter(machine => !!machine.revoked_at === revoked).map(machine => ({
    id: `m-${machine.id}`, machine, group: revoked ? 'revoked machines' : 'active machines',
  }))
  return [...rows(false), ...tokens.items.map(token => ({ id: `t-${token.id}`, token, group: 'pending enrollments' })), ...rows(true)]
}

function nextRowAfterRemoval(beforeIds: readonly string[], removedId: string, afterIds: readonly string[]): string | null {
  const remaining = new Set(afterIds)
  const at = beforeIds.indexOf(removedId)
  if (at >= 0) {
    const after = beforeIds.slice(at + 1).find(id => remaining.has(id))
    if (after) return after
    const before = beforeIds.slice(0, at).reverse().find(id => remaining.has(id))
    if (before) return before
  }
  return afterIds[0] ?? null
}

function Machines({ relay, onRevoke }: { relay: Relay; onRevoke: (credential: Credential) => void }) {
  const { machines, joins, 'enrollment-tokens': tokens } = relay.data!
  const items = useMemo(() => machineRows(relay.data!), [machines.items, tokens.items])
  const revoke = (credential: Credential) => <Button className="danger" disabled={!relay.canWrite} aria-haspopup="dialog"
    onClick={event => openDialog(event, () => onRevoke(credential))}>revoke {credential.name === 'machines' ? 'machine' : 'token'}…</Button>
  return <ListDetail<MachineRow> items={items} href={listHref} backLabel="back to machines" group={row => row.group} renderGroupHeader={groupHeading('machines')}
    toolbar={<Note className="mx-0! mt-0! mb-2! max-w-none! text-xs!">each enrolled machine holds one revocable credential. revoking a machine is the immediate kill switch: it ends the credential and makes all of its joins stale at once.</Note>}
    title={row => <span className="min-w-0 wrap-anywhere font-mono text-md">{'machine' in row ? row.machine.slug : 'enrollment token'}</span>}
    meta={row => <span className="text-right text-(length:--text-2xs) text-muted">{'machine' in row ? row.machine.revoked_at ? 'revoked' : 'active' : <>expires <ChatTime iso={row.token.expires_at} /></>}</span>}
    panel={(_, row) => {
      if (!row) return <><h2 tabIndex={-1}>access record unavailable</h2><p>the record is not loaded, or the token was used, revoked, or expired.</p></>
      if ('token' in row) return <article className="event-detail wrap-anywhere">
        <h2 tabIndex={-1}>pending enrollment</h2><DetailStatus relay={relay} /><Facts rows={[[ 'expires', <Time iso={row.token.expires_at} />], ['id', <code>{row.token.id}</code>]]} />
        <p className="text-muted">one-time, 5-minute enrollment token. the token value is only shown when it is created; revoke it if unused or no longer needed.</p>
        {revoke({ name: 'enrollment-tokens', id: row.token.id, label: 'enrollment token' })}
      </article>
      const { machine } = row
      const liveJoins = machine.revoked_at ? [] : joins.items.filter(join => join.machine_id === machine.id && join.state === 'active')
      const liveSummary = machine.revoked_at ? null
        : liveJoins.length ? `${liveJoins.length}${joins.next_cursor ? '+' : ''} active · reachable now`
          : joins.next_cursor ? 'none in loaded joins' : 'none · not reachable (not queued)'
      return <article className="event-detail wrap-anywhere">
        <h2 tabIndex={-1}>{machine.slug}</h2><DetailStatus relay={relay} />
        <StatusBadge tone={machine.revoked_at ? 'neutral' : liveJoins.length ? 'good' : 'neutral'}>
          {machine.revoked_at ? 'revoked credential' : liveJoins.length ? 'active · reachable now' : 'active credential'}
        </StatusBadge>
        <Facts rows={[[ 'enrolled', <Time iso={machine.created_at} />], ['revoked', machine.revoked_at && <Time iso={machine.revoked_at} />], ['live joins', liveSummary], ['id', <code>{machine.id}</code>]]} />
        {machine.revoked_at ? <p>this machine is revoked. its joins are stale and cannot receive work; enroll it again to issue a new credential.</p>
          : <>
            <Note tone="warn" className="my-3! max-w-none! text-xs!">kill switch: revoking this machine ends its credential immediately and makes all of its joins stale so no further relay work can reach it.</Note>
            {revoke({ name: 'machines', id: machine.id, label: machine.slug })}
          </>}
      </article>
    }}>
    {!items.length && <div className="empty-state max-w-[36rem] px-gutter py-8">
      <p className="m-0 text-fg">no machines enrolled yet. use add machine to create a one-time enrollment token.</p>
      <p className="mt-2 mb-0 font-mono text-2xs text-muted">use a short slug for each machine, not a private hostname.</p>
    </div>}
    <ListMore more={olderMore(relay, 'machines', !!machines.next_cursor)} label="load older machines" onLoad={() => relay.older('machines')} />
    <ListMore more={olderMore(relay, 'enrollment-tokens', !!tokens.next_cursor)} label="load older tokens" onLoad={() => relay.older('enrollment-tokens')} />
  </ListDetail>
}

const noop = () => {}

function planTokenRevoke(
  action: Credential,
  data: Relay['data'],
  onTokenRevoked: (removedId: string, beforeIds: string[]) => void,
  revokedToken: RefObject<boolean>,
): () => void {
  if (action.name !== 'enrollment-tokens') return noop
  const removedId = `t-${action.id}`
  const beforeIds = data ? machineRows(data).map(row => row.id) : []
  return () => {
    revokedToken.current = true
    onTokenRevoked(removedId, beforeIds)
  }
}

function AccessDialog({ relay, action, close, onTokenRevoked, landTokenRevokeFocus }: {
  relay: Relay
  action: 'enroll' | Credential
  close: () => void
  onTokenRevoked: (removedId: string, beforeIds: string[]) => void
  landTokenRevokeFocus: () => void
}) {
  const [error, setError] = useState<Error>()
  const { blocked, errorRef } = useUnknownResult<HTMLParagraphElement>(error)
  const lifetime = useRef<AbortController>(null)
  useLayoutEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    return () => controller.abort()
  }, [])
  const enrollment = action === 'enroll'
  // A machine revoke removes its opener from the panel; focus then lands on the panel's heading, above the result.
  // A token revoke removes the row itself: clear selection and land on the next row, previous row, or list heading.
  // A created token: TokenResult focuses its heading as it mounts, once the dialog has closed.
  const created = useRef(false)
  const revokedToken = useRef(false)
  const finalFocus = (opener: HTMLElement | null) => {
    if (created.current) return false as const
    if (revokedToken.current) {
      queueMicrotask(landTokenRevokeFocus)
      return false as const
    }
    if (opener) return opener
    queueMicrotask(() => {
      const heading = document.querySelector<HTMLElement>('.relay .detail-panel h2')
      if (heading) focusLanding(heading)
    })
    return false as const
  }
  return <Dialog open onOpenChange={close} busy={relay.busy} className={`[&_:is(.button,.input)]:min-h-(--relay-target) [&_:is(.button,.input)]:min-w-(--relay-target)
    [--relay-target:var(--spacing-target-pointer)] [@media(max-width:700px)]:[--relay-target:var(--spacing-target-coarse)] pointer-coarse:[--relay-target:var(--spacing-target-coarse)]
    [@media(max-width:700px)]:[&_.input]:text-input-touch pointer-coarse:[&_.input]:text-input-touch`} finalFocus={finalFocus}
    title={enrollment ? 'add machine' : `revoke ${action.label}?`} intent={enrollment ? 'default' : 'danger'}
    description={enrollment ? 'create a one-time, 5-minute token. run the enrollment command on the target machine using a short slug, not a private hostname.' : action.name === 'machines'
      ? 'immediate kill switch: this ends the machine credential and makes all of its joins stale right away so it cannot receive relay work. this cannot be undone.' : 'this unused token will no longer enroll a machine.'}>
    {(cancel, complete) => <form className="grid gap-[8px]" onSubmit={async event => {
      event.preventDefault()
      setError(undefined)
      const signal = lifetime.current!.signal
      try {
        let landSuccess = noop
        if (enrollment) {
          const slug = String(new FormData(event.currentTarget).get('slug')).trim()
          if (!slugPattern.test(slug) || slug.length > 32) { setError(new Error('use 1–32 lowercase letters or digits with single hyphens between groups.')); return }
          await relay.enroll(slug, signal)
          created.current = true
        } else {
          landSuccess = planTokenRevoke(action, relay.data, onTokenRevoked, revokedToken)
          await relay.revoke(action.name, action.id)
        }
        if (signal.aborted) return
        landSuccess()
        complete()
      } catch (error) {
        if (!signal.aborted) setError(error instanceof Error ? error : new Error('relay request failed.'))
      }
    }}>
      {enrollment && <label className="grid gap-[8px]">machine name<Input name="slug" required maxLength={32} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="e.g. laptop" /></label>}
      {!relay.online && <p role="status">{relayUnavailable}</p>}
      {/* The form gap already separates the error and the action row. */}
      {error && <p ref={errorRef} tabIndex={-1} role="alert" className="form-error m-0 text-(length:--text-2xs) text-danger empty:hidden has-[+.actions]:mb-[-8px]">{error.message}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5">{cancel}<Button type="submit" className={enrollment ? 'primary' : 'danger'} busy={relay.busy} failed={!!error} disabled={!relay.online || relay.failed || blocked}>
        {relay.busy ? enrollment ? 'creating…' : 'revoking…' : enrollment ? 'create token' : 'confirm revoke'}
      </Button></div>
    </form>}
  </Dialog>
}

function TokenResult({ relay, done }: { relay: Relay; done: () => void }) {
  const heading = useRef<HTMLHeadingElement>(null)
  const { token, slug } = relay.shown!
  useEffect(() => { heading.current?.focus() }, [])
  const command = `zeta relay enroll --server ${shellQuote(location.origin)} --machine ${slug} --token ${token.token}`
  return <section className="flex-none bg-stripe px-gutter py-[12px]" aria-labelledby="token-title">
    <h2 className="m-[0_0_4px]" id="token-title" ref={heading} tabIndex={-1}>enroll {slug}</h2>
    <Note tone="warn" className="my-2! text-xs!">shown once. expires at <Time iso={token.expires_at} />. run the enrollment command on the target machine, then join to make it reachable; revoking the machine stops it immediately.</Note>
    <code className={`${codeSurface} relay-token mb-[8px] block select-all px-[10px] py-[8px]`}>{token.token}</code>
    <div className="actions flex flex-wrap items-center gap-1.5"><CopyButton text={token.token} label="copy token" className="primary" />
      <CopyButton text={command} label="copy enrollment command" /><Button className="ghost" onClick={done}>done</Button></div>
  </section>
}

export function Component() {
  const location = useLocation()
  const params = useUrlParams()
  const view = views.find(name => params.get('view') === name) ?? 'conversations'
  const relay = useRelay(location.key)
  const dialogId = useRef(0)
  const [dialog, setDialog] = useState<{ id: number; action: 'enroll' | Credential; scope: string; closing?: boolean }>()
  const tokenRevokeFocus = useRef<{ removedId: string; beforeIds: string[] } | null>(null)
  const addMachine = useRef<HTMLButtonElement>(null)
  const open = (action: 'enroll' | Credential) => {
    tokenRevokeFocus.current = null
    setDialog({ id: ++dialogId.current, action, scope: location.key })
  }
  const unavailable = !relay.online || relay.failed
  const currentDialog = dialog && (dialog.closing || dialog.scope === location.key) && relay.data !== null ? dialog : undefined
  const selected = params.get('id')
  const landTokenRevokeFocus = () => {
    const pending = tokenRevokeFocus.current
    if (!pending || view !== 'machines') return
    if (document.querySelector('.relay .list-detail.open') || document.querySelector(modalSelector)) return
    const rows = [...document.querySelectorAll<HTMLElement>('.relay .list-column .rows [data-id]')]
    if (rows.some(row => row.dataset.id === pending.removedId)) return
    tokenRevokeFocus.current = null
    const nextId = nextRowAfterRemoval(pending.beforeIds, pending.removedId, rows.map(row => row.dataset.id!))
    const target = nextId
      ? rows.find(row => row.dataset.id === nextId) ?? null
      : document.querySelector<HTMLElement>('.relay .list-column h2.group-label')
    if (target) {
      target.scrollIntoView({ block: 'nearest' })
      focusLanding(target)
    }
  }
  useEffect(() => {
    if (view !== 'machines' || (selected && selected !== tokenRevokeFocus.current?.removedId)) tokenRevokeFocus.current = null
    else landTokenRevokeFocus()
  }, [view, selected, relay.data, currentDialog])
  const onTokenRevoked = (removedId: string, beforeIds: string[]) => {
    tokenRevokeFocus.current = { removedId, beforeIds }
    setDialog(current => current ? { ...current, closing: true } : current)
    if (params.get('id') === removedId) void setUrlParams(selectRow(params, null))
  }
  const retry = <Button disabled={!relay.online} busy={relay.fetching} onClick={relay.retry}>refresh relay</Button>
  const activeJoins = relay.data ? relay.data.joins.items.filter(join => join.state === 'active').length : 0
  const activeMachines = relay.data ? relay.data.machines.items.filter(machine => !machine.revoked_at).length : 0
  const viewContent = relay.data ? view === 'conversations' ? <Conversations relay={relay} /> : view === 'joins' ? <Joins relay={relay} /> : <Machines relay={relay} onRevoke={open} /> : null
  return <main className={`relay flex h-full w-full max-w-data mx-auto box-border flex-col px-12 pt-6 max-[900px]:px-5 max-[700px]:pt-3 [--relay-target:var(--spacing-target-pointer)] [@media(max-width:700px)]:[--relay-target:var(--spacing-target-coarse)] pointer-coarse:[--relay-target:var(--spacing-target-coarse)]
    [&_.list-detail]:min-h-0 [&_.list-detail]:flex-1
    [&_.list-column]:h-full [&_.list-column]:overflow-auto
    [&_.rows>.row]:grid-cols-[minmax(0,1fr)_auto] [&_.rows>.row]:min-h-[47px]
    [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current]):hover]:bg-hover
    [&_.list-select-row]:py-2 [&_.panel-bar]:bg-toolbar
    [&_.event-detail]:wrap-anywhere [&_.event-detail_h2]:font-mono [&_.event-detail_h2]:font-normal
    [&_:is(.button,.row>a,.chat-bubble_summary)]:min-h-(--relay-target) [&_:is(.button,.row>a,.chat-bubble_summary)]:min-w-(--relay-target)
    [@media(max-width:700px)]:[&_.list-detail.open>.list-column]:invisible [@media(max-width:700px)]:[&:has(.list-detail.open)>:not(.list-detail,.relay-chats)]:invisible`}>
    <title>relay · neenmachine</title>
    <PageHeader title="Relay" description="Live node reachability, 24-hour transport history, and machine access." action={relay.data !== null && <Button ref={addMachine} className="primary" disabled={!relay.canWrite}
      aria-haspopup="dialog" onClick={event => openDialog(event, () => open('enroll'))}>add machine</Button>} />
    {relay.data === null ? <Note tone="danger" role="alert"><p>not authorized. open relay through the tailnet address with the relay admin’s login.</p>{retry}</Note> : <>
      <div className="mt-2 mb-2 flex min-h-[50px] shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-3 py-1 [@media(max-width:700px)]:mt-1">
        <nav className="flex flex-wrap items-center gap-1 [&_.button]:px-2" aria-label="relay views">
          {views.map(name => <Button key={name} className="ghost aria-pressed:bg-selected" aria-pressed={name === view} onClick={() => {
            // A view opens with no row: its rows are not the last view's.
            if (name !== view) void setUrlParams({ view: name === 'conversations' ? null : name, id: null, tab: null }, { push: true })
          }}>{name}</Button>)}
        </nav>
        {relay.data && <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 px-1 font-mono text-2xs text-muted tabular-nums">
          <StatusBadge tone={activeJoins ? 'good' : 'neutral'}>{activeJoins}{relay.data.joins.next_cursor ? '+' : ''} live {activeJoins === 1 ? 'join' : 'joins'}</StatusBadge>
          <span>{activeMachines}{relay.data.machines.next_cursor ? '+' : ''} active {activeMachines === 1 ? 'machine' : 'machines'}</span>
        </div>}
      </div>
      {unavailable && <Note tone="warn" className="relay-feedback my-1! shrink-0 text-xs!" role="status"><div className="flex flex-wrap items-center gap-x-3 gap-y-1"><span>{relayUnavailable}{relay.data && ' showing saved results.'}</span>{retry}</div></Note>}
      {relay.shown && currentDialog?.action !== 'enroll' && <TokenResult relay={relay} done={() => {
        // The notice leaves with its done button: focus returns to the token's opener.
        if (addMachine.current) focusLanding(addMachine.current)
        relay.clear()
      }} />}
      {relay.dismissal && <p role="status" className="list-note m-0 px-gutter py-3">{relay.dismissal}</p>}
      {viewContent ?? (relay.pending && relay.online ? <SkeletonBody shape={view === 'conversations' ? 'chat' : 'list-detail'} search={params.toString()} status={`loading ${view}…`} /> : null)}
    </>}
    {currentDialog && <AccessDialog key={currentDialog.id} relay={relay} action={currentDialog.action} close={() => setDialog(undefined)}
      onTokenRevoked={onTokenRevoked} landTokenRevokeFocus={landTokenRevokeFocus} />}
  </main>
}
