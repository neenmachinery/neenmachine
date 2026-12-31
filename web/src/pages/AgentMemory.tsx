// NM-277 + NM-280: what the hosted agent remembers. One searchable list grouped by real kind
// with expandable details, inline edit (with pending-entry save-and-accept and CAS conflict recovery),
// per-kind add, plus a secondary pipeline tab for recent updates and the current prompt block.
import { type ReactNode, type RefObject, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { useNavigate, useNavigationType } from 'react-router'
import { Dialog, openDialog } from '../Dialog'
import { Ago } from '../Time'
import { Button, focusLanding, Glyph, Meter, SearchField, Segmented, StateMessage } from '../ui'
import { useUrlParams } from '../urlParams'
import { type Failure, OutageSurface, type Problem, SurfaceAlert, useOwnedRead, useOwnedValue, useOwnedWrite, useShown } from './agentOutage'
import { AgentCompactions } from './AgentCompactions'
import {
  actionButtonStyle, AddEntryForm, code, ConflictGoneRow, type EditingState, endSentence, failure,
  forgetSavedDraft, fullQuote, InlineEditForm, inlineQuote, overviewErrorText, quote, rememberSummary,
  scrollRowIntoView, seenSummaries, type StatusBanner, useMemoryEditor, type WriteError, writeErrorText,
} from './AgentMemoryEdit'
import {
  changeMemory, MainRefusal, type MemoryEntry, type MemoryEntryDetail, type MemoryOperation, type MemoryOverview,
  type MemoryPrompt, type MemorySource, type MemoryVersion, type MemoryVersionDetail, readMemory, readMemoryEntry,
  readMemoryLog, readMemoryPrompt, readMemoryVersion,
} from './agentMainApi'
import { AgentPeople } from './AgentPeople'
import { AgentMemoryHeader } from './AgentMemoryHeader'
import { type MemoryView, parseMemoryView, usePanelLanding } from './agentPanels'
import { memoryUrl } from './agentPeopleLogic'

const views: { value: MemoryView; label: string }[] = [
  { value: 'saved', label: 'saved' },
  { value: 'people', label: 'people' },
  { value: 'pipeline', label: 'pipeline' },
]

const DIFF_PREFETCH_LIMIT = 6
const kib = (bytes: number) => `${(bytes / 1024).toFixed(1)} KiB`

const rowToggleStyle = `relative -mt-px flex min-h-target-pointer w-full scroll-mt-[60px] max-[700px]:scroll-mt-[68px] pointer-coarse:scroll-mt-[68px] cursor-pointer items-start gap-2.5 border-line-soft bg-canvas px-gutter py-2.5 text-start font-mono text-fg outline-none touch-manipulation max-[700px]:min-h-target-coarse pointer-coarse:min-h-target-coarse [@media(hover:hover)_and_(pointer:fine)]:hover:z-[1] [@media(hover:hover)_and_(pointer:fine)]:hover:border-muted [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover focus-visible:z-[1] focus-visible:border-fg focus-visible:focus-indicator focus-visible:-outline-offset-2 aria-expanded:z-[1] aria-expanded:border-line-strong aria-expanded:bg-selected`

const sectionHeaderStyle = 'sticky top-0 z-[2] flex min-w-0 items-center gap-x-3 gap-y-1 border-y border-line-strong bg-toolbar px-gutter py-2 max-[700px]:py-1.5'

const headerAddButtonStyle = 'ms-auto shrink-0 min-[701px]:-my-[5px] max-[700px]:h-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse pointer-coarse:my-0 pointer-coarse:h-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse'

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

function EntryName({ id, entriesById, showDeletedTag = true }: {
  id: string
  entriesById: Map<string, MemoryEntry>
  showDeletedTag?: boolean
}) {
  const entry = entriesById.get(id)
  if (entry) return <>{inlineQuote(entry.summary)}</>
  const cached = seenSummaries.get(id)
  if (cached) {
    return <>{inlineQuote(cached)}{showDeletedTag && <> <span className="text-muted">(deleted)</span></>}</>
  }
  return <span className="text-muted">an entry that is no longer saved</span>
}

function VersionEntries({ version, entriesById }: { version: MemoryVersion; entriesById: Map<string, MemoryEntry> }) {
  const groups = versionChangeGroups(version)
  if (!groups.length) return null
  const multi = groups.length > 1
  const isDeleteVersion = version.kind === 'entry-resolve'
  return <span className={multi ? 'grid gap-0.5 text-sm text-fg wrap-anywhere' : 'text-sm text-fg wrap-anywhere'}>
    {groups.map((group) => {
      const omitTag = isDeleteVersion || (multi && (group.label === 'deleted' || group.label === 'removed'))
      return <span key={group.label} className={multi ? 'block' : undefined}>
        {multi && <span className="text-muted">{group.label}: </span>}
        {group.ids.map((id, i) => <span key={id}>
          {i > 0 && <span className="text-muted">{multi ? ', ' : ' · '}</span>}
          <EntryName id={id} entriesById={entriesById} showDeletedTag={!omitTag} />
        </span>)}
      </span>
    })}
  </span>
}

const unsupportedText = 'memory review is not available on this agent engine.'
// A memory read's failure on the surface: an engine without memory review cannot be read again.
const memoryFailure = (what: string) => (error: unknown): Failure => code(error) === 'memory_unsupported'
  ? { text: unsupportedText, retry: false } : failure(error, `cannot load ${what} right now. try again in a moment.`)
// Where the failed read's content goes: only an unsupported engine says it there too.
function ReadFailure({ error }: { error: unknown }) {
  return code(error) === 'memory_unsupported' ? <StateMessage message={unsupportedText} /> : null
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
        <span className="font-code text-xs text-muted wrap-anywhere">{source.session_id}</span>
      </li>
    })}
  </ul>
}

