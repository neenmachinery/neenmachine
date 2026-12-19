// NM-260: the engine's MCP servers. Writes are compare-and-set on the list's revision; a stale one asks for a reload.
import { type FormEvent, type KeyboardEvent, useEffect, useRef, useState } from 'react'
import { Button, Checkbox, Input, Note, Segmented, StateMessage } from '../ui'
import { addMcp, enableMcp, logoutMcp, type McpAdd, type McpList, type McpRestart, type McpServer, MainRefusal, readMcp, removeMcp,
  testMcp } from './agentMainApi'

const errorText = 'm-0 wrap-anywhere text-(length:--text-2xs) text-danger'
const field = 'grid gap-[6px] font-mono text-xs'
const box = 'w-full bg-toolbar!'
const area = `input ${box} box-border field-sizing-content min-h-target-pointer max-h-[160px] resize-none rounded-control border-0 p-[8px] font-mono text-base text-fg placeholder:text-muted outline-none focus-visible:focus-indicator pointer-coarse:min-h-target-coarse [@media(max-width:700px)]:text-input-touch`
// The whole value is one ${NAME} reference to the engine's mcp.env (a header may add "Bearer ").
const ref = String.raw`\$\{[A-Z][A-Z0-9_]{0,127}\}`
const envLine = new RegExp(String.raw`^([A-Za-z_][A-Za-z0-9_]{0,127})=(${ref})$`)
const headerLine = new RegExp(String.raw`^([A-Za-z0-9-]{1,64}):\s*((?:Bearer )?${ref})$`)
const namePattern = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/

const lines = (value: string) => value.split('\n').map((line) => line.trim()).filter(Boolean)

function pairs(value: string, pattern: RegExp, label: string) {
  const result: Record<string, string> = {}
  for (const line of lines(value)) {
    const match = pattern.exec(line)
    if (!match) throw new Error(`each ${label} line needs a \${NAME} reference, not a value: ${label === 'env' ? 'KEY=${NAME}' : 'Header: Bearer ${NAME}'}.`)
    result[match[1]] = match[2]
  }
  return result
}

// zeta does not reconnect a running session's servers: each session in `restart.sessions` keeps the old set until it restarts.
function restartNote(restart: McpRestart) {
  const count = restart.sessions === 1 ? '1 running session keeps' : `${restart.sessions} running sessions keep`
  return `saved. ${restart.sessions ? count : 'no running session keeps'} the old servers until the engine restarts (bin/nm up agent).`
    + (restart.complete ? '' : ' the session scan was partial.')
}

function facts(server: McpServer) {
  return [server.reserved ? 'managed, read-only' : server.enabled ? 'on' : 'off', server.status,
    server.transport === 'streamable-http' ? 'http' : server.transport, `${server.tool_count} tools`,
    server.oauth && (server.auth === 'unauthorized' ? 'oauth, signed out' : 'oauth')].filter(Boolean).join(' · ')
}

type Kind = 'command' | 'url'

function AddForm({ busy, onAdd, onCancel }: { busy: boolean; onAdd: (body: McpAdd) => Promise<boolean>; onCancel: () => void }) {
  const [kind, setKind] = useState<Kind>('command')
  const [oauth, setOauth] = useState(false)
  const [enabled, setEnabled] = useState(true)
  const [error, setError] = useState('')
  const first = useRef<HTMLInputElement>(null)
  useEffect(() => first.current?.focus(), [])
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = new FormData(event.currentTarget)
    const value = (key: string) => String(form.get(key) ?? '').trim()
    try {
      const name = value('name')
      if (!namePattern.test(name)) throw new Error('name: 1–64 letters, digits, _ or -, starting with a letter or digit.')
      if (name.toLowerCase() === 'nm') throw new Error('nm is the agent’s own server.')
      const env = pairs(String(form.get('env') ?? ''), envLine, 'env')
      const body: McpAdd = { name, oauth: kind === 'url' && oauth, enabled, ...(Object.keys(env).length && { env }) }
      if (kind === 'command') {
        body.command = value('command')
        const args = lines(String(form.get('args') ?? ''))
        if (args.length) body.args = args
      } else {
        body.url = value('url')
        const headers = pairs(String(form.get('headers') ?? ''), headerLine, 'header')
        if (Object.keys(headers).length) body.headers = headers
      }
      setError('')
      if (!await onAdd(body)) return
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'cannot add this server.')
    }
  }
  return <form className="grid gap-3 border-b border-line-soft px-gutter py-3" aria-label="add an MCP server" onSubmit={(event) => void submit(event)}
    onKeyDown={(event) => { if (event.key === 'Escape' && !event.defaultPrevented) { event.preventDefault(); onCancel() } }}>
    <label className={field}>name<Input ref={first} className={box} name="name" required maxLength={64} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="e.g. linear" /></label>
    <Segmented label="server kind" name="mcp-kind" value={kind} onChange={setKind}
      options={[{ value: 'command', label: 'local command' }, { value: 'url', label: 'http url' }]} />
    {kind === 'command' ? <>
      <label className={field}>command<Input className={box} name="command" required maxLength={1024} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="e.g. npx" /></label>
      <label className={field}><span>arguments <span className="text-muted">(one per line)</span></span>
        <textarea className={area} name="args" rows={2} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="-y&#10;@scope/server" /></label>
    </> : <>
      <label className={field}>url<Input className={box} name="url" type="url" required maxLength={1024} autoComplete="off" spellCheck={false} placeholder="https://example.com/mcp" /></label>
      <label className={field}><span>headers <span className="text-muted">(one per line, references only)</span></span>
        <textarea className={area} name="headers" rows={1} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="Authorization: Bearer ${TOKEN_NAME}" /></label>
      <Checkbox checked={oauth} onCheckedChange={setOauth} label="uses OAuth sign-in" />
    </>}
    <label className={field}><span>environment <span className="text-muted">(one per line, references only)</span></span>
      <textarea className={area} name="env" rows={1} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="API_KEY=${LINEAR_API_KEY}" /></label>
    <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">secret values never go in this form. set one on the host with <code>bin/nm agent-mcp-secret NAME</code>, then name it here as <code>{'${NAME}'}</code>.</p>
    <Checkbox checked={enabled} onCheckedChange={setEnabled} label="enabled" />
    {error && <p role="alert" className={errorText}>{error}</p>}
    <div className="flex flex-wrap items-center gap-1.5"><Button onClick={onCancel}>cancel</Button><Button type="submit" className="primary" busy={busy}>add server</Button></div>
  </form>
}

