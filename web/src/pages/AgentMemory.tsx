// NM-260 R12: what the hosted agent remembers. Entries by kind, the version log with diffs, and the memory block of the
// resident session's prompt. Every write is a compare-and-set on the revision this view read; a stale view reads again.
import { type ReactNode, useEffect, useId, useRef, useState } from 'react'
import { Ago } from '../Time'
import { Button, Meter, Note, Segmented, StateMessage, StatusBadge } from '../ui'
import { useUrlParams } from '../urlParams'
import { useNavigate } from 'react-router'
import { useRead } from './AgentHistory'
import {
  changeMemory, MainRefusal, type MemoryChange, type MemoryEntry, type MemoryEntryDetail, type MemoryOverview, type MemoryPrompt,
  type MemorySource, type MemoryVersion, type MemoryVersionDetail, readMemory, readMemoryEntry, readMemoryLog, readMemoryPrompt,
  readMemoryVersion,
} from './agentMainApi'

type View = 'entries' | 'log' | 'prompt'
const views: { value: View; label: string }[] = [
  { value: 'entries', label: 'entries' }, { value: 'log', label: 'log' }, { value: 'prompt', label: 'what it sees' },
]

// The refusal sentence the server wrote, else a generic one.
const failure = (error: unknown, fallback: string) => error instanceof MainRefusal ? error.message : fallback
const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''

function ReadFailure({ error, what, retry }: { error: unknown; what: string; retry: () => void }) {
  const unsupported = code(error) === 'memory_unsupported'
  return <StateMessage role="alert" message={failure(error, `cannot load ${what}.`)}
    action={unsupported ? undefined : <Button onClick={retry}>retry</Button>} />
}

// One read with its error kept (useRead drops it): memory refusals name why, and the view shows that sentence.
function useMemoryRead<T>(read: (signal: AbortSignal) => Promise<T>, key: string) {
  const error = useRef<unknown>(undefined)
  const state = useRead<T>((signal) => read(signal).catch((cause) => { error.current = cause; throw cause }), key)
  return { ...state, cause: error.current }
}

const sourceText = ({ session_id, seq_start, seq_end }: MemorySource) =>
  `session ${session_id}, messages ${seq_start === seq_end ? seq_start : `${seq_start}–${seq_end}`}`
const versionKind = (kind: string) => kind.replace(/^entry-/, '').replace(/-/g, ' ')
function operationsText(version: MemoryVersion) {
  const counts = new Map<string, number>()
  for (const op of version.operations) {
    const name = `${op.type}${op.automatic ? ' (automatic)' : ''}`
    counts.set(name, (counts.get(name) ?? 0) + Math.max(op.entry_ids.length, 1))
  }
  return [...counts].map(([name, n]) => `${name} ${n}`).join(' · ')
}

// The write the view runs, its outcome, and the one line that reports it. `done` re-reads what the write changed.
function useChange(done: () => void) {
  const [pending, setPending] = useState<string>()
  const [outcome, setOutcome] = useState<{ tone: 'good' | 'warn' | 'danger'; text: string; stale?: true }>()
  const line = useRef<HTMLParagraphElement>(null)
  const run = async (change: MemoryChange, success: string) => {
    if (pending) return
    setPending(change.target)
    setOutcome(undefined)
    try {
      await changeMemory(change)
      setOutcome({ tone: 'good', text: success })
      done()
    } catch (error) {
      const stale = code(error) === 'memory_stale'
      setOutcome({ tone: stale ? 'warn' : 'danger', stale: stale || undefined,
        text: stale ? 'memory changed since this view was read. nothing was changed; read it again, then retry.'
          : code(error) === 'secret_refused' ? 'zeta refused the change because it looks like a secret. nothing was saved.'
          : failure(error, 'the change is not confirmed. read memory again before retrying.') })
    } finally {
      setPending(undefined)
      // The row that held focus can be gone (resolve): the report takes focus.
      requestAnimationFrame(() => line.current?.focus({ preventScroll: true }))
    }
  }
  const report = (reread: () => void) => <p ref={line} tabIndex={-1} role={outcome?.tone === 'danger' ? 'alert' : 'status'}
    className={`m-0 flex min-h-target-pointer flex-wrap items-center gap-x-3 gap-y-1 px-gutter font-mono text-xs outline-none focus-visible:focus-indicator empty:hidden ${
      outcome?.tone === 'danger' ? 'text-danger' : outcome?.tone === 'warn' ? 'text-orange' : 'text-muted'}`}>
    {outcome && <span className="min-w-0 wrap-anywhere">{outcome.text}</span>}
    {outcome?.stale && <Button onClick={() => { setOutcome(undefined); reread() }}>read again</Button>}
  </p>
  return { pending, run, report }
}

