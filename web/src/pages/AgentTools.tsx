// NM-260: the engine's MCP servers. Writes are compare-and-set on the list's revision; a stale one asks for a reload.
import { type FormEvent, type KeyboardEvent, useEffect, useRef, useState } from 'react'
import { Button, Checkbox, Input, Note, Segmented, StateMessage } from '../ui'
import { addMcp, enableMcp, logoutMcp, type McpAdd, type McpList, type McpRestart, type McpServer, type McpWrite, MainRefusal, readMcp, removeMcp,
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
function restartNote(verb: string, restart: McpRestart) {
  const count = restart.sessions === 1 ? '1 running session keeps' : `${restart.sessions} running sessions keep`
  return `${verb}. ${restart.sessions ? count : 'no running session keeps'} the old servers until the engine restarts (bin/nm up agent).`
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
  return <form className="grid gap-3 border-b border-line-soft px-gutter py-3" aria-label="add an mcp server" onSubmit={(event) => void submit(event)}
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
      <Checkbox checked={oauth} onCheckedChange={setOauth} label="uses oauth sign-in" />
    </>}
    <label className={field}><span>environment <span className="text-muted">(one per line, references only)</span></span>
      <textarea className={area} name="env" rows={1} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="API_KEY=${LINEAR_API_KEY}" /></label>
    <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">secret values never go in this form, and no tokens in arguments or the url. set a secret on the host with <code>bin/nm agent-mcp-secret NAME</code>, then name it here as <code>{'${NAME}'}</code>.</p>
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
  const label = `server “${server.name}”`
  return <li className="grid min-w-0 gap-1 px-gutter py-2 odd:bg-stripe" data-server={server.name}>
    <span className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3">
      <strong className="min-w-0 font-mono text-base/[21px] font-normal wrap-anywhere">{server.name}</strong>
      <span className="font-mono text-2xs text-muted tabular-nums wrap-anywhere">{facts(server)}</span>
    </span>
    {(server.env.length > 0 || server.headers.length > 0) && <span className="font-mono text-2xs text-muted wrap-anywhere">
      {server.env.length > 0 && `env: ${server.env.join(', ')}`}{server.env.length > 0 && server.headers.length > 0 && ' · '}{server.headers.length > 0 && `headers: ${server.headers.join(', ')}`}
    </span>}
    {tested && <span className="font-mono text-2xs wrap-anywhere">{tested}</span>}
    {!server.reserved && <div className="flex flex-wrap items-center gap-1">
      <Button disabled={confirming} busy={busy} aria-label={`test ${label}`} onClick={onTest}>test</Button>
      <Button disabled={confirming} busy={busy} aria-label={`${server.enabled ? 'disable' : 'enable'} ${label}`} onClick={onEnable}>{server.enabled ? 'disable' : 'enable'}</Button>
      {server.oauth && <Button disabled={confirming} busy={busy} aria-label={`sign out of ${label}`} onClick={onLogout}>sign out</Button>}
      <Button ref={remove} className="ghost agent-account-remove ms-auto" disabled={confirming} busy={busy} aria-label={`remove ${label}`} onClick={onRemove}>remove</Button>
    </div>}
    {confirming && <form className="grid gap-2 rounded-panel border border-line-soft p-[8px]" aria-label={`remove ${label}`}
      onSubmit={(event) => { event.preventDefault(); onConfirm() }}
      onKeyDown={(event: KeyboardEvent) => { if (event.key === 'Escape') { event.preventDefault(); onBack() } }}>
      <p className="m-0 wrap-anywhere">remove <strong>{server.name}</strong> from the engine? its secrets in mcp.env stay.</p>
      <div className="flex flex-wrap items-center gap-1.5"><Button ref={back} aria-label={`back, keep ${label}`} onClick={onBack}>back</Button><Button type="submit" className="danger" busy={busy} aria-label={`confirm removal of ${label}`}>confirm removal</Button></div>
    </form>}
  </li>
}

type Outcome = { about: string; text: string; tone: 'ok' | 'warn' | 'danger'; stale?: true }

