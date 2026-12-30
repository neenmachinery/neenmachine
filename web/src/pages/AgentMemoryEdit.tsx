// Editor state, handlers, and inline forms for /agent?memory (NM-280).
import {
  type Dispatch, type KeyboardEvent, type RefObject, type SetStateAction,
  useCallback, useEffect, useId, useLayoutEffect, useRef, useState,
} from 'react'
import { Button, composing, focusLanding } from '../ui'
import { useOwnedRead, useOwnedWrite } from './agentOutage'
import { changeMemory, MainRefusal, type MemoryEntry, type MemoryOverview } from './agentMainApi'

const MAX_CONTENT_BYTES = 4 * 1024
const MAX_SEEN_SUMMARIES = 500
const MAX_SAVED_DRAFTS = 100
const DIRTY_EDIT_NOTICE = 'finish or cancel the open edit first.'
const DIRTY_ADD_NOTICE = 'finish or cancel the new entry first.'

// Bounded session cache of entry summaries so pipeline rows can name deleted entries by text.
export const seenSummaries = new Map<string, string>()

export function rememberSummary(id: string, summary: string) {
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

// Bounded session cache of cancelled dirty drafts, restored on the next edit of the same entry.
const savedDrafts = new Map<string, string>()

function rememberDraft(entryId: string, draft: string) {
  savedDrafts.delete(entryId)
  savedDrafts.set(entryId, draft)
  while (savedDrafts.size > MAX_SAVED_DRAFTS) {
    const oldest = savedDrafts.keys().next().value
    if (oldest === undefined) break
    savedDrafts.delete(oldest)
  }
}

export function forgetSavedDraft(entryId: string) {
  savedDrafts.delete(entryId)
}

export const code = (error: unknown) => error instanceof MainRefusal ? error.code : ''
export const failure = (error: unknown, fallback: string) => error instanceof MainRefusal && error.code ? error.message : fallback
export const fullQuote = (text: string) => `“${text}”`
export const inlineQuote = (text: string) => `“${text.replace(/\s+/g, ' ').trim()}”`

// Cut quoted announcement text at the last word boundary before 72 characters.
function truncateWords(text: string, limit = 72): string {
  const cleaned = text.replace(/\s+/g, ' ').trim()
  if (cleaned.length <= limit) return cleaned
  const slice = cleaned.slice(0, limit)
  const boundary = slice.lastIndexOf(' ')
  const cut = boundary > 0 ? slice.slice(0, boundary) : slice
  return `${cut.replace(/[.,;:!?\s]+$/, '')}…`
}

export const quote = (text: string) => `“${truncateWords(text, 72)}”`
const conflictQuote = (text: string) => `“${truncateWords(text, 120)}”`
export const endSentence = (quoted: string) => /[.!?…]”$/.test(quoted) ? quoted : `${quoted}.`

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

export const actionButtonStyle = 'scroll-mt-[60px] max-[700px]:scroll-mt-[68px] pointer-coarse:scroll-mt-[68px] max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse'

// Scroll a landing row into view below the sticky kind header; tall rows align to the top so their first lines stay visible.
export function scrollRowIntoView(el: HTMLElement | null) {
  if (!el) return
  const region = el.closest('[role="region"]')
  const regionHeight = region ? region.clientHeight : window.innerHeight
  const header = el.closest('section')?.querySelector('h2')?.parentElement
  const headerHeight = header ? header.getBoundingClientRect().height : 0
  const margin = parseFloat(getComputedStyle(el).scrollMarginTop) || 0
  const available = regionHeight - Math.max(headerHeight, margin)
  el.scrollIntoView({ block: el.getBoundingClientRect().height > available ? 'start' : 'nearest' })
}

const editorTextareaStyle = 'box-border block w-full min-w-0 max-h-64 overflow-y-auto resize-y border border-line-strong bg-canvas px-2.5 py-2 font-mono text-base/[22px] text-fg outline-none placeholder:text-muted focus-visible:border-fg focus-visible:focus-indicator max-[700px]:text-input-touch pointer-coarse:text-input-touch'

function fitTextarea(el: HTMLTextAreaElement | null) {
  if (!el) return
  const prevScrollTop = el.scrollTop
  el.style.height = 'auto'
  const border = el.offsetHeight - el.clientHeight
  const max = parseFloat(getComputedStyle(el).maxHeight) || 256
  el.style.height = `${Math.min(el.scrollHeight + border, max)}px`
  el.scrollTop = prevScrollTop
}

export type WriteError = { text: string; stale: boolean; reread: boolean }
export type StatusBanner = { tone: 'good' | 'warn' | 'danger'; text: string; reread?: boolean }

export function overviewErrorText(error: unknown): { message: string; retryable: boolean } {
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

export function writeErrorText(error: unknown): WriteError {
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
    return {
      stale: false,
      reread: false,
      text: 'the engine refused this change. check that the text is not blank and has no unsupported control characters, then try again.',
    }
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

export type EditingState = {
  entryId: string
  kindKey: string
  kindName: string
  index: number
  original: string
  draft: string
  restoredDraft?: boolean
  automatic: boolean
  accepted: boolean
  busy: false | 'save' | 'save-accept' | 'add-new'
  error?: string
  errorReread?: { wantAccept: boolean }
  notice?: string
  info?: string
  reloadError?: { message: string; wantAccept: boolean; fromSave: boolean }
  focusTick: number
  conflict?: {
    phase: 'reloading' | 'stale' | 'gone'
    wantAccept: boolean
    rereadOnly?: boolean
    fromSave?: boolean
  }
}

export type AddingState = {
  kindKey: string
  kindName: string
  draft: string
  busy: boolean
  error?: string
  errorReread?: boolean
  notice?: string
  info?: string
  reloadError?: string
  focusTick: number
  stale?: 'reloading' | 'ready'
  rereadOnly?: boolean
}

type PendingEditReload = {
  prevOverview: MemoryOverview | undefined
  entryId: string
  wantAccept: boolean
  cause: 'memory_stale' | 'memory_rejected' | 'reread'
  errorText: string
  fromSave: boolean
}

type PendingAddReload = {
  prevOverview: MemoryOverview | undefined
  kindKey: string
  cause: 'memory_stale' | 'reread'
}

const isEditDirty = (state: EditingState | undefined) =>
  !!state && (state.draft !== state.original || state.conflict !== undefined || state.reloadError !== undefined)

const isAddDirty = (state: AddingState | undefined) =>
  !!state && (state.draft.length > 0 || state.stale !== undefined || state.reloadError !== undefined)

function ByteHint({ text }: { text: string }) {
  const bytes = utf8Bytes(normalizeContent(text))
  if (bytes < 3000) return null
  return <span className={`font-mono text-xs tabular-nums ${bytes > MAX_CONTENT_BYTES ? 'text-danger' : 'text-muted'}`}>
    {bytes.toLocaleString()} / {MAX_CONTENT_BYTES.toLocaleString()} bytes
  </span>
}

export function InlineEditForm({
  editing, currentText, detailLoading, canEdit, detailTruncated,
  onMountChange, onDraftChange, onUseSavedText, onSave, onReadAgain, onRetryReload, onCancel,
}: {
  editing: EditingState
  currentText: string
  detailLoading: boolean
  canEdit: boolean
  detailTruncated: boolean
  onMountChange: (mounted: boolean) => void
  onDraftChange: (draft: string) => void
  onUseSavedText: () => void
  onSave: (acceptAfter: boolean) => void
  onReadAgain: () => void
  onRetryReload: () => void
  onCancel: () => void
}) {
  const fieldId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const alertRef = useRef<HTMLParagraphElement>(null)
  const pending = editing.automatic && !editing.accepted
  const reloading = editing.conflict?.phase === 'reloading'
  const stale = editing.conflict?.phase === 'stale'
  const saveAgain = stale && !!editing.conflict?.fromSave
  const busy = !!editing.busy
  const saveBlocked = reloading || detailLoading || !canEdit
  const truncatedId = useId()
  // The form's problems go to the surface's alert; the lines below keep them as plain text.
  // The editor's refused or stale save, on the surface's alert; the editor keeps the same text.
  useOwnedWrite(() => false, { outcome: [editing.notice, stale && 'memory changed since you opened it.', editing.error].filter(Boolean).join(' ') })
  // The editor's reload (the memory read again) that failed; its retry reloads it.
  useOwnedRead(() => editing.reloadError?.message, { again: onRetryReload })

  useEffect(() => {
    onMountChange(true)
    return () => onMountChange(false)
  }, [onMountChange])

  useLayoutEffect(() => {
    fitTextarea(textareaRef.current)
  }, [editing.entryId, editing.draft])

  useEffect(() => {
    formRef.current?.scrollIntoView({ block: 'nearest' })
    const el = textareaRef.current
    if (!el) return
    el.focus({ preventScroll: true })
    const end = el.value.length
    el.setSelectionRange(end, end)
    el.scrollTop = el.scrollHeight
  }, [editing.entryId])

  useEffect(() => {
    if (editing.focusTick === 0) return
    formRef.current?.scrollIntoView({ block: 'center' })
    textareaRef.current?.focus({ preventScroll: true })
  }, [editing.focusTick])

  useEffect(() => {
    if (!stale) return
    alertRef.current?.scrollIntoView({ block: 'nearest' })
    alertRef.current?.focus({ preventScroll: true })
  }, [stale])

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  return <form ref={formRef} className="grid scroll-mt-[60px] max-[700px]:scroll-mt-[68px] gap-2.5 border border-line-strong bg-canvas p-3" onKeyDown={onKeyDown}
    onSubmit={(event) => { event.preventDefault(); if (!saveBlocked) onSave(pending && editing.conflict?.wantAccept === true) }}>
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <label htmlFor={fieldId} className="font-mono text-xs font-medium text-muted">edit memory text</label>
      <ByteHint text={editing.draft} />
    </div>
    {editing.restoredDraft && <div className="flex flex-wrap items-center justify-between gap-2 bg-stripe px-2 py-1 font-mono text-sm text-muted wrap-anywhere">
      <span>restored your unsaved draft</span>
      <Button className={actionButtonStyle} disabled={busy} onClick={() => {
        onUseSavedText()
        requestAnimationFrame(() => textareaRef.current?.focus({ preventScroll: true }))
      }}>
        use saved text
      </Button>
    </div>}
    {editing.notice && <p className="m-0 px-2 py-1 font-mono text-sm text-orange wrap-anywhere">
      {editing.notice}
    </p>}
    {editing.info && <p role="status" className="m-0 px-2 py-1 font-mono text-sm text-muted wrap-anywhere">
      {editing.info}
    </p>}
    {reloading && <p role="status" className="m-0 px-2 py-1 font-mono text-sm text-orange wrap-anywhere">
      {editing.conflict?.rereadOnly
        ? 'reloading current memory…'
        : 'memory changed since you opened it. reloading current memory…'}
    </p>}
    {stale && <p ref={alertRef} tabIndex={-1}
      className="m-0 scroll-mt-[60px] max-[700px]:scroll-mt-[68px] pointer-coarse:scroll-mt-[68px] px-2 py-1 font-mono text-sm text-orange outline-none wrap-anywhere focus:focus-indicator">
      {currentText.trim()
        ? `memory changed since you opened it. now: ${conflictQuote(currentText)}`
        : 'memory changed since you opened it.'}
    </p>}
    {editing.reloadError && <div className="flex flex-wrap items-center justify-between gap-2 px-2 py-1 font-mono text-sm text-danger wrap-anywhere">
      <span>{editing.reloadError.message}</span>
    </div>}
    <textarea ref={textareaRef} id={fieldId} rows={3} className={editorTextareaStyle}
      value={editing.draft} disabled={busy} aria-describedby={detailTruncated ? truncatedId : undefined}
      onChange={(event) => onDraftChange(event.target.value)} />
    {detailTruncated && <p id={truncatedId} className="m-0 font-mono text-sm text-muted wrap-anywhere">
      this entry is too long to edit here.
    </p>}
    {pending && <p className="m-0 text-sm text-muted wrap-anywhere">
      this entry was saved automatically. editing keeps it pending, so a later automatic update can still replace it. use “save and accept” to keep your edit.
    </p>}
    {editing.error && <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-sm text-danger wrap-anywhere">
      <span>{editing.error}</span>
      {editing.errorReread && <Button className={actionButtonStyle} disabled={busy || reloading} onClick={() => {
        onReadAgain()
        requestAnimationFrame(() => textareaRef.current?.focus({ preventScroll: true }))
      }}>read again</Button>}
    </div>}
    <div className="flex flex-wrap items-center gap-2">
      {pending ? <>
        <Button className={`primary ${actionButtonStyle}`} busy={editing.busy === 'save-accept'}
          disabled={saveBlocked || editing.busy === 'save'}
          onClick={() => onSave(true)}>
          {editing.busy === 'save-accept' ? 'saving…' : detailLoading ? 'loading…' : saveAgain && editing.conflict?.wantAccept ? 'save and accept again' : 'save and accept'}
        </Button>
        <Button className={actionButtonStyle} busy={editing.busy === 'save'}
          disabled={saveBlocked || editing.busy === 'save-accept'}
          onClick={() => onSave(false)}>
          {editing.busy === 'save' ? 'saving…' : saveAgain && !editing.conflict?.wantAccept ? 'save again' : 'save'}
        </Button>
      </> : <Button type="submit" className={`primary ${actionButtonStyle}`} busy={editing.busy === 'save'} disabled={saveBlocked}>
        {editing.busy === 'save' ? 'saving…' : detailLoading ? 'loading…' : saveAgain ? 'save again' : 'save'}
      </Button>}
      <Button className={`ghost ${actionButtonStyle}`} disabled={busy} onClick={onCancel}>cancel</Button>
    </div>
  </form>
}

export function ConflictGoneRow({ editing, addableKinds, onMountChange, onDraftChange, onAddNew, onReadAgain, onRetryReload, onCancel }: {
  editing: EditingState
  addableKinds: { key: string; name: string }[]
  onMountChange: (mounted: boolean) => void
  onDraftChange: (draft: string) => void
  onAddNew: (kindKey: string) => void
  onReadAgain: () => void
  onRetryReload: () => void
  onCancel: () => void
}) {
  const fieldId = useId()
  const kindId = useId()
  const panelRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const initialKind = addableKinds.some((k) => k.key === editing.kindKey)
    ? editing.kindKey
    : (addableKinds[0]?.key ?? '')
  const [targetKind, setTargetKind] = useState(initialKind)
  const canPickKind = !addableKinds.some((k) => k.key === editing.kindKey) && addableKinds.length > 1
  const busy = !!editing.busy
  const reloading = editing.conflict?.phase === 'reloading'
  // The editor's refused or stale save, on the surface's alert; the editor keeps the same text.
  useOwnedWrite(() => false, { outcome: [editing.notice, !reloading && 'memory changed since you opened it: this entry was changed or removed.', editing.error].filter(Boolean).join(' ') })
  // The editor's reload (the memory read again) that failed; its retry reloads it.
  useOwnedRead(() => editing.reloadError?.message, { again: onRetryReload })

  useEffect(() => {
    onMountChange(true)
    return () => onMountChange(false)
  }, [onMountChange])

  useLayoutEffect(() => {
    fitTextarea(textareaRef.current)
  }, [editing.entryId, editing.draft])

  useEffect(() => {
    panelRef.current?.scrollIntoView({ block: 'center' })
    panelRef.current?.focus({ preventScroll: true })
  }, [editing.entryId, editing.conflict?.phase])

  useEffect(() => {
    if (editing.focusTick === 0) return
    panelRef.current?.scrollIntoView({ block: 'center' })
    textareaRef.current?.focus({ preventScroll: true })
  }, [editing.focusTick])

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  const chosenName = addableKinds.find((k) => k.key === targetKind)?.name ?? editing.kindName

  return <li className="min-w-0">
    <div ref={panelRef} tabIndex={-1} onKeyDown={onKeyDown}
      className="relative z-[1] -mt-px grid scroll-mt-[60px] max-[700px]:scroll-mt-20 gap-2.5 border border-line-strong bg-stripe px-gutter py-3 outline-none focus:focus-indicator focus:-outline-offset-2">
      {editing.notice && <p className="m-0 px-2 py-1 font-mono text-sm text-orange wrap-anywhere">
        {editing.notice}
      </p>}
      {editing.info && <p role="status" className="m-0 px-2 py-1 font-mono text-sm text-muted wrap-anywhere">
        {editing.info}
      </p>}
      <p role={reloading ? 'status' : undefined} className="m-0 px-2 py-1 font-mono text-sm text-orange wrap-anywhere">
        {reloading
          ? (editing.conflict?.rereadOnly
            ? 'reloading current memory…'
            : 'memory changed since you opened it. reloading current memory…')
          : 'memory changed since you opened it — this entry was changed or removed in the meantime. your text is kept below.'}
      </p>
      {editing.reloadError && <div className="flex flex-wrap items-center justify-between gap-2 px-2 py-1 font-mono text-sm text-danger wrap-anywhere">
        <span>{editing.reloadError.message}</span>
        </div>}
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <label htmlFor={fieldId} className="font-mono text-xs font-medium text-muted">your edited text</label>
        <ByteHint text={editing.draft} />
      </div>
      <textarea ref={textareaRef} id={fieldId} rows={3} className={editorTextareaStyle}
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
      {editing.error && <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-sm text-danger wrap-anywhere">
        <span>{editing.error}</span>
        {editing.errorReread && <Button className={actionButtonStyle} disabled={busy || reloading} onClick={() => {
          onReadAgain()
          requestAnimationFrame(() => textareaRef.current?.focus({ preventScroll: true }))
        }}>read again</Button>}
      </div>}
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

export function AddEntryForm({ adding, onMountChange, onDraftChange, onSubmit, onReadAgain, onRetryReload, onCancel }: {
  adding: AddingState
  onMountChange: (mounted: boolean) => void
  onDraftChange: (draft: string) => void
  onSubmit: () => void
  onReadAgain: () => void
  onRetryReload: () => void
  onCancel: () => void
}) {
  const fieldId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const reloading = adding.stale === 'reloading'
  const stale = adding.stale === 'ready'
  // The editor's refused or stale save, on the surface's alert; the editor keeps the same text.
  useOwnedWrite(() => false, { outcome: [adding.notice, stale && 'memory changed since you opened it.', adding.error].filter(Boolean).join(' ') })
  // The editor's reload (the memory read again) that failed; its retry reloads it.
  useOwnedRead(() => adding.reloadError, { again: onRetryReload })

  useEffect(() => {
    onMountChange(true)
    return () => onMountChange(false)
  }, [onMountChange])

  useLayoutEffect(() => {
    fitTextarea(textareaRef.current)
  }, [adding.kindKey, adding.draft])

  useEffect(() => {
    formRef.current?.scrollIntoView({ block: 'nearest' })
    textareaRef.current?.focus({ preventScroll: true })
  }, [adding.kindKey])

  useEffect(() => {
    if (adding.focusTick === 0) return
    formRef.current?.scrollIntoView({ block: 'center' })
    textareaRef.current?.focus({ preventScroll: true })
  }, [adding.focusTick])

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'Escape' || composing(event) || event.defaultPrevented || adding.busy) return
    event.preventDefault()
    event.stopPropagation()
    onCancel()
  }

  return <form ref={formRef} id={`memory-add-${adding.kindKey}`} onKeyDown={onKeyDown}
    className="grid scroll-mt-[60px] max-[700px]:scroll-mt-[68px] gap-2.5 border-b border-line-strong bg-stripe px-gutter py-3"
    onSubmit={(event) => { event.preventDefault(); onSubmit() }}>
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <label htmlFor={fieldId} className="font-mono text-xs font-medium text-fg">add to {adding.kindName}</label>
      <ByteHint text={adding.draft} />
    </div>
    {adding.notice && <p className="m-0 px-2 py-1 font-mono text-sm text-orange wrap-anywhere">
      {adding.notice}
    </p>}
    {adding.info && <p role="status" className="m-0 px-2 py-1 font-mono text-sm text-muted wrap-anywhere">
      {adding.info}
    </p>}
    {reloading && <p role="status" className="m-0 px-2 py-1 font-mono text-sm text-orange wrap-anywhere">
      {adding.rereadOnly
        ? 'reloading current memory…'
        : 'memory changed since you opened it. reloading current memory…'}
    </p>}
    {stale && <p className="m-0 px-2 py-1 font-mono text-sm text-orange wrap-anywhere">
      memory changed since you opened it. your text is kept below — try adding again.
    </p>}
    {adding.reloadError && <div className="flex flex-wrap items-center justify-between gap-2 px-2 py-1 font-mono text-sm text-danger wrap-anywhere">
      <span>{adding.reloadError}</span>
    </div>}
    <textarea ref={textareaRef} id={fieldId} rows={3} className={editorTextareaStyle}
      placeholder="write a fact to remember"
      value={adding.draft} disabled={adding.busy}
      onChange={(event) => onDraftChange(event.target.value)} />
    <p className="m-0 text-sm text-muted">saved manually as accepted.</p>
    {adding.error && <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-sm text-danger wrap-anywhere">
      <span>{adding.error}</span>
      {adding.errorReread && <Button className={actionButtonStyle} disabled={adding.busy || reloading} onClick={() => {
        onReadAgain()
        requestAnimationFrame(() => textareaRef.current?.focus({ preventScroll: true }))
      }}>read again</Button>}
    </div>}
    <div className="flex flex-wrap items-center gap-2">
      <Button type="submit" className={`primary ${actionButtonStyle}`} busy={adding.busy} disabled={reloading}>
        {adding.busy ? 'adding…' : stale ? 'add again' : 'add'}
      </Button>
      <Button className={`ghost ${actionButtonStyle}`} disabled={adding.busy} onClick={onCancel}>cancel</Button>
    </div>
  </form>
}

export function useMemoryEditor({
  overview,
  overviewError,
  overviewCause,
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
}: {
  overview: MemoryOverview | undefined
  overviewError: boolean
  overviewCause: unknown
  entriesById: Map<string, MemoryEntry>
  currentRevision: () => string | undefined
  noteRevision: (next: string) => void
  reread: () => void
  bumpDetailAttempt: () => void
  setExpandedIds: Dispatch<SetStateAction<Set<string>>>
  setStatus: Dispatch<SetStateAction<StatusBanner | undefined>>
  setAnnouncement: Dispatch<SetStateAction<string>>
  pendingFocusEntryIdRef: RefObject<string | null>
  kindHeadingRefs: RefObject<Map<string, HTMLHeadingElement>>
  addButtonRefs: RefObject<Map<string, HTMLButtonElement>>
  home: () => void
}) {
  const [editing, setEditing] = useState<EditingState>()
  const [adding, setAdding] = useState<AddingState>()
  // Every memory write of the editors: its outcome is the editor's own text, registered by the editor above.
  const writes = useOwnedWrite(() => false)
  const pendingEditReloadRef = useRef<PendingEditReload | null>(null)
  const pendingAddReloadRef = useRef<PendingAddReload | null>(null)
  const openEditorMountedRef = useRef(false)

  const setOpenEditorMounted = useCallback((mounted: boolean) => {
    openEditorMountedRef.current = mounted
  }, [])

  useEffect(() => {
    if (!overview) return
    const editWait = pendingEditReloadRef.current
    if (editWait && overview !== editWait.prevOverview) {
      pendingEditReloadRef.current = null
      if (overview.revision === editWait.prevOverview?.revision) bumpDetailAttempt()
      const fresh = entriesById.get(editWait.entryId)
      setEditing((current) => {
        if (!current || current.entryId !== editWait.entryId) return current
        if (fresh) {
          if (editWait.cause === 'reread') {
            return {
              ...current,
              automatic: fresh.automatic,
              accepted: fresh.accepted,
              conflict: undefined,
              reloadError: undefined,
              error: undefined,
              errorReread: undefined,
              info: 'read again. your text is kept.',
            }
          }
          if (editWait.cause === 'memory_rejected') {
            return {
              ...current,
              automatic: fresh.automatic,
              accepted: fresh.accepted,
              conflict: undefined,
              reloadError: undefined,
              error: editWait.errorText,
              errorReread: undefined,
              info: undefined,
            }
          }
          return {
            ...current,
            automatic: fresh.automatic,
            accepted: fresh.accepted,
            reloadError: undefined,
            info: undefined,
            conflict: { phase: 'stale', wantAccept: editWait.wantAccept, fromSave: editWait.fromSave },
          }
        }
        return {
          ...current,
          reloadError: undefined,
          info: editWait.cause === 'reread' ? 'read again. your text is kept.' : undefined,
          conflict: { phase: 'gone', wantAccept: editWait.wantAccept, fromSave: editWait.fromSave },
        }
      })
    } else if (!editWait) {
      setEditing((current) => {
        if (!current || current.busy || entriesById.has(current.entryId)) return current
        if (current.conflict?.phase === 'gone') return current
        if (isEditDirty(current)) {
          return {
            ...current,
            reloadError: undefined,
            error: undefined,
            errorReread: undefined,
            info: undefined,
            conflict: { phase: 'gone', wantAccept: current.conflict?.wantAccept ?? false, fromSave: current.conflict?.fromSave ?? false },
          }
        }
        forgetSavedDraft(current.entryId)
        return undefined
      })
    }
    const addWait = pendingAddReloadRef.current
    if (addWait && overview !== addWait.prevOverview) {
      pendingAddReloadRef.current = null
      setAdding((current) => current && current.kindKey === addWait.kindKey
        ? {
          ...current,
          reloadError: undefined,
          error: undefined,
          errorReread: undefined,
          rereadOnly: undefined,
          stale: addWait.cause === 'reread' ? undefined : 'ready',
          info: addWait.cause === 'reread' ? 'read again. your text is kept.' : undefined,
        }
        : current)
    }
  }, [overview, entriesById, bumpDetailAttempt])

  useEffect(() => {
    if (!overviewError) return
    const editWait = pendingEditReloadRef.current
    if (editWait) {
      pendingEditReloadRef.current = null
      const message = overviewErrorText(overviewCause).message
      setEditing((current) => current && current.entryId === editWait.entryId
        ? { ...current, conflict: undefined, info: undefined, reloadError: { message, wantAccept: editWait.wantAccept, fromSave: editWait.fromSave } }
        : current)
    }
    const addWait = pendingAddReloadRef.current
    if (addWait) {
      pendingAddReloadRef.current = null
      const message = overviewErrorText(overviewCause).message
      setAdding((current) => current && current.kindKey === addWait.kindKey
        ? { ...current, stale: undefined, rereadOnly: undefined, info: undefined, reloadError: message }
        : current)
    }
  }, [overviewError, overviewCause])

  const onDetailBodyLoaded = useCallback((entry: MemoryEntry, body: string) => {
    setEditing((current) => {
      if (!current || current.entryId !== entry.id || current.busy) return current
      if (body === current.original && entry.automatic === current.automatic && entry.accepted === current.accepted) {
        return current
      }
      if (body === current.original) {
        return { ...current, automatic: entry.automatic, accepted: entry.accepted }
      }
      if (body === current.draft || body === normalizeContent(current.draft)) {
        forgetSavedDraft(current.entryId)
        return {
          ...current,
          original: body,
          draft: body,
          restoredDraft: false,
          automatic: entry.automatic,
          accepted: entry.accepted,
          conflict: undefined,
          reloadError: undefined,
          error: undefined,
          errorReread: undefined,
        }
      }
      const dirty = current.draft !== current.original || !!current.restoredDraft || current.conflict !== undefined || current.reloadError !== undefined
      if (!dirty) {
        return {
          ...current,
          original: body,
          draft: body,
          automatic: entry.automatic,
          accepted: entry.accepted,
          info: 'updated to the current text',
        }
      }
      return {
        ...current,
        original: body,
        automatic: entry.automatic,
        accepted: entry.accepted,
        reloadError: undefined,
        error: undefined,
        errorReread: undefined,
        info: undefined,
        conflict: {
          phase: 'stale',
          wantAccept: current.conflict?.wantAccept ?? false,
          fromSave: current.conflict?.fromSave ?? false,
        },
      }
    })
  }, [])

  const blockIfDirty = (): boolean => {
    if (isEditDirty(editing)) {
      setEditing((current) => current
        ? { ...current, notice: DIRTY_EDIT_NOTICE, focusTick: current.focusTick + 1 }
        : current)
      if (!openEditorMountedRef.current) setStatus({ tone: 'warn', text: DIRTY_EDIT_NOTICE })
      return true
    }
    if (isAddDirty(adding)) {
      setAdding((current) => current
        ? { ...current, notice: DIRTY_ADD_NOTICE, focusTick: current.focusTick + 1 }
        : current)
      if (!openEditorMountedRef.current) setStatus({ tone: 'warn', text: DIRTY_ADD_NOTICE })
      return true
    }
    return false
  }

  const onStartEdit = (entry: MemoryEntry, kindKey: string, kindName: string, index: number, fullBody: string) => {
    if (editing?.entryId === entry.id) return
    if (blockIfDirty()) return
    pendingAddReloadRef.current = null
    pendingEditReloadRef.current = null
    setAdding(undefined)
    setStatus(undefined)
    setExpandedIds((current) => { const next = new Set(current); next.add(entry.id); return next })
    const saved = savedDrafts.get(entry.id)
    const hasRestored = saved !== undefined && saved !== fullBody
    const draft = hasRestored ? saved : fullBody
    if (saved === fullBody) forgetSavedDraft(entry.id)
    if (hasRestored) setAnnouncement('restored your unsaved draft.')
    setEditing({
      entryId: entry.id,
      kindKey,
      kindName,
      index,
      original: fullBody,
      draft,
      restoredDraft: hasRestored,
      automatic: entry.automatic,
      accepted: entry.accepted,
      busy: false,
      focusTick: 0,
    })
  }

  const onDraftChangeEdit = (draft: string) => {
    setEditing((current) => {
      if (!current) return current
      const reverted = draft === current.original
      if (reverted) forgetSavedDraft(current.entryId)
      return {
        ...current,
        draft,
        restoredDraft: reverted ? false : current.restoredDraft,
        error: undefined,
        errorReread: undefined,
        notice: undefined,
        info: undefined,
      }
    })
  }

  const onUseSavedText = () => {
    if (!editing || editing.busy) return
    forgetSavedDraft(editing.entryId)
    setAnnouncement((a) => a === 'restored your unsaved draft.' ? '' : a)
    setEditing((current) => current
      ? {
        ...current,
        draft: current.original,
        restoredDraft: false,
        error: undefined,
        errorReread: undefined,
        notice: undefined,
        info: undefined,
      }
      : current)
  }

  const onToggleEditingRow = (entryId: string, toggleRef: RefObject<HTMLButtonElement | null>) => {
    if (!editing || editing.entryId !== entryId || editing.busy) return
    if (blockIfDirty()) return
    pendingEditReloadRef.current = null
    forgetSavedDraft(entryId)
    setAnnouncement((a) => a === 'restored your unsaved draft.' ? '' : a)
    setEditing(undefined)
    setExpandedIds((current) => {
      const next = new Set(current)
      next.delete(entryId)
      return next
    })
    requestAnimationFrame(() => {
      if (toggleRef.current?.isConnected) {
        scrollRowIntoView(toggleRef.current)
        focusLanding(toggleRef.current)
      }
    })
  }

  const onCancelEdit = (editButtonRef?: RefObject<HTMLButtonElement | null>, toggleRef?: RefObject<HTMLButtonElement | null>) => {
    const current = editing
    const kindKey = current?.kindKey
    if (current) {
      if (current.conflict?.phase === 'gone' || current.draft === current.original) {
        forgetSavedDraft(current.entryId)
      } else {
        rememberDraft(current.entryId, current.draft)
      }
    }
    pendingEditReloadRef.current = null
    setAnnouncement((a) => a === 'restored your unsaved draft.' ? '' : a)
    setEditing(undefined)
    requestAnimationFrame(() => {
      if (editButtonRef?.current?.isConnected) {
        editButtonRef.current.scrollIntoView({ block: 'nearest' })
        focusLanding(editButtonRef.current)
      } else if (toggleRef?.current?.isConnected) {
        scrollRowIntoView(toggleRef.current)
        focusLanding(toggleRef.current)
      } else if (kindKey && kindHeadingRefs.current.get(kindKey)?.isConnected) {
        const heading = kindHeadingRefs.current.get(kindKey)!
        heading.scrollIntoView({ block: 'nearest' })
        focusLanding(heading)
      } else {
        home()
      }
    })
  }

  const startEditReload = (wantAccept: boolean, cause: 'memory_stale' | 'memory_rejected' | 'reread', fromSave: boolean, errorText = '') => {
    if (!editing || editing.busy) return
    pendingEditReloadRef.current = {
      prevOverview: overview,
      entryId: editing.entryId,
      wantAccept,
      cause,
      errorText,
      fromSave,
    }
    setEditing((current) => current && current.entryId === editing.entryId
      ? {
        ...current,
        busy: false,
        reloadError: undefined,
        error: undefined,
        errorReread: undefined,
        info: undefined,
        conflict: { phase: 'reloading', wantAccept, rereadOnly: cause === 'reread', fromSave },
      }
      : current)
    reread()
  }

  const onRetryEditReload = () => {
    if (!editing?.reloadError || editing.busy) return
    startEditReload(editing.reloadError.wantAccept, 'memory_stale', editing.reloadError.fromSave)
  }

  const onReadAgainEdit = () => {
    if (!editing || editing.busy) return
    startEditReload(editing.errorReread?.wantAccept ?? false, 'reread', false)
  }

  const onSaveEdit = async (acceptAfter: boolean) => {
    const revision = currentRevision()
    if (!editing || !revision || editing.busy) return
    const checked = validateDraft(editing.draft)
    if (!checked.ok) {
      setEditing((current) => current ? { ...current, error: checked.error, errorReread: undefined } : current)
      return
    }
    const target = editing
    setEditing({ ...target, busy: acceptAfter ? 'save-accept' : 'save', error: undefined, errorReread: undefined, notice: undefined, info: undefined, reloadError: undefined })
    setStatus(undefined)
    try {
      const updated = await writes.run(() => changeMemory({ op: 'update', revision, target: target.entryId, content: checked.text }))
      noteRevision(updated.revision)
      const nextEntryId = updated.entry_id ?? target.entryId
      forgetSavedDraft(target.entryId)
      if (acceptAfter) {
        try {
          const accepted = await writes.run(() => changeMemory({ op: 'accept', revision: updated.revision, target: nextEntryId }))
          noteRevision(accepted.revision)
        } catch (err) {
          rememberSummary(nextEntryId, checked.text)
          setEditing(undefined)
          bumpDetailAttempt()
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
      bumpDetailAttempt()
      setAnnouncement(acceptAfter
        ? `saved and accepted ${endSentence(quote(checked.text.trim()))}`
        : `saved ${endSentence(quote(checked.text.trim()))}`)
      reread()
    } catch (err) {
      const refusal = code(err)
      const info = writeErrorText(err)
      if (refusal === 'memory_stale' || refusal === 'memory_rejected') {
        pendingEditReloadRef.current = {
          prevOverview: overview,
          entryId: target.entryId,
          wantAccept: acceptAfter,
          cause: refusal,
          errorText: info.text,
          fromSave: true,
        }
        setEditing((current) => current && current.entryId === target.entryId
          ? { ...current, busy: false, error: undefined, errorReread: undefined, info: undefined, conflict: { phase: 'reloading', wantAccept: acceptAfter, fromSave: true } }
          : current)
        reread()
        return
      }
      setEditing((current) => current && current.entryId === target.entryId
        ? { ...current, busy: false, error: info.text, errorReread: info.reread ? { wantAccept: acceptAfter } : undefined }
        : current)
    }
  }

  const onAddFromGoneEdit = async (targetKindKey: string) => {
    const revision = currentRevision()
    if (!editing || !revision || editing.busy) return
    const checked = validateDraft(editing.draft)
    if (!checked.ok) {
      setEditing((current) => current ? { ...current, error: checked.error, errorReread: undefined } : current)
      return
    }
    const target = editing
    setEditing({ ...target, busy: 'add-new', error: undefined, errorReread: undefined, notice: undefined, info: undefined, reloadError: undefined })
    try {
      const added = await writes.run(() => changeMemory({ op: 'add', revision, kind: targetKindKey, content: checked.text }))
      noteRevision(added.revision)
      forgetSavedDraft(target.entryId)
      if (added.entry_id) {
        rememberSummary(added.entry_id, checked.text)
        pendingFocusEntryIdRef.current = added.entry_id
      }
      setEditing(undefined)
      setAnnouncement(`added ${endSentence(quote(checked.text.trim()))}`)
      reread()
    } catch (err) {
      const info = writeErrorText(err)
      if (code(err) === 'memory_stale') {
        pendingEditReloadRef.current = {
          prevOverview: overview,
          entryId: target.entryId,
          wantAccept: false,
          cause: 'memory_stale',
          errorText: '',
          fromSave: true,
        }
        setEditing((current) => current && current.entryId === target.entryId
          ? { ...current, busy: false, error: undefined, errorReread: undefined, info: undefined, conflict: { phase: 'reloading', wantAccept: false, fromSave: true } }
          : current)
        reread()
        return
      }
      setEditing((current) => current && current.entryId === target.entryId
        ? { ...current, busy: false, error: info.text, errorReread: info.reread ? { wantAccept: false } : undefined }
        : current)
    }
  }

  const onOpenAdd = (kindKey: string, kindName: string) => {
    if (adding?.kindKey === kindKey) return
    if (blockIfDirty()) return
    pendingEditReloadRef.current = null
    pendingAddReloadRef.current = null
    setEditing(undefined)
    setStatus(undefined)
    setAdding({ kindKey, kindName, draft: '', busy: false, focusTick: 0 })
  }

  const onDraftChangeAdd = (draft: string) => {
    setAdding((current) => current ? { ...current, draft, error: undefined, errorReread: undefined, notice: undefined, info: undefined } : current)
  }

  const onCancelAdd = () => {
    const kindKey = adding?.kindKey
    pendingAddReloadRef.current = null
    setAdding(undefined)
    if (kindKey) {
      requestAnimationFrame(() => {
        const opener = addButtonRefs.current.get(kindKey)
        if (opener?.isConnected) {
          opener.scrollIntoView({ block: 'nearest' })
          focusLanding(opener)
        }
      })
    }
  }

  const startAddReload = (cause: 'memory_stale' | 'reread') => {
    if (!adding || adding.busy) return
    pendingAddReloadRef.current = { prevOverview: overview, kindKey: adding.kindKey, cause }
    setAdding((current) => current
      ? {
        ...current,
        reloadError: undefined,
        error: undefined,
        errorReread: undefined,
        info: undefined,
        stale: 'reloading',
        rereadOnly: cause === 'reread',
      }
      : current)
    reread()
  }

  const onRetryAddReload = () => {
    if (!adding?.reloadError || adding.busy) return
    startAddReload('memory_stale')
  }

  const onReadAgainAdd = () => {
    if (!adding || adding.busy) return
    startAddReload('reread')
  }

  const onSubmitAdd = async () => {
    const revision = currentRevision()
    if (!adding || !revision || adding.busy) return
    const checked = validateDraft(adding.draft)
    if (!checked.ok) {
      setAdding((current) => current ? { ...current, error: checked.error, errorReread: undefined } : current)
      return
    }
    const target = adding
    setAdding({ ...target, busy: true, error: undefined, errorReread: undefined, notice: undefined, info: undefined, reloadError: undefined })
    try {
      const added = await writes.run(() => changeMemory({ op: 'add', revision, kind: target.kindKey, content: checked.text }))
      noteRevision(added.revision)
      if (added.entry_id) {
        rememberSummary(added.entry_id, checked.text)
        pendingFocusEntryIdRef.current = added.entry_id
      }
      setAdding(undefined)
      setAnnouncement(`added ${endSentence(quote(checked.text.trim()))}`)
      reread()
    } catch (err) {
      const info = writeErrorText(err)
      if (code(err) === 'memory_stale') {
        pendingAddReloadRef.current = { prevOverview: overview, kindKey: target.kindKey, cause: 'memory_stale' }
        setAdding((current) => current && current.kindKey === target.kindKey
          ? { ...current, busy: false, error: undefined, errorReread: undefined, info: undefined, stale: 'reloading', rereadOnly: undefined }
          : current)
        reread()
        return
      }
      setAdding((current) => current && current.kindKey === target.kindKey
        ? { ...current, busy: false, error: info.text, errorReread: info.reread || undefined }
        : current)
    }
  }

  const focusOpenEditor = () => {
    if (!openEditorMountedRef.current) return false
    if (editing) {
      setEditing((current) => current ? { ...current, focusTick: current.focusTick + 1 } : current)
      return true
    }
    if (adding) {
      setAdding((current) => current ? { ...current, focusTick: current.focusTick + 1 } : current)
      return true
    }
    return false
  }

  const editingGone = editing && !entriesById.has(editing.entryId)
    && (editing.conflict !== undefined || editing.reloadError !== undefined)
    ? editing
    : undefined

  return {
    editing,
    adding,
    editingGone,
    focusOpenEditor,
    setOpenEditorMounted,
    onDetailBodyLoaded,
    onStartEdit,
    onDraftChangeEdit,
    onUseSavedText,
    onToggleEditingRow,
    onSaveEdit,
    onReadAgainEdit,
    onRetryEditReload,
    onCancelEdit,
    onAddFromGoneEdit,
    onOpenAdd,
    onDraftChangeAdd,
    onSubmitAdd,
    onReadAgainAdd,
    onRetryAddReload,
    onCancelAdd,
  }
}