function Sources({ sources }: { sources: MemorySource[] }) {
  if (!sources.length) return <p className="m-0 text-2xs text-muted">no transcript source recorded (a manual change).</p>
  return <ul className="m-0 grid list-none gap-0.5 p-0 text-2xs text-muted">{sources.map((source) =>
    <li key={`${source.session_id}:${source.seq_start}:${source.seq_end}`} className="wrap-anywhere">
      from {sourceText(source)}{source.observed_at && <> · seen <Ago iso={source.observed_at} /></>}
    </li>)}</ul>
}

function EntryDetail({ id }: { id: string }) {
  const { value, error, retry, cause } = useMemoryRead<MemoryEntryDetail>((signal) => readMemoryEntry(id, signal), id)
  if (error) return <ReadFailure error={cause} what="this entry" retry={retry} />
  if (!value) return <p className="m-0 text-2xs text-muted">loading…</p>
  return <div className="grid gap-2 border-s border-line-soft ps-3">
    {(value.body !== value.summary || value.truncated) && <p className="m-0 whitespace-pre-wrap font-mono text-sm wrap-anywhere">
      {value.body}{value.truncated && <span className="text-muted"> (shortened)</span>}</p>}
    <Sources sources={value.sources} />
    {!!value.versions.length && <ol className="m-0 grid list-none gap-0.5 p-0 text-2xs text-muted">{value.versions.map((version) =>
      <li key={version.version} className="wrap-anywhere">{versionKind(version.kind)}{version.created_at && <> · <Ago iso={version.created_at} /></>}
        <span className="ms-2 font-mono">{version.version.slice(0, 8)}</span></li>)}</ol>}
  </div>
}

function EntryRow({ entry, revision, change }: { entry: MemoryEntry; revision: string; change: ReturnType<typeof useChange> }) {
  const [open, setOpen] = useState(false)
  const detail = useId()
  const busy = change.pending === entry.id
  return <li className="grid gap-1.5 px-gutter py-2 odd:bg-stripe">
    <p className="m-0 whitespace-pre-wrap font-mono text-sm/[20px] wrap-anywhere">{entry.summary || <span className="text-muted">(no text)</span>}</p>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      {entry.automatic && <StatusBadge tone={entry.accepted ? 'neutral' : 'warn'}>automatic</StatusBadge>}
      {entry.accepted && <StatusBadge tone="good">accepted</StatusBadge>}
      {entry.source_session_id && <span className="min-w-0 wrap-anywhere">session {entry.source_session_id}</span>}
      {entry.updated_at && <span>updated <Ago iso={entry.updated_at} /></span>}
    </div>
    <div className="flex flex-wrap items-center gap-1">
      <Button aria-expanded={open} aria-controls={open ? detail : undefined} onClick={() => setOpen((shown) => !shown)}>{open ? 'hide source' : 'source'}</Button>
      {entry.automatic && !entry.accepted && <Button busy={busy} disabled={!!change.pending && !busy}
        onClick={() => void change.run({ op: 'accept', revision, target: entry.id }, 'accepted. the entry stays until you resolve it.')}>accept</Button>}
      <Button busy={busy} disabled={!!change.pending && !busy} aria-label={`resolve (delete): ${entry.summary.slice(0, 80)}`}
        onClick={() => void change.run({ op: 'resolve', revision, target: entry.id }, 'resolved. undo it from the log if that was a mistake.')}>resolve</Button>
    </div>
    {open && <div id={detail}><EntryDetail id={entry.id} /></div>}
  </li>
}

function KindGroup({ title, description, entries, revision, change }: {
  title: string; description: string; entries: MemoryEntry[]; revision: string; change: ReturnType<typeof useChange>
}) {
  const heading = useId()
  return <section aria-labelledby={heading} className="grid gap-0">
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 bg-toolbar px-gutter py-1.5">
      <h3 id={heading} className="m-0 font-mono text-sm font-medium">{title} <span className="font-normal text-muted tabular-nums">{entries.length}</span></h3>
      {description && <span className="min-w-0 text-2xs text-muted wrap-anywhere">{description}</span>}
    </div>
    {entries.length ? <ul className="m-0 list-none p-0">{entries.map((entry) =>
      <EntryRow key={entry.id} entry={entry} revision={revision} change={change} />)}</ul>
      : <p className="m-0 px-gutter py-2 text-xs text-muted">nothing saved.</p>}
  </section>
}