export function AgentTools({ onClose }: { onClose: () => void }) {
  // The list stays on screen while it is read again, so a reload keeps the place and any open form.
  const [list, setList] = useState<McpList>()
  const [readFailed, setReadFailed] = useState(false)
  const [reading, setReading] = useState(true)
  const [attempt, setAttempt] = useState(0)
  const [busy, setBusy] = useState('')
  const [outcome, setOutcome] = useState<Outcome>()
  const [adding, setAdding] = useState(false)
  const [confirm, setConfirm] = useState('')
  const [tests, setTests] = useState<Record<string, string>>({})
  const heading = useRef<HTMLHeadingElement>(null)
  const addButton = useRef<HTMLButtonElement>(null)
  const line = useRef<HTMLParagraphElement>(null)
  const home = () => heading.current?.focus({ preventScroll: true })
  useEffect(home, [])
  // The control that held focus can be gone (remove, or the closed form): the report takes focus once it is on screen.
  useEffect(() => { if (outcome) line.current?.focus({ preventScroll: true }) }, [outcome])
  useEffect(() => {
    const ctrl = new AbortController()
    setReading(true)
    void readMcp(ctrl.signal).then((next) => { if (!ctrl.signal.aborted) { setList(next); setReadFailed(false); setReading(false) } },
      () => { if (!ctrl.signal.aborted) { setReadFailed(true); setReading(false) } })
    return () => ctrl.abort()
  }, [attempt])
  // The button that asked for the read goes away or moves, so focus goes to the heading.
  const reload = () => { home(); setOutcome(undefined); setAttempt((n) => n + 1) }

  async function act<T>(key: string, about: string, write: (revision: string) => Promise<T>, done: (result: T) => Outcome | undefined) {
    if (!list || busy) return false
    setBusy(key)
    try {
      setOutcome(done(await write(list.revision)))
      return true
    } catch (cause) {
      setOutcome(cause instanceof MainRefusal && cause.code === 'stale_revision'
        ? { about, tone: 'warn', stale: true, text: 'the server list changed since it loaded. reload it and check before you retry.' }
        : { about, tone: 'danger', text: cause instanceof Error ? cause.message : 'the change was not confirmed. reload the list before retrying.' })
      return false
    } finally {
      setBusy('')
    }
  }
  const saved = (about: string, verb: string) => (result: McpWrite): Outcome => {
    setList({ revision: result.revision, servers: result.servers })
    return { about, tone: 'ok', text: restartNote(verb, result.restart) }
  }
  const quoted = (name: string) => `server “${name}”`

  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-tools-title">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
      <h2 id="agent-tools-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        tools <span className="text-(length:--text-2xs) text-muted">mcp servers</span>
      </h2>
      <div className="flex flex-wrap items-center gap-1">
        <Button ref={addButton} aria-expanded={adding} disabled={!list} onClick={() => setAdding((open) => !open)}>add server</Button>
        <Button busy={reading} onClick={reload}>reload</Button>
        <Button onClick={onClose}>back to main agent</Button>
      </div>
    </div>
    <p ref={line} tabIndex={-1} role={outcome?.tone === 'danger' ? 'alert' : 'status'}
      className={`m-0 flex min-h-target-pointer flex-wrap items-center gap-x-3 gap-y-1 px-gutter font-mono text-xs outline-none focus-visible:focus-indicator empty:hidden ${
        outcome?.tone === 'danger' ? 'text-danger' : outcome?.tone === 'warn' ? 'text-orange' : 'text-muted'}`}>
      {outcome && <span className="min-w-0 wrap-anywhere">{outcome.about}: {outcome.text}</span>}
      {outcome?.stale && <Button onClick={reload}>reload list</Button>}
    </p>
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="mcp servers" tabIndex={0}>
      <Note className="mx-gutter! my-3! max-w-none! text-xs!">servers the agent engine can use. nm is the agent’s own server and stays as provisioned. a change takes effect in the main agent at its next restart or rebind; new sessions use it at once.</Note>
      {readFailed && list && <p role="alert" className={`${errorText} px-gutter pb-2`}>cannot reload the mcp servers. the list below may be out of date.</p>}
      {adding && list && <AddForm busy={busy === 'add'} onCancel={() => { setAdding(false); addButton.current?.focus() }}
        onAdd={(body) => act('add', quoted(body.name), (revision) => addMcp(revision, body), (result) => { setAdding(false); return saved(quoted(body.name), 'added')(result) })} />}
      {readFailed && !list ? <StateMessage role="alert" message="cannot load the mcp servers." action={<Button onClick={reload}>retry</Button>} />
        : !list ? <StateMessage message="loading mcp servers…" />
        : !list.servers.length ? <StateMessage message="no mcp servers." />
        : <ol className="m-0 list-none p-0">{list.servers.map((server) => <Row key={server.name} server={server} busy={busy === server.name}
          tested={tests[server.name]} confirming={confirm === server.name}
          onTest={() => void act(server.name, quoted(server.name), (revision) => testMcp(revision, server.name), (result) => {
            const text = `test: ${result.status}, ${result.tool_count} tools.`
            setTests((current) => ({ ...current, [server.name]: text }))
            return { about: quoted(server.name), tone: 'ok', text }
          })}
          onEnable={() => void act(server.name, quoted(server.name), (revision) => enableMcp(revision, server.name, !server.enabled), saved(quoted(server.name), server.enabled ? 'disabled' : 'enabled'))}
          onLogout={() => void act(server.name, quoted(server.name), (revision) => logoutMcp(revision, server.name), (result) => {
            setList(result)
            return { about: quoted(server.name), tone: 'ok', text: 'signed out.' }
          })}
          onRemove={() => setConfirm(server.name)} onBack={() => setConfirm('')}
          onConfirm={() => void act(server.name, quoted(server.name), (revision) => removeMcp(revision, server.name), (result) => {
            setConfirm('')
            return saved(quoted(server.name), 'removed')(result)
          })} />)}</ol>}
    </div>
  </section>
}