// The newest version of `log` that deleted this entry: what the inline delete undo reverses.
function findDeletionVersion(log: MemoryVersion[], entryId: string) {
  const found = log.find((row) => row.operations.some((op) => op.type === 'resolve' && op.entry_ids.includes(entryId)))
  if (!found) {
    throw new MainRefusal(409, 'memory_rejected', false, 'the delete is no longer in recent updates. undo it from the pipeline tab.')
  }
  return found.version
}

type InlineDeleted = {
  entryId: string
  summary: string
  kindKey: string
  index: number
  undoing: boolean
  error?: WriteError
}

type DeleteTarget = { entry: MemoryEntry; kindKey: string; index: number }

type DisplayKind = {
  key: string
  name: string
  description: string
  entries: MemoryEntry[]
  matchCount: number
  keptEntryId?: string
  addable: boolean
}

const entryMatches = (entry: MemoryEntry, terms: string[]) => {
  const hay = entry.summary.toLowerCase()
  return terms.every((term) => hay.includes(term))
}

function ExpandedEntry({
  detailId, entry, kindKey, kindName, index, locked, keptForEdit, overviewRevision, detailAttempt, editing,
  toggleRef, editButtonRef, onMountEditor, onDetailBodyLoaded, onStartEdit, onDraftChange, onUseSavedText,
  onSaveEdit, onReadAgain, onRetryReload, onCancelEdit,
}: {
  detailId: string
  entry: MemoryEntry
  kindKey: string
  kindName: string
  index: number
  locked: boolean
  keptForEdit?: boolean
  overviewRevision: string
  detailAttempt: number
  editing: EditingState | undefined
  toggleRef: RefObject<HTMLButtonElement | null>
  editButtonRef: RefObject<HTMLButtonElement | null>
  onMountEditor: (mounted: boolean) => void
  onDetailBodyLoaded: (entry: MemoryEntry, body: string) => void
  onStartEdit: (entry: MemoryEntry, kindKey: string, kindName: string, index: number, fullBody: string) => void
  onDraftChange: (draft: string) => void
  onUseSavedText: () => void
  onSaveEdit: (acceptAfter: boolean) => void
  onReadAgain: () => void
  onRetryReload: () => void
  onCancelEdit: (editButtonRef: RefObject<HTMLButtonElement | null>, toggleRef: RefObject<HTMLButtonElement | null>) => void
}) {
  const truncatedNoteId = useId()
  // Keyed on entry.id + overviewRevision + detailAttempt: clears fresh `value` synchronously on revision change or save,
  // while `latest` keeps the previous detail on screen (dimmed, aria-busy) until the refetch arrives.
  const { value, latest, error, cause } = useOwnedValue<MemoryEntryDetail>(
    (signal) => readMemoryEntry(entry.id, signal),
    `${entry.id}-${overviewRevision}-${detailAttempt}`,
    memoryFailure('entry details'),
    { land: () => toggleRef.current?.focus() },
  )
  const isEditing = editing?.entryId === entry.id
  const detailLoading = !value && !error
  const shown = value ?? (latest?.id === entry.id ? latest : undefined)
  const refreshing = detailLoading && !!shown
  const canEdit = !!value && !value.truncated
  const showTruncatedNote = !error && !!shown?.truncated
  const hasExtraBody = shown ? ((shown.body && shown.body !== entry.summary) || shown.truncated) : false

  useEffect(() => {
    if (value && isEditing && !editing?.busy) onDetailBodyLoaded(entry, value.body)
  }, [value, isEditing, editing?.busy, entry, onDetailBodyLoaded])

  return <div id={detailId} className="grid gap-3 border-x border-b border-line-strong bg-stripe px-gutter py-3 ps-[calc(var(--spacing-gutter)+24px)]">
    {keptForEdit && <p className="m-0 font-mono text-xs text-muted wrap-anywhere">
      shown because you are editing it
    </p>}
    {error ? <ReadFailure error={cause} />
      : !shown ? <p className="m-0 text-sm text-muted">loading details…</p>
      : <div aria-busy={refreshing || undefined} className={`grid gap-3${refreshing ? ' opacity-60' : ''}`}>
        {hasExtraBody && <div className="grid gap-1">
          <h4 className="m-0 font-mono text-xs font-medium text-muted">full text</h4>
          <p className="m-0 whitespace-pre-wrap font-mono text-base/[22px] text-fg wrap-anywhere">
            {shown.body}{shown.truncated && <span className="text-muted"> (shortened by engine)</span>}
          </p>
        </div>}
        <div className="grid gap-1">
          <h4 className="m-0 font-mono text-xs font-medium text-muted">source</h4>
          <Sources sources={shown.sources} />
        </div>
        {!!shown.versions.length && <div className="grid gap-1">
          <h4 className="m-0 font-mono text-xs font-medium text-muted">history</h4>
          <ol className="m-0 grid list-none gap-1 p-0 text-sm text-muted [&_time]:text-sm">
            {shown.versions.map((version) => <li key={version.version} className="wrap-anywhere">
              <span className="text-fg">{versionHeadline(version)}</span>
              {version.created_at && <> · <Ago iso={version.created_at} /></>}
              {versionSummary(version) && (version.kind === 'update' || version.kind === 'entry-update') && <> · {versionSummary(version)}</>}
            </li>)}
          </ol>
        </div>}
      </div>}
    {isEditing ? <InlineEditForm editing={editing} currentText={value?.body ?? entry.summary} detailLoading={detailLoading}
      canEdit={canEdit} detailTruncated={showTruncatedNote}
      onMountChange={onMountEditor} onDraftChange={onDraftChange} onUseSavedText={onUseSavedText}
      onSave={onSaveEdit} onReadAgain={onReadAgain} onRetryReload={onRetryReload}
      onCancel={() => onCancelEdit(editButtonRef, toggleRef)} />
      : <div className="flex flex-wrap items-center gap-2 pt-1">
        <Button ref={editButtonRef} className={actionButtonStyle} disabled={locked || !canEdit}
          aria-busy={detailLoading || undefined}
          aria-describedby={showTruncatedNote ? truncatedNoteId : undefined}
          aria-label={detailLoading ? `loading… ${quote(entry.summary)}` : `edit ${quote(entry.summary)}`}
          onClick={() => { if (value && !value.truncated) onStartEdit(entry, kindKey, kindName, index, value.body) }}>
          {detailLoading ? 'loading…' : 'edit'}
        </Button>
        {showTruncatedNote && <span id={truncatedNoteId} className="text-sm text-muted wrap-anywhere">
          this entry is too long to edit here.
        </span>}
      </div>}
  </div>
}

