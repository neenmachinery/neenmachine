import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { UnknownWrite } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { useUnknownResult } from '../formWrite'
import { CodeBlock, codeSurface } from '../Markdown'
import { Ago, Time } from '../Time'
import { Button, Checkbox, focusLanding, Input, Note, PageHeader, RadioGroup, Select, StatusBadge } from '../ui'
import { CopyButton, shellQuote } from './artifactCommands'
import { ALL, type Access, type Call, type Client, type Code, clientName, forbidden, type Grants, grantSummary, isDefault, type Server, useMcp } from './mcpApi'

type Mcp = ReturnType<typeof useMcp>
type Action = { kind: 'create' } | { kind: 'revoke'; client: Client } | { kind: 'grants'; client: Client }
const LOOPBACK = 'http://127.0.0.1:8110'
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`
const failure = (error: unknown) => error instanceof Error ? error.message : 'the request failed.'

function Section({ title, meta, action, children }: { title: string; meta?: ReactNode; action?: ReactNode; children: ReactNode }) {
  const id = useId()
  return <section className="mt-8 [&:first-of-type]:mt-4" aria-labelledby={id}>
    <div className="mb-2 flex min-h-[50px] flex-wrap items-center justify-between gap-x-4 gap-y-1 bg-toolbar px-4 py-1">
      <div className="min-w-0"><h2 id={id} data-section={title} tabIndex={-1} className="m-0 font-mono text-sm font-semibold">{title}</h2>
        {meta && <p className="m-0 font-mono text-2xs text-muted">{meta}</p>}</div>
      {action}
    </div>
    {children}
  </section>
}

const rowStyle = 'flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-2.5 min-h-[47px] odd:bg-stripe'

function serverState(server: Server): { tone: 'good' | 'warn' | 'bad' | 'neutral'; label: string; error?: string } {
  if (!server.valid) return { tone: 'bad', label: 'invalid definition', error: 'invalid' }
  if (server.state === 'ready') return { tone: 'good', label: 'ready' }
  if (server.state === 'pending') return { tone: 'neutral', label: 'pending' }
  return { tone: 'warn', label: 'failing', error: server.state }
}

function Servers({ mcp }: { mcp: Mcp }) {
  const servers = Object.entries(mcp.servers.data ?? {})
  const ready = servers.filter(([, s]) => s.valid && s.state === 'ready').length
  const { refresh } = mcp
  return <Section title="servers" meta={`${ready} of ${count(servers.length, 'server')} ready · catalog rebuilds every 6 hours`}
    action={<Button busy={refresh.isPending} onClick={event => { event.currentTarget.focus({ preventScroll: true }); refresh.mutate() }}>
      {refresh.isPending ? 'refreshing…' : 'refresh catalog'}</Button>}>
    {refresh.error && <p role="alert" className="my-2 mx-0 px-4 font-mono text-2xs text-danger">{failure(refresh.error)}</p>}
    {!servers.length ? <p className="m-0 px-4 py-3 font-mono text-xs text-muted">no upstream servers are defined. add one under <code>services/mcp/servers/</code>.</p>
      : <ul className="m-0 list-none p-0 font-mono">{servers.map(([name, server]) => {
        const state = serverState(server)
        return <li key={name} className={rowStyle}>
          <span className="min-w-[8ch] text-md">{name}</span>
          <StatusBadge tone={state.tone}>{state.label}</StatusBadge>
          <span className="text-xs tabular-nums text-muted">{count(server.tools, 'tool')}{state.error && server.tools > 0 ? ' (last good)' : ''}</span>
          {server.built_at && <span className="text-2xs text-muted">built <Ago iso={server.built_at} /></span>}
          {state.error && <span className="text-2xs text-orange">last error <code>{state.error}</code></span>}
        </li>
      })}</ul>}
  </Section>
}

function ClientRow({ client, mcp, onAction }: { client: Client; mcp: Mcp; onAction: (action: Action) => void }) {
  const issuing = mcp.code.isPending && mcp.code.variables?.id === client.id
  return <li className="grid gap-1.5 px-4 py-3 odd:bg-stripe">
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <h3 className="m-0 font-mono text-md font-normal wrap-anywhere">{client.name}</h3>
      <StatusBadge tone={client.enrolled ? 'good' : 'neutral'}>{client.enrolled ? 'enrolled' : 'waiting for enrollment'}</StatusBadge>
      {client.loopback && <StatusBadge>loopback</StatusBadge>}
    </div>
    <p className="m-0 flex flex-wrap gap-x-[1.5ch] font-mono text-2xs text-muted">
      <span>created <Time iso={client.created_at} /></span>
      <span>last used {client.last_used_at ? <Ago iso={client.last_used_at} /> : 'never'}</span>
    </p>
    <p className="m-0 font-mono text-xs"><span className="text-muted">access </span>
      {grantSummary(client.grants)}{!isDefault(client.grants) && <span className="text-muted"> (narrowed)</span>}</p>
    <div className="-ml-[10px] flex flex-wrap items-center gap-1">
      <Button className="ghost" busy={issuing} onClick={event => { event.currentTarget.focus({ preventScroll: true }); mcp.code.mutate(client) }}>
        {issuing ? 'issuing…' : client.enrolled ? 'new code (re-enroll)' : 'new code'}</Button>
      <Button className="ghost" aria-haspopup="dialog" onClick={event => openDialog(event, () => onAction({ kind: 'grants', client }))}>edit access…</Button>
      <Button className="ghost danger" aria-haspopup="dialog" onClick={event => openDialog(event, () => onAction({ kind: 'revoke', client }))}>revoke…</Button>
    </div>
  </li>
}

function Clients({ mcp, onAction }: { mcp: Mcp; onAction: (action: Action) => void }) {
  const clients = mcp.clients.data
  return <Section title="clients" meta={clients && `${count(clients.length, 'client')} · a new client gets all servers, read+write`}>
    {mcp.code.error && <p role="alert" className="my-2 mx-0 px-4 font-mono text-2xs text-danger">{failure(mcp.code.error)}</p>}
    {mcp.clients.error ? <p role="alert" className="m-0 px-4 py-3 font-mono text-xs text-danger">cannot load clients: {failure(mcp.clients.error)}</p>
      : !clients ? <p role="status" className="m-0 px-4 py-3 font-mono text-xs text-muted">loading clients…</p>
      : !clients.length ? <p className="m-0 px-4 py-3 font-mono text-xs text-muted">no clients yet. use add client to make a one-time enrollment code for a machine.</p>
      : <ul className="m-0 list-none p-0">{clients.map(client => <ClientRow key={client.id} client={client} mcp={mcp} onAction={onAction} />)}</ul>}
  </Section>
}

const clock = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit' })
const cell = 'px-3 py-2 text-left align-top wrap-anywhere'

function Calls({ mcp }: { mcp: Mcp }) {
  const calls = mcp.calls.data
  const names = new Map((mcp.clients.data ?? []).map(client => [client.id, client.name]))
  return <Section title="recent calls" meta="the last 100 calls · metadata only, never arguments or results">
    {mcp.calls.error ? <p role="alert" className="m-0 px-4 py-3 font-mono text-xs text-danger">cannot load calls: {failure(mcp.calls.error)}</p>
      : !calls ? <p role="status" className="m-0 px-4 py-3 font-mono text-xs text-muted">loading calls…</p>
      : !calls.length ? <p className="m-0 px-4 py-3 font-mono text-xs text-muted">no calls yet.</p>
      // Phones show each call as a wrapped line: the page never scrolls sideways.
      : <table className="relative w-full border-collapse font-mono text-2xs tabular-nums max-[700px]:block max-[700px]:[&_tbody]:block max-[700px]:[&_tr]:flex max-[700px]:[&_tr]:flex-wrap max-[700px]:[&_tr]:gap-x-3 max-[700px]:[&_tr]:px-4 max-[700px]:[&_tr]:py-2 max-[700px]:[&_td]:p-0">
        <caption className="sr-only">recent calls, newest first</caption>
        <thead className="text-muted max-[700px]:sr-only"><tr>{['time', 'client', 'server', 'tool', 'class', 'outcome', 'ms'].map(name =>
          <th key={name} scope="col" className={`${cell} font-normal ${name === 'ms' ? 'text-right!' : ''}`}>{name}</th>)}</tr></thead>
        <tbody>{calls.map(call => <CallRow key={call.id} call={call} name={names.get(call.client_id)} />)}</tbody>
      </table>}
  </Section>
}

function CallRow({ call, name }: { call: Call; name?: string }) {
  return <tr className="odd:bg-stripe">
    <td className={`${cell} whitespace-nowrap`}><time dateTime={call.at} title={new Date(call.at).toLocaleString()}>{clock.format(new Date(call.at))}</time></td>
    <td className={cell}>{name ?? <span className="text-muted">revoked client</span>}</td>
    <td className={cell}>{call.server}</td>
    <td className={cell}>{call.tool}</td>
    <td className={cell}>{call.class}</td>
    <td className={`${cell} ${call.outcome === 'ok' ? 'text-positive' : 'text-orange'}`}>{call.outcome.replaceAll('_', ' ')}</td>
    <td className={`${cell} text-right`}>{call.ms}<span className="min-[701px]:hidden"> ms</span></td>
  </tr>
}

function Recipe({ label, text }: { label: string; text: string }) {
  return <div className="mt-3">
    <div className="flex items-center justify-between gap-2"><p className="m-0 font-mono text-2xs text-muted">{label}</p>
      <CopyButton className="ghost copy -mr-[10px] px-1.5 text-(length:--text-2xs)" text={text} label={`copy ${label}`} /></div>
    <CodeBlock label={label} className="select-all text-2xs"><code>{text}</code></CodeBlock>
  </div>
}

const enrollCommand = (origin: string, name: string, code: string) =>
  `curl -fsS --json ${shellQuote(JSON.stringify({ code, name }))} ${origin}/mcp/api/enroll`

function Connect() {
  const origin = location.origin
  const url = `${origin}/mcp/api/mcp`
  return <Section title="connect a machine" meta="one entry per machine; every upstream server comes through it">
    <ol className="m-0 grid gap-1 px-4 pl-9 font-mono text-xs">
      <li>an admin adds a client on this page and gets a one-time enrollment code (5 minutes).</li>
      <li>on the machine, over the tailnet, exchange the code for a key. the reply holds the key once; this page never sees it. save it as <code>HUB_KEY</code> in the machine's environment.</li>
      <li>add the hub to the machine's MCP client with the URL and header below.</li>
    </ol>
    <div className="px-4">
      <Recipe label="enroll command" text={enrollCommand(origin, '<name>', '<code>')} />
      <Recipe label="hub URL" text={url} />
      <Recipe label="header" text={'Authorization: Bearer ${HUB_KEY}'} />
      <Recipe label="zeta command" text={`zeta mcp add hub --url ${url} --header 'Authorization=Bearer \${HUB_KEY}'`} />
      <p className="mt-4 mb-0 font-mono text-2xs text-muted">the hosted agent uses a loopback client: enroll on this host at <code>{LOOPBACK}/mcp/api/enroll</code>, set the key with <code>bin/nm agent-mcp-secret HUB_KEY</code>, add <code>hub</code> with URL <code>{LOOPBACK}/mcp/api/mcp</code> in agent tools, then run <code>bin/nm up agent</code>.</p>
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
      <Note tone="warn" className="my-2! text-xs!">shown once. it expires at <Time iso={code.expires_at} /> and works once.
        {code.loopback ? ' this is a loopback client: run the command on this host.' : ' run the command on the machine over the tailnet.'} the key it returns is shown only there.</Note>
      <code className={`${codeSurface} mb-2 block select-all px-[10px] py-[8px] wrap-anywhere`}>{code.code}</code>
    </>}
    <div className="flex flex-wrap items-center gap-1.5">
      {!expired && <><CopyButton text={code.code} label="copy code" className="primary" />
        <CopyButton text={enrollCommand(origin, code.name, code.code)} label="copy enroll command" /></>}
      <Button className="ghost" onClick={done}>done</Button>
    </div>
  </section>
}

const levelOptions = [
  { value: 'write', label: 'read+write' },
  { value: 'read', label: 'read only' },
  { value: 'none', label: 'no access, only the servers below' },
]

function GrantEditor({ client, servers, grants, onChange }: { client: Client; servers: string[]; grants: Grants; onChange: (grants: Grants) => void }) {
  const base = (grants[ALL] as Access | undefined) ?? 'none'
  // Servers named in the grant stay editable even after their definition is gone.
  const names = [...new Set([...servers, ...Object.keys(grants).filter(name => name !== ALL)])].sort()
  const inherit = base === 'none' ? 'no access' : `same as all servers (${base === 'write' ? 'read+write' : 'read only'})`
  return <div className="grid gap-3">
    <RadioGroup label="all servers, now and later" value={base} options={levelOptions} onValueChange={value => {
      const next = { ...grants }
      if (value === 'none') delete next[ALL]
      else next[ALL] = value as Access
      onChange(next)
    }} />
    <fieldset className="m-0 grid gap-1 border-0 p-0">
      <legend className="mb-1 p-0 font-mono text-xs">per server</legend>
      {names.map(name => <Select key={name} label={name} value={grants[name] ?? 'inherit'} fit options={[
        { value: 'inherit', label: inherit }, { value: 'write', label: 'read+write' }, { value: 'read', label: 'read only' },
      ]} onValueChange={value => {
        const next = { ...grants }
        if (value === 'inherit') delete next[name]
        else next[name] = value as Access
        onChange(next)
      }} />)}
    </fieldset>
    <p className="m-0 font-mono text-2xs text-muted">{client.name}: {grantSummary(grants)}</p>
  </div>
}

function ActionDialog({ mcp, action, close, onCreated }: { mcp: Mcp; action: Action; close: () => void; onCreated: (code: Code) => void }) {
  const [error, setError] = useState<Error>()
  const { blocked, errorRef } = useUnknownResult<HTMLParagraphElement>(error)
  const [busy, setBusy] = useState(false)
  const [grants, setGrants] = useState<Grants>(action.kind === 'grants' ? action.client.grants : {})
  const created = useRef(false)
  const removed = useRef(false)
  const title = action.kind === 'create' ? 'add client' : action.kind === 'revoke' ? `revoke ${action.client.name}?` : `access for ${action.client.name}`
  const description = action.kind === 'create'
    ? 'a client is one machine. it starts with all servers, read+write; narrow it later with edit access. the next step shows a one-time, 5-minute enrollment code.'
    : action.kind === 'revoke' ? 'its key stops working at once and any open code is deleted. this cannot be undone; add the client again to reconnect.'
    : 'the default is all servers, read+write. narrow it to some servers or to read-only tools. the change applies to the next call.'
  const finalFocus = (opener: HTMLElement | null) => {
    if (created.current) return false as const
    if (removed.current || !opener) {
      queueMicrotask(() => {
        const heading = document.querySelector<HTMLElement>('.mcp [data-section="clients"]')
        if (heading) focusLanding(heading)
      })
      return false as const
    }
    return opener
  }
  return <Dialog open onOpenChange={close} busy={busy} title={title} description={description} intent={action.kind === 'revoke' ? 'danger' : 'default'}
    initialFocus={action.kind === 'revoke' ? 'cancel' : 'first'} finalFocus={finalFocus}>
    {(cancel, complete) => <form className="grid gap-[8px]" onSubmit={async event => {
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
          await mcp.revoke.mutateAsync(action.client)
          removed.current = true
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
      {action.kind === 'grants' && <GrantEditor client={action.client} servers={Object.keys(mcp.servers.data ?? {})} grants={grants} onChange={setGrants} />}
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
  // Move a fresh code into page state and drop it from the mutation, so it is held in one place only.
  useEffect(() => {
    if (!mcp.code.data) return
    setCode(mcp.code.data)
    mcp.code.reset()
  }, [mcp.code.data])
  const denied = forbidden(mcp.servers.error)
  const failed = !!mcp.servers.error && !denied
  return <main className="mcp mx-auto box-border w-full max-w-data px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 max-[700px]:[&_.button]:min-h-target-coarse max-[700px]:[&_.button]:min-w-target-coarse">
    <title>MCP gateway · neenmachine</title>
    <PageHeader title="MCP gateway" description="One MCP server for every machine: upstream servers, client keys, and recent calls."
      action={mcp.servers.isSuccess && <Button ref={add} className="primary" aria-haspopup="dialog" onClick={event => openDialog(event, () => setAction({ kind: 'create' }))}>add client</Button>} />
    {denied && <Note tone="warn" role="status" label="read only" className="max-w-none!">
      <p>managing the gateway needs the admin login. open this page signed in to Serve as the login set in <code>NM_ADMIN_LOGIN</code> on this host. until then servers, clients, and calls stay hidden.</p>
      <p>to connect a machine, ask the admin for a one-time enrollment code, then follow the steps below.</p>
    </Note>}
    {failed && <Note tone="danger" role="alert" className="max-w-none!"><p>cannot load the gateway: {failure(mcp.servers.error)}</p>
      <Button onClick={() => { void mcp.servers.refetch() }}>retry</Button></Note>}
    {mcp.servers.isPending && <p role="status" className="mt-4 font-mono text-xs text-muted">loading the gateway…</p>}
    {code && <CodeResult code={code} done={() => {
      setCode(undefined)
      if (add.current) focusLanding(add.current)
    }} />}
    {mcp.servers.isSuccess && <>
      <Servers mcp={mcp} />
      <Clients mcp={mcp} onAction={setAction} />
      <Calls mcp={mcp} />
    </>}
    <Connect />
    {action && <ActionDialog key={action.kind + ('client' in action ? action.client.id : '')} mcp={mcp} action={action} close={() => setAction(undefined)} onCreated={setCode} />}
  </main>
}
