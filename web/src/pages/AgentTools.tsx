// NM-260: the engine's MCP servers. Writes are compare-and-set on the list's revision and run one at a time; a stale one
// asks for a reload. A test does not change the revision, so it runs beside writes and only holds its own row.
import { type FormEvent, type KeyboardEvent, useEffect, useId, useRef, useState } from 'react'
import { Button, Checkbox, Input, Segmented, StateMessage, StatusBadge } from '../ui'
import { addMcp, enableMcp, logoutMcp, type McpAdd, type McpList, type McpRestart, type McpServer, type McpWrite, MainRefusal, readMcp, removeMcp,
  testMcp } from './agentMainApi'
import { type SignIn, SignInPanel, useMcpSignIn } from './AgentToolsSignIn'
import { useOwnedRead, useOwnedWrite } from './agentOutage'
import { usePanelLanding } from './agentPanels'

const errorText = 'm-0 wrap-anywhere text-(length:--text-2xs) text-danger'
const field = 'grid gap-[6px] font-mono text-xs'
const fieldLabel = 'font-mono text-xs'
const checkRow = '[&_label]:inline-flex [&_label]:gap-1.5 [&_label]:font-mono [&_label]:text-xs [&_.choice-box]:w-auto [&_.choice-box]:min-w-0'
const box = 'w-full bg-toolbar!'
const areaBase = `input ${box} box-border field-sizing-content max-h-[160px] resize-none rounded-control border-0 p-[8px] font-mono text-base text-fg placeholder:text-muted outline-none focus-visible:focus-indicator [@media(max-width:700px)]:text-input-touch`
const area = `${areaBase} min-h-target-pointer pointer-coarse:min-h-target-coarse`
// Two lines plus padding so WebKit (without field-sizing: content) never clips the two-line placeholder.
const argsArea = `${areaBase} min-h-[calc(2*var(--text-base--line-height)+16px)] [@media(max-width:700px)]:min-h-[calc(2*var(--text-input-touch--line-height)+16px)]`
// The whole value is one ${NAME} reference to the engine's mcp.env (a header may add "Bearer ").
const ref = String.raw`\$\{[A-Z][A-Z0-9_]{0,127}\}`
const envLine = new RegExp(String.raw`^([A-Za-z_][A-Za-z0-9_]{0,127})=(${ref})$`)
const headerLine = new RegExp(String.raw`^([A-Za-z0-9-]{1,64}):\s*((?:Bearer )?${ref})$`)
const namePattern = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
const unconfirmed = 'the change was not confirmed. reload the list before retrying.'
const panelWrite = 'write'
const testText = (cause: unknown) => cause instanceof MainRefusal ? cause.code === 'stale_revision' ? staleText : `test: ${cause.message}` : 'test: no answer. try again.'
const staleText = 'the server list changed since it loaded. reload it and check before you retry.'
const lockId = 'agent-tools-lock'
const signInLockId = 'agent-tools-sign-in-lock'