function Entries({ overview, change }: { overview: MemoryOverview; change: ReturnType<typeof useChange> }) {
  const total = overview.kinds.reduce((sum, kind) => sum + kind.entries.length, overview.other.length)
  return <div className="grid gap-3 pb-4">
    <Note className="mx-gutter! my-2! max-w-none! text-xs!">
      {total ? `${total} saved ${total === 1 ? 'entry' : 'entries'}. ` : 'nothing is saved yet. '}
      the agent saves these on this host only. accept keeps an automatic entry; resolve deletes it (undo from the log).
    </Note>
    {overview.kinds.map((kind) => <KindGroup key={kind.key} title={kind.name} description={kind.description} entries={kind.entries}
      revision={overview.revision} change={change} />)}
    {!!overview.other.length && <KindGroup title="other" description="entries zeta did not name in a kind view."
      entries={overview.other} revision={overview.revision} change={change} />}
  </div>
}

function Diff({ text }: { text: string }) {
  return <pre className="m-0 whitespace-pre-wrap bg-stripe p-2 font-mono text-xs/[18px] wrap-anywhere">{text.split('\n').map((line, n) =>
    <span key={n} className={`block ${line.startsWith('+') && !line.startsWith('+++') ? 'text-positive'
      : line.startsWith('-') && !line.startsWith('---') ? 'text-danger' : line.startsWith('@@') ? 'text-muted' : ''}`}>{line || ' '}</span>)}</pre>
}

function VersionDetail({ id }: { id: string }) {
  const { value, error, retry, cause } = useMemoryRead<MemoryVersionDetail>((signal) => readMemoryVersion(id, signal), id)
  if (error) return <ReadFailure error={cause} what="this version" retry={retry} />
  if (!value) return <p className="m-0 text-2xs text-muted">loading…</p>
  return <div className="grid gap-2">
    <Sources sources={value.sources} />
    {value.diff ? <Diff text={value.diff} /> : <p className="m-0 text-2xs text-muted">no text changed.</p>}
    {value.diff_truncated && <p className="m-0 text-2xs text-muted">the diff is shortened to 64 KiB.</p>}
  </div>
}

function VersionRow({ version, revision, change }: { version: MemoryVersion; revision: string; change: ReturnType<typeof useChange> }) {
  const [open, setOpen] = useState(false)
  const detail = useId()
  const busy = change.pending === version.version
  return <li className="grid gap-1.5 px-gutter py-2 odd:bg-stripe">
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 font-mono text-sm">
      <span>{versionKind(version.kind)}</span>
      {version.created_at && <span className="text-2xs text-muted"><Ago iso={version.created_at} /></span>}
      <span className="text-2xs text-muted">{version.version.slice(0, 8)}</span>
    </div>
    {!!version.operations.length && <p className="m-0 text-2xs text-muted wrap-anywhere">{operationsText(version)}
      {version.operations[0]?.reason && <> · {version.operations[0].reason}</>}</p>}
    <div className="flex flex-wrap items-center gap-1">
      <Button aria-expanded={open} aria-controls={open ? detail : undefined} onClick={() => setOpen((shown) => !shown)}>{open ? 'hide diff' : 'diff'}</Button>
      <Button busy={busy} disabled={!!change.pending && !busy}
        onClick={() => void change.run({ op: 'undo', revision, target: version.version }, 'undone. the log has a new undo version.')}>undo</Button>
    </div>
    {open && <div id={detail}><VersionDetail id={version.version} /></div>}
  </li>
}

function Log({ revision, attempt, change }: { revision: string; attempt: number; change: ReturnType<typeof useChange> }) {
  const { value, error, retry, cause } = useMemoryRead<MemoryVersion[]>(readMemoryLog, `log-${attempt}`)
  if (error) return <ReadFailure error={cause} what="the memory log" retry={retry} />
  if (!value) return <StateMessage message="loading the memory log…" />
  if (!value.length) return <StateMessage message="no memory changes yet." />
  return <div className="grid gap-0 pb-4">
    <Note className="mx-gutter! my-2! max-w-none! text-xs!">newest first. undo reverses one version; it adds a new version and keeps history.</Note>
    <ol className="m-0 list-none p-0">{value.map((version) => <VersionRow key={version.version} version={version} revision={revision} change={change} />)}</ol>
  </div>
}