function Row({ server, busy, tested, confirming, onTest, onEnable, onLogout, onRemove, onConfirm, onBack }: {
  server: McpServer; busy: boolean; tested?: string; confirming: boolean
  onTest: () => void; onEnable: () => void; onLogout: () => void; onRemove: () => void; onConfirm: () => void; onBack: () => void
}) {
  const back = useRef<HTMLButtonElement>(null)
  const remove = useRef<HTMLButtonElement>(null)
  const wasConfirming = useRef(false)
  useEffect(() => {
    if (confirming) back.current?.focus()
    else if (wasConfirming.current) remove.current?.focus()
    wasConfirming.current = confirming
  }, [confirming])
  const label = server.name
  return <li className="grid min-w-0 gap-1 px-gutter py-2 odd:bg-stripe" data-server={server.name}>
    <span className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3">
      <strong className="min-w-0 font-mono text-base/[21px] font-normal wrap-anywhere">{server.name}</strong>
      <span className="font-mono text-2xs text-muted tabular-nums wrap-anywhere">{facts(server)}</span>
    </span>
    {(server.env.length > 0 || server.headers.length > 0) && <span className="font-mono text-2xs text-muted wrap-anywhere">
      {server.env.length > 0 && `env: ${server.env.join(', ')}`}{server.env.length > 0 && server.headers.length > 0 && ' · '}{server.headers.length > 0 && `headers: ${server.headers.join(', ')}`}
    </span>}
    {tested && <span role="status" className="font-mono text-2xs wrap-anywhere">{tested}</span>}
    {!server.reserved && <div className="flex flex-wrap items-center gap-1">
      <Button disabled={confirming} busy={busy} aria-label={`test ${label}`} onClick={onTest}>test</Button>
      <Button disabled={confirming} busy={busy} aria-label={`${server.enabled ? 'disable' : 'enable'} ${label}`} onClick={onEnable}>{server.enabled ? 'disable' : 'enable'}</Button>
      {server.oauth && <Button disabled={confirming} busy={busy} aria-label={`sign out of ${label}`} onClick={onLogout}>sign out</Button>}
      <Button ref={remove} className="ghost agent-account-remove ms-auto" disabled={confirming} busy={busy} aria-label={`remove ${label}`} onClick={onRemove}>remove</Button>
    </div>}
    {confirming && <form className="grid gap-2 rounded-panel border border-line-soft p-[8px]" aria-label={`remove ${label}`}
      onSubmit={(event) => { event.preventDefault(); onConfirm() }}
      onKeyDown={(event: KeyboardEvent) => { if (event.key === 'Escape') { event.preventDefault(); onBack() } }}>
      <p className="m-0 wrap-anywhere">remove <strong>{label}</strong> from the engine? its secrets in mcp.env stay.</p>
      <div className="flex flex-wrap items-center gap-1.5"><Button ref={back} onClick={onBack}>back</Button><Button type="submit" className="danger" busy={busy}>confirm removal</Button></div>
    </form>}
  </li>
}

