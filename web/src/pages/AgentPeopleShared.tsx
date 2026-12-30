// Shared presentational rows, banners, and commitment completion helper for PeopleOverview and PersonDetail (NM-267 S4).
import { useOwnedRead, useOwnedWrite } from './agentOutage'
import { useCallback, useRef, useState } from 'react'
import { Link } from 'react-router'
import { openDialog } from '../Dialog'
import { Ago } from '../Time'
import { Button, StatusBadge } from '../ui'
import {
  type CommitmentDirection,
  type CommitmentRecord,
  type CommitmentStatus,
  completeCommitment,
  type PersonRecord,
  readCommitment,
} from './agentMainApi'
import {
  commitmentScheduleInfo,
  directionLabel,
  memoryUrl,
  personalErrorText,
  sourceChannelLabel,
} from './agentPeopleLogic'
import {
  CommitmentForm,
  type DeleteRecordTarget,
  peopleActionStyle,
  SnoozeForm,
} from './AgentPeopleForms'

export const PAGE_LIMIT = 100
export const sectionHeaderStyle = 'sticky top-0 z-[2] flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 border-y border-line-strong bg-toolbar px-gutter py-2 max-[700px]:py-1.5'
export const inlineLinkStyle = 'inline-flex min-h-target-pointer min-w-target-pointer touch-manipulation items-center font-mono text-xs text-fg underline decoration-line-strong underline-offset-[.2em] outline-none hover:decoration-current focus-visible:focus-indicator pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse'
export const filterButtonStyle = 'ghost h-target-pointer min-h-target-pointer min-w-target-pointer max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse'
export const rowLinkStyle = 'grid min-w-0 grid-cols-[minmax(0,1fr)] min-h-[47px] gap-1 border-b border-line-soft bg-canvas px-gutter py-2.5 text-fg no-underline outline-none focus-visible:z-[1] focus-visible:focus-indicator focus-visible:-outline-offset-2 [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover pointer-coarse:min-h-target-coarse'

export type StatusFilter = CommitmentStatus | 'all'
export type DirectionFilter = CommitmentDirection | 'all'
export type RowScope = 'due' | 'list' | 'detail'
export type OpenCommitmentState = { scope: RowScope; id: string; mode: 'edit' | 'snooze' } | null

export type NoticeBanner = {
  tone: 'good' | 'warn' | 'danger'
  text: string
  savedGroup?: 'people' | 'commitments'
}

export type PatchRegistry = {
  person?: (fresh: PersonRecord) => void
  commitment?: (fresh: CommitmentRecord) => void
}

export function quoteShort(text: string): string {
  const cleaned = text.replace(/\s+/g, ' ').trim()
  if (cleaned.length <= 64) return `“${cleaned}”`
  return `“${cleaned.slice(0, 64).trimEnd()}…”`
}

export const isPlainClick = (event: { metaKey: boolean; ctrlKey: boolean; shiftKey: boolean; altKey: boolean; button: number }) =>
  !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0

export function commitmentSavedMessage(updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate'): string {
  if (action === 'recreate') return `added commitment ${quoteShort(updated.summary)}.`
  if (action === 'snooze') return `snoozed ${quoteShort(updated.summary)}${updated.review_on ? ` (review ${updated.review_on})` : ''}.`
  if (updated.status === 'canceled') return `canceled ${quoteShort(updated.summary)}.`
  return `updated ${quoteShort(updated.summary)} (v${updated.version}).`
}

// The rows stay while a refresh failed; the failed read is on the surface's alert, with its retry.
export function StaleBanner({ what, detail }: { what: string; detail: string }) {
  return <p className="mx-gutter my-2 border border-orange bg-stripe px-3 py-2 font-mono text-xs text-orange wrap-anywhere">showing last loaded {what} — {detail}</p>
}

// A people list's first page (`stale`: the last rows stay) and older page, as the surface says them.
export const pageFailure = (what: string, fallback: string) => (cause: unknown, stale: boolean) =>
  stale ? `cannot refresh ${what}.` : personalErrorText(cause, fallback).text
export const moreFailure = (fallback: string) => (cause: unknown) => personalErrorText(cause, fallback).text