const kib = (bytes: number) => `${(bytes / 1024).toFixed(1)} KiB`

function Prompt() {
  const [attempt, setAttempt] = useState(0)
  const { value, error, cause } = useMemoryRead<MemoryPrompt>(readMemoryPrompt, `prompt-${attempt}`)
  const again = <Button onClick={() => setAttempt((n) => n + 1)}>read again</Button>
  if (error) {
    return <StateMessage role={code(cause) === 'turn_running' ? undefined : 'alert'} action={again}
      message={code(cause) === 'turn_running' ? 'the agent is running a turn. read again when it is idle.' : failure(cause, 'cannot read the prompt.')} />
  }
  if (!value) return <StateMessage message="reading the resident session…" />
  const percent = value.bytes === null ? 0 : Math.round(value.bytes / value.cap * 100)
  return <div className="grid gap-3 px-gutter py-3 pb-4">
    <p className="m-0 text-xs text-muted wrap-anywhere">the memory block in the system prompt of the resident session ({value.session_id}). zeta projects at
      most {kib(value.cap)} of memory and refreshes it when the session resumes.</p>
    {value.block === null ? <Note className="my-0! max-w-none! text-xs!">this session's prompt has no memory block.</Note> : <>
      <div className="grid gap-1.5">
        <p className="m-0 font-mono text-sm tabular-nums">{kib(value.bytes ?? 0)} of {kib(value.cap)} ({percent}%)</p>
        <Meter value={value.bytes ?? 0} max={value.cap} label="memory block size against the cap" />
      </div>
      <p className="m-0 text-xs text-muted">{value.last_resume_at ? <>last resume <Ago iso={value.last_resume_at} /></> : 'not resumed since the agent service started.'}</p>
      <details className="group grid gap-2">
        <summary className="flex min-h-target-pointer cursor-pointer list-none items-center gap-2 font-mono text-sm outline-none focus-visible:focus-indicator pointer-coarse:min-h-target-coarse [&::-webkit-details-marker]:hidden">
          <span className="group-open:hidden">show the block</span><span className="hidden group-open:inline">hide the block</span>
        </summary>
        <pre className="m-0 whitespace-pre-wrap bg-stripe p-2 font-mono text-xs/[18px] wrap-anywhere">{value.block}</pre>
      </details>
    </>}
    <div>{again}</div>
  </div>
}

export function AgentMemory({ onClose }: { onClose: () => void }) {
  const params = useUrlParams()
  const navigate = useNavigate()
  const requested = params.get('memory')
  const view: View = requested === 'log' || requested === 'prompt' ? requested : 'entries'
  const [attempt, setAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const { value: overview, error, retry, cause } = useMemoryRead<MemoryOverview>(readMemory, `memory-${attempt}`)
  const change = useChange(reread)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => heading.current?.focus({ preventScroll: true }), [])
  let body: ReactNode
  if (view === 'prompt') body = <Prompt />
  else if (error) body = <ReadFailure error={cause} what="memory" retry={retry} />
  else if (!overview) body = <StateMessage message="loading memory…" />
  else body = view === 'log' ? <Log revision={overview.revision} attempt={attempt} change={change} /> : <Entries overview={overview} change={change} />
  return <section className="flex min-h-0 flex-1 flex-col" aria-labelledby="agent-memory-title">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 bg-toolbar px-gutter py-2">
      <h2 id="agent-memory-title" ref={heading} tabIndex={-1} className="m-0 font-mono text-base/[21px] font-normal outline-none focus-visible:focus-indicator focus-visible:outline-offset-3">
        memory {overview?.profile && <span className="text-(length:--text-2xs) text-muted">{overview.profile} profile</span>}
      </h2>
      <Button onClick={onClose}>back to main agent</Button>
    </div>
    <div className="flex min-w-0 flex-wrap items-center gap-2 px-gutter py-1">
      <Segmented label="memory view" name="agent-memory-view" value={view} options={views}
        onChange={(next) => navigate(`/agent?${new URLSearchParams({ memory: next === 'entries' ? '' : next })}`, { replace: true })} />
    </div>
    {view !== 'prompt' && change.report(reread)}
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-label={`memory ${view === 'prompt' ? 'prompt' : view}`} tabIndex={0}>{body}</div>
  </section>
}
