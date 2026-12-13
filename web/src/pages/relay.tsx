import { Component as ReactComponent, memo, type RefObject, type ReactNode, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useLocation } from 'react-router'
import { Dialog, openDialog } from '../Dialog'
import { useUnknownResult } from '../formWrite'
import { ListDetail, ListMore, ListRows } from '../ListDetail'
import { SkeletonBody } from '../Skeleton'
import { Time } from '../Time'
import { Input, Button, focusLanding, PageHeader, StateMessage, factsStyle } from '../ui'
import { CopyButton, shellQuote } from './artifactCommands'
import { slugPattern, type Collection, type Join, type Machine, type Token } from './relayApi'
import type { Bubble, Conversation } from './relayConversations'
import { relayUnavailable, useRelay } from './relayQuery'
import { setUrlParams, useUrlParams } from '../urlParams'

const views = ['conversations', 'joins', 'machines'] as const
const groupHeading = (name: string, rows: readonly unknown[]) => <h2 className="group-label sticky top-0 z-[2] m-0 flex min-h-11 items-center gap-2 bg-toolbar px-gutter font-mono text-sm font-semibold capitalize">{name} <span className="text-xs font-normal text-muted">{rows.length} shown</span></h2>
type Relay = ReturnType<typeof useRelay>
type Credential = { name: 'machines' | 'enrollment-tokens'; id: string; label: string }
const listHref = () => null
const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' })
const ChatTime = ({ iso }: { iso: string }) => <time dateTime={iso} title={new Date(iso).toLocaleString()}>{clock.format(new Date(iso))}</time>