export function StoreSeparationBar({ onOpenSavedGroup, compact = false }: {
  onOpenSavedGroup: (group: 'people' | 'commitments') => void
  compact?: boolean
}) {
  return <div className="flex min-w-0 flex-col gap-x-4 gap-y-1 border-b border-line-soft bg-stripe px-gutter py-2 font-mono text-xs min-[701px]:flex-row min-[701px]:flex-wrap min-[701px]:items-center min-[701px]:justify-between">
    <p className="m-0 min-w-0 text-muted wrap-anywhere min-[701px]:flex-1">
      <span className="font-medium text-fg">reminders and dates</span>
      {' · '}
      {compact
        ? 'structured record in agent.db; zeta saved memory is separate and never merged automatically.'
        : 'structured operational state in agent.db. narrative context stays separately in zeta saved memory — changes here never merge or overwrite saved memory.'}
    </p>
    <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1">
      <Link to={memoryUrl({ view: 'saved', group: 'people' })} className={inlineLinkStyle}
        onClick={(event) => { if (!isPlainClick(event)) return; event.preventDefault(); onOpenSavedGroup('people') }}>
        saved memory: people
      </Link>
      <Link to={memoryUrl({ view: 'saved', group: 'commitments' })} className={inlineLinkStyle}
        onClick={(event) => { if (!isPlainClick(event)) return; event.preventDefault(); onOpenSavedGroup('commitments') }}>
        saved memory: commitments
      </Link>
    </div>
  </div>
}

export function LoadMoreRow({
  label,
  loadedCount,
  total,
  moreState,
  onLoadMore,
}: {
  label: string
  loadedCount: number
  total: number
  moreState: 'loading' | 'failed' | undefined
  onLoadMore: () => void
}) {
  const loading = moreState === 'loading'
  // A failed page is the list's owned read on the surface's alert; its retry, like the button, reads the same page.
  return <div className="flex flex-wrap items-center gap-2 px-gutter py-3">
    <Button className={peopleActionStyle} busy={loading} failed={moreState === 'failed'} onClick={onLoadMore}>
      {loading ? 'loading more…' : `load more ${label} (${loadedCount} of ${total})`}
    </Button>
  </div>
}

export function useCompleteCommitment({
  onPatchCommitment,
  onClearOpenIfMatch,
  onNotice,
  onAnnounce,
  onRefresh,
}: {
  onPatchCommitment: (fresh: CommitmentRecord) => void
  onClearOpenIfMatch: (id: string) => void
  onNotice: (banner: NoticeBanner | undefined) => void
  onAnnounce: (text: string) => void
  onRefresh: () => void
}) {
  const [completingId, setCompletingId] = useState<string | null>(null)
  // The completion's outcome is the row's notice; the owned write and its reread hold only their own runs here.
  const completes = useOwnedWrite(() => false)
  const reread = useOwnedRead<CommitmentRecord>(() => false)

  const complete = useCallback(async (commitment: CommitmentRecord) => {
    if (completingId) return
    setCompletingId(commitment.id)
    onNotice(undefined)
    try {
      const completed = await completes.run(() => completeCommitment(commitment.id, commitment.version))
      onClearOpenIfMatch(commitment.id)
      onPatchCommitment(completed)
      const text = `completed ${quoteShort(commitment.summary)}.`
      onAnnounce(text)
      onNotice({ tone: 'good', text })
      onRefresh()
    } catch (err) {
      const info = personalErrorText(err, 'could not complete this commitment.')
      if (info.conflict || info.invalidState || info.unknown) {
        const got: { fresh?: CommitmentRecord } = {}
        await reread.run((signal) => readCommitment(commitment.id, signal), { value: (value) => { got.fresh = value } })
        const { fresh } = got
        if (fresh) {
          onPatchCommitment(fresh)
          onNotice({
            tone: 'warn',
            text: fresh.status === 'active'
              ? (info.unknown
                ? `could not confirm completion. reloaded current state (still active, v${fresh.version}).`
                : `commitment changed (now v${fresh.version}). current state has been reloaded — try again.`)
              : `commitment is already ${fresh.status} (v${fresh.version}). current state has been reloaded.`,
          })
        } else {
          onNotice({ tone: 'warn', text: info.text })
        }
        onRefresh()
      } else if (info.notFound) {
        onNotice({ tone: 'warn', text: 'this commitment was already deleted. list refreshed.' })
        onRefresh()
      } else {
        onNotice({ tone: 'danger', text: info.text })
      }
    } finally {
      setCompletingId(null)
    }
  }, [completingId, onAnnounce, onClearOpenIfMatch, onNotice, onPatchCommitment, onRefresh, completes.run, reread.run])

  return { completingId, complete }
}

