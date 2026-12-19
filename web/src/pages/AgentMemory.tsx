// NM-277 + NM-280: what the hosted agent remembers. One searchable list grouped by real kind
// with expandable details, inline edit (with pending-entry save-and-accept and CAS conflict recovery),
// per-kind add, plus a secondary pipeline tab for recent updates and the current prompt block.
import { type KeyboardEvent, type ReactNode, type RefObject, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { useNavigate, useNavigationType } from 'react-router'
import { Dialog, openDialog } from '../Dialog'
import { Ago } from '../Time'
import { Button, composing, focusLanding, Glyph, Meter, Note, PageHeader, SearchField, Segmented, StateMessage } from '../ui'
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

const MAX_CONTENT_BYTES = 4 * 1024
const MAX_SEEN_SUMMARIES = 500
const DIFF_PREFETCH_LIMIT = 6

const messagingDescriptions: Record<string, string> = {
  people: 'Stable facts needed to identify or understand people.',
  preferences: 'Stated likes, dislikes, communication preferences, and corrections.',
  routines: 'Repeated schedules and habits.',
  threads: 'Open conversation topics and follow-ups.',
  commitments: 'Promises, requests, deadlines, and obligations until completed.',
}

// Bounded session cache of entry summaries so pipeline rows can name deleted entries by text.
const seenSummaries = new Map<string, string>()

function rememberSummary(id: string, summary: string) {
  const cleaned = summary.trim()
  if (!cleaned) return
  seenSummaries.delete(id)
  seenSummaries.set(id, cleaned)
  while (seenSummaries.size > MAX_SEEN_SUMMARIES) {
    const oldest = seenSummaries.keys().next().value
    if (oldest === undefined) break
    seenSummaries.delete(oldest)
  }
}

const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''
const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code ? error.message : fallback
const fullQuote = (text: string) => `“${text}”`
const inlineQuote = (text: string) => `“${text.replace(/\s+/g, ' ').trim()}”`
const quote = (text: string) => `“${text.length > 72 ? `${text.slice(0, 72)}…` : text}”`
const endSentence = (quoted: string) => /[.!?…]”$/.test(quoted) ? quoted : `${quoted}.`
const kib = (bytes: number) => `${(bytes / 1024).toFixed(1)} KiB`
const normalizeContent = (text: string) => text.replace(/\r\n/g, '\n').replace(/\r/g, '\n')
const utf8Bytes = (text: string) => new TextEncoder().encode(text).length

function validateDraft(draft: string): { ok: true; text: string } | { ok: false; error: string } {
  const text = normalizeContent(draft)
  if (!text.trim()) return { ok: false, error: 'memory text cannot be blank.' }
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i)
    if (ch < 32 && ch !== 10 && ch !== 9) {
      return { ok: false, error: 'memory text contains unsupported control characters.' }
    }
  }
  if (utf8Bytes(text) > MAX_CONTENT_BYTES) {
    return { ok: false, error: 'memory text is too long (limit is 4,096 bytes). shorten it and try again.' }
  }
  return { ok: true, text }
}

const rowToggleStyle = `relative -mt-px flex min-h-target-pointer w-full scroll-mt-[60px] max-[700px]:scroll-mt-16 cursor-pointer items-start gap-2.5 border-line-soft bg-canvas px-gutter py-2.5 text-start font-mono text-fg outline-none touch-manipulation max-[700px]:min-h-target-coarse pointer-coarse:min-h-target-coarse [@media(hover:hover)_and_(pointer:fine)]:hover:z-[1] [@media(hover:hover)_and_(pointer:fine)]:hover:border-muted [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover focus-visible:z-[1] focus-visible:border-fg focus-visible:focus-indicator focus-visible:-outline-offset-2 aria-expanded:z-[1] aria-expanded:border-line-strong aria-expanded:bg-selected`

const sectionHeaderStyle = 'sticky top-0 z-[2] flex min-w-0 items-center gap-x-3 gap-y-1 border-y border-line-strong bg-toolbar px-gutter py-1.5'

const editorTextareaStyle = 'box-border block w-full min-w-0 resize-y border border-line-strong bg-canvas px-2.5 py-2 font-mono text-base/[22px] text-fg outline-none placeholder:text-muted focus-visible:border-fg focus-visible:focus-indicator max-[700px]:text-input-touch pointer-coarse:text-input-touch'

const actionButtonStyle = 'scroll-mt-[60px] max-[700px]:scroll-mt-16 max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse'

type WriteError = { text: string; stale: boolean; reread: boolean }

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

function writeErrorText(error: unknown): WriteError {
  const refusal = code(error)
  if (refusal === 'memory_stale') {
    return {
      stale: true,
      reread: true,
      text: 'memory changed since you opened it. read it again, then retry.',
    }
  }
  if (refusal === 'secret_refused') {
    return {
      stale: false,
      reread: false,
      text: 'the engine refused this text because it looks like a secret. nothing was saved.',
    }
  }
  if (refusal === 'content_blank') {
    return { stale: false, reread: false, text: 'memory text cannot be blank.' }
  }
  if (refusal === 'content_too_long') {
    return { stale: false, reread: false, text: 'memory text is too long (limit is 4,096 bytes). shorten it and try again.' }
  }
  if (refusal === 'invalid_kind') {
    return { stale: false, reread: true, text: 'that memory kind is no longer available. read memory again and retry.' }
  }
  if (refusal === 'memory_rejected') {
    return { stale: false, reread: true, text: 'this entry or change is no longer available. read memory again.' }
  }
  if (refusal === 'memory_busy') {
    return { stale: false, reread: false, text: 'memory is busy right now. wait a moment and try again.' }
  }
  if (refusal === 'engine_unavailable') {
    return { stale: false, reread: false, text: 'cannot reach the agent engine right now. nothing was saved.' }
  }
  if (refusal === 'invalid') {
    return { stale: false, reread: false, text: 'the engine refused this change. check that the text is not blank and try again.' }
  }
  if (error instanceof MainRefusal && error.code) {
    return { stale: false, reread: false, text: error.message }
  }
  return {
    stale: false,
    reread: true,
    text: 'the change could not be confirmed. read memory again before retrying.',
  }
}

// Plain English for engine operation and version records (no `entry-`, `resolve (automatic) 1`, or hashes).
function cleanReason(reason: string): string {
  const trimmed = reason.trim()
  if (!trimmed || /^memory updater$/i.test(trimmed) || /^(new|refined) memory entry$/i.test(trimmed)) return ''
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
    case 'entry-update': {
      if (anyAuto) return 'automatic update'
      const types = new Set(version.operations.map((op) => op.type))
      if (types.size === 1 && types.has('add')) return 'added'
      if (types.size === 1 && types.has('update')) return 'edited'
      return 'memory update'
    }
    case 'update': return anyAuto ? 'automatic update' : 'memory update'
    default: return version.kind.replace(/^entry-/, '').replace(/-/g, ' ') || 'memory update'
  }
}

function operationPhrase(op: MemoryOperation): string {
  const n = Math.max(op.entry_ids.length, 1)
  const noun = n === 1 ? 'entry' : 'entries'
  switch (op.type) {
    case 'create':
    case 'add': return `added ${n} ${noun}`
    case 'update': return `edited ${n} ${noun}`
    case 'resolve': return op.automatic ? `removed ${n} ${noun}` : `deleted ${n} ${noun}`
    case 'accept': return `accepted ${n} ${noun}`
    case 'undo': return n === 1 ? 'reversed 1 change' : `reversed ${n} changes`
    case 'sync': return cleanReason(op.reason) || 'updated memory layout'
    default: return `${op.type} (${n})`
  }
}

function opChangeLabel(op: MemoryOperation): string {
  switch (op.type) {
    case 'create':
    case 'add': return 'added'
    case 'update': return 'edited'
    case 'resolve': return op.automatic ? 'removed' : 'deleted'
    case 'accept': return 'accepted'
    case 'undo': return 'undid'
    default: return op.type
  }
}

const singleActionKinds = new Set(['entry-create', 'entry-accept', 'entry-resolve', 'entry-undo', 'entry-update'])

function versionSummary(version: MemoryVersion): string {
  if (!version.operations.length) return ''
  if (version.kind === 'schema-profile') {
    return cleanReason(version.operations[0]?.reason ?? '') || 'updated memory profile'
  }
  const reasons = [...new Set(version.operations.map((op) => cleanReason(op.reason)).filter(Boolean))]
  // Avoid repeating the headline (e.g. "deleted · deleted 1 entry") for single-operation entry records.
  if (version.operations.length === 1 && singleActionKinds.has(version.kind)) {
    const count = version.operations[0].entry_ids.length
    const countPart = count > 1 ? `${count} entries` : ''
    if (countPart && reasons.length) return `${countPart} — ${reasons.join('; ')}`
    return countPart || reasons.join('; ')
  }
  const parts = version.operations.map(operationPhrase)
  const base = parts.join(', ')
  return reasons.length ? `${base} — ${reasons.join('; ')}` : base
}

type ChangeGroup = { label: string; ids: string[] }