function Facts({ rows, className = '' }: { rows: [string, ReactNode][]; className?: string }) {
  return <dl className={`${factsStyle} ${className}`}>{rows.filter(([, value]) => value !== null).map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
}

function JoinPanel({ join }: { join?: Join }) {
  if (!join) return <p className="text-muted">this join is not in the loaded list.</p>
  return <article className="event-detail wrap-anywhere">
    <p className="event-kind mb-2 mt-0 flex items-center gap-2 font-mono text-[12px]/[18px] font-medium text-muted">{join.state === 'active' ? 'active join' : 'stale join'}</p>
    <h2><code>{join.address}</code></h2>
    <Facts rows={[
      ['state', join.state], ['lease', <>{join.state === 'active' ? 'ends ' : 'ended '}<Time iso={join.lease_expires_at} /></>],
      ['session', <code>{join.session_id}</code>], ['machine id', <code>{join.machine_id}</code>],
    ]} />
  </article>
}

const MessageBubble = memo(function MessageBubble({ bubble }: { bubble: Bubble }) {
  const { message: m, sender, side } = bubble
  return <li className={`chat-bubble box-border max-w-[min(88%,68ch)] min-w-[min(100%,12rem)] px-4 py-3 wrap-anywhere text-wrap ${side === 'right' ? 'self-end bg-selected' : 'self-start bg-stripe'}`} data-message={m.id}>
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 font-mono text-[12px]/[18px]"><strong className="font-normal text-muted">{sender}</strong><ChatTime iso={m.created_at} /></div>
          <p className="mt-1.5 mb-0 whitespace-pre-wrap font-sans text-[16px]/[22px] font-normal text-fg">{m.title}</p>
          {m.body && <p className="mt-1.5 mb-0 whitespace-pre-wrap text-wrap font-sans text-[15px]/[24px]">{m.body}</p>}
          <details className="group mt-1">
            <summary className="w-fit list-none content-center cursor-pointer font-mono text-[12px]/[18px] text-muted [&::-webkit-details-marker]:hidden before:me-[6px] before:inline-block before:content-['›'] group-open:before:rotate-90">details</summary>
            <Facts className="[.chat-bubble_&]:gap-x-[10px] [.chat-bubble_&]:gap-y-[4px] [.chat-bubble_&]:m-[6px_0_0] [.chat-bubble_&]:text-[12px] [&_dd]:wrap-anywhere" rows={[
              ['kind', m.kind], ['state', m.delivery_state], ['acknowledged', m.acknowledged_at && <Time iso={m.acknowledged_at} />],
              ['sent', <Time iso={m.created_at} />], ['expires', <Time iso={m.expires_at} />],
              ['from', <code>{m.from}</code>], ['to', <code>{m.to}</code>],
              ['sender session', <code>{m.from_session_id}</code>], ['recipient session', <code>{m.to_session_id}</code>],
              ['reply to', m.in_reply_to && <code>{m.in_reply_to}</code>], ['id', <code>{m.id}</code>],
            ]} />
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
  return (!relay.online || relay.failed) && <p className="hidden [@media(max-width:700px)]:block m-0 flex-none px-gutter py-[6px] text-muted" role="status">{relayUnavailable} showing saved results.</p>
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
    <h2 className="chat-heading m-0 flex-none wrap-anywhere bg-toolbar px-gutter py-3 font-mono text-[20px]/[26px] font-normal" tabIndex={-1}>{pair.label}</h2><DetailStatus relay={relay} />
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

const pairTitle = (pair: Conversation) => <><span className="min-w-0 wrap-anywhere font-sans text-[16px]/[22px]">{pair.label}</span><span className="wrap-anywhere text-[13px]/[20px] font-normal text-muted">{pair.latest.title}</span></>
const pairMeta = (pair: Conversation) => <span className="grid gap-[2px] text-right font-mono text-[12px]/[18px] text-muted"><span>{pair.latest.kind.replaceAll('_', ' ')}</span><ChatTime iso={pair.latest.created_at} /></span>
const noConversations = 'no conversations yet. add a machine to enroll it, then join and send a message from an agent.'

function Conversations({ relay }: { relay: Relay }) {
  const data = relay.data!
  return <div className={`relay-chats flex min-h-0 flex-1 flex-col
    [&_.list-detail]:grid-rows-[minmax(0,1fr)]
    [&_.row>a]:flex-col [&_.row>a]:items-stretch [&_.row>a]:justify-center [&_.row>a]:gap-[2px] [&_.row>a]:py-[10px]
    [&_time]:whitespace-nowrap [&_time]:text-[12px] [&_time]:text-muted [&_time]:tabular-nums
    [&_.resize-handle]:hidden [&_.detail-panel]:flex [&_.detail-panel]:flex-col [&_.detail-panel]:overflow-hidden
    [&_.panel-bar]:flex-none [&_.panel-bar]:px-[calc(var(--spacing-gutter)-10px)] [&_.panel-bar]:py-0
    [@media(min-width:701px)]:[&_.panel-bar]:justify-start [@media(max-width:700px)]:[&_.panel-bar:not(:has(.agent-shell-trigger))]:justify-start
    [&_.panel-body]:flex [&_.panel-body]:min-h-0 [&_.panel-body]:flex-1 [&_.panel-body]:flex-col [&_.panel-body]:p-0
    [@media(min-width:701px)]:[&_.list-detail.open]:grid-cols-[minmax(0,min(36%,24rem))_minmax(0,1fr)]
    [@media(min-width:701px)]:[&_.list-detail.open>.list-column]:[grid-area:1/1] [@media(min-width:701px)]:[&_.list-detail.open>.list-column]:p-0
    [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:[grid-area:1/2] [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:w-full
    [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:shadow-none [@media(min-width:701px)]:[&_.list-detail.open>.detail-panel]:[border-left:1px_solid_var(--color-line-soft)]
    [@media(max-width:700px)]:[&_.panel-bar]:static [@media(max-width:700px)]:[&_.panel-bar]:h-auto [@media(max-width:700px)]:[&_.panel-bar]:min-h-target-coarse`}>
    <ListDetail items={data.threads.pairs} group={() => "Conversations"} renderGroupHeader={groupHeading} href={listHref} backLabel="back to conversations" title={pairTitle} meta={pairMeta}
      panel={(_, pair) => <ListRows value={() => document.querySelectorAll<HTMLElement>('.relay-chats :is(.chat-heading, .chat-missing h2)')}>
        {pair ? <Thread key={pair.id} pair={pair} relay={relay} /> : <div className="chat-missing wrap-anywhere px-gutter pt-[8px] pb-[12px]">
          <h2 tabIndex={-1}>conversation unavailable</h2><DetailStatus relay={relay} />
          <p className="text-muted">{data.messages ? 'this conversation is not in the loaded messages.' : 'this conversation has no retained messages.'}</p>
        </div>}
        {/* After the search, focus lands on the panel's heading: the conversation it found, else still unavailable. */}
        <ListMore more={pair ? 'done' : olderMore(relay, 'messages', !!data.messages)} label="search older messages" onLoad={() => relay.older('messages')} />
      </ListRows>}>
      {!data.threads.pairs.length && <div className="empty-state max-w-[36rem] px-gutter py-8">
        <p className="m-0 text-fg">{noConversations}</p>
        <p className="mt-2 mb-0 font-mono text-[12px]/[18px] text-muted">1. add machine · 2. run <code>zeta relay enroll</code> · 3. run <code>zeta relay join</code></p>
      </div>}
    </ListDetail>
  </div>
}

function Joins({ relay }: { relay: Relay }) {
  const { joins } = relay.data!
  return <ListDetail items={joins.items} group={() => "Joins"} renderGroupHeader={groupHeading} href={listHref} backLabel="back to joins"
    title={j => <span className="min-w-0 wrap-anywhere font-sans text-[16px]/[22px]">{j.address}</span>}
    meta={j => <span className="text-right font-mono text-[12px]/[18px] text-muted">{j.state}</span>}
    panel={(_, join) => <><DetailStatus relay={relay} /><JoinPanel join={join} /></>}>
    {!joins.items.length && <div className="empty-state max-w-[36rem] px-gutter py-8">
      <p className="m-0 text-fg">no joins yet. an agent appears here after it runs <code>zeta relay join</code>.</p>
      <p className="mt-2 mb-0 font-mono text-[12px]/[18px] text-muted">active leases stay listed here while agents are connected.</p>
    </div>}
    <ListMore more={olderMore(relay, 'joins', !!joins.next_cursor)} label="load older joins" onLoad={() => relay.older('joins')} />
  </ListDetail>
}

type MachineRow = ({ machine: Machine } | { token: Token }) & { id: string; group: string }
function Machines({ relay, onRevoke }: { relay: Relay; onRevoke: (credential: Credential) => void }) {
  const { machines, 'enrollment-tokens': tokens } = relay.data!
  const items = useMemo(() => {
    const rows = (revoked: boolean) => machines.items.filter(machine => !!machine.revoked_at === revoked).map(machine => ({
      id: `m-${machine.id}`, machine, group: revoked ? 'revoked machines' : 'active machines',
    }))
    return [...rows(false), ...tokens.items.map(token => ({ id: `t-${token.id}`, token, group: 'pending enrollments' })), ...rows(true)]
  }, [machines.items, tokens.items])
  const revoke = (credential: Credential) => <Button className="danger" disabled={!relay.canWrite} aria-haspopup="dialog"
    onClick={event => openDialog(event, () => onRevoke(credential))}>revoke {credential.name === 'machines' ? 'machine' : 'token'}…</Button>
  return <ListDetail<MachineRow> items={items} href={listHref} backLabel="back to machines" group={row => row.group} renderGroupHeader={groupHeading}
    title={row => <span className="min-w-0 wrap-anywhere font-sans text-[16px]/[22px]">{'machine' in row ? row.machine.slug : 'enrollment token'}</span>}
    meta={row => <span className="text-right text-[12px] text-muted">{'machine' in row ? row.machine.revoked_at ? 'revoked' : 'active' : <>expires <ChatTime iso={row.token.expires_at} /></>}</span>}
    panel={(_, row) => {
      if (!row) return <><h2 tabIndex={-1}>access record unavailable</h2><p>the record is not loaded, or the token was used, revoked, or expired.</p></>
      if ('token' in row) return <article className="event-detail wrap-anywhere">
        <h2 tabIndex={-1}>pending enrollment</h2><DetailStatus relay={relay} /><Facts rows={[[ 'expires', <Time iso={row.token.expires_at} />], ['id', <code>{row.token.id}</code>]]} />
        <p className="text-muted">the token value is only shown when it is created.</p>
        {revoke({ name: 'enrollment-tokens', id: row.token.id, label: 'enrollment token' })}
      </article>
      const { machine } = row
      return <article className="event-detail wrap-anywhere">
        <h2 tabIndex={-1}>{machine.slug}</h2><DetailStatus relay={relay} />
        <Facts rows={[[ 'enrolled', <Time iso={machine.created_at} />], ['revoked', machine.revoked_at && <Time iso={machine.revoked_at} />], ['id', <code>{machine.id}</code>]]} />
        {machine.revoked_at ? <p>this machine is revoked. enroll it again to give it a new credential.</p>
          : revoke({ name: 'machines', id: machine.id, label: machine.slug })}
      </article>
    }}>
    {!items.length && <div className="empty-state max-w-[36rem] px-gutter py-8">
      <p className="m-0 text-fg">no machines enrolled yet. use add machine to create a one-time enrollment token.</p>
      <p className="mt-2 mb-0 font-mono text-[12px]/[18px] text-muted">each enrolled machine receives its own revocable credential.</p>
    </div>}
    <ListMore more={olderMore(relay, 'machines', !!machines.next_cursor)} label="load older machines" onLoad={() => relay.older('machines')} />
    <ListMore more={olderMore(relay, 'enrollment-tokens', !!tokens.next_cursor)} label="load older tokens" onLoad={() => relay.older('enrollment-tokens')} />
  </ListDetail>
}

function AccessDialog({ relay, action, close }: { relay: Relay; action: 'enroll' | Credential; close: () => void }) {
  const [error, setError] = useState<Error>()
  const { blocked, errorRef } = useUnknownResult<HTMLParagraphElement>(error)
  const lifetime = useRef<AbortController>(null)
  useLayoutEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    return () => controller.abort()
  }, [])
  const enrollment = action === 'enroll'
  // A revoke removes its opener from the panel; focus then lands on the panel's heading, above the result. It is focused
  // here, as the shell does: Base UI would move focus from the panel to its first control.
  // A created token: TokenResult focuses its heading as it mounts, once the dialog has closed.
  const created = useRef(false)
  const finalFocus = (opener: HTMLElement | null) => {
    if (created.current) return false as const
    if (opener) return opener
    queueMicrotask(() => {
      const heading = document.querySelector<HTMLElement>('.relay .detail-panel h2')
      if (heading) focusLanding(heading)
    })
    return false as const
  }
  return <Dialog open onOpenChange={close} busy={relay.busy} className={`[&_:is(.button,.input)]:min-h-(--relay-target) [&_:is(.button,.input)]:min-w-(--relay-target)
    [--relay-target:var(--spacing-target-pointer)] [@media(max-width:700px)]:[--relay-target:var(--spacing-target-coarse)] pointer-coarse:[--relay-target:var(--spacing-target-coarse)]
    [@media(max-width:700px)]:[&_.input]:text-[16px] pointer-coarse:[&_.input]:text-[16px]`} finalFocus={finalFocus}
    title={enrollment ? 'add machine' : `revoke ${action.label}?`} intent={enrollment ? 'default' : 'danger'}
    description={enrollment ? 'create a one-time token. run the enrollment command on the new machine.' : action.name === 'machines'
      ? 'this ends the machine credential and makes its joins stale. this cannot be undone.' : 'this token will no longer enroll a machine.'}>
    {(cancel, complete) => <form className="grid gap-[8px]" onSubmit={async event => {
      event.preventDefault()
      setError(undefined)
      const signal = lifetime.current!.signal
      try {
        if (enrollment) {
          const slug = String(new FormData(event.currentTarget).get('slug')).trim()
          if (!slugPattern.test(slug) || slug.length > 32) { setError(new Error('use 1–32 lowercase letters or digits with single hyphens between groups.')); return }
          await relay.enroll(slug, signal)
          created.current = true
        } else await relay.revoke(action.name, action.id)
        if (!signal.aborted) complete()
      } catch (error) {
        if (!signal.aborted) setError(error instanceof Error ? error : new Error('relay request failed.'))
      }
    }}>
      {enrollment && <label className="grid gap-[8px]">machine name<Input name="slug" required maxLength={32} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="e.g. laptop" /></label>}
      {!relay.online && <p role="status">{relayUnavailable}</p>}
      {/* The form gap already separates the error and the action row. */}
      {error && <p ref={errorRef} tabIndex={-1} role="alert" className="form-error m-0 text-[12px] text-danger empty:hidden has-[+.actions]:mb-[-8px]">{error.message}</p>}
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
    <p className="m-[0_0_8px]">shown once. expires at <Time iso={token.expires_at} />.</p>
    <code className="relay-token mb-[8px] block select-all wrap-anywhere bg-toolbar px-[10px] py-[8px]">{token.token}</code>
    <div className="actions flex flex-wrap items-center gap-1.5"><CopyButton text={token.token} label="copy token" className="primary" />
      <CopyButton text={command} label="copy enrollment command" /><Button className="ghost" onClick={done}>done</Button></div>
  </section>
}

export function Component() {
  const location = useLocation()
  const params = useUrlParams()
  const view = views.find(name => params.get('view') === name) ?? 'conversations'
  const relay = useRelay(location.key)
  const [dialog, setDialog] = useState<{ action: 'enroll' | Credential; scope: string }>()
  const addMachine = useRef<HTMLButtonElement>(null)
  const open = (action: 'enroll' | Credential) => setDialog({ action, scope: location.key })
  const unavailable = !relay.online || relay.failed
  const currentDialog = dialog?.scope === location.key && relay.data !== null ? dialog.action : undefined
  const retry = <Button disabled={!relay.online} busy={relay.fetching} onClick={relay.retry}>refresh relay</Button>
  const viewContent = relay.data ? view === 'conversations' ? <Conversations relay={relay} /> : view === 'joins' ? <Joins relay={relay} /> : <Machines relay={relay} onRevoke={open} /> : null
  return <main className={`relay flex h-full w-full max-w-data mx-auto box-border flex-col px-12 pt-[76px] max-[900px]:px-5 max-[700px]:pt-[30px] [--relay-target:var(--spacing-target-pointer)] [@media(max-width:700px)]:[--relay-target:var(--spacing-target-coarse)] pointer-coarse:[--relay-target:var(--spacing-target-coarse)]
    [&_.list-detail]:min-h-0 [&_.list-detail]:flex-1
    [&_.list-column]:h-full [&_.list-column]:overflow-auto
    [&_.rows>.row]:grid-cols-[minmax(0,1fr)_auto] [&_.rows>.row]:min-h-[47px]
    [&_.rows>.row:nth-child(odd):not([data-current],[data-picked])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current]):hover]:bg-hover
    [&_.list-select-row]:py-2 [&_.panel-bar]:bg-toolbar
    [&_.event-detail]:wrap-anywhere [&_.event-detail_h2]:font-mono [&_.event-detail_h2]:font-normal
    [&_:is(.button,.row>a,.chat-bubble_summary)]:min-h-(--relay-target) [&_:is(.button,.row>a,.chat-bubble_summary)]:min-w-(--relay-target)
    [@media(max-width:700px)]:[&_.list-detail.open>.list-column]:invisible [@media(max-width:700px)]:[&:has(.list-detail.open)>:not(.list-detail,.relay-chats)]:invisible`}>
    <title>relay · neenmachine</title>
    <PageHeader title="Relay" description="Review conversations, joins, and machine access." action={relay.data !== null && <Button ref={addMachine} className="primary" disabled={!relay.canWrite}
      aria-haspopup="dialog" onClick={event => openDialog(event, () => open('enroll'))}>add machine</Button>} />
    {relay.data === null ? <StateMessage role="alert" message="not authorized. open relay through the tailnet address with the relay admin’s login." action={retry} /> : <>
      <nav className="mt-[43px] mb-2 flex min-h-[50px] shrink-0 flex-wrap items-center gap-1 bg-toolbar px-3 py-1 max-[700px]:mt-[25px] [&_.button]:px-2" aria-label="relay views">
        {views.map(name => <Button key={name} className="ghost aria-pressed:bg-selected" aria-pressed={name === view} onClick={() => {
          // A view opens with no row: its rows are not the last view's.
          if (name !== view) void setUrlParams({ view: name === 'conversations' ? null : name, id: null, tab: null }, { push: true })
        }}>{name}</Button>)}
      </nav>
      {unavailable && <div className="relay-feedback flex flex-wrap items-center gap-x-[10px] gap-y-[4px] px-gutter py-[6px] text-muted" role="status"><span>{relayUnavailable}{relay.data && ' showing saved results.'}</span>{retry}</div>}
      {relay.shown && currentDialog !== 'enroll' && <TokenResult relay={relay} done={() => {
        // The notice leaves with its done button: focus returns to the token's opener.
        if (addMachine.current) focusLanding(addMachine.current)
        relay.clear()
      }} />}
      {relay.dismissal && <p role="status" className="list-note m-0 px-gutter py-3">{relay.dismissal}</p>}
      {viewContent ?? (relay.pending && relay.online ? <SkeletonBody shape={view === 'conversations' ? 'chat' : 'list-detail'} search={params.toString()} status={`loading ${view}…`} /> : null)}
    </>}
    {currentDialog && <AccessDialog key={location.key} relay={relay} action={currentDialog} close={() => setDialog(undefined)} />}
  </main>
}