export function AgentTools({ onClose }: { onClose: () => void }) {
  const [state, setState] = useState<{ list?: McpList; error?: true }>({})
  const [attempt, setAttempt] = useState(0)
  const [busy, setBusy] = useState('')
  const [fault, setFault] = useState('')
  const [notice, setNotice] = useState('')
  const [stale, setStale] = useState(false)
  const [adding, setAdding] = useState(false)
  const [confirm, setConfirm] = useState('')
  const [tests, setTests] = useState<Record<string, string>>({})
  const heading = useRef<HTMLHeadingElement>(null)
  const addButton = useRef<HTMLButtonElement>(null)
  useEffect(() => heading.current?.focus({ preventScroll: true }), [])
  useEffect(() => {
    const ctrl = new AbortController()
    void readMcp(ctrl.signal).then((list) => { if (!ctrl.signal.aborted) { setState({ list }); setStale(false) } },
      () => { if (!ctrl.signal.aborted) setState((current) => ({ ...current, error: true })) })
    return () => ctrl.abort()
  }, [attempt])
  const reload = () => { setFault(''); setAttempt((n) => n + 1) }
  const list = state.list

  async function act<T>(key: string, write: (revision: string) => Promise<T>, done: (result: T) => void) {
    if (!list || busy) return false
    setBusy(key)
    setFault('')
    setNotice('')
    try {
      done(await write(list.revision))
      return true
    } catch (cause) {
      if (cause instanceof MainRefusal && cause.code === 'stale_revision') setStale(true)
      else setFault(cause instanceof Error ? cause.message : 'the change was not confirmed. reload the list before retrying.')
      return false
    } finally {
      setBusy('')
    }
  }
  const written = (result: McpList & { restart?: McpRestart }) => {
    setState({ list: { revision: result.revision, servers: result.servers } })
    if (result.restart) setNotice(restartNote(result.restart))
  }

  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-tools-title">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
      <h2 id="agent-tools-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        tools <span className="text-(length:--text-2xs) text-muted">MCP servers</span>
      </h2>
      <div className="flex flex-wrap items-center gap-1">
        <Button ref={addButton} aria-expanded={adding} disabled={!list || stale} onClick={() => setAdding((open) => !open)}>add server</Button>
        <Button busy={!list && !state.error} onClick={reload}>reload</Button>
        <Button onClick={onClose}>back to main agent</Button>
      </div>
    </div>
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="MCP servers" tabIndex={0}>
      <Note className="mx-gutter! my-3! max-w-none! text-xs!">servers the agent engine can use. nm is the agent’s own server and stays as provisioned. a change takes effect in the main agent at its next restart or rebind; new sessions use it at once.</Note>
      {stale && <Note tone="warn" role="alert" className="mx-gutter! my-3! max-w-none! text-xs!">
        <p className="m-0">the server list changed since it loaded. reload it and check before you retry.</p>
        <Button className="mt-1" onClick={reload}>reload list</Button>
      </Note>}
      {fault && <p role="alert" className={`${errorText} px-gutter pb-2`}>{fault}</p>}
      {notice && <p role="status" className="m-0 px-gutter pb-2 font-mono text-2xs wrap-anywhere">{notice}</p>}
      {adding && list && !stale && <AddForm busy={busy === 'add'} onCancel={() => { setAdding(false); addButton.current?.focus() }}
        onAdd={(body) => act('add', (revision) => addMcp(revision, body), (result) => { written(result); setAdding(false); addButton.current?.focus() })} />}
      {state.error && !list ? <StateMessage role="alert" message="cannot load the MCP servers." action={<Button onClick={reload}>retry</Button>} />
        : !list ? <StateMessage message="loading MCP servers…" />
        : !list.servers.length ? <StateMessage message="no MCP servers." />
        : <ol className="m-0 list-none p-0">{list.servers.map((server) => <Row key={server.name} server={server} busy={busy === server.name}
          tested={tests[server.name]} confirming={confirm === server.name}
          onTest={() => void act(server.name, (revision) => testMcp(revision, server.name),
            (result) => setTests((current) => ({ ...current, [server.name]: `test: ${result.status}, ${result.tool_count} tools` })))}
          onEnable={() => void act(server.name, (revision) => enableMcp(revision, server.name, !server.enabled), written)}
          onLogout={() => void act(server.name, (revision) => logoutMcp(revision, server.name), (result) => { written(result); setNotice(`signed out of ${server.name}.`) })}
          onRemove={() => setConfirm(server.name)} onBack={() => setConfirm('')}
          onConfirm={() => void act(server.name, (revision) => removeMcp(revision, server.name), (result) => { setConfirm(''); written(result); heading.current?.focus() })} />)}</ol>}
    </div>
  </section>
}