function EntryRow({
  entry, kindKey, kindName, index, busyId, expanded, keptForEdit, overviewRevision, detailAttempt, editing,
  registerToggle, onToggleOpen, onToggleEditingRow, onMountEditor, onDetailBodyLoaded, onStartEdit, onDraftChange,
  onUseSavedText, onSaveEdit, onReadAgain, onRetryReload, onCancelEdit, onAccept, onRequestDelete,
}: {
  entry: MemoryEntry
  kindKey: string
  kindName: string
  index: number
  busyId: string | null
  expanded: boolean
  keptForEdit?: boolean
  overviewRevision: string
  detailAttempt: number
  editing: EditingState | undefined
  registerToggle: (id: string, el: HTMLButtonElement | null) => void
  onToggleOpen: (id: string) => void
  onToggleEditingRow: (id: string, toggleRef: RefObject<HTMLButtonElement | null>) => void
  onMountEditor: (mounted: boolean) => void
  onDetailBodyLoaded: (entry: MemoryEntry, body: string) => void
  onStartEdit: (entry: MemoryEntry, kindKey: string, kindName: string, index: number, fullBody: string) => void
  onDraftChange: (draft: string) => void
  onUseSavedText: () => void
  onSaveEdit: (acceptAfter: boolean) => void
  onReadAgain: () => void
  onRetryReload: () => void
  onCancelEdit: (editButtonRef: RefObject<HTMLButtonElement | null>, toggleRef: RefObject<HTMLButtonElement | null>) => void
  onAccept: (entry: MemoryEntry, toggle: HTMLButtonElement | null) => void
  onRequestDelete: (target: DeleteTarget) => void
}) {
  const detailId = useId()
  const toggleRef = useRef<HTMLButtonElement>(null)
  const editButtonRef = useRef<HTMLButtonElement>(null)
  const isEditing = editing?.entryId === entry.id
  const open = expanded || isEditing
  const busy = busyId === entry.id
  const locked = !!busyId || !!editing?.busy
  const stateLabel = entry.automatic
    ? (entry.accepted ? 'saved automatically · accepted' : 'saved automatically · not yet accepted')
    : 'saved manually'

  return <li className="min-w-0">
    <button ref={(el) => { toggleRef.current = el; registerToggle(entry.id, el) }}
      type="button" aria-expanded={open} aria-controls={open ? detailId : undefined}
      className={rowToggleStyle} onClick={() => {
        if (isEditing) onToggleEditingRow(entry.id, toggleRef)
        else onToggleOpen(entry.id)
      }}>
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
    {/* Its state, when it changed, and the commands that need no full text stay on the row; opening it reads the full
        text, its source and history, and offers edit. */}
    <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 px-gutter pb-2 ps-[calc(var(--spacing-gutter)+24px)] font-mono text-2xs text-muted [&_time]:text-2xs">
      <span className="min-w-0 wrap-anywhere">{stateLabel}{entry.updated_at && <> · updated <Ago iso={entry.updated_at} /></>}</span>
      {entry.automatic && !entry.accepted && <Button className={actionButtonStyle} busy={busy} disabled={locked && !busy}
        aria-label={`accept ${quote(entry.summary)}`} onClick={() => onAccept(entry, toggleRef.current)}>
        {busy ? 'accepting…' : 'accept'}
      </Button>}
      <Button className={`danger ${actionButtonStyle}`} aria-haspopup="dialog" disabled={locked}
        aria-label={`delete ${quote(entry.summary)}`}
        onClick={(event) => openDialog(event, () => onRequestDelete({ entry, kindKey, index }))}>
        delete
      </Button>
    </div>
    {open && <ExpandedEntry detailId={detailId} entry={entry} kindKey={kindKey} kindName={kindName} index={index}
      locked={locked} keptForEdit={keptForEdit} overviewRevision={overviewRevision} detailAttempt={detailAttempt}
      editing={editing} toggleRef={toggleRef} editButtonRef={editButtonRef} onMountEditor={onMountEditor}
      onDetailBodyLoaded={onDetailBodyLoaded} onStartEdit={onStartEdit} onDraftChange={onDraftChange}
      onUseSavedText={onUseSavedText} onSaveEdit={onSaveEdit} onReadAgain={onReadAgain} onRetryReload={onRetryReload}
      onCancelEdit={onCancelEdit} />}
  </li>
}