export function CommitmentRow({
  commitment,
  scope,
  hostToday,
  showPersonLink,
  busyComplete,
  openMode,
  onOpenPerson,
  onComplete,
  onToggleMode,
  onSaved,
  onReloaded,
  onUnknownWrite,
  onRequestDelete,
  registerRow,
}: {
  commitment: CommitmentRecord
  scope: RowScope
  hostToday?: string
  showPersonLink: boolean
  busyComplete: boolean
  openMode: 'edit' | 'snooze' | null
  onOpenPerson: (personId: string) => void
  onComplete: (commitment: CommitmentRecord) => void
  onToggleMode: (scope: RowScope, id: string, mode: 'edit' | 'snooze' | null, returnFocusEl: HTMLButtonElement | null) => void
  onSaved: (updated: CommitmentRecord, action: 'edit' | 'snooze' | 'recreate') => void
  onReloaded: (fresh: CommitmentRecord) => void
  onUnknownWrite: () => void
  onRequestDelete: (target: DeleteRecordTarget) => void
  registerRow?: (id: string, el: HTMLLIElement | null) => void
}) {
  const editBtnRef = useRef<HTMLButtonElement>(null)
  const snoozeBtnRef = useRef<HTMLButtonElement>(null)
  const schedule = commitmentScheduleInfo(commitment, hostToday)
  const active = commitment.status === 'active'

  return <li ref={(el) => registerRow?.(commitment.id, el)} tabIndex={-1} data-commitment={commitment.id}
    className="grid min-w-0 gap-2 border-b border-line-soft bg-canvas px-gutter py-2.5 outline-none focus-visible:focus-indicator focus-visible:-outline-offset-2 odd:bg-stripe">
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 font-mono text-2xs text-muted">
      <StatusBadge tone={schedule.tone}>{schedule.label}</StatusBadge>
      <StatusBadge tone="neutral">{directionLabel(commitment.direction)}</StatusBadge>
      {schedule.secondary && <span className="wrap-anywhere">{schedule.secondary}</span>}
      {showPersonLink && <Link to={memoryUrl({ view: 'people', person: commitment.person_id })}
        className={inlineLinkStyle}
        onClick={(event) => { if (!isPlainClick(event)) return; event.preventDefault(); onOpenPerson(commitment.person_id) }}>
        {commitment.person_name}
      </Link>}
    </div>

    <p className="m-0 font-mono text-base/[22px] text-fg wrap-anywhere">{commitment.summary}</p>

    <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-1">
      <span className="min-w-0 font-mono text-2xs text-muted wrap-anywhere [&_time]:text-2xs">
        source: {sourceChannelLabel(commitment.source_channel)}
        {commitment.source_event_id && <> · event {commitment.source_event_id}</>}
        {commitment.completed_at && <> · completed <Ago iso={commitment.completed_at} /></>}
        {' · '}updated <Ago iso={commitment.updated_at} />
        {' · '}v{commitment.version}
      </span>

      <div className="flex shrink-0 flex-wrap items-center gap-1.5">
        {active && <>
          <Button className={peopleActionStyle} busy={busyComplete}
            aria-label={`complete ${quoteShort(commitment.summary)}`}
            onClick={() => onComplete(commitment)}>
            {busyComplete ? 'completing…' : 'complete'}
          </Button>
          <Button ref={snoozeBtnRef} className={peopleActionStyle}
            aria-expanded={openMode === 'snooze'}
            aria-label={`snooze ${quoteShort(commitment.summary)}`}
            onClick={() => onToggleMode(scope, commitment.id, openMode === 'snooze' ? null : 'snooze', snoozeBtnRef.current)}>
            snooze
          </Button>
          <Button ref={editBtnRef} className={peopleActionStyle}
            aria-expanded={openMode === 'edit'}
            aria-label={`edit ${quoteShort(commitment.summary)}`}
            onClick={() => onToggleMode(scope, commitment.id, openMode === 'edit' ? null : 'edit', editBtnRef.current)}>
            edit
          </Button>
        </>}
        <Button className={`danger ${peopleActionStyle}`} aria-haspopup="dialog"
          aria-label={`delete ${quoteShort(commitment.summary)}`}
          onClick={(event) => openDialog(event, () => onRequestDelete({ kind: 'commitment', commitment }))}>
          delete
        </Button>
      </div>
    </div>

    {openMode === 'snooze' && <SnoozeForm commitment={commitment} hostToday={hostToday}
      onSaved={(updated) => onSaved(updated, 'snooze')}
      onReloaded={onReloaded}
      onCancel={() => onToggleMode(scope, commitment.id, null, snoozeBtnRef.current)} />}

    {openMode === 'edit' && <CommitmentForm mode="edit" personId={commitment.person_id} personName={commitment.person_name}
      commitment={commitment} hostToday={hostToday}
      onSaved={(updated, created) => onSaved(updated, created ? 'recreate' : 'edit')}
      onReloaded={onReloaded}
      onUnknownWrite={onUnknownWrite}
      onCancel={() => onToggleMode(scope, commitment.id, null, editBtnRef.current)} />}
  </li>
}