function versionChangeGroups(version: MemoryVersion): ChangeGroup[] {
  const byLabel = new Map<string, string[]>()
  for (const op of version.operations) {
    if (!op.entry_ids.length) continue
    const label = opChangeLabel(op)
    const list = byLabel.get(label) ?? []
    for (const id of op.entry_ids) {
      if (!list.includes(id)) list.push(id)
    }
    byLabel.set(label, list)
  }
  return [...byLabel.entries()].map(([label, ids]) => ({ label, ids }))
}

// Parse removed/added entry text from zeta's unified diff so deleted rows stay named after reload.
const renderedDiffLine = /^[+-]\s*-\s+`([A-Za-z0-9_-]{1,128})`\s+\([^)]*\)\s+(.+)$/

function extractNamesFromDiff(diff: string, version: MemoryVersion): [string, string][] {
  if (!diff) return []
  const found = new Map<string, string>()
  const lines = diff.split('\n')
  for (const line of lines) {
    const match = renderedDiffLine.exec(line)
    if (match) found.set(match[1], match[2].trim())
  }
  // Fallback for simplified diffs without `- \`id\` (date)` lines: match a single removed entry.
  const removedIds = [...new Set(
    version.operations
      .filter((op) => op.type === 'resolve')
      .flatMap((op) => op.entry_ids)
      .filter((id) => !found.has(id)),
  )]
  if (removedIds.length === 1) {
    for (const line of lines) {
      if (!line.startsWith('-') || line.startsWith('---')) continue
      const text = line.slice(1).replace(/^\s*-\s+/, '').trim()
      if (!text || text.startsWith('#') || text === '_None._') continue
      found.set(removedIds[0], text)
      break
    }
  }
  return [...found.entries()]
}

function EntryName({ id, entriesById }: { id: string; entriesById: Map<string, MemoryEntry> }) {
  const entry = entriesById.get(id)
  if (entry) return <>{inlineQuote(entry.summary)}</>
  const cached = seenSummaries.get(id)
  if (cached) return <>{inlineQuote(cached)} <span className="text-muted">(deleted)</span></>
  return <span className="text-muted">an entry that is no longer saved</span>
}