function InlineDeletedRow({ item, resultRef, onUndo, onDismiss, onReadAgain }: {
  item: InlineDeleted
  resultRef: RefObject<HTMLDivElement | null>
  onUndo: () => void
  onDismiss: () => void
  onReadAgain: () => void
}) {
  // The undo's refused or stale outcome, on the surface's alert; the row keeps the same text.
  useOwnedWrite(() => false, { outcome: item.error?.text })
  return <li className="min-w-0">
    <div ref={resultRef} tabIndex={-1} role={item.error ? undefined : 'status'}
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

function VersionDetail({ version, onDiffLoaded, focus }: {
  version: MemoryVersion
  onDiffLoaded: (diff: string, version: MemoryVersion) => void
  focus: () => void
}) {
  const { value, error, cause } = useOwnedValue<MemoryVersionDetail>((signal) => readMemoryVersion(version.version, signal), version.version,
    memoryFailure('this update'), { land: focus })
  const [showDiff, setShowDiff] = useState(false)
  const diffId = useId()

  useEffect(() => {
    if (value?.diff) onDiffLoaded(value.diff, version)
  }, [value?.diff, version, onDiffLoaded])

  if (error) return <ReadFailure error={cause} />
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
    </div>
    {showDiff && value.diff && <div id={diffId} className="grid gap-1">
      <Diff text={value.diff} />
      {value.diff_truncated && <p className="m-0 text-xs text-muted">the diff is shortened to 64 KiB by the engine.</p>}
    </div>}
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
    {/* Its id and undo stay on the row; opening it reads its source and raw diff. */}
    <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 px-gutter pb-2 ps-[calc(var(--spacing-gutter)+24px)] font-mono text-2xs text-muted">
      <span>change <span className="font-code">{version.version.slice(0, 8)}</span></span>
      <Button className={`danger ${actionButtonStyle}`} aria-haspopup="dialog" disabled={pending}
        aria-label={`undo ${headline}`}
        onClick={(event) => openDialog(event, () => onRequestUndo(version))}>
        undo
      </Button>
    </div>
    {open && <div id={detailId} className="grid gap-3 border-x border-b border-line-strong bg-stripe px-gutter py-3 ps-[calc(var(--spacing-gutter)+24px)]">
      <VersionDetail version={version} onDiffLoaded={onDiffLoaded} focus={() => toggleRef.current?.focus()} />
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
    {value.block === null ? <>
      <p className="m-0 text-sm text-muted">no memory block in the current prompt yet.</p>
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
        <p className="m-0 font-mono text-xs text-muted wrap-anywhere">session <span className="font-code">{value.session_id}</span></p>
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
  // The prompt's own read: its alert (when the failure is one to announce) retries it from the heading.
  const { value, error, cause } = useOwnedValue<MemoryPrompt>(readMemoryPrompt, `prompt-${attempt}`, (cause) => {
    const failed = promptErrorText(cause)
    return failed.alert && (failed.retryable ? failed.message : { text: failed.message, retry: false })
  }, { land: home })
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

  const readAgain = () => { home(); setAttempt((n) => n + 1) }
  const refresh = <Button className={actionButtonStyle} onClick={readAgain}>read again</Button>
  const failed = error ? promptErrorText(cause) : undefined
  let content: ReactNode
  if (failed) {
    const info = failed
    content = <div className="grid gap-2.5 px-gutter py-3">
      <p className="m-0 text-sm text-muted wrap-anywhere">{info.message}</p>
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
  const { latest: versions, error, cause } = useOwnedValue<MemoryVersion[]>(readMemoryLog, `log-${attempt}`, memoryFailure('recent updates'), { land: home })
  // Names of deleted entries, read best-effort from version diffs: a failure keeps the row's fallback text.
  const names = useOwnedRead<MemoryVersionDetail>(() => false)
  const { run: readName, abort: stopNames } = names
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
    let stopped = false
    void (async () => {
      for (const version of missing) {
        if (stopped) return
        await readName((signal) => readMemoryVersion(version.version, signal), { value: (detail) => onDiffLoaded(detail.diff, version) })
      }
    })()
    return () => { stopped = true; stopNames() }
  }, [versions, entriesById, onDiffLoaded, readName, stopNames])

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
    {error ? <ReadFailure error={cause} />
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
  const errorId = useId()
  const completedRef = useRef(false)
  // The confirmed write's outcome, shown on the dialog's own surface (`Shown` below), not the page behind it.
  const confirms = useOwnedWrite(() => false, { outcome: error?.text, shared: true })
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
    {(cancel, complete) => <OutageSurface>
      {/* A modal is its own surface: its refusal is announced inside it. */}
      <SurfaceAlert className="sr-only" />
      <Shown problem={confirms.problem} />
      {error && <p id={errorId} className="form-error m-0 text-xs text-danger empty:hidden">{error.text}</p>}
      <div className="actions flex flex-wrap items-center gap-2">
        {cancel}
        {error?.reread ? <Button onClick={() => { completedRef.current = true; complete(onReadAgain) }}>read again</Button>
          : <Button className="danger" busy={busy} failed={!!error} aria-describedby={error ? errorId : undefined} onClick={async () => {
            if (!open || busy) return
            setBusy(true)
            setError(undefined)
            try {
              const afterClose = await confirms.run(onConfirm)
              completedRef.current = true
              complete(afterClose)
            } catch (err) {
              setError(writeErrorText(err))
            } finally {
              setBusy(false)
            }
          }}>{busy ? busyLabel : label}</Button>}
      </div>
    </OutageSurface>}
  </Dialog>
}

export function AgentMemory({ onClose: _onClose }: { onClose?: () => void }) {
  const params = useUrlParams()
  const navigate = useNavigate()
  const navType = useNavigationType()
  const requested = params.get('memory')
  const view: MemoryView = parseMemoryView(params)
  const targetGroup = view === 'saved' ? params.get('group')?.trim() || null : null
  const [zetaNeeded, setZetaNeeded] = useState(view !== 'people')
  const [peopleBusy, setPeopleBusy] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [detailAttempt, setDetailAttempt] = useState(0)
  const reread = useCallback(() => setAttempt((n) => n + 1), [])
  const bumpDetailAttempt = useCallback(() => setDetailAttempt((n) => n + 1), [])
  useEffect(() => {
    if (view !== 'people') setZetaNeeded(true)
  }, [view])
  // The overview's own read. Its failure is said below, where the view knows whether an editor's reload owns it.
  const overviewRead = useOwnedValue<MemoryOverview>(
    // Off (still loading) until a zeta view needs it.
    zetaNeeded ? readMemory : undefined,
    zetaNeeded ? `memory-${attempt}` : 'memory-idle',
    () => false,
  )
  const { value, latest: overview, error, cause } = overviewRead

  const [query, setQuery] = useState('')
  const [busyId, setBusyId] = useState<string | null>(null)
  const [status, setStatus] = useState<StatusBanner>()
  const [announcement, setAnnouncement] = useState('')
  const [expandedIds, setExpandedIds] = useState<Set<string>>(() => new Set())
  const [inlineDeleted, setInlineDeleted] = useState<InlineDeleted>()
  const [deleting, setDeleting] = useState<DeleteTarget>()
  const [undoing, setUndoing] = useState<MemoryVersion>()
  const [updatesSettled, setUpdatesSettled] = useState(false)
  const markUpdatesSettled = useCallback(() => setUpdatesSettled(true), [])

  const sectionRef = useRef<HTMLElement>(null)
  const statusRef = useRef<HTMLParagraphElement>(null)
  const inlineResultRef = useRef<HTMLDivElement>(null)
  const rowToggleRefs = useRef(new Map<string, HTMLButtonElement>())
  const kindHeadingRefs = useRef(new Map<string, HTMLHeadingElement>())
  const addButtonRefs = useRef(new Map<string, HTMLButtonElement>())
  const pendingFocusEntryIdRef = useRef<string | null>(null)
  const focusedGroupRef = useRef<string | null>(null)
  const prevViewRef = useRef<MemoryView>(view)
  const revisionRef = useRef<string | undefined>(undefined)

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

  const home = useCallback(() => {
    const h1 = sectionRef.current?.querySelector('h1')
    if (h1) focusLanding(h1)
  }, [])
  usePanelLanding(home)

  // On history Back/Forward between saved, people, and pipeline, land focus on the heading (WebKit otherwise falls to body).
  const personParam = params.get('person')
  useEffect(() => {
    if (prevViewRef.current !== view) {
      prevViewRef.current = view
      if (view === 'saved') setUpdatesSettled(false)
      if (navType === 'POP' && requested !== 'prompt' && !targetGroup && !personParam) home()
    }
  }, [view, navType, requested, targetGroup, personParam, home])

  // When linked to a specific saved-memory group (e.g. /agent?memory&group=people), focus that group heading once loaded.
  useEffect(() => {
    if (view !== 'saved' || !targetGroup) {
      focusedGroupRef.current = null
      return
    }
    if (!overview || focusedGroupRef.current === targetGroup) return
    focusedGroupRef.current = targetGroup
    const frame = requestAnimationFrame(() => {
      const heading = kindHeadingRefs.current.get(targetGroup)
      if (heading?.isConnected) {
        heading.scrollIntoView({ block: 'start' })
        focusLanding(heading)
      } else {
        home()
      }
    })
    return () => cancelAnimationFrame(frame)
  }, [view, targetGroup, overview, home])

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
      if (toggle) {
        scrollRowIntoView(toggle)
        focusLanding(toggle)
      }
    }
  }, [overview, entriesById, inlineDeleted])

  const editor = useMemoryEditor({
    overview,
    overviewError: error,
    overviewCause: cause,
    entriesById,
    currentRevision,
    noteRevision,
    reread,
    bumpDetailAttempt,
    setExpandedIds,
    setStatus,
    setAnnouncement,
    pendingFocusEntryIdRef,
    kindHeadingRefs,
    addButtonRefs,
    home,
  })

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
      ...overview.kinds.map((kind) => ({ ...kind, matchCount: kind.entries.length, addable: true })),
      ...(legacyEntries.length > 0 || inlineDeleted?.kindKey === 'legacy' || editor.editing?.kindKey === 'legacy'
        ? [{
          key: 'legacy',
          name: 'Legacy',
          description: 'Whole-kind documents saved outside individual entries.',
          entries: legacyEntries,
          matchCount: legacyEntries.length,
          addable: false,
        }] : []),
      ...(unknownEntries.length > 0 || inlineDeleted?.kindKey === 'other' || editor.editing?.kindKey === 'other'
        ? [{
          key: 'other',
          name: 'Other',
          description: 'Saved entries not assigned to a kind.',
          entries: unknownEntries,
          matchCount: unknownEntries.length,
          addable: false,
        }] : []),
    ].map((kind) => {
      const entries = inlineDeleted ? kind.entries.filter((entry) => entry.id !== inlineDeleted.entryId) : kind.entries
      return { ...kind, entries, matchCount: entries.length }
    })
    if (!terms.length) return base
    return base
      .map((kind) => {
        let matchCount = 0
        let keptEntryId: string | undefined
        const entries = kind.entries.filter((entry) => {
          if (entryMatches(entry, terms)) {
            matchCount++
            return true
          }
          if (editor.editing?.entryId === entry.id) {
            keptEntryId = entry.id
            return true
          }
          return false
        })
        return { ...kind, entries, matchCount, keptEntryId }
      })
      .filter((kind) => kind.entries.length > 0 || inlineDeleted?.kindKey === kind.key || editor.editing?.kindKey === kind.key || editor.adding?.kindKey === kind.key)
  }, [overview, terms, inlineDeleted, editor.editing?.entryId, editor.editing?.kindKey, editor.adding?.kindKey])

  const matched = useMemo(() => groups.reduce((sum, kind) => sum + kind.matchCount, 0), [groups])

  const toggleExpanded = (id: string) => {
    setExpandedIds((current) => {
      const next = new Set(current)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const onAccept = async (entry: MemoryEntry, toggle: HTMLButtonElement | null) => {
    const revision = currentRevision()
    if (!revision || busyId) return
    setBusyId(entry.id)
    setStatus(undefined)
    try {
      const { revision: nextRevision } = await writes.run(() => changeMemory({ op: 'accept', revision, target: entry.id }))
      noteRevision(nextRevision)
      setAnnouncement(`accepted ${endSentence(quote(entry.summary))}`)
      if (toggle) {
        scrollRowIntoView(toggle)
        focusLanding(toggle)
      }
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
      const { revision: nextRevision } = await writes.run(async () =>
        changeMemory({ op: 'undo', revision, target: findDeletionVersion(await readMemoryLog(new AbortController().signal), target.entryId) }))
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
    if (nextToggle?.isConnected) { scrollRowIntoView(nextToggle); focusLanding(nextToggle); return }
    const heading = kindHeadingRefs.current.get(target.kindKey)
    if (heading?.isConnected) { heading.scrollIntoView({ block: 'nearest' }); focusLanding(heading); return }
    home()
  }

  const switchView = (next: MemoryView) => {
    if (next === view) return
    setStatus(undefined)
    navigate(memoryUrl({ view: next }))
  }

  const openSavedGroup = useCallback((group: 'people' | 'commitments') => {
    setStatus(undefined)
    setQuery('')
    navigate(memoryUrl({ view: 'saved', group }))
  }, [navigate])

  const showSearch = view === 'saved' && !!overview && (total > 0 || !!trimmed)
  const showOverviewReadBanner = view !== 'people' && error && !!overview && !editor.editing?.reloadError && !editor.adding?.reloadError
  const overviewReadError = showOverviewReadBanner ? overviewErrorText(cause) : undefined
  // A failed overview read, with no overview yet or above the last loaded one, goes to the surface's alert.
  const overviewFailure = view !== 'people' && error && !overview ? overviewErrorText(cause) : overviewReadError
  useShown(overviewFailure && { text: overviewFailure.message, read: true,
    retry: overviewFailure.retryable ? () => { if (!overview) home(); overviewRead.retry() } : undefined })
  // Every memory write of the page; a danger status (a refused or unconfirmed write) is its outcome, and the status line
  // keeps it as plain text.
  const writes = useOwnedWrite(() => false, { outcome: view !== 'people' && status?.tone === 'danger' && status.text })

  let body: ReactNode
  if (view === 'people') {
    body = <AgentPeople onOpenSavedGroup={openSavedGroup} onBusyChange={setPeopleBusy} home={home} />
  } else if (error && !overview) {
    body = null
  } else if (!overview) {
    body = <StateMessage message="loading memory…" />
  } else if (view === 'pipeline') {
    body = <div className="grid gap-0">
      <UpdatesSection attempt={attempt} entriesById={entriesById} pending={!!undoing || !!busyId}
        onRequestUndo={(version) => setUndoing(version)}
        onSettled={markUpdatesSettled}
        home={home} />
      <PromptSection initialOpen={requested === 'prompt'} focusReady={updatesSettled} home={home} />
      <AgentCompactions />
    </div>
  } else {
    body = <div className="grid gap-0 pb-6">
      {total === 0 && <p className="m-0 px-gutter pt-3 pb-1 text-sm text-muted">nothing is saved yet.</p>}
      {trimmed && matched === 0 && !inlineDeleted && !editor.editing && !editor.adding ? <StateMessage message={`no saved entries match “${trimmed}”.`}
        action={<Button onClick={() => setQuery('')}>clear search</Button>} />
        : groups.map((kind) => {
          const deletedHere = inlineDeleted?.kindKey === kind.key ? inlineDeleted : undefined
          const goneHere = editor.editingGone?.kindKey === kind.key ? editor.editingGone : undefined
          const addingHere = editor.adding?.kindKey === kind.key ? editor.adding : undefined
          const rows: ReactNode[] = kind.entries.map((entry, idx) =>
            <EntryRow key={entry.id} entry={entry} kindKey={kind.key} kindName={kind.name} index={idx}
              busyId={busyId} expanded={expandedIds.has(entry.id)} keptForEdit={kind.keptEntryId === entry.id}
              overviewRevision={overview.revision} detailAttempt={detailAttempt}
              editing={editor.editing?.entryId === entry.id ? editor.editing : undefined}
              registerToggle={registerToggle} onToggleOpen={toggleExpanded}
              onToggleEditingRow={editor.onToggleEditingRow}
              onMountEditor={editor.setOpenEditorMounted}
              onDetailBodyLoaded={editor.onDetailBodyLoaded}
              onStartEdit={editor.onStartEdit}
              onDraftChange={editor.onDraftChangeEdit}
              onUseSavedText={editor.onUseSavedText}
              onSaveEdit={(acceptAfter) => void editor.onSaveEdit(acceptAfter)}
              onReadAgain={editor.onReadAgainEdit}
              onRetryReload={editor.onRetryEditReload}
              onCancelEdit={editor.onCancelEdit}
              onAccept={(row, toggle) => void onAccept(row, toggle)}
              onRequestDelete={(target) => setDeleting(target)} />)
          if (goneHere) {
            rows.splice(Math.min(goneHere.index, rows.length), 0,
              <ConflictGoneRow key="__conflict_gone__" editing={goneHere} addableKinds={addableKinds}
                onMountChange={editor.setOpenEditorMounted}
                onDraftChange={editor.onDraftChangeEdit}
                onAddNew={(targetKindKey) => void editor.onAddFromGoneEdit(targetKindKey)}
                onReadAgain={editor.onReadAgainEdit}
                onRetryReload={editor.onRetryEditReload}
                onCancel={() => editor.onCancelEdit()} />)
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
                {kind.name}{trimmed && <span className="font-normal text-muted tabular-nums"> {kind.matchCount}</span>}
              </h2>
              {kind.addable && <Button ref={(el) => registerAddButton(kind.key, el)}
                className={headerAddButtonStyle}
                aria-pressed={!!addingHere}
                aria-controls={addingHere ? `memory-add-${kind.key}` : undefined}
                aria-label={`add to ${kind.name}`}
                disabled={!!addingHere || !!busyId || !!editor.editing?.busy || !!editor.adding?.busy}
                onClick={() => editor.onOpenAdd(kind.key, kind.name)}>
                add
              </Button>}
            </div>
            {kind.description && <p className="m-0 px-gutter pt-1.5 font-mono text-2xs text-muted wrap-anywhere">{kind.description}</p>}
            {addingHere && <AddEntryForm adding={addingHere}
              onMountChange={editor.setOpenEditorMounted}
              onDraftChange={editor.onDraftChangeAdd}
              onSubmit={() => void editor.onSubmitAdd()}
              onReadAgain={editor.onReadAgainAdd}
              onRetryReload={editor.onRetryAddReload}
              onCancel={editor.onCancelAdd} />}
            {rows.length > 0 ? <ul className="m-0 list-none p-0">{rows}</ul>
              : trimmed ? <p className="m-0 px-gutter py-2.5 text-sm text-muted wrap-anywhere">no matches.</p>
              : !addingHere && <p className="m-0 px-gutter py-2.5 text-sm text-muted wrap-anywhere">nothing saved.</p>}
          </section>
        })}
      <p className="m-0 px-gutter pt-3 font-mono text-2xs text-muted wrap-anywhere">automatic saving: {overview.automatic === false ? 'off on this host; the agent saves nothing on its own, existing entries stay' : overview.automatic ? 'on' : 'unknown'}. saved facts stay on this host only.</p>
    </div>
  }

  const undoSummary = undoing ? versionSummary(undoing) : ''

  return <section ref={sectionRef} className="flex min-h-0 flex-1 flex-col" aria-label="memory">
    <AgentMemoryHeader />
    <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-2 gap-y-1.5 border-b border-line-soft bg-toolbar px-gutter py-1.5 max-[700px]:[&_.segmented_label>span]:hidden">
      <Segmented label="memory view" name="agent-memory-view" value={view} options={views} onChange={switchView} />
      {showSearch && <div className="flex min-w-0 flex-1 items-center justify-end gap-x-3 max-[700px]:min-w-[10rem] max-[700px]:has-[input:not(:placeholder-shown)]:basis-full">
        <div className="min-w-0 w-64 max-w-full max-[700px]:w-full [&_.search-field]:w-full">
          <SearchField label="search saved memory" placeholder="search" value={query} onChange={setQuery} />
        </div>
        <span role="status" aria-live="polite" className="font-mono text-xs text-muted tabular-nums whitespace-nowrap max-[700px]:hidden">
          {trimmed && `${matched} of ${total} ${total === 1 ? 'entry' : 'entries'}`}
        </span>
      </div>}
      {showSearch && trimmed && <span role="status" aria-live="polite" className="hidden basis-full font-mono text-xs text-muted tabular-nums max-[700px]:block">
        {`${matched} of ${total} ${total === 1 ? 'entry' : 'entries'}`}
      </span>}
    </div>
    {view !== 'people' && status && <p ref={statusRef} tabIndex={-1} role={status.tone === 'danger' ? undefined : 'status'}
      className={`m-0 flex min-h-target-pointer shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-line-soft bg-stripe px-gutter py-1.5 font-mono text-sm outline-none focus:focus-indicator focus:-outline-offset-2 ${
        status.tone === 'danger' ? 'text-danger' : status.tone === 'warn' ? 'text-orange' : 'text-fg'}`}>
      <span className="min-w-0 wrap-anywhere">{status.text}</span>
      <span className="flex shrink-0 items-center gap-2">
        {status.reread && <Button className={actionButtonStyle} onClick={() => { setStatus(undefined); if (!editor.focusOpenEditor()) home(); reread() }}>read again</Button>}
        <Button className={`ghost ${actionButtonStyle}`} aria-label="dismiss status" onClick={() => { setStatus(undefined); home() }}>dismiss</Button>
      </span>
    </p>}
    <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">{announcement}</p>
    <div className="min-h-0 flex-1 overflow-y-auto" role="region" aria-busy={view === 'people' ? peopleBusy : (!error && !value)}
      aria-label={view === 'pipeline' ? 'memory pipeline' : view === 'people' ? 'people and commitments' : 'saved memory'} tabIndex={0}>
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
        const { revision: nextRevision } = await writes.run(() => changeMemory({ op: 'resolve', revision, target: target.entry.id }))
        noteRevision(nextRevision)
        forgetSavedDraft(target.entry.id)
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
        const { revision: nextRevision } = await writes.run(() => changeMemory({ op: 'undo', revision, target: target.version }))
        noteRevision(nextRevision)
        return () => {
          reread()
          setStatus({ tone: 'good', text: 'undone. update history has a new undo entry.' })
        }
      }} />
  </section>
}

// Shows the dialog's own write (registered `shared`, outside its surface) on the dialog's surface.
function Shown({ problem }: { problem: Problem | undefined }) {
  useShown(problem)
  return null
}
