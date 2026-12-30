import { type CSSProperties, Fragment, type RefObject, useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { UnknownWrite } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { useUnknownResult } from '../formWrite'
import { CodeBlock, codeSurface } from '../Markdown'
import { Ago, Time } from '../Time'
import { Button, Checkbox, focusLanding, Input, Note, PageHeader, RadioGroup, Select, StatusBadge } from '../ui'
import { CopyButton, shellQuote } from './artifactCommands'
import { ALL, type Access, type Call, type Client, type Code, clientName, definitions, forbidden, type Grants, grantable, grantSummary, Refusal, said, type Server, short, transient, useMcp } from './mcpApi'

type Mcp = ReturnType<typeof useMcp>
type Action = { kind: 'create' } | { kind: 'revoke'; client: Client } | { kind: 'grants'; client: Client }
const LOOPBACK = 'http://127.0.0.1:8110'
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`
const failure = (error: unknown) => error instanceof Error ? error.message : 'the request failed.'
const loadFailure = (error: unknown) => `${said(error)}${transient(error) ? ' this is usually temporary: try again.' : ''}`
// Land focus on an element and bring it into view: a long list can hold it far from where the user was.
const land = (element: HTMLElement) => { focusLanding(element); element.scrollIntoView({ block: 'nearest' }) }
const sectionHeading = (title: string) => document.querySelector<HTMLElement>(`.mcp [data-section="${title}"]`)
const clientHeading = (id: string) => `mcp-client-${id}`
type Query = { error: unknown; isFetching: boolean; refetch: () => Promise<{ error: unknown }> }

// A retry that works sends focus to the section heading: the retry button goes away with the error.
function Retry({ query, section, className }: { query: Query; section: string; className?: string }) {
  return <Button className={className} busy={query.isFetching} onClick={async event => {
    event.currentTarget.focus({ preventScroll: true })
    const result = await query.refetch()
    if (!result.error) requestAnimationFrame(() => { const heading = sectionHeading(section); if (heading) land(heading) })
  }}>{query.isFetching ? 'retrying…' : 'retry'}</Button>
}

// A failed load. With nothing loaded it takes the section's place; after a failed background refetch it is a small note
// above what loaded earlier. A retry that works sends focus to the section heading, since the retry button goes away.
function LoadError({ what, query, section, stale }: { what: string; query: Query; section: string; stale?: boolean }) {
  const retry = <Retry query={query} section={section} className={stale ? 'ghost px-1.5' : undefined} />
  return stale
    ? <p role="alert" className="my-1 mx-0 flex flex-wrap items-center gap-x-2 px-4 font-mono text-2xs text-danger">cannot refresh {what} {short(query.error)}. showing what loaded earlier. {retry}</p>
    : <div role="alert" className="grid justify-items-start gap-2 px-4 py-3 font-mono text-xs text-danger">cannot load {what}: {loadFailure(query.error)}{retry}</div>
}

const loading = (what: string) => <p role="status" className="m-0 min-h-[94px] px-4 py-3 font-mono text-xs text-muted">loading {what}…</p>

function Section({ title, meta, action, children }: { title: string; meta?: ReactNode; action?: ReactNode; children: ReactNode }) {
  const id = useId()
  return <section className="mt-8 [&:first-of-type]:mt-4" aria-labelledby={id}>
    <div className="mb-2 flex min-h-[50px] items-center justify-between gap-x-4 bg-toolbar px-4 py-1">
      <div className="min-w-0 flex-1"><h2 id={id} data-section={title} tabIndex={-1} className="m-0 font-mono text-sm font-semibold">{title}</h2>
        {/* The meta keeps its height while it loads (two lines on phones), so the list below does not jump when it arrives. */}
        {meta !== undefined && <p className="m-0 font-mono text-2xs text-muted max-[700px]:min-h-[2lh]">{meta || '\u00a0'}</p>}</div>
      {action}
    </div>
    {children}
  </section>
}

const rowStyle = 'flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2.5 min-h-[47px] odd:bg-stripe'

// A server without its credential is waiting for setup, not failing.
function serverState(server: Server): { tone: 'good' | 'warn' | 'bad' | 'neutral'; label: string; error?: string; hint?: string } {
  if (!server.valid) return { tone: 'bad', label: 'invalid definition', error: 'invalid' }
  if (server.state === 'ready') return { tone: 'good', label: 'ready' }
  if (server.state === 'pending') return { tone: 'neutral', label: 'pending' }
  // With an account the connection exists and the broker refused its token; without one there is nothing connected yet.
  if (server.state === 'credential_unavailable') return { tone: 'warn', label: 'needs credential', hint: server.account
    ? `the accounts broker gave no token for ${server.account}: check it in /accounts, then refresh catalog`
    : 'connect its account in /accounts, then refresh catalog' }
  return { tone: 'bad', label: 'failing', error: server.state }
}

// `down`: every load failed after the page loaded. One page-level note says so; the sections hold their own notes back.
function Servers({ mcp, down }: { mcp: Mcp; down: boolean }) {
  const data = mcp.servers.data
  const servers = Object.entries(data ?? {})
  const ready = servers.filter(([, s]) => s.valid && s.state === 'ready').length
  const { refresh } = mcp
  // The count stays whole; "rebuilt every 6 h" may wrap like prose (keeping "6 h" together), so it never runs under the button.
  // The ready count shows only when a server is not ready; each such row says why.
  return <Section title="servers" meta={data ? <><span className="whitespace-nowrap">{ready < servers.length ? `${ready} of ${count(servers.length, 'server')} ready` : count(servers.length, 'server')}</span>{' '}
    <span>· rebuilt every 6&nbsp;h</span></> : ''}
    action={<Button className={data ? undefined : 'invisible'} busy={refresh.isPending} onClick={event => { event.currentTarget.focus({ preventScroll: true }); refresh.mutate() }}>
      {refresh.isPending ? 'refreshing…' : 'refresh catalog'}</Button>}>
    {!down && refresh.error && <p role="alert" className="my-2 mx-0 px-4 font-mono text-2xs text-danger">refresh failed: {said(refresh.error)} try again.</p>}
    {!down && data && !!mcp.servers.error && <LoadError what="servers" query={mcp.servers} section="servers" stale />}
    {!data ? loading('servers')
      : !servers.length ? <p className="m-0 px-4 py-3 font-mono text-xs text-muted">no upstream servers are defined. add one under <code>services/mcp/servers/</code>.</p>
      : <ul className="m-0 list-none p-0 font-mono">{servers.map(([name, server]) => {
        const state = serverState(server)
        // A server expanded per account names its definition (what grants use) and its account.
        const origin = [server.definition && server.definition !== name && server.definition, server.account && `account ${server.account}`].filter(Boolean).join(' · ')
        return <li key={name} className={rowStyle}>
          <span className="min-w-[8ch] text-md">{name}{origin && <span className="text-2xs text-muted"> {origin}</span>}</span>
          {state.tone !== 'good' && <StatusBadge tone={state.tone}>{state.label}</StatusBadge>}
          <span className="text-xs tabular-nums text-muted">{count(server.tools, 'tool')}{state.tone !== 'good' && server.tools > 0 ? ' (last good)' : ''}</span>
          {server.built_at && <span className="text-2xs text-muted">built <Ago iso={server.built_at} /></span>}
          {state.error && <span className="text-2xs text-orange">last error <code>{state.error}</code></span>}
          {state.hint && <span className="text-2xs text-muted">{state.hint}</span>}
        </li>
      })}</ul>}
  </Section>
}

// A refusal means no code was issued. Anything else is safe to try again: a new code replaces the last one.
const codeFailure = (error: unknown) => error instanceof Refusal && error.status < 500
  ? `no code was issued: ${error.message}` : `cannot issue a code: ${said(error)} try again.`

// A client revoked elsewhere: its code request gets client_not_found and its row leaves with the refreshed list.
const gone = (error: unknown) => error instanceof Refusal && error.code === 'client_not_found'

function ClientRow({ client, mcp, names, onAction, onGone, opener }: {
  client: Client; mcp: Mcp; names?: string[]; onAction: (action: Action) => void; onGone: (client: Client) => void; opener: RefObject<HTMLElement | null>
}) {
  const mine = mcp.code.variables?.id === client.id
  const issuing = mcp.code.isPending && mine
  const heading = clientHeading(client.id)
  return <li className="grid gap-1.5 px-4 py-3 odd:bg-stripe">
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <h3 id={heading} tabIndex={-1} className="m-0 font-mono text-md font-normal wrap-anywhere">{client.name}</h3>
      {!client.enrolled && <StatusBadge>waiting for enrollment</StatusBadge>}
      {client.loopback && <StatusBadge>loopback</StatusBadge>}
    </div>
    <p className="m-0 flex flex-wrap gap-x-[1.5ch] font-mono text-2xs text-muted">
      <span>created <Time iso={client.created_at} /></span>
      <span>last used {client.last_used_at ? <Ago iso={client.last_used_at} /> : 'never'}</span>
    </p>
    <p className="m-0 font-mono text-xs"><span className="text-muted">access </span>
      {grantSummary(client.grants, names)}</p>
    <div className="-ml-[10px] flex flex-wrap items-center gap-1">
      <Button className="ghost" busy={issuing} aria-describedby={heading} onClick={event => {
        event.currentTarget.focus({ preventScroll: true })
        opener.current = event.currentTarget
        mcp.code.mutate(client, { onError: error => { if (gone(error)) onGone(client) } })
      }}>{issuing ? 'issuing…' : client.enrolled ? 'new code (re-enroll)' : 'new code'}</Button>
      <Button className="ghost" aria-haspopup="dialog" aria-describedby={heading} onClick={event => openDialog(event, () => onAction({ kind: 'grants', client }))}>edit access…</Button>
      <Button className="ghost danger" aria-haspopup="dialog" aria-describedby={heading} onClick={event => openDialog(event, () => onAction({ kind: 'revoke', client }))}>revoke…</Button>
    </div>
    {mine && mcp.code.error && !gone(mcp.code.error) && <p role="alert" className="m-0 font-mono text-2xs text-danger">{codeFailure(mcp.code.error)}</p>}
  </li>
}

function Clients({ mcp, down, onAction, opener }: { mcp: Mcp; down: boolean; onAction: (action: Action) => void; opener: RefObject<HTMLElement | null> }) {
  const clients = mcp.clients.data
  const names = mcp.servers.data && definitions(mcp.servers.data)
  // Why a client's row left after its code request, shown where the row was: before `next`, else last.
  // It goes with the next code request or dialog.
  const [missing, setMissing] = useState<{ text: string; next?: string }>()
  const issuing = mcp.code.isPending
  useEffect(() => { if (issuing) setMissing(undefined) }, [issuing])
  // Like a revoke: focus goes to the next client's heading (else the previous one, else the list heading) before the row goes.
  const onGone = (client: Client) => {
    const list = clients ?? []
    const at = list.findIndex(item => item.id === client.id)
    const next = at < 0 ? undefined : list[at + 1]?.id
    const focus = at < 0 ? undefined : (list[at + 1] ?? list[at - 1])?.id
    setMissing({ text: `no code was issued: ${client.name} is gone. the list is refreshed.`, next })
    const heading = (focus && document.getElementById(clientHeading(focus))) || sectionHeading('clients')
    if (heading) land(heading)
  }
  const act = (action: Action) => { setMissing(undefined); onAction(action) }
  const gap = missing && <li><p role="alert" className="m-0 px-4 py-2 font-mono text-2xs text-danger">{missing.text}</p></li>
  return <Section title="clients" meta={clients ? count(clients.length, 'client') : ''}>
    {!!mcp.clients.error && !(down && clients) && <LoadError what="clients" query={mcp.clients} section="clients" stale={!!clients} />}
    {!clients ? !mcp.clients.error && loading('clients')
      : <ul className="m-0 list-none p-0">
        {clients.map(client => <Fragment key={client.id}>
          {missing?.next === client.id && gap}
          <ClientRow client={client} mcp={mcp} names={names} onAction={act} onGone={onGone} opener={opener} />
        </Fragment>)}
        {missing && !clients.some(client => client.id === missing.next) && gap}
        {!clients.length && <li className="px-4 py-3 font-mono text-xs text-muted">no clients yet. use add client to make a one-time enrollment code for a machine.</li>}
      </ul>}
  </Section>
}

const clock = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit' })
const cell = 'px-3 py-2 text-left align-top wrap-anywhere'

function Calls({ mcp, down }: { mcp: Mcp; down: boolean }) {
  const data = mcp.calls.data
  const calls = data?.calls
  const names = new Map((mcp.clients.data ?? []).map(client => [client.id, client.name]))
  const who = (call: Call) => names.get(call.client_id) ?? <span className="text-muted">revoked client</span>
  return <Section title="recent calls" meta="the last 100 calls · metadata only, never arguments or results">
    {!!mcp.calls.error && !(down && data) && <LoadError what="calls" query={mcp.calls} section="recent calls" stale={!!data} />}
    {!!data?.skipped && <p className="my-1 mx-0 px-4 font-mono text-2xs text-orange">{count(data.skipped, 'row')} not shown: the gateway sent {data.skipped === 1 ? 'a row' : 'rows'} this page cannot read.</p>}
    {!calls ? !mcp.calls.error && loading('calls')
      : !calls.length ? <p className="m-0 px-4 py-3 font-mono text-xs text-muted">no calls yet.</p>
      : <>
        <table className="mcp-calls relative w-full border-collapse font-mono text-2xs tabular-nums max-[700px]:hidden">
          <caption className="sr-only">recent calls, newest first</caption>
          <thead className="text-muted"><tr>{['time', 'client', 'server', 'tool', 'class', 'outcome', 'ms'].map(name =>
            <th key={name} scope="col" className={`${cell} font-normal ${name === 'ms' ? 'text-right!' : ''}`}>{name}</th>)}</tr></thead>
          <tbody>{calls.map(call => <tr key={call.id} className="odd:bg-stripe">
            <td className={`${cell} whitespace-nowrap`}><When at={call.at} /></td>
            <td className={cell}>{who(call)}</td>
            <td className={cell}>{call.server}</td>
            <td className={`${cell} ${call.class === 'unknown' ? 'text-muted' : ''}`}>{call.tool}</td>
            <td className={`${cell} ${call.class === 'unknown' ? 'text-muted' : ''}`}>{call.class}</td>
            <td className={`${cell} ${outcomeTone(call)}`}>{call.outcome.replaceAll('_', ' ')}</td>
            <td className={`${cell} text-right`}>{call.ms}</td>
          </tr>)}</tbody>
        </table>
        {/* Phones: one call per two lines, `time · outcome · ms` over `client → server/tool (class)`; the page never scrolls sideways. */}
        <ul className="mcp-calls m-0 list-none p-0 font-mono text-2xs tabular-nums min-[701px]:hidden" aria-label="recent calls, newest first">
          {calls.map(call => <li key={call.id} className="grid gap-0.5 px-4 py-2 odd:bg-stripe">
            <span className="flex flex-wrap gap-x-[1.5ch]"><When at={call.at} /><span className={outcomeTone(call)}>{call.outcome.replaceAll('_', ' ')}</span><span className="text-muted">{call.ms} ms</span></span>
            <span className="wrap-anywhere">{who(call)} <span className="text-muted" aria-label="called">→</span> {call.server}/<span className={call.class === 'unknown' ? 'text-muted' : ''}>{call.tool}</span> <span className="text-muted">({call.class})</span></span>
          </li>)}
        </ul>
      </>}
  </Section>
}

const outcomeTone = (call: Call) => call.outcome === 'ok' ? 'text-positive' : 'text-orange'
const When = ({ at }: { at: string }) => <time dateTime={at} title={new Date(at).toLocaleString()}>{clock.format(new Date(at))}</time>

function Recipe({ label, text }: { label: string; text: string }) {
  return <div className="mt-3">
    <div className="flex items-center justify-between gap-2"><p className="m-0 font-mono text-2xs text-muted">{label}</p>
      <CopyButton className="ghost copy mb-1 px-1.5 text-(length:--text-2xs)" text={text} label={`copy ${label}`} /></div>
    <CodeBlock label={label} className="select-all text-2xs"><code>{text}</code></CodeBlock>
  </div>
}

const enrollCommand = (origin: string, name: string, code: string) =>
  `curl -fsS --json ${shellQuote(JSON.stringify({ code, name }))} ${origin}/mcp/api/enroll`

// The recipes stay for every new machine. The numbered steps show until a first machine has enrolled, and the hosted
// agent's loopback steps until a loopback client has enrolled; without the admin login (no client list) both show.
// While the client list loads neither shows, so they do not flash in and out.
function Connect({ clients, pending }: { clients?: Client[]; pending: boolean }) {
  const origin = location.origin
  const url = `${origin}/mcp/api/mcp`
  return <Section title="connect a machine">
    {!pending && !clients?.some(client => client.enrolled) && <ol className="m-0 grid gap-1 px-4 pl-9 font-mono text-xs">
      <li>an admin adds a client on this page and gets a one-time enrollment code (5 minutes).</li>
      <li>on the machine, over the tailnet, exchange the code for a key. the reply holds the key once; this page never sees it. save it as <code>HUB_KEY</code> in the machine's environment.</li>
      <li>add the hub to the machine's MCP client with the URL and header below.</li>
    </ol>}
    <div className="px-4">
      <Recipe label="enroll command" text={enrollCommand(origin, '<name>', '<code>')} />
      <Recipe label="hub URL" text={url} />
      <Recipe label="header" text={'Authorization: Bearer ${HUB_KEY}'} />
      <Recipe label="zeta command" text={`zeta mcp add hub --url ${url} --header 'Authorization=Bearer \${HUB_KEY}'`} />
      {!pending && !clients?.some(client => client.loopback && client.enrolled) && <p className="mt-4 mb-0 font-mono text-2xs text-muted [&_code]:[font:inherit]">the hosted agent uses a loopback client: enroll on this host at <code>{LOOPBACK}/mcp/api/enroll</code>, set the key with <code>bin/nm agent-mcp-secret HUB_KEY</code>, add <code>hub</code> with URL <code>{LOOPBACK}/mcp/api/mcp</code> in agent tools, then run <code>bin/nm up agent</code>.</p>}
    </div>
  </Section>
}

function CodeResult({ code, done }: { code: Code; done: () => void }) {
  const heading = useRef<HTMLHeadingElement>(null)
  const [expired, setExpired] = useState(() => Date.parse(code.expires_at) <= Date.now())
  useEffect(() => { heading.current?.focus() }, [code])
  useEffect(() => {
    const timer = setTimeout(() => setExpired(true), Math.max(0, Date.parse(code.expires_at) - Date.now()))
    return () => clearTimeout(timer)
  }, [code])
  const origin = code.loopback ? LOOPBACK : location.origin
  return <section className="mt-4 bg-stripe px-4 py-3" aria-labelledby="mcp-code-title">
    <h2 className="m-[0_0_4px] font-mono text-md font-normal wrap-anywhere" id="mcp-code-title" ref={heading} tabIndex={-1}>enroll {code.name}</h2>
    {expired ? <Note tone="danger" role="alert" className="my-2! text-xs!">this code expired. use new code on the client to issue another.</Note> : <>
      <Note tone="warn" className="my-2! text-xs! [&_time]:[font:inherit]">shown once. it expires at <Time iso={code.expires_at} /> and works once.
        {code.loopback ? ' this is a loopback client: run the command on this host.' : ' run the command on the machine over the tailnet.'} the key it returns is shown only there.</Note>
      <code className={`${codeSurface} mb-2 block select-all px-[10px] py-[8px] wrap-anywhere`}>{code.code}</code>
    </>}
    <div className="flex flex-wrap items-center gap-1.5">
      {!expired && <><CopyButton text={code.code} label="copy code" name={`copy code for ${code.name}`} className="primary" />
        <CopyButton text={enrollCommand(origin, code.name, code.code)} label="copy enroll command" name={`copy enroll command for ${code.name}`} className="" /></>}
      <Button onClick={done}>done</Button>
    </div>
  </section>
}

const levelOptions = [
  { value: 'write', label: 'read+write' },
  { value: 'read', label: 'read only' },
  { value: 'none', label: 'no access, only the servers below' },
]

// `names`: the server definitions. `dropped`: names in the saved grant the gateway no longer takes; saving removes them.
function GrantEditor({ client, names, dropped, shared, grants, onChange }: {
  client: Client; names: string[]; dropped: string[]; shared: [string, string[]][]; grants: Grants; onChange: (grants: Grants) => void
}) {
  const base = (grants[ALL] as Access | undefined) ?? 'none'
  const inherit = base === 'none' ? 'no access' : `same as all servers (${base === 'write' ? 'read+write' : 'read only'})`
  // Values start in one column: the label column fits the longest server name.
  const labels = { '--label': `${Math.max(0, ...names.map(name => name.length)) + 2}ch` } as CSSProperties
  return <div className="grid gap-3">
    <RadioGroup label="all servers, now and later" value={base} options={levelOptions} onValueChange={value => {
      const next = { ...grants }
      if (value === 'none') delete next[ALL]
      else next[ALL] = value as Access
      onChange(next)
    }} />
    <fieldset style={labels} className="m-0 grid gap-1 border-0 p-0 [&_.choice-caret]:ml-auto [&_.choice-trigger]:w-full [&_.choice-trigger]:justify-start [&_.choice-trigger-label]:w-(--label) [&_.choice-trigger-label]:shrink-0 [&_.choice-trigger-label]:text-left">
      <legend className="mb-1 p-0 font-medium">per server</legend>
      {shared.map(([name, accounts]) => <p key={name} className="m-0 mb-1 font-mono text-2xs text-muted">{name}: one setting covers every connected account{accounts.length ? ` (${accounts.join(', ')})` : ''}.</p>)}
      {names.map(name => <Select key={name} label={name} value={grants[name] ?? 'inherit'} fit options={[
        { value: 'inherit', label: inherit }, { value: 'write', label: 'read+write' }, { value: 'read', label: 'read only' },
      ]} onValueChange={value => {
        const next = { ...grants }
        if (value === 'inherit') delete next[name]
        else next[name] = value as Access
        onChange(next)
      }} />)}
    </fieldset>
    {!!dropped.length && <p className="m-0 font-mono text-2xs text-orange">saving removes {dropped.join(', ')}: no server has {dropped.length === 1 ? 'that name' : 'those names'} now.</p>}
    <p className="m-0 font-mono text-2xs text-muted">{client.name}: {grantSummary(grants)}</p>
  </div>
}

function ActionDialog({ mcp, action, close, onCreated, onRevoked }: { mcp: Mcp; action: Action; close: () => void; onCreated: (code: Code) => void; onRevoked: (client: Client) => void }) {
  const [error, setError] = useState<Error>()
  const { blocked, errorRef } = useUnknownResult<HTMLParagraphElement>(error)
  const [busy, setBusy] = useState(false)
  // Grants name `*` or a server definition. With no server list loaded the saved grant stays as it is.
  const servers = mcp.servers.data
  const names = servers ? definitions(servers) : Object.keys(action.kind === 'grants' ? action.client.grants : {}).filter(name => name !== ALL).sort()
  const [{ kept: initial, dropped }] = useState(() => grantable(action.kind === 'grants' ? action.client.grants : {}, names))
  // Definitions with several connected accounts, each with its account labels.
  const shared = names.flatMap((name): [string, string[]][] => {
    const members = Object.values(servers ?? {}).filter(server => server.definition === name)
    return members.length > 1 ? [[name, members.flatMap(server => server.account ? [server.account] : [])]] : []
  })
  const [grants, setGrants] = useState<Grants>(initial)
  const created = useRef(false)
  const removed = useRef(false)
  // After a revoke focus goes to the next client's heading (else the previous one, else the list heading), in view.
  const neighbor = useRef<string>(undefined)
  const title = action.kind === 'create' ? 'add client' : action.kind === 'revoke' ? `revoke ${action.client.name}?` : `access for ${action.client.name}`
  const description = action.kind === 'create'
    ? 'a client is one machine. it starts with all servers, read+write; narrow it later with edit access. the next step shows a one-time, 5-minute enrollment code.'
    : action.kind === 'revoke' ? 'its key stops working at once and any open code is deleted. this cannot be undone; add the client again to reconnect.'
    : 'the default is all servers, read+write. narrow it to some servers or to read-only tools. the change applies to the next call.'
  const finalFocus = (opener: HTMLElement | null) => {
    if (created.current) return false as const
    if (removed.current || !opener) {
      queueMicrotask(() => {
        const heading = (neighbor.current && document.getElementById(clientHeading(neighbor.current))) || sectionHeading('clients')
        if (heading) land(heading)
      })
      return false as const
    }
    return opener
  }
  return <Dialog open onOpenChange={close} busy={busy} title={title} description={description} intent={action.kind === 'revoke' ? 'danger' : 'default'}
    initialFocus={action.kind === 'revoke' ? 'cancel' : 'first'} finalFocus={finalFocus}>
    {(cancel, complete) => <form className="mt-2 grid gap-[8px]" onSubmit={async event => {
      event.preventDefault()
      setError(undefined)
      try {
        setBusy(true)
        if (action.kind === 'create') {
          const form = new FormData(event.currentTarget)
          const name = String(form.get('name')).trim()
          if (!clientName.test(name)) { setError(new Error('use 1–32 lowercase letters, digits, or hyphens, starting with a letter or digit.')); return }
          const code = await mcp.create.mutateAsync({ name, loopback: form.get('loopback') === 'on' })
          mcp.create.reset()
          created.current = true
          complete(() => onCreated(code))
          return
        }
        if (action.kind === 'revoke') {
          const list = mcp.clients.data ?? []
          const at = list.findIndex(client => client.id === action.client.id)
          neighbor.current = (list[at + 1] ?? list[at - 1])?.id
          await mcp.revoke.mutateAsync(action.client)
          removed.current = true
          onRevoked(action.client)
        } else await mcp.grant.mutateAsync({ target: action.client, grants })
        complete()
      } catch (error) {
        setError(error instanceof UnknownWrite ? error : new Error(failure(error)))
      } finally {
        setBusy(false)
      }
    }}>
      {action.kind === 'create' && <>
        <label className="grid gap-[8px] font-mono text-xs">client name<Input name="name" required maxLength={32} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="e.g. laptop" /></label>
        <LoopbackField />
      </>}
      {action.kind === 'grants' && <GrantEditor client={action.client} names={names} dropped={dropped} shared={shared} grants={grants} onChange={setGrants} />}
      {error && <p ref={errorRef} tabIndex={-1} role="alert" className="form-error m-0 text-(length:--text-2xs) text-danger has-[+.actions]:mb-[-8px]">{error.message}</p>}
      <div className="actions flex flex-wrap items-center gap-1.5">{cancel}
        <Button type="submit" className={action.kind === 'revoke' ? 'danger' : 'primary'} busy={busy} failed={!!error} disabled={blocked}>
          {action.kind === 'create' ? busy ? 'creating…' : 'create client' : action.kind === 'revoke' ? busy ? 'revoking…' : 'confirm revoke' : busy ? 'saving…' : 'save access'}
        </Button></div>
    </form>}
  </Dialog>
}

function LoopbackField() {
  const [checked, setChecked] = useState(false)
  return <div className="font-mono text-xs">
    <Checkbox checked={checked} onCheckedChange={setChecked} label="loopback client (the hosted agent on this host)" />
    {checked && <input type="hidden" name="loopback" value="on" />}
    <p className="mt-1 mb-0 text-2xs text-muted">a loopback key works only on this host, never through the gateway.</p>
  </div>
}

export function Component() {
  const mcp = useMcp()
  const [action, setAction] = useState<Action>()
  const [code, setCode] = useState<Code>()
  const add = useRef<HTMLButtonElement>(null)
  // The button that asked for the shown code: `done` returns focus there (no opener: add client).
  const opener = useRef<HTMLElement>(null)
  // Move a fresh code into page state and drop it from the mutation, so it is held in one place only.
  useEffect(() => {
    if (!mcp.code.data) return
    setCode(mcp.code.data)
    mcp.code.reset()
  }, [mcp.code.data])
  // A code dies with its client. A new client may not be listed yet, so drop the code only once its client was listed and left.
  const listed = useRef(false)
  const clients = mcp.clients.data
  useEffect(() => { listed.current = false }, [code])
  useEffect(() => {
    if (!code || !clients) return
    if (clients.some(client => client.id === code.client)) listed.current = true
    else if (listed.current) setCode(undefined)
  }, [code, clients])
  const denied = forbidden(mcp.servers.error)
  // Sections stay once loaded: a failed background refetch shows as a note in its section, never in place of the page.
  const loaded = mcp.servers.data !== undefined
  const failed = !loaded && !!mcp.servers.error && !denied
  const down = loaded && !!mcp.servers.error && !!mcp.clients.error && !!mcp.calls.error
  return <main className="mcp mx-auto box-border w-full max-w-data px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 max-[700px]:[&_.button]:min-h-target-coarse max-[700px]:[&_.button]:min-w-target-coarse">
    <title>MCP gateway · neenmachine</title>
    <PageHeader title="MCP gateway" description="One MCP server for every machine: upstream servers, client keys, and recent calls."
      action={<Button ref={add} className={loaded ? 'primary' : 'primary invisible'} aria-haspopup="dialog" onClick={event => openDialog(event, () => setAction({ kind: 'create' }))}>add client</Button>} />
    {denied && <Note tone="warn" role="status" label="read only" className="max-w-none!">
      <p>managing the gateway needs the admin login. open this page signed in to Serve as the login set in <code>NM_ADMIN_LOGIN</code> on this host. until then servers, clients, and calls stay hidden.</p>
      <p>to connect a machine, ask the admin for a one-time enrollment code, then follow the steps below.</p>
    </Note>}
    {failed && <Note tone="danger" role="alert" className="max-w-none!"><p>cannot load the gateway: {loadFailure(mcp.servers.error)}</p>
      <Retry query={mcp.reload} section="servers" /></Note>}
    {down && <p role="alert" className="mt-4 mb-0 flex flex-wrap items-center gap-x-2 font-mono text-xs text-danger">cannot refresh the gateway {short(mcp.servers.error)}. showing what loaded earlier. <Retry query={mcp.reload} section="servers" className="ghost px-1.5" /></p>}
    {code && <CodeResult code={code} done={() => {
      setCode(undefined)
      const target = opener.current?.isConnected ? opener.current : add.current
      if (target) land(target)
    }} />}
    {!denied && !failed && <>
      <Servers mcp={mcp} down={down} />
      <Clients mcp={mcp} down={down} onAction={setAction} opener={opener} />
      <Calls mcp={mcp} down={down} />
    </>}
    <Connect clients={mcp.clients.data} pending={mcp.admin && mcp.clients.isPending} />
    {action && <ActionDialog key={action.kind + ('client' in action ? action.client.id : '')} mcp={mcp} action={action} close={() => setAction(undefined)}
      onCreated={created => { opener.current = null; setCode(created) }}
      onRevoked={client => setCode(current => current?.client === client.id ? undefined : current)} />}
  </main>
}