const lines = (value: string) => value.split('\n').map((line) => line.trim()).filter(Boolean)
const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`
const quoted = (name: string) => `server “${name}”`

type Field = 'name' | 'command' | 'url' | 'args' | 'headers' | 'env'
class FormError extends Error { constructor(readonly field: Field | undefined, message: string) { super(message) } }

// Each non-blank line is one pair; a refusal names the line as the user sees it in the box.
function pairs(value: string, pattern: RegExp, label: 'env' | 'header') {
  const result: Record<string, string> = {}
  value.split('\n').forEach((raw, index) => {
    const line = raw.trim()
    if (!line) return
    const match = pattern.exec(line)
    if (!match) throw new FormError(label === 'env' ? 'env' : 'headers',
      `${label} line ${index + 1} needs a \${NAME} reference, not a value: ${label === 'env' ? 'KEY=${NAME}' : 'Header: Bearer ${NAME}'}.`)
    result[match[1]] = match[2]
  })
  return result
}

// The server refuses these without echoing the input (mcp_servers.URL_SECRET, URL_FORM); the form says it first.
function urlProblem(value: string) {
  let url: URL
  try { url = new URL(value) } catch { return 'the url needs http or https and a host.' }
  if (!['http:', 'https:'].includes(url.protocol) || !url.hostname) return 'the url needs http or https and a host.'
  if (url.username || url.password || url.search || url.hash)
    return 'the url cannot have a query, fragment, or user name; put a token in a header reference.'
  return ''
}

// A hint, never a block: an argument that looks like a token belongs in mcp.env.
const tokenFlag = /^--?(?:api[-_]?key|key|token|secret|password|pass|auth)(?:=(.+))?$/i
const tokenShape = /^(?:ghp_|gho_|github_pat_|sk-|sk_|xox[abp]-|glpat-|AKIA)|^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_-]{32,}$/
function tokenArgs(value: string) {
  const args = value.split('\n').map((line) => line.trim())
  const found: number[] = []
  args.forEach((arg, index) => {
    if (!arg) return
    const flag = tokenFlag.exec(arg)
    const previous = index > 0 && tokenFlag.test(args[index - 1]) && !tokenFlag.exec(args[index - 1])?.[1]
    if ((flag && flag[1]) || tokenShape.test(arg) || (previous && !arg.startsWith('-') && !arg.includes('${'))) found.push(index + 1)
  })
  return found
}

// zeta does not reconnect a running session's servers: each session in `restart.sessions` keeps the old set until it restarts.
function restartNote(verb: string, restart: McpRestart) {
  const count = restart.sessions === 1 ? '1 running session keeps' : `${restart.sessions} running sessions keep`
  return `${verb}. ${restart.sessions ? count : 'no running session keeps'} the old servers until the engine restarts.`
    + (restart.complete ? '' : ' the session scan was partial.')
}

const broken = new Set(['failed', 'timed-out', 'malformed'])

// The row's metadata line, under its name. zeta's list does not read the credential store (it always reports
// `unauthorized`), so an OAuth row says only that it signs in, and its listed tool count is not a fact: its `test` line
// gives the real one. A failed status is the row's badge, not repeated here.
function facts(server: McpServer) {
  return [server.reserved && 'managed · read-only', server.enabled ? 'enabled' : 'disabled', server.transport === 'streamable-http' ? 'http' : server.transport,
    server.oauth ? 'oauth · tool count after test' : plural(server.tool_count, 'tool'), server.enabled && !server.oauth && !broken.has(server.status) && server.status].filter(Boolean).join(' · ')
}

type Kind = 'command' | 'url'
// `checked`: the form refused it before sending; a refusal the server answered is the write's own outcome.
type FormRefusal = { text: string; field?: Field; stale?: true; checked?: true }
type Add = (body: McpAdd) => Promise<FormRefusal | undefined>

function AddForm({ servers, locked, busy, onAdd, onStart, onCancel, onReload }: {
  servers: McpServer[]; locked: boolean; busy: boolean; onAdd: Add; onStart: () => void; onCancel: () => void; onReload: () => void
}) {
  const id = useId()
  const [kind, setKind] = useState<Kind>('command')
  const [oauth, setOauth] = useState(false)
  const [enabled, setEnabled] = useState(true)
  const [args, setArgs] = useState('')
  const [error, setError] = useState<FormRefusal>()
  const form = useRef<HTMLFormElement>(null)
  const first = useRef<HTMLInputElement>(null)
  const fieldAlert = useRef<HTMLSpanElement>(null)
  const formAlert = useRef<HTMLDivElement>(null)
  const reloadButton = useRef<HTMLButtonElement>(null)
  useEffect(() => first.current?.focus(), [])
  useEffect(() => {
    if (!error) return
    if (error.field) {
      const target = form.current?.elements.namedItem(error.field)
      if (target instanceof HTMLElement) target.focus()
      fieldAlert.current?.scrollIntoView({ block: 'nearest' })
      return
    }
    if (error.stale) reloadButton.current?.focus()
    formAlert.current?.scrollIntoView({ block: 'nearest' })
  }, [error])
  const show = (refusal: FormRefusal) => setError({ ...refusal })
  useOwnedWrite(() => false, { outcome: error?.checked && error.text })
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || locked) return
    onStart()
    const data = new FormData(event.currentTarget)
    const value = (key: string) => String(data.get(key) ?? '').trim()
    try {
      const name = value('name')
      if (!namePattern.test(name)) throw new FormError('name', 'name: 1–64 letters, digits, _ or -, starting with a letter or digit.')
      if (name.toLowerCase() === 'nm') throw new FormError('name', 'nm is the agent’s own server.')
      if (servers.some((server) => server.name === name)) throw new FormError('name', `a server named “${name}” exists.`)
      const env = pairs(String(data.get('env') ?? ''), envLine, 'env')
      const body: McpAdd = { name, oauth: kind === 'url' && oauth, enabled, ...(Object.keys(env).length && { env }) }
      if (kind === 'command') {
        body.command = value('command')
        if (lines(args).length) body.args = lines(args)
      } else {
        body.url = value('url')
        const problem = urlProblem(body.url)
        if (problem) throw new FormError('url', problem)
        const headers = pairs(String(data.get('headers') ?? ''), headerLine, 'header')
        if (Object.keys(headers).length) body.headers = headers
      }
      // The last error keeps its place until the reply, so the buttons below it do not move under a second press.
      const refusal = await onAdd(body)
      if (refusal) show(refusal)
    } catch (cause) {
      show(cause instanceof FormError ? { text: cause.message, field: cause.field, checked: true } : { text: 'cannot add this server.', checked: true })
    }
  }
  const errorId = (name: Field) => `${id}-${name}-error`
  const invalid = (name: Field) => error?.field === name || undefined
  const described = (name: Field, extra?: string) => [extra, error?.field === name && errorId(name)].filter(Boolean).join(' ') || undefined
  const fieldError = (name: Field) => error?.field === name ? <span ref={fieldAlert} id={errorId(name)} className={errorText}>{error.text}</span> : null
  const tokens = kind === 'command' ? tokenArgs(args) : []
  return <form ref={form} className="grid gap-3 border-b border-line-soft px-gutter py-3" aria-label="add an mcp server" onSubmit={(event) => void submit(event)}
    onKeyDown={(event) => { if (event.key === 'Escape' && !event.defaultPrevented) { event.preventDefault(); onCancel() } }}>
    <div className={field}>
      <label htmlFor={`${id}-name`} className={fieldLabel}>name</label>
      <Input id={`${id}-name`} ref={first} className={box} name="name" required maxLength={64} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="e.g. linear" aria-invalid={invalid('name')} aria-describedby={described('name')} />
      {fieldError('name')}
    </div>
    <Segmented label="server kind" name="mcp-kind" value={kind} onChange={(next) => { setKind(next); setError(undefined) }}
      options={[{ value: 'command', label: 'local command' }, { value: 'url', label: 'http url' }]} />
    {kind === 'command' ? <>
      <div className={field}>
        <label htmlFor={`${id}-command`} className={fieldLabel}>command</label>
        <Input id={`${id}-command`} className={box} name="command" required maxLength={1024} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="e.g. npx" aria-invalid={invalid('command')} aria-describedby={described('command')} />
        {fieldError('command')}
      </div>
      <div className={field}>
        <label htmlFor={`${id}-args`} className={fieldLabel}>arguments <span className="text-muted">(one per line)</span></label>
        <textarea id={`${id}-args`} className={argsArea} name="args" rows={2} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="-y&#10;@scope/server" value={args}
          onChange={(event) => setArgs(event.target.value)} aria-invalid={invalid('args')} aria-describedby={described('args', tokens.length ? 'agent-tools-token' : undefined)} />
        {tokens.length > 0 && <span id="agent-tools-token" className="wrap-anywhere text-(length:--text-2xs) text-orange">
          {tokens.length === 1 ? `argument ${tokens[0]} looks` : `arguments ${tokens.join(', ')} look`} like a secret. arguments are stored as plain text: put the value in env as a {'${NAME}'} reference.</span>}
        {fieldError('args')}
      </div>
    </> : <>
      <div className={field}>
        <label htmlFor={`${id}-url`} className={fieldLabel}>url</label>
        <Input id={`${id}-url`} className={box} name="url" type="url" required maxLength={1024} autoComplete="off" spellCheck={false} placeholder="https://example.com/mcp" aria-invalid={invalid('url')} aria-describedby={described('url')} />
        {fieldError('url')}
      </div>
      <div className={field}>
        <label htmlFor={`${id}-headers`} className={fieldLabel}>headers <span className="text-muted">(one per line, references only)</span></label>
        <textarea id={`${id}-headers`} className={area} name="headers" rows={1} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="Authorization: Bearer ${TOKEN_NAME}" aria-invalid={invalid('headers')} aria-describedby={described('headers')} />
        {fieldError('headers')}
      </div>
      <div className={checkRow}><Checkbox checked={oauth} onCheckedChange={setOauth} label="uses oauth sign-in" /></div>
    </>}
    <div className={field}>
      <label htmlFor={`${id}-env`} className={fieldLabel}>environment <span className="text-muted">(one per line, references only)</span></label>
      <textarea id={`${id}-env`} className={area} name="env" rows={1} autoComplete="off" autoCapitalize="none" spellCheck={false} placeholder="API_KEY=${LINEAR_API_KEY}" aria-invalid={invalid('env')} aria-describedby={described('env')} />
      {fieldError('env')}
    </div>
    <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">secret values never go in this form, and no tokens in arguments or the url. set a secret on the host with <code>bin/nm agent-mcp-secret NAME</code>, then name it here as <code>{'${NAME}'}</code>.</p>
    <div className={checkRow}><Checkbox checked={enabled} onCheckedChange={setEnabled} label="enabled" /></div>
    {error && !error.field && <div ref={formAlert} className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <p className={error.stale ? 'm-0 wrap-anywhere text-(length:--text-2xs) text-orange' : errorText}>{error.text}</p>
      {error.stale && <Button ref={reloadButton} onClick={() => { setError(undefined); onReload() }}>reload list</Button>}
    </div>}
    <div className="flex flex-wrap items-center gap-1.5"><Button onClick={onCancel}>cancel</Button>
      <Button type="submit" className="primary min-w-[12ch]" busy={busy || locked} aria-describedby={locked ? lockId : undefined}>add server</Button></div>
  </form>
}

type Test = { text: string; tone: 'ok' | 'danger' }

function Row({ server, busy, locked, testing, tested, confirming, signIn, onTest, onEnable, onSignIn, onLogout, onRemove, onConfirm, onBack }: {
  server: McpServer; busy: boolean; locked: boolean; testing: boolean; tested?: Test; confirming: boolean; signIn: SignIn
  onTest: () => void; onEnable: () => void; onSignIn: () => void; onLogout: () => void; onRemove: () => void; onConfirm: () => void; onBack: () => void
}) {
  const back = useRef<HTMLButtonElement>(null)
  const remove = useRef<HTMLButtonElement>(null)
  const wasConfirming = useRef(false)
  useEffect(() => {
    if (confirming) back.current?.focus()
    else if (wasConfirming.current && remove.current?.isConnected) remove.current.focus()
    wasConfirming.current = confirming
  }, [confirming])
  const label = quoted(server.name)
  // A write waits while another runs (one revision); `busy` is this row's own action.
  const hold = { busy: busy || locked, 'aria-describedby': locked && !busy ? lockId : undefined }
  // One sign-in at a time: its panel sits in its own row, so no other row's controls move.
  const own = signIn.attempt?.name === server.name
  const refusedId = useId()
  return <li className="grid min-w-0 gap-1 px-gutter py-2 odd:bg-stripe outline-none focus-visible:focus-indicator" data-server={server.name} tabIndex={-1}>
    <span className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3">
      <strong className={`min-w-0 font-mono text-base/[21px] font-normal wrap-anywhere ${server.enabled ? '' : 'text-muted'}`}>{server.name}</strong>
      {server.enabled && broken.has(server.status) && <StatusBadge tone="bad">{server.status}</StatusBadge>}
    </span>
    <span className="font-mono text-2xs text-muted tabular-nums wrap-anywhere">{facts(server)}</span>
    {(server.env.length > 0 || server.headers.length > 0) && <span className="font-mono text-2xs text-muted wrap-anywhere">
      {[server.env.length > 0 && `env: ${server.env.join(', ')}`, server.headers.length > 0 && `headers: ${server.headers.join(', ')}`].filter(Boolean).join(' · ')}</span>}
    {/* The test's progress and result are announced here; a refused test is the surface's alert, so the row keeps its
        reason as plain text that describes the test button. */}
    {!server.reserved && <span role="status" className={`font-mono text-2xs wrap-anywhere empty:hidden ${testing ? 'text-muted' : ''}`}>
      {testing ? `testing “${server.name}”…` : tested?.tone !== 'danger' && tested?.text}</span>}
    {!server.reserved && !testing && tested?.tone === 'danger' && <span id={refusedId} className="font-mono text-2xs text-danger wrap-anywhere">{tested.text}</span>}
    {!server.reserved && <div className="flex flex-wrap items-center gap-1">
      <Button disabled={confirming} busy={testing || busy} aria-label={`test ${label}`}
        aria-describedby={!testing && tested?.tone === 'danger' ? refusedId : undefined} onClick={onTest}>test</Button>
      <Button disabled={confirming} {...hold} busy={hold.busy || testing} aria-label={`${server.enabled ? 'disable' : 'enable'} ${label}`} onClick={onEnable}>{server.enabled ? 'disable' : 'enable'}</Button>
      {/* zeta's list does not read the credential store, so `auth` cannot tell signed in from signed out: offer both. */}
      {server.oauth && <Button disabled={confirming || (signIn.active && !own)} {...hold} busy={hold.busy || (own && (signIn.active || signIn.busy))} aria-label={`sign in to ${label}`}
        aria-describedby={hold['aria-describedby'] ?? (signIn.active && !own ? signInLockId : undefined)} onClick={onSignIn}>sign in</Button>}
      {server.oauth && <Button disabled={confirming || (own && signIn.active)} {...hold} busy={hold.busy || testing} aria-label={`sign out of ${label}`} onClick={onLogout}>sign out</Button>}
      <Button ref={remove} className="ghost agent-account-remove ms-auto" disabled={confirming} busy={busy || testing} aria-label={`remove ${label}`} onClick={onRemove}>remove</Button>
    </div>}
    {own && <SignInPanel signIn={signIn} />}
    {confirming && <form className="grid gap-2 rounded-panel border border-line-soft p-[8px]" aria-label={`remove ${label}`}
      onSubmit={(event) => { event.preventDefault(); onConfirm() }}
      onKeyDown={(event: KeyboardEvent) => { if (event.key === 'Escape') { event.preventDefault(); onBack() } }}>
      <p className="m-0 wrap-anywhere">remove <strong>{server.name}</strong> from the engine? its secrets in mcp.env stay.</p>
      <div className="flex flex-wrap items-center gap-1.5"><Button ref={back} aria-label={`back, keep ${label}`} onClick={onBack}>back</Button>
        <Button type="submit" className="danger" {...hold} aria-label={`confirm removal of ${label}`}>confirm removal</Button></div>
    </form>}
  </li>
}

type Outcome = { about: string; text: string; tone: 'ok' | 'warn' | 'danger'; stale?: true; code?: string }

export function AgentTools({ onClose }: { onClose: () => void }) {
  // The list stays on screen while it is read again, so a reload keeps the place and any open form.
  const [list, setList] = useState<McpList>()
  const [writing, setWriting] = useState<{ target: string; about: string }>()
  const [testing, setTesting] = useState<ReadonlySet<string>>(new Set())
  const [outcome, setOutcome] = useState<Outcome>()
  const [adding, setAdding] = useState(false)
  const [confirm, setConfirm] = useState('')
  const [tests, setTests] = useState<Record<string, Test>>({})
  const [added, setAdded] = useState('')
  const section = useRef<HTMLElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const addButton = useRef<HTMLButtonElement>(null)
  const line = useRef<HTMLParagraphElement>(null)
  // The control that started the write; the report takes focus only if focus is still there or was lost with it.
  const origin = useRef<Element | null>(null)
  const writeLock = useRef(false)
  const running = useRef(new Set<string>())
  const home = () => heading.current?.focus({ preventScroll: true })
  const forget = (name: string) => setTests((current) => { const next = { ...current }; delete next[name]; return next })
  usePanelLanding(home)
  // The list read, with its own failure and retry (it reads only the list again). Every write outcome, and each
  // server's test, registers through `writes`: refused, stale, or unanswered, each is on the surface's alert, and its
  // reason stays as plain text where it happened.
  const listRead = useOwnedRead<McpList>(() => list ? 'cannot reload the mcp servers. the list below may be out of date.' : 'cannot load the mcp servers.')
  const writes = useOwnedWrite()
  const { run: runList } = listRead
  const readList = () => void runList(readMcp, { value: (next) => { setList(next); setTests({}); writes.clear() } })
  // Clears the panel's outcome line and its registration.
  const dismiss = () => { setOutcome(undefined); writes.clear(panelWrite) }
  useEffect(() => {
    const active = document.activeElement
    if (outcome && (active === origin.current || !active || active === document.body)) line.current?.focus({ preventScroll: true })
  }, [outcome])
  // A new server is shown and takes focus, so the user sees where it landed.
  useEffect(() => {
    if (!added) return
    const row = section.current?.querySelector<HTMLElement>(`li[data-server="${CSS.escape(added)}"]`)
    if (row) { row.scrollIntoView({ block: 'nearest' }); row.focus({ preventScroll: true }) }
    setAdded('')
  }, [added, list])
  useEffect(readList, [])
  // Focus goes back to what the reload was for: the open confirmation or form, else the heading.
  const reload = () => {
    const open = section.current?.querySelector<HTMLElement>('li form button[type=submit], form[aria-label="add an mcp server"] button[type=submit]')
    if (open) open.focus(); else home()
    dismiss()
    readList()
  }
  const closeForm = () => { setAdding(false); addButton.current?.focus() }

  // A refusal is the server's own lowercase text; anything else (a 500, a lost connection) may or may not have happened.
  const refusal = (cause: unknown): Omit<Outcome, 'about'> => cause instanceof MainRefusal && cause.code === 'stale_revision'
    ? { tone: 'warn', stale: true, text: staleText }
    : { tone: 'danger', text: cause instanceof MainRefusal ? cause.message : unconfirmed, code: cause instanceof MainRefusal ? cause.code : undefined }

  // A panel write's failure on the surface: what it was about, and why (refused, stale, or unanswered).
  const refused = (about: string) => (cause: unknown) => `${about}: ${refusal(cause).text}`
  // One compare-and-set write (`send` runs it through `writes`): it returns the failure for the caller to show, or
  // nothing once `done` ran.
  async function write<T>(target: string, about: string, send: (revision: string) => Promise<T>, done: (result: T) => void) {
    if (!list || writeLock.current) return undefined
    writeLock.current = true
    origin.current = document.activeElement
    setOutcome(undefined)
    setWriting({ target, about })
    const revision = list.revision
    try {
      done(await send(revision))
      return undefined
    } catch (cause) {
      return { about, ...refusal(cause) }
    } finally {
      writeLock.current = false
      setWriting(undefined)
    }
  }
  const saved = (name: string, verb: string) => (result: McpWrite) => {
    setList({ revision: result.revision, servers: result.servers })
    forget(name)
    setOutcome({ about: quoted(name), tone: 'ok', text: restartNote(verb, result.restart) })
  }
  const change = (name: string, verb: string, send: (revision: string) => Promise<McpWrite>, after?: () => void) =>
    void write(name, quoted(name), send, (result) => { after?.(); saved(name, verb)(result) }).then((failed) => { if (failed) setOutcome(failed) })

  async function test(name: string) {
    if (!list || running.current.has(name)) return
    running.current.add(name)
    dismiss()
    setTesting((current) => new Set(current).add(name))
    forget(name)
    const revision = list.revision
    try {
      const result = await writes.run(() => testMcp(revision, name), (cause) => `${quoted(name)}: ${testText(cause)}`, `test:${name}`)
      setTests((current) => ({ ...current, [name]: { tone: 'ok', text: `test: ${result.status}, ${plural(result.tool_count, 'tool')}.` } }))
    } catch (cause) {
      const failed = refusal(cause)
      // A test never takes focus: the stale report is announced where it is.
      if (failed.stale) { origin.current = null; setOutcome({ about: quoted(name), ...failed }) }
      else setTests((current) => ({ ...current, [name]: { tone: 'danger', text: testText(cause) } }))
    } finally {
      running.current.delete(name)
      setTesting((current) => { const next = new Set(current); next.delete(name); return next })
    }
  }

  const add: Add = async (body) => {
    const failed = await write('add', quoted(body.name), (revision) => writes.run(() => addMcp(revision, body), refused(quoted(body.name)), panelWrite), (result) => {
      saved(body.name, 'added')(result)
      setAdding(false)
      setAdded(body.name)
    })
    if (!failed) return undefined
    return { text: failed.text, stale: failed.stale, field: failed.code === 'exists' ? 'name' : failed.code === 'invalid' && failed.text.startsWith('the url') ? 'url' : undefined }
  }

  const locked = Boolean(writing)
  // A finished sign-in changes the row's auth: read the list again where it is, without moving focus.
  const signIn = useMcpSignIn(readList)
  return <section ref={section} className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-tools-title">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
      <h2 id="agent-tools-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        tools
      </h2>
      <div className="flex flex-wrap items-center gap-1">
        <Button ref={addButton} aria-expanded={adding} disabled={!list} onClick={() => { if (adding) closeForm(); else { dismiss(); setAdding(true) } }}>add server</Button>
        <Button busy={listRead.reading || !list && !listRead.failed} onClick={reload}>reload</Button>
        <Button onClick={onClose}>back to main agent</Button>
      </div>
    </div>
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label="mcp servers" tabIndex={0}>
      {adding && list && <AddForm servers={list.servers} locked={locked && writing?.target !== 'add'} busy={writing?.target === 'add'} onAdd={add} onStart={dismiss} onCancel={closeForm} onReload={reload} />}
      {listRead.failed && !list ? null
        : !list ? <StateMessage message="loading mcp servers…" />
        : !list.servers.length ? <StateMessage message="no mcp servers." />
        : <ol className="m-0 list-none p-0">{list.servers.map((server) => <Row key={server.name} server={server} busy={writing?.target === server.name}
          locked={locked && writing?.target !== server.name} testing={testing.has(server.name)} tested={tests[server.name]} confirming={confirm === server.name}
          signIn={signIn} onSignIn={() => signIn.start(server.name, list.revision)}
          onTest={() => void test(server.name)}
          onEnable={() => { signIn.clear(server.name); change(server.name, server.enabled ? 'disabled' : 'enabled', (revision) => writes.run(() => enableMcp(revision, server.name, !server.enabled), refused(quoted(server.name)), panelWrite)) }}
          onLogout={() => { signIn.clear(server.name); void write(server.name, quoted(server.name), (revision) => writes.run(() => logoutMcp(revision, server.name), refused(quoted(server.name)), panelWrite), (result) => {
            setList(result)
            forget(server.name)
            setOutcome({ about: quoted(server.name), tone: 'ok', text: 'signed out.' })
          }).then((failed) => { if (failed) setOutcome(failed) }) }}
          onRemove={() => { dismiss(); setConfirm(server.name) }} onBack={() => setConfirm('')}
          onConfirm={() => { signIn.clear(server.name); change(server.name, 'removed', (revision) => writes.run(() => removeMcp(revision, server.name), refused(quoted(server.name)), panelWrite), () => setConfirm('')) }} />)}</ol>}
      {signIn.active && <span id={signInLockId} hidden>another sign-in is in progress.</span>}
    </div>
    {/* Below the list, so a report never moves the rows; it clears when the next change starts. */}
    <p ref={line} tabIndex={-1} role={outcome?.tone === 'danger' ? undefined : 'status'}
      className={`m-0 flex min-h-target-pointer flex-wrap items-center gap-x-3 gap-y-1 border-t border-line-soft px-gutter py-1 font-mono text-xs outline-none focus-visible:focus-indicator empty:hidden ${
        outcome?.tone === 'danger' ? 'text-danger' : outcome?.tone === 'warn' ? 'text-orange' : 'text-muted'}`}>
      {writing ? <span id={lockId} className="min-w-0 wrap-anywhere">{writing.about}: saving… other changes wait until it ends.</span>
        : outcome && <span className="min-w-0 wrap-anywhere">{outcome.about}: {outcome.text}</span>}
      {!writing && outcome?.stale && <Button onClick={reload}>reload list</Button>}
    </p>
  </section>
}
