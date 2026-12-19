// NM-277: what the hosted agent remembers. One searchable list grouped by kind with expandable details,
// plus a secondary pipeline tab for recent updates and the current prompt block.
import { type ReactNode, type RefObject, useEffect, useId, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { Dialog, openDialog } from '../Dialog'
import { Ago } from '../Time'
import { Button, focusLanding, Glyph, Meter, Note, PageHeader, SearchField, Segmented, StateMessage, StatusBadge } from '../ui'
import { useUrlParams } from '../urlParams'
import { useRead } from './AgentHistory'
import {
  changeMemory, MainRefusal, type MemoryEntry, type MemoryEntryDetail, type MemoryOperation, type MemoryOverview,
  type MemoryPrompt, type MemorySource, type MemoryVersion, type MemoryVersionDetail, readMemory, readMemoryEntry,
  readMemoryLog, readMemoryPrompt, readMemoryVersion,
} from './agentMainApi'

type View = 'saved' | 'pipeline'
const views: { value: View; label: string }[] = [
  { value: 'saved', label: 'saved' },
  { value: 'pipeline', label: 'pipeline' },
]

const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''
const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code ? error.message : fallback
const fullQuote = (text: string) => `“${text}”`
const inlineQuote = (text: string) => `“${text.replace(/\s+/g, ' ').trim()}”`
const quote = (text: string) => `“${text.length > 72 ? `${text.slice(0, 72)}…` : text}”`
const kib = (bytes: number) => `${(bytes / 1024).toFixed(1)} KiB`

const rowToggleStyle = `relative -mt-px flex min-h-target-pointer w-full cursor-pointer items-start gap-2.5 border-line-soft bg-canvas px-gutter py-2.5 text-start font-mono text-fg outline-none touch-manipulation max-[700px]:min-h-target-coarse pointer-coarse:min-h-target-coarse [@media(hover:hover)_and_(pointer:fine)]:hover:z-[1] [@media(hover:hover)_and_(pointer:fine)]:hover:border-muted [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover focus-visible:z-[1] focus-visible:border-fg focus-visible:focus-indicator focus-visible:-outline-offset-2 aria-expanded:z-[1] aria-expanded:border-line-strong aria-expanded:bg-selected`

const sectionHeaderStyle = 'sticky top-0 z-[2] flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 border-y border-line-strong bg-toolbar px-gutter py-2'

function overviewErrorText(error: unknown): { message: string; retryable: boolean } {
  const refusal = code(error)
  if (refusal === 'memory_unsupported') {
    return {
      message: 'memory review is not available on this agent engine. update the agent engine to a revision that supports memory review, then reload.',
      retryable: false,
    }
  }
  if (refusal === 'memory_format') {
    return {
      message: 'memory on this host is not set up for entries yet. stop the agent, run bin/nm agent-memory-profile from the deploy checkout, then start the agent again.',
      retryable: true,
    }
  }
  if (refusal === 'memory_no_project') {
    return {
      message: 'the agent has not started a memory workspace yet. send one message to the main agent, then retry.',
      retryable: true,
    }
  }
  if (refusal === 'engine_unavailable') {
    return {
      message: 'cannot reach the agent engine right now. check that the agent is running, then retry.',
      retryable: true,
    }
  }
  if (refusal === 'memory_busy') {
    return {
      message: 'memory is busy right now. wait a moment and retry.',
      retryable: true,
    }
  }
  if (error instanceof MainRefusal && error.code) {
    return { message: `${error.message} try again in a moment.`, retryable: true }
  }
  return {
    message: 'cannot load memory right now. the agent service returned an error; check that it is healthy and retry.',
    retryable: true,
  }
}

function writeErrorText(error: unknown): { text: string; stale: boolean } {
  if (code(error) === 'memory_stale') {
    return {
      stale: true,
      text: 'memory changed since this view was read. read it again, then retry.',
    }
  }
  if (code(error) === 'secret_refused') {
    return {
      stale: false,
      text: 'the engine refused this change because it looks like a secret. nothing was saved.',
    }
  }
  return {
    stale: false,
    text: failure(error, 'the change could not be confirmed. read memory again before retrying.'),
  }
}

// Plain English for engine operation and version records (no `entry-`, `resolve (automatic) 1`, or hashes).
function cleanReason(reason: string): string {
  const trimmed = reason.trim()
  if (!trimmed || /^memory updater$/i.test(trimmed)) return ''
  return trimmed.replace(/^memory updater:\s*/i, '')
}

function versionHeadline(version: MemoryVersion): string {
  const anyAuto = version.operations.some((op) => op.automatic)
  switch (version.kind) {
    case 'schema-profile': return 'memory profile updated'
    case 'entry-create': return anyAuto ? 'saved automatically' : 'saved'
    case 'entry-accept': return 'accepted'
    case 'entry-resolve': return anyAuto ? 'removed automatically' : 'deleted'
    case 'entry-undo': return 'undid a change'
    case 'update': return anyAuto ? 'automatic update' : 'memory update'
    default: return version.kind.replace(/^entry-/, '').replace(/-/g, ' ') || 'memory update'
  }
}

function operationPhrase(op: MemoryOperation): string {
  const n = Math.max(op.entry_ids.length, 1)
  const noun = n === 1 ? 'entry' : 'entries'
  switch (op.type) {
    case 'create': return `added ${n} ${noun}`
    case 'resolve': return op.automatic ? `removed ${n} ${noun}` : `deleted ${n} ${noun}`
    case 'accept': return `accepted ${n} ${noun}`
    case 'undo': return n === 1 ? 'reversed 1 change' : `reversed ${n} changes`
    case 'sync': return cleanReason(op.reason) || 'updated memory layout'
    default: return `${op.type} (${n})`
  }
}

function versionSummary(version: MemoryVersion): string {
  if (!version.operations.length) return ''
  if (version.kind === 'schema-profile') {
    return cleanReason(version.operations[0]?.reason ?? '') || 'updated memory profile'
  }
  const parts = version.operations.map(operationPhrase)
  const reasons = [...new Set(version.operations.map((op) => cleanReason(op.reason)).filter(Boolean))]
  const base = parts.join(', ')
  return reasons.length ? `${base} — ${reasons.join('; ')}` : base
}

function versionEntryIds(version: MemoryVersion): string[] {
  return [...new Set(version.operations.flatMap((op) => op.entry_ids))]
}

function ReadFailure({ error, what, retry, focus }: { error: unknown; what: string; retry: () => void; focus: () => void }) {
  const unsupported = code(error) === 'memory_unsupported'
  const message = unsupported
    ? 'memory review is not available on this agent engine.'
    : failure(error, `cannot load ${what} right now. try again in a moment.`)
  return <StateMessage role="alert" message={message}
    action={unsupported ? undefined : <Button onClick={() => { focus(); retry() }}>retry</Button>} />
}

function Sources({ sources, emptyText = 'saved manually (no conversation source).' }: { sources: MemorySource[]; emptyText?: string }) {
  if (!sources.length) return <p className="m-0 text-xs text-muted">{emptyText}</p>
  return <ul className="m-0 grid list-none gap-1.5 p-0">
    {sources.map((source) => {
      const range = source.seq_start === source.seq_end
        ? `message ${source.seq_start}`
        : `messages ${source.seq_start}–${source.seq_end}`
      return <li key={`${source.session_id}:${source.seq_start}:${source.seq_end}`} className="grid gap-0.5 wrap-anywhere">
        <span className="text-xs text-fg">
          conversation, {range}
          {source.observed_at && <span className="text-muted"> · seen <Ago iso={source.observed_at} /></span>}
        </span>
        <span className="font-mono text-2xs text-muted wrap-anywhere">{source.session_id}</span>
      </li>
    })}
  </ul>
}

// The newest log version that deleted this entry: what the inline delete undo reverses.
async function findDeletionVersion(entryId: string) {
  const log = await readMemoryLog(new AbortController().signal)
  const found = log.find((row) => row.operations.some((op) => op.type === 'resolve' && op.entry_ids.includes(entryId)))
  if (!found) {
    throw new MainRefusal(409, 'memory_rejected', false, 'the delete is no longer in recent updates. undo it from the pipeline tab.')
  }
  return found.version
}

type StatusBanner = { tone: 'good' | 'warn' | 'danger'; text: string; stale?: boolean }

type InlineDeleted = {
  entryId: string
  summary: string
  kindKey: string
  index: number
  revision: string
  undoing: boolean
  error?: { text: string; stale: boolean }
}

type DeleteTarget = { entry: MemoryEntry; kindKey: string; index: number }

function EntryDetail({ entry, focus }: { entry: MemoryEntry; focus: () => void }) {
  const { value, error, retry, cause } = useRead<MemoryEntryDetail>((signal) => readMemoryEntry(entry.id, signal), entry.id)
  if (error) return <ReadFailure error={cause} what="entry details" retry={retry} focus={focus} />
  if (!value) return <p className="m-0 text-xs text-muted">loading details…</p>
  const hasExtraBody = (value.body && value.body !== entry.summary) || value.truncated
  return <div className="grid gap-3">
    {hasExtraBody && <div className="grid gap-1">
      <h4 className="m-0 font-mono text-xs font-medium text-muted">full text</h4>
      <p className="m-0 whitespace-pre-wrap font-mono text-base/[22px] text-fg wrap-anywhere">
        {value.body}{value.truncated && <span className="text-muted"> (shortened by engine)</span>}
      </p>
    </div>}
    <div className="grid gap-1">
      <h4 className="m-0 font-mono text-xs font-medium text-muted">source</h4>
      <Sources sources={value.sources} />
    </div>
    {!!value.versions.length && <div className="grid gap-1">
      <h4 className="m-0 font-mono text-xs font-medium text-muted">history</h4>
      <ol className="m-0 grid list-none gap-1 p-0 text-xs text-muted">
        {value.versions.map((version) => <li key={version.version} className="wrap-anywhere">
          <span className="text-fg">{versionHeadline(version)}</span>
          {version.created_at && <> · <Ago iso={version.created_at} /></>}
          {versionSummary(version) && version.kind === 'update' && <> · {versionSummary(version)}</>}
        </li>)}
      </ol>
    </div>}
  </div>
}

function EntryRow({ entry, kindKey, index, busyId, onAccept, onRequestDelete }: {
  entry: MemoryEntry
  kindKey: string
  index: number
  busyId: string | null
  onAccept: (entry: MemoryEntry) => void
  onRequestDelete: (target: DeleteTarget) => void
}) {
  const [open, setOpen] = useState(false)
  const detailId = useId()
  const toggleRef = useRef<HTMLButtonElement>(null)
  const busy = busyId === entry.id
  const stateLabel = entry.automatic
    ? (entry.accepted ? 'saved automatically · accepted' : 'saved automatically · not yet accepted')
    : 'saved manually'
  return <li className="min-w-0">
    <button ref={toggleRef} type="button" aria-expanded={open} aria-controls={open ? detailId : undefined}
      className={rowToggleStyle} onClick={() => setOpen((shown) => !shown)}>
      <span className={`mt-[4px] flex size-[14px] shrink-0 items-center justify-center text-muted ${open ? 'rotate-90 text-fg' : ''}`} aria-hidden="true">
        <Glyph name="chevron" />
      </span>
      <span className="min-w-0 flex-1 whitespace-pre-wrap text-base/[22px] text-fg wrap-anywhere">
        {entry.summary || <span className="text-muted">(no text)</span>}
      </span>
      {entry.automatic && !entry.accepted && <span className="mt-[2px] shrink-0">
        <StatusBadge tone="neutral">new</StatusBadge>
      </span>}
    </button>
    {open && <div id={detailId} className="grid gap-3 border-x border-b border-line-strong bg-stripe px-gutter py-3 ps-[calc(var(--spacing-gutter)+24px)]">
      <p className="m-0 font-mono text-xs text-muted wrap-anywhere">
        {stateLabel}{entry.updated_at && <> · updated <Ago iso={entry.updated_at} /></>}
      </p>
      <EntryDetail entry={entry} focus={() => toggleRef.current?.focus()} />
      <div className="flex flex-wrap items-center gap-2 pt-1">
        {entry.automatic && !entry.accepted && <Button busy={busy} disabled={!!busyId && !busy}
          aria-label={`accept ${quote(entry.summary)}`} onClick={() => onAccept(entry)}>
          {busy ? 'accepting…' : 'accept'}
        </Button>}
        <Button className="danger" aria-haspopup="dialog" disabled={!!busyId}
          aria-label={`delete ${quote(entry.summary)}`}
          onClick={(event) => openDialog(event, () => onRequestDelete({ entry, kindKey, index }))}>
          delete
        </Button>
      </div>
      <p className="m-0 text-xs text-muted">edit is not available yet; delete it and tell the agent the right fact.</p>
    </div>}
  </li>
}

function InlineDeletedRow({ item, resultRef, onUndo, onDismiss, onReadAgain }: {
  item: InlineDeleted
  resultRef: RefObject<HTMLLIElement | null>
  onUndo: () => void
  onDismiss: () => void
  onReadAgain: () => void
}) {
  return <li ref={resultRef} tabIndex={-1} role={item.error ? 'alert' : 'status'}
    className="relative z-[1] -mt-px flex min-h-target-pointer flex-wrap items-center justify-between gap-x-3 gap-y-2 border border-line-strong bg-stripe px-gutter py-2 font-mono text-xs outline-none focus:focus-indicator focus:-outline-offset-2 max-[700px]:min-h-target-coarse">
    <span className={`min-w-0 flex-1 wrap-anywhere ${item.error ? (item.error.stale ? 'text-orange' : 'text-danger') : 'text-fg'}`}>
      {item.error ? item.error.text : <>deleted {fullQuote(item.summary)}.</>}
    </span>
    <span className="flex shrink-0 flex-wrap items-center gap-2">
      {item.error?.stale ? <Button onClick={onReadAgain}>read again</Button>
        : <Button busy={item.undoing} aria-label={`undo deleting ${quote(item.summary)}`} onClick={onUndo}>
          {item.undoing ? 'undoing…' : 'undo'}
        </Button>}
      <Button className="ghost" aria-label="dismiss deleted notice" disabled={item.undoing} onClick={onDismiss}>dismiss</Button>
    </span>
  </li>
}

// Each line hangs: a wrapped continuation indents past the +/- column, so one line's end stays visible.
function Diff({ text }: { text: string }) {
  return <pre className="m-0 whitespace-pre-wrap border border-line-soft bg-canvas p-2.5 font-mono text-xs/[18px] wrap-anywhere [font-variant-ligatures:none]">
    {text.split('\n').map((line, n) => <span key={n}
      className={`block ps-[2ch] -indent-[2ch] ${line.startsWith('+') && !line.startsWith('+++') ? 'text-positive'
        : line.startsWith('-') && !line.startsWith('---') ? 'text-danger' : line.startsWith('@@') ? 'text-muted' : ''}`}>
      {line || ' '}
    </span>)}
  </pre>
}

function VersionDetail({ version, pending, onRequestUndo, focus }: {
  version: MemoryVersion
  pending: boolean
  onRequestUndo: (version: MemoryVersion) => void
  focus: () => void
}) {
  const { value, error, retry, cause } = useRead<MemoryVersionDetail>((signal) => readMemoryVersion(version.version, signal), version.version)
  const [showDiff, setShowDiff] = useState(false)
  const diffId = useId()
  if (error) return <ReadFailure error={cause} what="this update" retry={retry} focus={focus} />
  if (!value) return <p className="m-0 text-xs text-muted">loading update details…</p>
  return <div className="grid gap-3">
    <div className="grid gap-1">
      <h4 className="m-0 font-mono text-xs font-medium text-muted">source</h4>
      <Sources sources={value.sources} emptyText="manual change (no conversation source)." />
    </div>
    <div className="flex flex-wrap items-center gap-2">
      {value.diff ? <Button aria-expanded={showDiff} aria-controls={showDiff ? diffId : undefined}
        onClick={() => setShowDiff((shown) => !shown)}>
        {showDiff ? 'hide raw diff' : 'show raw diff'}
      </Button> : <span className="text-xs text-muted">no text diff.</span>}
      <Button className="danger" aria-haspopup="dialog" disabled={pending}
        aria-label={`undo ${versionHeadline(version)}`}
        onClick={(event) => openDialog(event, () => onRequestUndo(version))}>
        undo
      </Button>
    </div>
    {showDiff && value.diff && <div id={diffId} className="grid gap-1">
      <Diff text={value.diff} />
      {value.diff_truncated && <p className="m-0 text-xs text-muted">the diff is shortened to 64 KiB by the engine.</p>}
    </div>}
    <p className="m-0 font-mono text-2xs text-muted">change {version.version.slice(0, 8)}</p>
  </div>
}

function VersionRow({ version, entriesById, pending, onRequestUndo }: {
  version: MemoryVersion
  entriesById: Map<string, MemoryEntry>
  pending: boolean
  onRequestUndo: (version: MemoryVersion) => void
}) {
  const [open, setOpen] = useState(false)
  const detailId = useId()
  const toggleRef = useRef<HTMLButtonElement>(null)
  const headline = versionHeadline(version)
  const summary = versionSummary(version)
  const ids = versionEntryIds(version)
  return <li className="min-w-0">
    <button ref={toggleRef} type="button" aria-expanded={open} aria-controls={open ? detailId : undefined}
      className={rowToggleStyle} onClick={() => setOpen((shown) => !shown)}>
      <span className={`mt-[4px] flex size-[14px] shrink-0 items-center justify-center text-muted ${open ? 'rotate-90 text-fg' : ''}`} aria-hidden="true">
        <Glyph name="chevron" />
      </span>
      <span className="grid min-w-0 flex-1 gap-0.5">
        <span className="flex flex-wrap items-baseline gap-x-2.5 gap-y-0.5">
          <span className="text-sm font-medium text-fg">{headline}</span>
          {version.created_at && <span className="text-xs text-muted"><Ago iso={version.created_at} /></span>}
        </span>
        {summary && <span className="text-xs text-muted wrap-anywhere">{summary}</span>}
        {!!ids.length && <span className="text-xs text-fg wrap-anywhere">
          {ids.map((id, i) => {
            const entry = entriesById.get(id)
            return <span key={id}>
              {i > 0 && <span className="text-muted"> · </span>}
              {entry ? inlineQuote(entry.summary) : <span className="text-muted">removed entry <span className="text-2xs">({id})</span></span>}
            </span>
          })}
        </span>}
      </span>
    </button>
    {open && <div id={detailId} className="grid gap-3 border-x border-b border-line-strong bg-stripe px-gutter py-3 ps-[calc(var(--spacing-gutter)+24px)]">
      <VersionDetail version={version} pending={pending} onRequestUndo={onRequestUndo} focus={() => toggleRef.current?.focus()} />
    </div>}
  </li>
}

function PromptSection({ initialOpen, home }: { initialOpen: boolean; home: () => void }) {
  const [attempt, setAttempt] = useState(0)
  const [showBlock, setShowBlock] = useState(initialOpen)
  const blockId = useId()
  const headingId = useId()
  const { value, error, cause } = useRead<MemoryPrompt>(readMemoryPrompt, `prompt-${attempt}`)
  const refresh = <Button onClick={() => { home(); setAttempt((n) => n + 1) }}>read again</Button>
  let content: ReactNode
  if (error) {
    const refusal = code(cause)
    const message = refusal === 'turn_running'
      ? 'the agent is answering a message right now. read again once it is idle.'
      : refusal === 'session_unbound'
        ? 'the main thread has not started an engine session yet. send a message, then read again.'
        : failure(cause, 'cannot read the current prompt block right now.')
    content = <div className="grid gap-2.5 px-gutter py-3">
      <p role={refusal === 'turn_running' || refusal === 'session_unbound' ? undefined : 'alert'} className="m-0 text-sm text-muted wrap-anywhere">{message}</p>
      {refusal !== 'memory_unsupported' && <div>{refresh}</div>}
    </div>
  } else if (!value) {
    content = <p className="m-0 px-gutter py-3 text-xs text-muted">reading the current prompt…</p>
  } else {
    const percent = value.bytes === null ? 0 : Math.round(value.bytes / value.cap * 100)
    content = <div className="grid gap-2.5 px-gutter py-3">
      <p className="m-0 text-xs text-muted wrap-anywhere">
        the memory block included in the agent's current prompt (up to {kib(value.cap)}, refreshed when the session resumes).
      </p>
      {value.block === null ? <>
        <Note className="my-0! max-w-none! text-xs!">no memory block is loaded in the current prompt yet.</Note>
        <div>{refresh}</div>
      </> : <>
        <div className="grid max-w-reading gap-1.5">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 font-mono text-sm tabular-nums">
            <span>{kib(value.bytes ?? 0)} of {kib(value.cap)} ({percent}%)</span>
            <span className="text-xs text-muted">
              {value.last_resume_at ? <>refreshed <Ago iso={value.last_resume_at} /></> : 'not refreshed since restart'}
            </span>
          </div>
          <Meter value={value.bytes ?? 0} max={value.cap} label="memory prompt block size against the 32 KiB cap" />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button aria-expanded={showBlock} aria-controls={showBlock ? blockId : undefined}
            onClick={() => setShowBlock((shown) => !shown)}>
            {showBlock ? 'hide prompt block' : 'show prompt block'}
          </Button>
          {refresh}
        </div>
        {showBlock && <div id={blockId} className="grid gap-1.5">
          <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">session {value.session_id}</p>
          <pre className="m-0 whitespace-pre-wrap border border-line-soft bg-stripe p-3 font-mono text-xs/[18px] wrap-anywhere [font-variant-ligatures:none]">{value.block}</pre>
        </div>}
      </>}
    </div>
  }
  return <section aria-labelledby={headingId}>
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 border-b border-line-strong bg-toolbar px-gutter py-2">
      <h2 id={headingId} className="m-0 font-mono text-sm font-medium text-fg">what the agent sees</h2>
    </div>
    {content}
  </section>
}

function UpdatesSection({ attempt, entriesById, pending, onRequestUndo, home }: {
  attempt: number
  entriesById: Map<string, MemoryEntry>
  pending: boolean
  onRequestUndo: (version: MemoryVersion) => void
  home: () => void
}) {
  const headingId = useId()
  const { latest: versions, error, retry, cause } = useRead<MemoryVersion[]>(readMemoryLog, `log-${attempt}`)
  return <section aria-labelledby={headingId} className="pb-4">
    <div className={sectionHeaderStyle}>
      <h2 id={headingId} className="m-0 font-mono text-sm font-medium text-fg">
        updates {versions && <span className="font-normal text-muted tabular-nums">{versions.length}</span>}
      </h2>
      <span className="min-w-0 text-xs text-muted wrap-anywhere">newest first. undoing reverses one update and records a new undo entry.</span>
    </div>
    {error ? <ReadFailure error={cause} what="recent updates" retry={retry} focus={home} />
      : !versions ? <StateMessage message="loading recent updates…" />
      : !versions.length ? <StateMessage message="no memory updates yet." />
      : <ol className="m-0 list-none p-0">
        {versions.map((version) => <VersionRow key={version.version} version={version} entriesById={entriesById}
          pending={pending} onRequestUndo={onRequestUndo} />)}
      </ol>}
  </section>
}

export function AgentMemory({ onClose: _onClose }: { onClose?: () => void }) {
  const params = useUrlParams()
  const navigate = useNavigate()
  const requested = params.get('memory')
  const view: View = requested === 'pipeline' || requested === 'log' || requested === 'prompt' ? 'pipeline' : 'saved'
  const [attempt, setAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const { value, latest: overview, error, retry, cause } = useRead<MemoryOverview>(readMemory, `memory-${attempt}`)

  const [query, setQuery] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [status, setStatus] = useState<StatusBanner>()
  const [inlineDeleted, setInlineDeleted] = useState<InlineDeleted>()
  const [deleting, setDeleting] = useState<DeleteTarget>()
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [deleteError, setDeleteError] = useState<{ text: string; stale: boolean }>()
  const [undoing, setUndoing] = useState<MemoryVersion>()
  const [undoBusy, setUndoBusy] = useState(false)
  const [undoError, setUndoError] = useState<{ text: string; stale: boolean }>()

  const sectionRef = useRef<HTMLElement>(null)
  const statusRef = useRef<HTMLParagraphElement>(null)
  const inlineResultRef = useRef<HTMLLIElement>(null)
  const deleteCompletedRef = useRef(false)
  const undoCompletedRef = useRef(false)

  const home = () => {
    const h1 = sectionRef.current?.querySelector('h1')
    if (h1) focusLanding(h1)
  }
  useEffect(home, [])

  useEffect(() => {
    if (status) statusRef.current?.focus({ preventScroll: true, focusVisible: true } as FocusOptions)
  }, [status])

  const entriesById = useMemo(() => {
    const map = new Map<string, MemoryEntry>()
    if (!overview) return map
    for (const kind of overview.kinds) for (const entry of kind.entries) map.set(entry.id, entry)
    for (const entry of overview.other) map.set(entry.id, entry)
    return map
  }, [overview])

  const total = useMemo(() => {
    if (!overview) return 0
    const all = [...overview.kinds.flatMap((kind) => kind.entries), ...overview.other]
    return inlineDeleted ? all.filter((entry) => entry.id !== inlineDeleted.entryId).length : all.length
  }, [overview, inlineDeleted])
  const trimmed = query.trim()
  const terms = useMemo(() => trimmed.toLowerCase().split(/\s+/).filter(Boolean), [trimmed])

  const groups = useMemo(() => {
    if (!overview) return []
    const base = [
      ...overview.kinds,
      ...(overview.other.length > 0 || inlineDeleted?.kindKey === 'other'
        ? [{ key: 'other', name: 'Other', description: 'Saved entries not assigned to a kind.', entries: overview.other }]
        : []),
    ].map((kind) => inlineDeleted ? { ...kind, entries: kind.entries.filter((entry) => entry.id !== inlineDeleted.entryId) } : kind)
    if (!terms.length) return base
    return base
      .map((kind) => ({
        ...kind,
        entries: kind.entries.filter((entry) => {
          const hay = entry.summary.toLowerCase()
          return terms.every((term) => hay.includes(term))
        }),
      }))
      .filter((kind) => kind.entries.length > 0 || inlineDeleted?.kindKey === kind.key)
  }, [overview, terms, inlineDeleted])

  const matched = useMemo(() => groups.reduce((sum, kind) => sum + kind.entries.length, 0), [groups])

  const onAccept = async (entry: MemoryEntry) => {
    if (!overview || busyId) return
    setBusyId(entry.id)
    setStatus(undefined)
    try {
      await changeMemory({ op: 'accept', revision: overview.revision, target: entry.id })
      setStatus({ tone: 'good', text: `accepted ${quote(entry.summary)}.` })
      reread()
    } catch (err) {
      const info = writeErrorText(err)
      setStatus({ tone: info.stale ? 'warn' : 'danger', text: info.text, stale: info.stale })
    } finally {
      setBusyId(null)
    }
  }

  const onUndoInlineDelete = async () => {
    if (!inlineDeleted || inlineDeleted.undoing) return
    const target = inlineDeleted
    setInlineDeleted({ ...target, undoing: true, error: undefined })
    try {
      const version = await findDeletionVersion(target.entryId)
      await changeMemory({ op: 'undo', revision: target.revision, target: version })
      setInlineDeleted(undefined)
      setStatus({ tone: 'good', text: `restored ${quote(target.summary)}.` })
      reread()
    } catch (err) {
      const info = writeErrorText(err)
      setInlineDeleted((current) => current && current.entryId === target.entryId
        ? { ...current, undoing: false, error: info }
        : current)
    }
  }

  const switchView = (next: View) => {
    if (next === view) return
    setStatus(undefined)
    navigate(next === 'saved' ? '/agent?memory' : '/agent?memory=pipeline')
  }

  let body: ReactNode
  if (error) {
    const info = overviewErrorText(cause)
    body = <StateMessage role="alert" message={info.message}
      action={info.retryable ? <Button onClick={() => { home(); retry() }}>retry</Button> : undefined} />
  } else if (!overview) {
    body = <StateMessage message="loading memory…" />
  } else if (view === 'pipeline') {
    body = <div className="grid gap-0">
      <PromptSection initialOpen={requested === 'prompt'} home={home} />
      <UpdatesSection attempt={attempt} entriesById={entriesById} pending={undoBusy || !!busyId}
        onRequestUndo={(version) => { undoCompletedRef.current = false; setUndoError(undefined); setUndoing(version) }}
        home={home} />
    </div>
  } else {
    body = <div className="grid gap-0 pb-6">
      {overview.automatic === false && <Note className="mx-gutter! my-3! max-w-none! text-xs!">
        automatic memory is off on this host, so the agent saves nothing on its own yet; existing entries stay.
      </Note>}
      {overview.automatic !== false && total === 0 && <Note className="mx-gutter! my-3! max-w-none! text-xs!">
        {overview.automatic === true
          ? 'nothing is saved yet. as you talk with the agent, it saves facts about you here on this host only.'
          : 'nothing is saved yet. saved facts stay on this host only.'}
      </Note>}
      {trimmed && matched === 0 && !inlineDeleted ? <StateMessage message={`no saved entries match “${trimmed}”.`}
        action={<Button onClick={() => setQuery('')}>clear search</Button>} />
        : groups.map((kind) => {
          const deletedHere = inlineDeleted?.kindKey === kind.key ? inlineDeleted : undefined
          const rows: ReactNode[] = kind.entries.map((entry, idx) =>
            <EntryRow key={entry.id} entry={entry} kindKey={kind.key} index={idx} busyId={busyId}
              onAccept={(row) => void onAccept(row)}
              onRequestDelete={(target) => { deleteCompletedRef.current = false; setDeleteError(undefined); setDeleting(target) }} />)
          if (deletedHere) {
            rows.splice(Math.min(deletedHere.index, rows.length), 0,
              <InlineDeletedRow key="__deleted__" item={deletedHere}
                resultRef={inlineResultRef} onUndo={() => void onUndoInlineDelete()}
                onDismiss={() => { setInlineDeleted(undefined); home() }}
                onReadAgain={() => { setInlineDeleted(undefined); home(); reread() }} />)
          }
          return <section key={kind.key} aria-labelledby={`memory-kind-${kind.key}`}>
            <div className={sectionHeaderStyle}>
              <h2 id={`memory-kind-${kind.key}`} className="m-0 font-mono text-sm font-medium text-fg">
                {kind.name} <span className="font-normal text-muted tabular-nums">{kind.entries.length}</span>
              </h2>
              {kind.description && <span className="min-w-0 text-xs text-muted wrap-anywhere">{kind.description}</span>}
            </div>
            {rows.length > 0 ? <ul className="m-0 list-none p-0">{rows}</ul>
              : <p className="m-0 px-gutter py-2.5 text-xs text-muted">nothing saved.</p>}
          </section>
        })}
    </div>
  }

  return <section ref={sectionRef} className="flex min-h-0 flex-1 flex-col" aria-label="memory">
    <title>memory · main agent · neenmachine</title>
    <div className="mb-2 shrink-0 max-[700px]:px-gutter">
      <PageHeader title="memory" description="what the agent saves about you on this host."
        action={<Button onClick={() => navigate('/agent')}>back to main agent</Button>} />
    </div>
    {overview && !error && <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-line-soft bg-toolbar px-gutter py-1.5">
      <Segmented label="memory view" name="agent-memory-view" value={view} options={views} onChange={switchView} />
      {view === 'saved' && <div className="flex min-w-0 flex-1 flex-wrap items-center justify-end gap-x-3 gap-y-1 max-[700px]:basis-full max-[700px]:justify-start">
        <div className="min-w-0 w-64 max-w-full max-[700px]:flex-1 [&_.search-field]:w-full">
          <SearchField label="search saved memory" placeholder="search memory" value={query} onChange={setQuery} />
        </div>
        <span role="status" aria-live="polite" className="font-mono text-xs text-muted tabular-nums whitespace-nowrap">
          {trimmed ? `${matched} of ${total} ${total === 1 ? 'entry' : 'entries'}` : `${total} saved ${total === 1 ? 'entry' : 'entries'}`}
        </span>
      </div>}
    </div>}
    {status && <p ref={statusRef} tabIndex={-1} role={status.tone === 'danger' ? 'alert' : 'status'}
      className={`m-0 flex min-h-target-pointer shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-line-soft bg-stripe px-gutter py-1.5 font-mono text-xs outline-none focus:focus-indicator focus:-outline-offset-2 ${
        status.tone === 'danger' ? 'text-danger' : status.tone === 'warn' ? 'text-orange' : 'text-fg'}`}>
      <span className="min-w-0 wrap-anywhere">{status.text}</span>
      <span className="flex shrink-0 items-center gap-2">
        {status.stale && <Button onClick={() => { setStatus(undefined); home(); reread() }}>read again</Button>}
        <Button className="ghost" aria-label="dismiss status" onClick={() => { setStatus(undefined); home() }}>dismiss</Button>
      </span>
    </p>}
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={!error && !value}
      aria-label={view === 'pipeline' ? 'memory pipeline' : 'saved memory'} tabIndex={0}>
      {body}
    </div>

    <Dialog open={!!deleting} intent="danger" busy={deleteBusy}
      title="delete this memory?"
      description={deleting && <>
        <p className="whitespace-pre-wrap text-fg wrap-anywhere">{fullQuote(deleting.entry.summary)}</p>
        <p className="text-muted">the agent will stop seeing this fact. you can undo it right after or from the pipeline tab.</p>
      </>}
      finalFocus={(opener) => deleteCompletedRef.current ? false : (opener ?? false)}
      onOpenChange={(open) => { if (!open) { setDeleting(undefined); setDeleteError(undefined) } }}>
      {(cancel, complete) => <>
        {deleteError && <p className="form-error m-0 text-xs text-danger empty:hidden" role="alert">{deleteError.text}</p>}
        <div className="actions flex flex-wrap items-center gap-2">
          {cancel}
          {deleteError?.stale ? <Button onClick={() => complete(() => { home(); reread() })}>read again</Button>
            : <Button className="danger" busy={deleteBusy} failed={!!deleteError} onClick={async () => {
              if (!deleting || !overview || deleteBusy) return
              setDeleteBusy(true)
              setDeleteError(undefined)
              try {
                const { revision } = await changeMemory({ op: 'resolve', revision: overview.revision, target: deleting.entry.id })
                deleteCompletedRef.current = true
                setStatus(undefined)
                setInlineDeleted({
                  entryId: deleting.entry.id,
                  summary: deleting.entry.summary,
                  kindKey: deleting.kindKey,
                  index: deleting.index,
                  revision,
                  undoing: false,
                })
                reread()
                complete(() => {
                  queueMicrotask(() => inlineResultRef.current?.focus({ preventScroll: true, focusVisible: true } as FocusOptions))
                })
              } catch (err) {
                setDeleteError(writeErrorText(err))
              } finally {
                setDeleteBusy(false)
              }
            }}>{deleteBusy ? 'deleting…' : 'delete'}</Button>}
        </div>
      </>}
    </Dialog>

    <Dialog open={!!undoing} intent="danger" busy={undoBusy}
      title={undoing?.kind === 'schema-profile' ? 'undo profile change?' : 'undo this memory update?'}
      description={undoing && (undoing.kind === 'schema-profile'
        ? 'this reverts the messaging memory profile (people, preferences, routines, threads, commitments). undoing adds a new entry to update history.'
        : `this reverses "${versionHeadline(undoing)}"${versionSummary(undoing) ? ` (${versionSummary(undoing)})` : ''}. undoing adds a new entry to update history.`)}
      finalFocus={(opener) => undoCompletedRef.current ? false : (opener ?? false)}
      onOpenChange={(open) => { if (!open) { setUndoing(undefined); setUndoError(undefined) } }}>
      {(cancel, complete) => <>
        {undoError && <p className="form-error m-0 text-xs text-danger empty:hidden" role="alert">{undoError.text}</p>}
        <div className="actions flex flex-wrap items-center gap-2">
          {cancel}
          {undoError?.stale ? <Button onClick={() => complete(() => { home(); reread() })}>read again</Button>
            : <Button className="danger" busy={undoBusy} failed={!!undoError} onClick={async () => {
              if (!undoing || !overview || undoBusy) return
              setUndoBusy(true)
              setUndoError(undefined)
              try {
                await changeMemory({ op: 'undo', revision: overview.revision, target: undoing.version })
                undoCompletedRef.current = true
                reread()
                complete(() => {
                  setStatus({ tone: 'good', text: 'undone. update history has a new undo entry.' })
                })
              } catch (err) {
                setUndoError(writeErrorText(err))
              } finally {
                setUndoBusy(false)
              }
            }}>{undoBusy ? 'undoing…' : 'undo update'}</Button>}
        </div>
      </>}
    </Dialog>
  </section>
}