function VersionEntries({ version, entriesById }: { version: MemoryVersion; entriesById: Map<string, MemoryEntry> }) {
  const groups = versionChangeGroups(version)
  if (!groups.length) return null
  const multi = groups.length > 1
  return <span className={multi ? 'grid gap-0.5 text-sm text-fg wrap-anywhere' : 'text-sm text-fg wrap-anywhere'}>
    {groups.map((group) => <span key={group.label} className={multi ? 'block' : undefined}>
      {multi && <span className="text-muted">{group.label}: </span>}
      {group.ids.map((id, i) => <span key={id}>
        {i > 0 && <span className="text-muted">{multi ? ', ' : ' · '}</span>}
        <EntryName id={id} entriesById={entriesById} />
      </span>)}
    </span>)}
  </span>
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
  if (!sources.length) return <p className="m-0 text-sm text-muted">{emptyText}</p>
  return <ul className="m-0 grid list-none gap-1.5 p-0">
    {sources.map((source) => {
      const range = source.seq_start === source.seq_end
        ? `message ${source.seq_start}`
        : `messages ${source.seq_start}–${source.seq_end}`
      return <li key={`${source.session_id}:${source.seq_start}:${source.seq_end}`} className="grid gap-0.5 wrap-anywhere">
        <span className="text-sm text-fg [&_time]:text-sm">
          conversation, {range}
          {source.observed_at && <span className="text-muted"> · seen <Ago iso={source.observed_at} /></span>}
        </span>
        <span className="font-mono text-xs text-muted wrap-anywhere">{source.session_id}</span>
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

type StatusBanner = { tone: 'good' | 'warn' | 'danger'; text: string; reread?: boolean }

type InlineDeleted = {
  entryId: string
  summary: string
  kindKey: string
  index: number
  undoing: boolean
  error?: WriteError
}

type DeleteTarget = { entry: MemoryEntry; kindKey: string; index: number }

type EditingState = {
  entryId: string
  kindKey: string
  kindName: string
  index: number
  draft: string
  dirty: boolean
  automatic: boolean
  accepted: boolean
  busy: false | 'save' | 'save-accept' | 'add-new'
  error?: string
  conflict?: {
    phase: 'reloading' | 'stale' | 'gone'
    wantAccept: boolean
  }
}

type AddingState = {
  kindKey: string
  kindName: string
  draft: string
  busy: boolean
  error?: string
  stale?: 'reloading' | 'ready'
}

type DisplayKind = {
  key: string
  name: string
  description: string
  entries: MemoryEntry[]
  addable: boolean
}

function ByteHint({ text }: { text: string }) {
  const bytes = utf8Bytes(normalizeContent(text))
  if (bytes < 3000) return null
  return <span className={`font-mono text-xs tabular-nums ${bytes > MAX_CONTENT_BYTES ? 'text-danger' : 'text-muted'}`}>
    {bytes.toLocaleString()} / {MAX_CONTENT_BYTES.toLocaleString()} bytes
  </span>
}

function EntryDetail({ entry, detailAttempt, onBodyLoaded, focus }: {
  entry: MemoryEntry
  detailAttempt: number
  onBodyLoaded: (entryId: string, body: string) => void
  focus: () => void
}) {
  const { value, error, retry, cause } = useRead<MemoryEntryDetail>(
    (signal) => readMemoryEntry(entry.id, signal),
    `${entry.id}-${detailAttempt}`,
  )
  useEffect(() => {
    if (value?.body) onBodyLoaded(entry.id, value.body)
  }, [entry.id, value?.body, onBodyLoaded])

  if (error) return <ReadFailure error={cause} what="entry details" retry={retry} focus={focus} />
  if (!value) return <p className="m-0 text-sm text-muted">loading details…</p>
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
      <ol className="m-0 grid list-none gap-1 p-0 text-sm text-muted [&_time]:text-sm">
        {value.versions.map((version) => <li key={version.version} className="wrap-anywhere">
          <span className="text-fg">{versionHeadline(version)}</span>
          {version.created_at && <> · <Ago iso={version.created_at} /></>}
          {versionSummary(version) && (version.kind === 'update' || version.kind === 'entry-update') && <> · {versionSummary(version)}</>}
        </li>)}
      </ol>
    </div>}
  </div>
}

function InlineEditForm({ editing, onDraftChange, onSave, onCancel }: {
  editing: EditingState
  onDraftChange: (draft: string) => void
  onSave: (acceptAfter: boolean) => void
  onCancel: () => void
}) {
  const fieldId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const alertRef = useRef<HTMLParagraphElement>(null)
  const pending = editing.automatic && !editing.accepted
  const reloading = editing.conflict?.phase === 'reloading'
  const stale = editing.conflict?.phase === 'stale'
  const busy = !!editing.busy

  useEffect(() => {
    formRef.current?.scrollIntoView({ block: 'nearest' })
    textareaRef.current?.focus({ preventScroll: true })
  }, [editing.entryId])

  useEffect(() => {
    if (!stale) return
    formRef.current?.scrollIntoView({ block: 'nearest' })
    alertRef.current?.focus({ preventScroll: true })
  }, [stale])

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  return <form ref={formRef} className="grid scroll-mt-[60px] max-[700px]:scroll-mt-16 gap-2.5 border border-line-strong bg-canvas p-3" onKeyDown={onKeyDown}
    onSubmit={(event) => { event.preventDefault(); onSave(pending && editing.conflict?.wantAccept === true) }}>
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <label htmlFor={fieldId} className="font-mono text-xs font-medium text-muted">edit memory text</label>
      <ByteHint text={editing.draft} />
    </div>
    {reloading && <p role="status" className="m-0 font-mono text-sm text-orange wrap-anywhere">
      memory changed since you opened it. reloading current memory…
    </p>}
    {stale && <p ref={alertRef} tabIndex={-1} role="alert"
      className="m-0 font-mono text-sm text-orange outline-none wrap-anywhere focus:focus-indicator">
      memory changed since you opened it. the refreshed entry is shown above, and your text is kept below.
    </p>}
    <textarea ref={textareaRef} id={fieldId} rows={3} className={editorTextareaStyle}
      value={editing.draft} disabled={busy}
      onChange={(event) => onDraftChange(event.target.value)} />
    {pending && <p className="m-0 text-sm text-muted wrap-anywhere">
      this entry was saved automatically. editing keeps it pending, so a later automatic update can still replace it. use “save and accept” to keep your edit.
    </p>}
    {editing.error && <p role="alert" className="m-0 font-mono text-sm text-danger wrap-anywhere">{editing.error}</p>}
    <div className="flex flex-wrap items-center gap-2">
      {pending ? <>
        <Button className={`primary ${actionButtonStyle}`} busy={editing.busy === 'save-accept'}
          disabled={reloading || editing.busy === 'save'}
          onClick={() => onSave(true)}>
          {editing.busy === 'save-accept' ? 'saving…' : stale && editing.conflict?.wantAccept ? 'save and accept again' : 'save and accept'}
        </Button>
        <Button className={actionButtonStyle} busy={editing.busy === 'save'}
          disabled={reloading || editing.busy === 'save-accept'}
          onClick={() => onSave(false)}>
          {editing.busy === 'save' ? 'saving…' : stale && !editing.conflict?.wantAccept ? 'save again' : 'save'}
        </Button>
      </> : <Button type="submit" className={`primary ${actionButtonStyle}`} busy={editing.busy === 'save'} disabled={reloading}>
        {editing.busy === 'save' ? 'saving…' : stale ? 'save again' : 'save'}
      </Button>}
      <Button className={`ghost ${actionButtonStyle}`} disabled={busy} onClick={onCancel}>cancel</Button>
    </div>
  </form>
}

function ConflictGoneRow({ editing, addableKinds, onDraftChange, onAddNew, onCancel }: {
  editing: EditingState
  addableKinds: { key: string; name: string }[]
  onDraftChange: (draft: string) => void
  onAddNew: (kindKey: string) => void
  onCancel: () => void
}) {
  const fieldId = useId()
  const kindId = useId()
  const panelRef = useRef<HTMLDivElement>(null)
  const initialKind = addableKinds.some((k) => k.key === editing.kindKey)
    ? editing.kindKey
    : (addableKinds[0]?.key ?? '')
  const [targetKind, setTargetKind] = useState(initialKind)
  const canPickKind = !addableKinds.some((k) => k.key === editing.kindKey) && addableKinds.length > 1
  const busy = !!editing.busy
  const reloading = editing.conflict?.phase === 'reloading'

  useEffect(() => {
    panelRef.current?.focus({ preventScroll: true })
  }, [editing.entryId, editing.conflict?.phase])

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  const chosenName = addableKinds.find((k) => k.key === targetKind)?.name ?? editing.kindName

  return <li className="min-w-0">
    <div ref={panelRef} tabIndex={-1} onKeyDown={onKeyDown}
      className="relative z-[1] -mt-px grid scroll-mt-[60px] max-[700px]:scroll-mt-16 gap-2.5 border border-line-strong bg-stripe px-gutter py-3 outline-none focus:focus-indicator focus:-outline-offset-2">
      <p role="alert" className="m-0 font-mono text-sm text-orange wrap-anywhere">
        {reloading
          ? 'memory changed since you opened it. reloading current memory…'
          : 'memory changed since you opened it — this entry was changed or removed in the meantime. your text is kept below.'}
      </p>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <label htmlFor={fieldId} className="font-mono text-xs font-medium text-muted">your edited text</label>
        <ByteHint text={editing.draft} />
      </div>
      <textarea id={fieldId} rows={3} className={editorTextareaStyle}
        value={editing.draft} disabled={busy}
        onChange={(event) => onDraftChange(event.target.value)} />
      {canPickKind && <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={kindId} className="font-mono text-xs text-muted">add to kind</label>
        <select id={kindId} value={targetKind} disabled={busy}
          className="h-target-pointer border border-line-strong bg-canvas px-2 font-mono text-sm text-fg outline-none focus-visible:border-fg focus-visible:focus-indicator max-[700px]:h-target-coarse"
          onChange={(event) => setTargetKind(event.target.value)}>
          {addableKinds.map((kind) => <option key={kind.key} value={kind.key}>{kind.name}</option>)}
        </select>
      </div>}
      {editing.error && <p role="alert" className="m-0 font-mono text-sm text-danger wrap-anywhere">{editing.error}</p>}
      <div className="flex flex-wrap items-center gap-2">
        {targetKind && <Button className={`primary ${actionButtonStyle}`} busy={editing.busy === 'add-new'} disabled={reloading}
          onClick={() => onAddNew(targetKind)}>
          {editing.busy === 'add-new' ? 'adding…' : canPickKind ? `add as new entry in ${chosenName}` : 'add as new entry'}
        </Button>}
        <Button className={`ghost ${actionButtonStyle}`} disabled={busy} onClick={onCancel}>cancel</Button>
      </div>
    </div>
  </li>
}

function AddEntryForm({ adding, onDraftChange, onSubmit, onCancel }: {
  adding: AddingState
  onDraftChange: (draft: string) => void
  onSubmit: () => void
  onCancel: () => void
}) {
  const fieldId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const reloading = adding.stale === 'reloading'
  const stale = adding.stale === 'ready'

  useEffect(() => {
    formRef.current?.scrollIntoView({ block: 'nearest' })
    textareaRef.current?.focus({ preventScroll: true })
  }, [adding.kindKey])

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || adding.busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  return <form ref={formRef} id={`memory-add-${adding.kindKey}`} onKeyDown={onKeyDown}
    className="grid scroll-mt-[60px] max-[700px]:scroll-mt-16 gap-2.5 border-b border-line-strong bg-stripe px-gutter py-3"
    onSubmit={(event) => { event.preventDefault(); onSubmit() }}>
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <label htmlFor={fieldId} className="font-mono text-xs font-medium text-fg">add to {adding.kindName}</label>
      <ByteHint text={adding.draft} />
    </div>
    {reloading && <p role="status" className="m-0 font-mono text-sm text-orange wrap-anywhere">
      memory changed since you opened it. reloading current memory…
    </p>}
    {stale && <p role="alert" className="m-0 font-mono text-sm text-orange wrap-anywhere">
      memory changed since you opened it. your text is kept below — try adding again.
    </p>}
    <textarea ref={textareaRef} id={fieldId} rows={3} className={editorTextareaStyle}
      placeholder="write a fact to remember"
      value={adding.draft} disabled={adding.busy}
      onChange={(event) => onDraftChange(event.target.value)} />
    <p className="m-0 text-sm text-muted">saved manually as accepted.</p>
    {adding.error && <p role="alert" className="m-0 font-mono text-sm text-danger wrap-anywhere">{adding.error}</p>}
    <div className="flex flex-wrap items-center gap-2">
      <Button type="submit" className={`primary ${actionButtonStyle}`} busy={adding.busy} disabled={reloading}>
        {adding.busy ? 'adding…' : stale ? 'add again' : 'add'}
      </Button>
      <Button className={`ghost ${actionButtonStyle}`} disabled={adding.busy} onClick={onCancel}>cancel</Button>
    </div>
  </form>
}

function EntryRow({
  entry, kindKey, kindName, index, busyId, expanded, detailAttempt, editing,
  registerToggle, onToggleOpen, onBodyLoaded, onStartEdit, onDraftChange, onSaveEdit, onCancelEdit,
  onAccept, onRequestDelete,
}: {
  entry: MemoryEntry
  kindKey: string
  kindName: string
  index: number
  busyId: string | null
  expanded: boolean
  detailAttempt: number
  editing: EditingState | undefined
  registerToggle: (id: string, el: HTMLButtonElement | null) => void
  onToggleOpen: (id: string) => void
  onBodyLoaded: (entryId: string, body: string) => void
  onStartEdit: (entry: MemoryEntry, kindKey: string, kindName: string, index: number, fullBody?: string) => void
  onDraftChange: (draft: string) => void
  onSaveEdit: (acceptAfter: boolean) => void
  onCancelEdit: (editButtonRef: RefObject<HTMLButtonElement | null>, toggleRef: RefObject<HTMLButtonElement | null>) => void
  onAccept: (entry: MemoryEntry, toggle: HTMLButtonElement | null) => void
  onRequestDelete: (target: DeleteTarget) => void
}) {
  const detailId = useId()
  const toggleRef = useRef<HTMLButtonElement>(null)
  const editButtonRef = useRef<HTMLButtonElement>(null)
  const loadedBodyRef = useRef<string | undefined>(undefined)
  const isEditing = editing?.entryId === entry.id
  const open = expanded || isEditing
  const busy = busyId === entry.id
  const locked = !!busyId || !!editing?.busy
  const stateLabel = entry.automatic
    ? (entry.accepted ? 'saved automatically · accepted' : 'saved automatically · not yet accepted')
    : 'saved manually'

  const handleBody = useCallback((id: string, body: string) => {
    loadedBodyRef.current = body
    onBodyLoaded(id, body)
  }, [onBodyLoaded])

  return <li className="min-w-0">
    <button ref={(el) => { toggleRef.current = el; registerToggle(entry.id, el) }}
      type="button" aria-expanded={open} aria-controls={open ? detailId : undefined}
      className={rowToggleStyle} onClick={() => { if (!isEditing) onToggleOpen(entry.id) }}>
      <span className={`mt-[4px] flex size-[14px] shrink-0 items-center justify-center text-muted ${open ? 'rotate-90 text-fg' : ''}`} aria-hidden="true">
        <Glyph name="chevron" />
      </span>
      <span className="min-w-0 flex-1 whitespace-pre-wrap text-base/[22px] text-fg wrap-anywhere">
        {entry.summary || <span className="text-muted">(no text)</span>}
      </span>
      {entry.automatic && !entry.accepted && <span className="mt-[1px] shrink-0 border border-line-strong px-2 py-0 font-mono text-sm/[19px] font-medium text-muted">
        new
      </span>}
    </button>
    {open && <div id={detailId} className="grid gap-3 border-x border-b border-line-strong bg-stripe px-gutter py-3 ps-[calc(var(--spacing-gutter)+24px)]">
      <p className="m-0 font-mono text-sm text-muted wrap-anywhere [&_time]:text-sm">
        {stateLabel}{entry.updated_at && <> · updated <Ago iso={entry.updated_at} /></>}
      </p>
      <EntryDetail entry={entry} detailAttempt={detailAttempt} onBodyLoaded={handleBody} focus={() => toggleRef.current?.focus()} />
      {isEditing ? <InlineEditForm editing={editing} onDraftChange={onDraftChange} onSave={onSaveEdit}
        onCancel={() => onCancelEdit(editButtonRef, toggleRef)} />
        : <div className="flex flex-wrap items-center gap-2 pt-1">
          <Button ref={editButtonRef} className={actionButtonStyle} disabled={locked}
            aria-label={`edit ${quote(entry.summary)}`}
            onClick={() => onStartEdit(entry, kindKey, kindName, index, loadedBodyRef.current)}>
            edit
          </Button>
          {entry.automatic && !entry.accepted && <Button className={actionButtonStyle} busy={busy} disabled={locked && !busy}
            aria-label={`accept ${quote(entry.summary)}`} onClick={() => onAccept(entry, toggleRef.current)}>
            {busy ? 'accepting…' : 'accept'}
          </Button>}
          <Button className={`danger ${actionButtonStyle}`} aria-haspopup="dialog" disabled={locked}
            aria-label={`delete ${quote(entry.summary)}`}
            onClick={(event) => openDialog(event, () => onRequestDelete({ entry, kindKey, index }))}>
            delete
          </Button>
        </div>}
    </div>}
  </li>
}

function InlineDeletedRow({ item, resultRef, onUndo, onDismiss, onReadAgain }: {
  item: InlineDeleted
  resultRef: RefObject<HTMLDivElement | null>
  onUndo: () => void
  onDismiss: () => void
  onReadAgain: () => void
}) {
  return <li className="min-w-0">
    <div ref={resultRef} tabIndex={-1} role={item.error ? 'alert' : 'status'}
      className="relative z-[1] -mt-px flex min-h-target-pointer scroll-mt-[60px] max-[700px]:scroll-mt-16 flex-wrap items-center justify-between gap-x-3 gap-y-2 border border-line-strong bg-stripe px-gutter py-2 font-mono text-sm outline-none focus:focus-indicator focus:-outline-offset-2 max-[700px]:min-h-target-coarse">
      <span className={`min-w-0 flex-1 wrap-anywhere ${item.error ? (item.error.stale ? 'text-orange' : 'text-danger') : 'text-fg'}`}>
        {item.error ? item.error.text : <>deleted {endSentence(fullQuote(item.summary))}</>}
      </span>
      <span className="flex shrink-0 flex-wrap items-center gap-2">
        {item.error?.reread ? <Button className={actionButtonStyle} onClick={onReadAgain}>read again</Button>
          : <Button className={actionButtonStyle} busy={item.undoing} aria-label={`undo deleting ${quote(item.summary)}`} onClick={onUndo}>
            {item.undoing ? 'undoing…' : 'undo'}
          </Button>}
        <Button className={`ghost ${actionButtonStyle}`} aria-label="dismiss deleted notice" disabled={item.undoing} onClick={onDismiss}>dismiss</Button>
      </span>
    </div>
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

function VersionDetail({ version, pending, onRequestUndo, onDiffLoaded, focus }: {
  version: MemoryVersion
  pending: boolean
  onRequestUndo: (version: MemoryVersion) => void
  onDiffLoaded: (diff: string, version: MemoryVersion) => void
  focus: () => void
}) {
  const { value, error, retry, cause } = useRead<MemoryVersionDetail>((signal) => readMemoryVersion(version.version, signal), version.version)
  const [showDiff, setShowDiff] = useState(false)
  const diffId = useId()

  useEffect(() => {
    if (value?.diff) onDiffLoaded(value.diff, version)
  }, [value?.diff, version, onDiffLoaded])

  if (error) return <ReadFailure error={cause} what="this update" retry={retry} focus={focus} />
  if (!value) return <p className="m-0 text-sm text-muted">loading update details…</p>
  return <div className="grid gap-3">
    <div className="grid gap-1">
      <h4 className="m-0 font-mono text-xs font-medium text-muted">source</h4>
      <Sources sources={value.sources} emptyText="manual change (no conversation source)." />
    </div>
    <div className="flex flex-wrap items-center gap-2">
      {value.diff ? <Button className={actionButtonStyle} aria-expanded={showDiff} aria-controls={showDiff ? diffId : undefined}
        onClick={() => setShowDiff((shown) => !shown)}>
        {showDiff ? 'hide raw diff' : 'show raw diff'}
      </Button> : <span className="text-sm text-muted">no text diff.</span>}
      <Button className={`danger ${actionButtonStyle}`} aria-haspopup="dialog" disabled={pending}
        aria-label={`undo ${versionHeadline(version)}`}
        onClick={(event) => openDialog(event, () => onRequestUndo(version))}>
        undo
      </Button>
    </div>
    {showDiff && value.diff && <div id={diffId} className="grid gap-1">
      <Diff text={value.diff} />
      {value.diff_truncated && <p className="m-0 text-xs text-muted">the diff is shortened to 64 KiB by the engine.</p>}
    </div>}
    <p className="m-0 font-mono text-xs text-muted">change {version.version.slice(0, 8)}</p>
  </div>
}

function VersionRow({ version, entriesById, pending, onRequestUndo, onDiffLoaded }: {
  version: MemoryVersion
  entriesById: Map<string, MemoryEntry>
  pending: boolean
  onRequestUndo: (version: MemoryVersion) => void
  onDiffLoaded: (diff: string, version: MemoryVersion) => void
}) {
  const [open, setOpen] = useState(false)
  const detailId = useId()
  const toggleRef = useRef<HTMLButtonElement>(null)
  const headline = versionHeadline(version)
  const summary = versionSummary(version)
  return <li className="min-w-0">
    <button ref={toggleRef} type="button" aria-expanded={open} aria-controls={open ? detailId : undefined}
      className={rowToggleStyle} onClick={() => setOpen((shown) => !shown)}>
      <span className={`mt-[4px] flex size-[14px] shrink-0 items-center justify-center text-muted ${open ? 'rotate-90 text-fg' : ''}`} aria-hidden="true">
        <Glyph name="chevron" />
      </span>
      <span className="grid min-w-0 flex-1 gap-0.5">
        <span className="flex flex-wrap items-baseline gap-x-2.5 gap-y-0.5">
          <span className="text-sm font-medium text-fg">{headline}</span>
          {version.created_at && <span className="text-sm text-muted [&_time]:text-sm"><Ago iso={version.created_at} /></span>}
        </span>
        {summary && <span className="text-xs text-muted wrap-anywhere">{summary}</span>}
        <VersionEntries version={version} entriesById={entriesById} />
      </span>
    </button>
    {open && <div id={detailId} className="grid gap-3 border-x border-b border-line-strong bg-stripe px-gutter py-3 ps-[calc(var(--spacing-gutter)+24px)]">
      <VersionDetail version={version} pending={pending} onRequestUndo={onRequestUndo} onDiffLoaded={onDiffLoaded} focus={() => toggleRef.current?.focus()} />
    </div>}
  </li>
}

function promptErrorText(cause: unknown): { message: string; alert: boolean; retryable: boolean } {
  const refusal = code(cause)
  if (refusal === 'turn_running') {
    return { message: 'the agent is answering a message right now. read again once it is idle.', alert: false, retryable: true }
  }
  if (refusal === 'session_unbound') {
    return { message: 'the main thread has not started an engine session yet. send a message, then read again.', alert: false, retryable: true }
  }
  return {
    message: failure(cause, 'cannot read the current prompt block right now.'),
    alert: true,
    retryable: refusal !== 'memory_unsupported',
  }
}

function PromptBody({ value, showBlock, onToggleBlock, blockId, refresh }: {
  value: MemoryPrompt
  showBlock: boolean
  onToggleBlock: () => void
  blockId: string
  refresh: ReactNode
}) {
  const percent = value.bytes === null ? 0 : Math.round(value.bytes / value.cap * 100)
  return <div className="grid gap-2.5 px-gutter py-3">
    <p className="m-0 text-sm text-muted wrap-anywhere">
      the memory block included in the agent&apos;s current prompt (up to {kib(value.cap)}, refreshed when the session resumes).
    </p>
    {value.block === null ? <>
      <Note className="my-0! max-w-none! text-sm!">no memory block is loaded in the current prompt yet.</Note>
      <div>{refresh}</div>
    </> : <>
      <div className="grid max-w-reading gap-1.5">
        <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 font-mono text-sm tabular-nums">
          <span>{kib(value.bytes ?? 0)} of {kib(value.cap)} ({percent}%)</span>
          <span className="text-xs text-muted [&_time]:text-xs">
            {value.last_resume_at ? <>refreshed <Ago iso={value.last_resume_at} /></> : 'not refreshed since restart'}
          </span>
        </div>
        <Meter value={value.bytes ?? 0} max={value.cap} label="memory prompt block size against the 32 KiB cap" />
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button className={actionButtonStyle} aria-expanded={showBlock} aria-controls={showBlock ? blockId : undefined} onClick={onToggleBlock}>
          {showBlock ? 'hide prompt block' : 'show prompt block'}
        </Button>
        {refresh}
      </div>
      {showBlock && <div id={blockId} className="grid gap-1.5">
        <p className="m-0 font-mono text-xs text-muted wrap-anywhere">session {value.session_id}</p>
        <pre className="m-0 whitespace-pre-wrap border border-line-soft bg-stripe p-3 font-mono text-xs/[18px] wrap-anywhere [font-variant-ligatures:none]">{value.block}</pre>
      </div>}
    </>}
  </div>
}

function PromptSection({ initialOpen, focusReady, home }: { initialOpen: boolean; focusReady: boolean; home: () => void }) {
  const [attempt, setAttempt] = useState(0)
  const [showBlock, setShowBlock] = useState(initialOpen)
  const blockId = useId()
  const headingId = useId()
  const headingRef = useRef<HTMLHeadingElement>(null)
  const focusedRef = useRef(false)
  const { value, error, cause } = useRead<MemoryPrompt>(readMemoryPrompt, `prompt-${attempt}`)
  const promptSettled = value !== undefined || !!error

  useEffect(() => {
    if (initialOpen) setShowBlock(true)
    if (!initialOpen) focusedRef.current = false
  }, [initialOpen])

  useEffect(() => {
    if (!initialOpen || !focusReady || !promptSettled || focusedRef.current || !headingRef.current) return
    focusedRef.current = true
    headingRef.current.scrollIntoView({ block: 'start' })
    focusLanding(headingRef.current)
  }, [initialOpen, focusReady, promptSettled])

  const refresh = <Button className={actionButtonStyle} onClick={() => { home(); setAttempt((n) => n + 1) }}>read again</Button>
  let content: ReactNode
  if (error) {
    const info = promptErrorText(cause)
    content = <div className="grid gap-2.5 px-gutter py-3">
      <p role={info.alert ? 'alert' : undefined} className="m-0 text-sm text-muted wrap-anywhere">{info.message}</p>
      {info.retryable && <div>{refresh}</div>}
    </div>
  } else if (!value) {
    content = <p className="m-0 px-gutter py-3 text-sm text-muted">reading the current prompt…</p>
  } else {
    content = <PromptBody value={value} showBlock={showBlock} onToggleBlock={() => setShowBlock((shown) => !shown)}
      blockId={blockId} refresh={refresh} />
  }
  return <section aria-labelledby={headingId} className="pb-6">
    <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 border-y border-line-strong bg-toolbar px-gutter py-2">
      <h2 id={headingId} ref={headingRef} tabIndex={-1}
        className="m-0 font-mono text-sm font-medium text-fg outline-none focus-visible:focus-indicator">
        what the agent sees
      </h2>
    </div>
    {content}
  </section>
}

function UpdatesSection({ attempt, entriesById, pending, onRequestUndo, onSettled, home }: {
  attempt: number
  entriesById: Map<string, MemoryEntry>
  pending: boolean
  onRequestUndo: (version: MemoryVersion) => void
  onSettled: () => void
  home: () => void
}) {
  const headingId = useId()
  const { latest: versions, error, retry, cause } = useRead<MemoryVersion[]>(readMemoryLog, `log-${attempt}`)
  const [, setDiffTick] = useState(0)
  const settled = !!error || versions !== undefined
  useEffect(() => { if (settled) onSettled() }, [settled, onSettled])

  const onDiffLoaded = useCallback((diff: string, version: MemoryVersion) => {
    let added = false
    for (const [id, text] of extractNamesFromDiff(diff, version)) {
      if (!seenSummaries.has(id)) added = true
      rememberSummary(id, text)
    }
    if (added) setDiffTick((n) => n + 1)
  }, [])

  // After a reload, populate deleted entry names for the newest rows from their version diffs.
  useEffect(() => {
    if (!versions?.length) return
    const missing = versions.filter((version) =>
      version.operations.some((op) => op.entry_ids.some((id) => !entriesById.has(id) && !seenSummaries.has(id))),
    ).slice(0, DIFF_PREFETCH_LIMIT)
    if (!missing.length) return
    const controller = new AbortController()
    void (async () => {
      for (const version of missing) {
        if (controller.signal.aborted) return
        try {
          const detail = await readMemoryVersion(version.version, controller.signal)
          if (controller.signal.aborted) return
          onDiffLoaded(detail.diff, version)
        } catch {
          // Best-effort naming; the row still renders its fallback text.
        }
      }
    })()
    return () => controller.abort()
  }, [versions, entriesById, onDiffLoaded])

  return <section aria-labelledby={headingId} className="pb-4">
    <div className="sticky top-0 z-[2] flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-0.5 border-y border-line-strong bg-toolbar px-gutter py-2">
      <h2 id={headingId} className="m-0 font-mono text-sm font-medium text-fg">
        updates {versions && <span className="font-normal text-muted tabular-nums">{versions.length}</span>}
      </h2>
      <span className="min-w-0 text-xs text-muted wrap-anywhere max-[700px]:hidden">newest first. undoing reverses one update and records a new undo entry.</span>
    </div>
    <p className="m-0 hidden border-b border-line-soft bg-stripe px-gutter py-1.5 text-xs text-muted wrap-anywhere max-[700px]:block">
      newest first. undoing reverses one update and records a new undo entry.
    </p>
    {error ? <ReadFailure error={cause} what="recent updates" retry={retry} focus={home} />
      : !versions ? <StateMessage message="loading recent updates…" />
      : !versions.length ? <StateMessage message="no memory updates yet." />
      : <ol className="m-0 list-none p-0">
        {versions.map((version) => <VersionRow key={version.version} version={version} entriesById={entriesById}
          pending={pending} onRequestUndo={onRequestUndo} onDiffLoaded={onDiffLoaded} />)}
      </ol>}
  </section>
}

// Single destructive-write confirmation dialog shared by delete and pipeline undo (resets on open only).
function ConfirmWrite({ open, title, description, label, busyLabel, onClose, onConfirm, onReadAgain }: {
  open: boolean
  title: string
  description: ReactNode
  label: string
  busyLabel: string
  onClose: () => void
  onConfirm: () => Promise<() => void>
  onReadAgain: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<WriteError>()
  const completedRef = useRef(false)
  useEffect(() => {
    if (!open) return
    setError(undefined)
    completedRef.current = false
  }, [open])

  return <Dialog open={open} intent="danger" busy={busy}
    title={title}
    description={description}
    finalFocus={(opener) => completedRef.current ? false : (opener ?? false)}
    onOpenChange={(next) => { if (!next) { setError(undefined); onClose() } }}>
    {(cancel, complete) => <>
      {error && <p className="form-error m-0 text-xs text-danger empty:hidden" role="alert">{error.text}</p>}
      <div className="actions flex flex-wrap items-center gap-2">
        {cancel}
        {error?.reread ? <Button onClick={() => { completedRef.current = true; complete(onReadAgain) }}>read again</Button>
          : <Button className="danger" busy={busy} failed={!!error} onClick={async () => {
            if (!open || busy) return
            setBusy(true)
            setError(undefined)
            try {
              const afterClose = await onConfirm()
              completedRef.current = true
              complete(afterClose)
            } catch (err) {
              setError(writeErrorText(err))
            } finally {
              setBusy(false)
            }
          }}>{busy ? busyLabel : label}</Button>}
      </div>
    </>}
  </Dialog>
}

export function AgentMemory({ onClose: _onClose }: { onClose?: () => void }) {
  const params = useUrlParams()
  const navigate = useNavigate()
  const navType = useNavigationType()
  const requested = params.get('memory')
  const view: View = requested === 'pipeline' || requested === 'log' || requested === 'prompt' ? 'pipeline' : 'saved'
  const [attempt, setAttempt] = useState(0)
  const [detailAttempt, setDetailAttempt] = useState(0)
  const reread = () => setAttempt((n) => n + 1)
  const { value, latest: overview, error, retry, cause } = useRead<MemoryOverview>(readMemory, `memory-${attempt}`)

  const [query, setQuery] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [status, setStatus] = useState<StatusBanner>()
  const [announcement, setAnnouncement] = useState('')
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set())
  const [inlineDeleted, setInlineDeleted] = useState<InlineDeleted>()
  const [deleting, setDeleting] = useState<DeleteTarget>()
  const [undoing, setUndoing] = useState<MemoryVersion>()
  const [editing, setEditing] = useState<EditingState>()
  const [adding, setAdding] = useState<AddingState>()
  const [updatesSettled, setUpdatesSettled] = useState(false)
  const markUpdatesSettled = useCallback(() => setUpdatesSettled(true), [])

  const sectionRef = useRef<HTMLElement>(null)
  const statusRef = useRef<HTMLParagraphElement>(null)
  const inlineResultRef = useRef<HTMLDivElement>(null)
  const rowToggleRefs = useRef(new Map<string, HTMLButtonElement>())
  const kindHeadingRefs = useRef(new Map<string, HTMLHeadingElement>())
  const addButtonRefs = useRef(new Map<string, HTMLButtonElement>())
  const pendingFocusEntryIdRef = useRef<string | null>(null)
  const prevViewRef = useRef<View>(view)
  const revisionRef = useRef<string | undefined>(undefined)
  const pendingEditReloadRef = useRef<{ prevOverview: MemoryOverview | undefined; entryId: string; wantAccept: boolean } | null>(null)
  const pendingAddReloadRef = useRef<{ prevOverview: MemoryOverview | undefined; kindKey: string } | null>(null)

  const noteRevision = (next: string) => { revisionRef.current = next }
  const currentRevision = () => revisionRef.current ?? overview?.revision

  const registerToggle = (id: string, el: HTMLButtonElement | null) => {
    if (el) rowToggleRefs.current.set(id, el)
    else rowToggleRefs.current.delete(id)
  }

  const registerKindHeading = (key: string, el: HTMLHeadingElement | null) => {
    if (el) kindHeadingRefs.current.set(key, el)
    else kindHeadingRefs.current.delete(key)
  }

  const registerAddButton = (key: string, el: HTMLButtonElement | null) => {
    if (el) addButtonRefs.current.set(key, el)
    else addButtonRefs.current.delete(key)
  }

  const home = () => {
    const h1 = sectionRef.current?.querySelector('h1')
    if (h1) focusLanding(h1)
  }
  useEffect(home, [])

  // On history Back/Forward between saved and pipeline, land focus on the heading (WebKit otherwise falls to body).
  useEffect(() => {
    if (prevViewRef.current !== view) {
      prevViewRef.current = view
      if (view === 'saved') setUpdatesSettled(false)
      if (navType === 'POP' && requested !== 'prompt') home()
    }
  }, [view, navType, requested])

  useEffect(() => {
    if (status) statusRef.current?.focus({ preventScroll: true, focusVisible: true } as FocusOptions)
  }, [status])

  useEffect(() => {
    if (inlineDeleted?.entryId) {
      inlineResultRef.current?.focus({ preventScroll: true, focusVisible: true } as FocusOptions)
    }
  }, [inlineDeleted?.entryId])

  const entriesById = useMemo(() => {
    const map = new Map<string, MemoryEntry>()
    if (!overview) return map
    for (const kind of overview.kinds) for (const entry of kind.entries) map.set(entry.id, entry)
    for (const entry of overview.other) map.set(entry.id, entry)
    return map
  }, [overview])

  useEffect(() => {
    if (!overview) return
    revisionRef.current = overview.revision
    for (const [id, entry] of entriesById) {
      if (entry.summary) rememberSummary(id, entry.summary)
    }
    const pendingId = pendingFocusEntryIdRef.current
    if (pendingId && entriesById.has(pendingId) && inlineDeleted?.entryId !== pendingId) {
      pendingFocusEntryIdRef.current = null
      const toggle = rowToggleRefs.current.get(pendingId)
      if (toggle) focusLanding(toggle)
    }
    const editWait = pendingEditReloadRef.current
    if (editWait && overview !== editWait.prevOverview) {
      pendingEditReloadRef.current = null
      const fresh = entriesById.get(editWait.entryId)
      setEditing((current) => {
        if (!current || current.entryId !== editWait.entryId) return current
        if (fresh) {
          return {
            ...current,
            automatic: fresh.automatic,
            accepted: fresh.accepted,
            conflict: { phase: 'stale', wantAccept: editWait.wantAccept },
          }
        }
        return { ...current, conflict: { phase: 'gone', wantAccept: editWait.wantAccept } }
      })
    }
    const addWait = pendingAddReloadRef.current
    if (addWait && overview !== addWait.prevOverview) {
      pendingAddReloadRef.current = null
      setAdding((current) => current && current.kindKey === addWait.kindKey ? { ...current, stale: 'ready' } : current)
    }
  }, [overview, entriesById, inlineDeleted])

  const total = useMemo(() => {
    if (!overview) return 0
    const all = [...overview.kinds.flatMap((kind) => kind.entries), ...overview.other]
    return inlineDeleted ? all.filter((entry) => entry.id !== inlineDeleted.entryId).length : all.length
  }, [overview, inlineDeleted])
  const trimmed = query.trim()
  const terms = useMemo(() => trimmed.toLowerCase().split(/\s+/).filter(Boolean), [trimmed])

  const addableKinds = useMemo(
    () => (overview?.kinds ?? []).map((kind) => ({ key: kind.key, name: kind.name })),
    [overview],
  )

  const groups: DisplayKind[] = useMemo(() => {
    if (!overview) return []
    const legacyEntries = overview.other.filter((entry) => !entry.kind || entry.kind === 'legacy')
    const unknownEntries = overview.other.filter((entry) => !!entry.kind && entry.kind !== 'legacy')
    const base: DisplayKind[] = [
      ...overview.kinds.map((kind) => ({
        ...kind,
        description: kind.description || messagingDescriptions[kind.key] || '',
        addable: true,
      })),
      ...(legacyEntries.length > 0 || inlineDeleted?.kindKey === 'legacy' || editing?.kindKey === 'legacy'
        ? [{
          key: 'legacy',
          name: 'Legacy',
          description: 'Whole-kind documents saved outside individual entries.',
          entries: legacyEntries,
          addable: false,
        }] : []),
      ...(unknownEntries.length > 0 || inlineDeleted?.kindKey === 'other' || editing?.kindKey === 'other'
        ? [{
          key: 'other',
          name: 'Other',
          description: 'Saved entries not assigned to a kind.',
          entries: unknownEntries,
          addable: false,
        }] : []),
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
      .filter((kind) => kind.entries.length > 0 || inlineDeleted?.kindKey === kind.key || editing?.kindKey === kind.key || adding?.kindKey === kind.key)
  }, [overview, terms, inlineDeleted, editing?.kindKey, adding?.kindKey])

  const matched = useMemo(() => groups.reduce((sum, kind) => sum + kind.entries.length, 0), [groups])

  const toggleExpanded = (id: string) => {
    setExpandedIds((current) => {
      const next = new Set(current)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const onBodyLoaded = useCallback((entryId: string, body: string) => {
    setEditing((current) => current && current.entryId === entryId && !current.dirty ? { ...current, draft: body } : current)
  }, [])

  const onStartEdit = (entry: MemoryEntry, kindKey: string, kindName: string, index: number, fullBody?: string) => {
    setAdding(undefined)
    setStatus(undefined)
    setExpandedIds((current) => { const next = new Set(current); next.add(entry.id); return next })
    setEditing({
      entryId: entry.id,
      kindKey,
      kindName,
      index,
      draft: fullBody ?? entry.summary,
      dirty: false,
      automatic: entry.automatic,
      accepted: entry.accepted,
      busy: false,
    })
  }

  const onCancelEdit = (editButtonRef?: RefObject<HTMLButtonElement | null>, toggleRef?: RefObject<HTMLButtonElement | null>) => {
    const kindKey = editing?.kindKey
    pendingEditReloadRef.current = null
    setEditing(undefined)
    requestAnimationFrame(() => {
      if (editButtonRef?.current?.isConnected) focusLanding(editButtonRef.current)
      else if (toggleRef?.current?.isConnected) focusLanding(toggleRef.current)
      else if (kindKey && kindHeadingRefs.current.get(kindKey)?.isConnected) focusLanding(kindHeadingRefs.current.get(kindKey)!)
      else home()
    })
  }

  const onSaveEdit = async (acceptAfter: boolean) => {
    const revision = currentRevision()
    if (!editing || !revision || editing.busy) return
    const checked = validateDraft(editing.draft)
    if (!checked.ok) {
      setEditing((current) => current ? { ...current, error: checked.error } : current)
      return
    }
    const target = editing
    setEditing({ ...target, busy: acceptAfter ? 'save-accept' : 'save', error: undefined })
    setStatus(undefined)
    try {
      const updated = await changeMemory({ op: 'update', revision, target: target.entryId, content: checked.text })
      noteRevision(updated.revision)
      const nextEntryId = updated.entry_id ?? target.entryId
      if (acceptAfter) {
        try {
          const accepted = await changeMemory({ op: 'accept', revision: updated.revision, target: nextEntryId })
          noteRevision(accepted.revision)
        } catch (err) {
          rememberSummary(nextEntryId, checked.text)
          setEditing(undefined)
          setDetailAttempt((n) => n + 1)
          reread()
          const info = writeErrorText(err)
          setStatus({
            tone: info.stale ? 'warn' : 'danger',
            text: info.stale
              ? 'your edit was saved, but memory changed before it could be accepted. review the refreshed entry to accept it.'
              : `your edit was saved, but accepting failed: ${info.text}`,
            reread: !info.stale && info.reread,
          })
          return
        }
      }
      rememberSummary(nextEntryId, checked.text)
      if (nextEntryId !== target.entryId) {
        setExpandedIds((current) => {
          const next = new Set(current)
          next.delete(target.entryId)
          next.add(nextEntryId)
          return next
        })
      }
      pendingFocusEntryIdRef.current = nextEntryId
      setEditing(undefined)
      setDetailAttempt((n) => n + 1)
      setAnnouncement(acceptAfter
        ? `saved and accepted ${endSentence(quote(checked.text.trim()))}`
        : `saved ${endSentence(quote(checked.text.trim()))}`)
      reread()
    } catch (err) {
      const refusal = code(err)
      if (refusal === 'memory_stale' || refusal === 'memory_rejected') {
        pendingEditReloadRef.current = { prevOverview: overview, entryId: target.entryId, wantAccept: acceptAfter }
        setEditing((current) => current && current.entryId === target.entryId
          ? { ...current, busy: false, error: undefined, conflict: { phase: 'reloading', wantAccept: acceptAfter } }
          : current)
        setDetailAttempt((n) => n + 1)
        reread()
        return
      }
      setEditing((current) => current && current.entryId === target.entryId
        ? { ...current, busy: false, error: writeErrorText(err).text }
        : current)
    }
  }

  const onAddFromGoneEdit = async (targetKindKey: string) => {
    const revision = currentRevision()
    if (!editing || !revision || editing.busy) return
    const checked = validateDraft(editing.draft)
    if (!checked.ok) {
      setEditing((current) => current ? { ...current, error: checked.error } : current)
      return
    }
    const target = editing
    setEditing({ ...target, busy: 'add-new', error: undefined })
    try {
      const added = await changeMemory({ op: 'add', revision, kind: targetKindKey, content: checked.text })
      noteRevision(added.revision)
      if (added.entry_id) {
        rememberSummary(added.entry_id, checked.text)
        pendingFocusEntryIdRef.current = added.entry_id
      }
      setEditing(undefined)
      setAnnouncement(`added ${endSentence(quote(checked.text.trim()))}`)
      reread()
    } catch (err) {
      if (code(err) === 'memory_stale') {
        pendingEditReloadRef.current = { prevOverview: overview, entryId: target.entryId, wantAccept: false }
        setEditing((current) => current && current.entryId === target.entryId
          ? { ...current, busy: false, error: undefined, conflict: { phase: 'reloading', wantAccept: false } }
          : current)
        reread()
        return
      }
      setEditing((current) => current && current.entryId === target.entryId
        ? { ...current, busy: false, error: writeErrorText(err).text }
        : current)
    }
  }

  const onToggleAdd = (kindKey: string, kindName: string) => {
    if (adding?.kindKey === kindKey) {
      pendingAddReloadRef.current = null
      setAdding(undefined)
      return
    }
    setEditing(undefined)
    setStatus(undefined)
    setAdding({ kindKey, kindName, draft: '', busy: false })
  }

  const onCancelAdd = () => {
    const kindKey = adding?.kindKey
    pendingAddReloadRef.current = null
    setAdding(undefined)
    if (kindKey) {
      const opener = addButtonRefs.current.get(kindKey)
      if (opener?.isConnected) focusLanding(opener)
    }
  }

  const onSubmitAdd = async () => {
    const revision = currentRevision()
    if (!adding || !revision || adding.busy) return
    const checked = validateDraft(adding.draft)
    if (!checked.ok) {
      setAdding((current) => current ? { ...current, error: checked.error } : current)
      return
    }
    const target = adding
    setAdding({ ...target, busy: true, error: undefined })
    try {
      const added = await changeMemory({ op: 'add', revision, kind: target.kindKey, content: checked.text })
      noteRevision(added.revision)
      if (added.entry_id) {
        rememberSummary(added.entry_id, checked.text)
        pendingFocusEntryIdRef.current = added.entry_id
      }
      setAdding(undefined)
      setAnnouncement(`added ${endSentence(quote(checked.text.trim()))}`)
      reread()
    } catch (err) {
      if (code(err) === 'memory_stale') {
        pendingAddReloadRef.current = { prevOverview: overview, kindKey: target.kindKey }
        setAdding((current) => current && current.kindKey === target.kindKey
          ? { ...current, busy: false, error: undefined, stale: 'reloading' }
          : current)
        reread()
        return
      }
      setAdding((current) => current && current.kindKey === target.kindKey
        ? { ...current, busy: false, error: writeErrorText(err).text }
        : current)
    }
  }

  const onAccept = async (entry: MemoryEntry, toggle: HTMLButtonElement | null) => {
    const revision = currentRevision()
    if (!revision || busyId) return
    setBusyId(entry.id)
    setStatus(undefined)
    try {
      const { revision: nextRevision } = await changeMemory({ op: 'accept', revision, target: entry.id })
      noteRevision(nextRevision)
      setAnnouncement(`accepted ${endSentence(quote(entry.summary))}`)
      if (toggle) focusLanding(toggle)
      reread()
    } catch (err) {
      const info = writeErrorText(err)
      setStatus({ tone: info.stale ? 'warn' : 'danger', text: info.text, reread: info.reread })
    } finally {
      setBusyId(null)
    }
  }

  const onUndoInlineDelete = async () => {
    const revision = currentRevision()
    if (!inlineDeleted || inlineDeleted.undoing || !revision) return
    const target = inlineDeleted
    setInlineDeleted({ ...target, undoing: true, error: undefined })
    try {
      const version = await findDeletionVersion(target.entryId)
      const { revision: nextRevision } = await changeMemory({ op: 'undo', revision, target: version })
      noteRevision(nextRevision)
      pendingFocusEntryIdRef.current = target.entryId
      setInlineDeleted(undefined)
      setAnnouncement(`restored ${endSentence(quote(target.summary))}`)
      reread()
    } catch (err) {
      const info = writeErrorText(err)
      setInlineDeleted((current) => current && current.entryId === target.entryId
        ? { ...current, undoing: false, error: info }
        : current)
    }
  }

  // Move focus to the row taking the dismissed delete notice's place, else previous row, else kind heading.
  const onDismissInlineDelete = () => {
    const target = inlineDeleted
    setInlineDeleted(undefined)
    if (!target) { home(); return }
    const kind = groups.find((g) => g.key === target.kindKey)
    const nextEntry = kind && kind.entries.length > 0
      ? kind.entries[Math.min(target.index, kind.entries.length - 1)]
      : undefined
    const nextToggle = nextEntry ? rowToggleRefs.current.get(nextEntry.id) : undefined
    if (nextToggle?.isConnected) { focusLanding(nextToggle); return }
    const heading = kindHeadingRefs.current.get(target.kindKey)
    if (heading?.isConnected) { focusLanding(heading); return }
    home()
  }

  const switchView = (next: View) => {
    if (next === view) return
    setStatus(undefined)
    navigate(next === 'saved' ? '/agent?memory' : '/agent?memory=pipeline')
  }

  const showSearch = view === 'saved' && (total > 0 || !!trimmed)
  const editingGone = editing && !entriesById.has(editing.entryId) && editing.conflict?.phase !== undefined ? editing : undefined

  let body: ReactNode
  if (error) {
    const info = overviewErrorText(cause)
    body = <StateMessage role="alert" message={info.message}
      action={info.retryable ? <Button onClick={() => { home(); retry() }}>retry</Button> : undefined} />
  } else if (!overview) {
    body = <StateMessage message="loading memory…" />
  } else if (view === 'pipeline') {
    body = <div className="grid gap-0">
      <UpdatesSection attempt={attempt} entriesById={entriesById} pending={!!undoing || !!busyId}
        onRequestUndo={(version) => setUndoing(version)}
        onSettled={markUpdatesSettled}
        home={home} />
      <PromptSection initialOpen={requested === 'prompt'} focusReady={updatesSettled} home={home} />
    </div>
  } else {
    body = <div className="grid gap-0 pb-6">
      {total > 0 && !trimmed && <p role="status" aria-live="polite"
        className="m-0 hidden px-gutter py-1.5 font-mono text-xs text-muted tabular-nums max-[700px]:block">
        {`${total} saved ${total === 1 ? 'entry' : 'entries'}`}
      </p>}
      {overview.automatic === false && <Note className="mx-gutter! my-3! max-w-none! text-sm!">
        automatic memory is off on this host, so the agent saves nothing on its own yet; existing entries stay.
      </Note>}
      {overview.automatic !== false && total === 0 && <Note className="mx-gutter! my-3! max-w-none! text-sm!">
        {overview.automatic === true
          ? 'nothing is saved yet. as you talk with the agent, it saves facts about you here on this host only.'
          : 'nothing is saved yet. saved facts stay on this host only.'}
      </Note>}
      {trimmed && matched === 0 && !inlineDeleted && !editingGone && !adding ? <StateMessage message={`no saved entries match “${trimmed}”.`}
        action={<Button onClick={() => setQuery('')}>clear search</Button>} />
        : groups.map((kind) => {
          const deletedHere = inlineDeleted?.kindKey === kind.key ? inlineDeleted : undefined
          const goneHere = editingGone?.kindKey === kind.key ? editingGone : undefined
          const addingHere = adding?.kindKey === kind.key ? adding : undefined
          const rows: ReactNode[] = kind.entries.map((entry, idx) =>
            <EntryRow key={entry.id} entry={entry} kindKey={kind.key} kindName={kind.name} index={idx}
              busyId={busyId} expanded={expandedIds.has(entry.id)} detailAttempt={detailAttempt}
              editing={editing?.entryId === entry.id ? editing : undefined}
              registerToggle={registerToggle} onToggleOpen={toggleExpanded} onBodyLoaded={onBodyLoaded}
              onStartEdit={onStartEdit}
              onDraftChange={(draft) => setEditing((c) => c ? { ...c, draft, dirty: true, error: undefined } : c)}
              onSaveEdit={(acceptAfter) => void onSaveEdit(acceptAfter)}
              onCancelEdit={onCancelEdit}
              onAccept={(row, toggle) => void onAccept(row, toggle)}
              onRequestDelete={(target) => setDeleting(target)} />)
          if (goneHere) {
            rows.splice(Math.min(goneHere.index, rows.length), 0,
              <ConflictGoneRow key="__conflict_gone__" editing={goneHere} addableKinds={addableKinds}
                onDraftChange={(draft) => setEditing((c) => c ? { ...c, draft, dirty: true, error: undefined } : c)}
                onAddNew={(targetKindKey) => void onAddFromGoneEdit(targetKindKey)}
                onCancel={() => onCancelEdit()} />)
          }
          if (deletedHere) {
            rows.splice(Math.min(deletedHere.index, rows.length), 0,
              <InlineDeletedRow key="__deleted__" item={deletedHere}
                resultRef={inlineResultRef} onUndo={() => void onUndoInlineDelete()}
                onDismiss={onDismissInlineDelete}
                onReadAgain={() => { setInlineDeleted(undefined); home(); reread() }} />)
          }
          return <section key={kind.key} aria-labelledby={`memory-kind-${kind.key}`}>
            <div className={sectionHeaderStyle}>
              <h2 id={`memory-kind-${kind.key}`} ref={(el) => registerKindHeading(kind.key, el)} tabIndex={-1}
                className="m-0 shrink-0 font-mono text-sm font-medium text-fg outline-none scroll-mt-[60px] max-[700px]:scroll-mt-16 focus-visible:focus-indicator">
                {kind.name} <span className="font-normal text-muted tabular-nums">{kind.entries.length}</span>
              </h2>
              {kind.description && <span className="min-w-0 text-xs text-muted wrap-anywhere max-[700px]:hidden">{kind.description}</span>}
              {kind.addable && <Button ref={(el) => registerAddButton(kind.key, el)}
                className="ms-auto shrink-0 max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse"
                aria-expanded={!!addingHere}
                aria-controls={addingHere ? `memory-add-${kind.key}` : undefined}
                aria-label={addingHere ? `close add to ${kind.name}` : `add to ${kind.name}`}
                disabled={!!busyId || !!editing?.busy || !!adding?.busy}
                onClick={() => onToggleAdd(kind.key, kind.name)}>
                {addingHere ? 'close' : 'add'}
              </Button>}
            </div>
            {kind.description && <p className="m-0 hidden border-b border-line-soft bg-stripe px-gutter py-1.5 text-xs text-muted wrap-anywhere max-[700px]:block">
              {kind.description}
            </p>}
            {addingHere && <AddEntryForm adding={addingHere}
              onDraftChange={(draft) => setAdding((c) => c ? { ...c, draft, error: undefined } : c)}
              onSubmit={() => void onSubmitAdd()}
              onCancel={onCancelAdd} />}
            {rows.length > 0 ? <ul className="m-0 list-none p-0">{rows}</ul>
              : !addingHere && <p className="m-0 px-gutter py-2.5 text-sm text-muted wrap-anywhere">nothing saved.</p>}
          </section>
        })}
    </div>
  }

  const undoSummary = undoing ? versionSummary(undoing) : ''

  return <section ref={sectionRef} className="flex min-h-0 flex-1 flex-col" aria-label="memory">
    <title>memory · main agent · neenmachine</title>
    <div className="mb-2 shrink-0 max-[700px]:px-gutter">
      <PageHeader title="memory" description="what the agent saves about you on this host."
        action={<Button className="max-[700px]:min-h-target-coarse" onClick={() => navigate('/agent')}>back to main agent</Button>} />
    </div>
    {overview && !error && <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-2 gap-y-1.5 border-b border-line-soft bg-toolbar px-gutter py-1.5 max-[700px]:[&_.segmented_label>span]:hidden">
      <Segmented label="memory view" name="agent-memory-view" value={view} options={views} onChange={switchView} />
      {showSearch && <div className="flex min-w-0 flex-1 items-center justify-end gap-x-3 max-[700px]:min-w-[10rem] max-[700px]:has-[input:not(:placeholder-shown)]:basis-full">
        <div className="min-w-0 w-64 max-w-full max-[700px]:w-full [&_.search-field]:w-full">
          <SearchField label="search saved memory" placeholder="search" value={query} onChange={setQuery} />
        </div>
        <span role="status" aria-live="polite" className="font-mono text-xs text-muted tabular-nums whitespace-nowrap max-[700px]:hidden">
          {trimmed ? `${matched} of ${total} ${total === 1 ? 'entry' : 'entries'}` : `${total} saved ${total === 1 ? 'entry' : 'entries'}`}
        </span>
      </div>}
      {showSearch && trimmed && <span role="status" aria-live="polite" className="hidden basis-full font-mono text-xs text-muted tabular-nums max-[700px]:block">
        {`${matched} of ${total} ${total === 1 ? 'entry' : 'entries'}`}
      </span>}
    </div>}
    {status && <p ref={statusRef} tabIndex={-1} role={status.tone === 'danger' ? 'alert' : 'status'}
      className={`m-0 flex min-h-target-pointer shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-line-soft bg-stripe px-gutter py-1.5 font-mono text-sm outline-none focus:focus-indicator focus:-outline-offset-2 ${
        status.tone === 'danger' ? 'text-danger' : status.tone === 'warn' ? 'text-orange' : 'text-fg'}`}>
      <span className="min-w-0 wrap-anywhere">{status.text}</span>
      <span className="flex shrink-0 items-center gap-2">
        {status.reread && <Button className={actionButtonStyle} onClick={() => { setStatus(undefined); home(); reread() }}>read again</Button>}
        <Button className={`ghost ${actionButtonStyle}`} aria-label="dismiss status" onClick={() => { setStatus(undefined); home() }}>dismiss</Button>
      </span>
    </p>}
    <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">{announcement}</p>
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={!error && !value}
      aria-label={view === 'pipeline' ? 'memory pipeline' : 'saved memory'} tabIndex={0}>
      {body}
    </div>

    <ConfirmWrite open={!!deleting}
      title="delete this memory?"
      description={deleting && <>
        <p className="whitespace-pre-wrap text-fg wrap-anywhere">{fullQuote(deleting.entry.summary)}</p>
        <p className="text-muted">the agent will stop seeing this fact. you can undo it right after or from the pipeline tab.</p>
      </>}
      label="delete"
      busyLabel="deleting…"
      onClose={() => setDeleting(undefined)}
      onReadAgain={() => { home(); reread() }}
      onConfirm={async () => {
        const target = deleting
        const revision = currentRevision()
        if (!target || !revision) return () => {}
        const { revision: nextRevision } = await changeMemory({ op: 'resolve', revision, target: target.entry.id })
        noteRevision(nextRevision)
        return () => {
          if (target.entry.summary) rememberSummary(target.entry.id, target.entry.summary)
          setStatus(undefined)
          setInlineDeleted({
            entryId: target.entry.id,
            summary: target.entry.summary,
            kindKey: target.kindKey,
            index: target.index,
            undoing: false,
          })
          reread()
        }
      }} />

    <ConfirmWrite open={!!undoing}
      title={undoing?.kind === 'schema-profile' ? 'undo profile change?' : 'undo this memory update?'}
      description={undoing && (undoing.kind === 'schema-profile'
        ? 'this reverts the messaging memory profile (people, preferences, routines, threads, commitments). undoing adds a new entry to update history.'
        : `this reverses "${versionHeadline(undoing)}"${undoSummary ? ` (${undoSummary})` : ''}. undoing adds a new entry to update history.`)}
      label="undo update"
      busyLabel="undoing…"
      onClose={() => setUndoing(undefined)}
      onReadAgain={() => { home(); reread() }}
      onConfirm={async () => {
        const target = undoing
        const revision = currentRevision()
        if (!target || !revision) return () => {}
        const { revision: nextRevision } = await changeMemory({ op: 'undo', revision, target: target.version })
        noteRevision(nextRevision)
        return () => {
          reread()
          setStatus({ tone: 'good', text: 'undone. update history has a new undo entry.' })
        }
      }} />
  </section>
}
