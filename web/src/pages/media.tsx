import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { UnknownWrite } from '../api'
import { holdFocusForWrite } from '../formWrite'
import { ListDetail, ListMore } from '../ListDetail'
import { notice } from '../notice'
import { Ago, Time } from '../Time'
import { Button, buttonStyle, Facts, focusLanding, Glyph, Input, Note, PageHeader, PageState, StatusBadge } from '../ui'
import { setUrlParams, useUrlParams } from '../urlParams'
import {
  CANDIDATES_PAGE_SIZE,
  type CandidateDetail,
  type CandidateSummary,
  DEFAULT_EXTERNAL_COPY_NOTICE,
  MAX_TITLE_CHARS,
  MEDIA_FILTERS,
  MIN_MOVIE_YEAR,
  type ManualImportResponse,
  MediaApiError,
  type MediaFilterKey,
  type MediaStatus,
  candidateHeadline,
  candidateStateLabel,
  candidateStateTone,
  capacityTone,
  fetchCandidateDetail,
  fetchCandidates,
  fetchMediaStatus,
  formatBinaryBytes,
  isSafeExternalHttpUrl,
  jellyfinStateLabel,
  jellyfinStateTone,
  locationLabel,
  maxMovieYear,
  mediaErrorMessage,
  outboxErrorLabel,
  outboxKindLabel,
  parseDraftYear,
  parseMediaFilter,
  queueCandidateImport,
  readinessLabel,
  readinessTone,
  reviewReasonLabel,
  reviewReasonShort,
  rootReasonLabel,
  statesForFilter,
} from './mediaApi'

type CandidateDraft = {
  title: string
  year: string
  baseVersion: number
  dirty: boolean
}

type ConflictState = {
  code: string
  previousVersion: number
  latest: CandidateDetail
}

function seedDraft(detail: CandidateDetail): CandidateDraft {
  const title = detail.proposed_title ?? detail.parsed_title ?? ''
  const yearNum = detail.proposed_year ?? detail.parsed_year
  return {
    title,
    year: yearNum !== null ? String(yearNum) : '',
    baseVersion: detail.version,
    dirty: false,
  }
}

function countForFilter(counts: Record<string, number>, key: MediaFilterKey): number {
  return statesForFilter(key).reduce((sum, state) => sum + (counts[state] ?? 0), 0)
}

function CapacityMeter({ capacity }: { capacity: MediaStatus['capacity'] }) {
  const { free_bytes: free, reserve_bytes: reserve, warning_bytes: warning, state } = capacity
  if (free === null || reserve === null || warning === null || reserve <= 0) return null
  const warningFloor = reserve + warning
  const scaleMax = Math.max(free, warningFloor + Math.max(warning, reserve * 0.5), reserve * 2)
  const clampPct = (val: number) => Math.max(0, Math.min(100, (val / scaleMax) * 100))
  const freePct = clampPct(free)
  const reservePct = Math.max(2, Math.min(98, clampPct(reserve)))
  const warnPct = Math.max(2, Math.min(98, clampPct(warningFloor)))
  const fillClass = state === 'blocked' ? 'bg-danger' : state === 'warning' ? 'bg-orange' : 'bg-positive'

  return (
    <div className="mt-3">
      <div
        role="meter"
        aria-label="Free space relative to reserve floor and warning band"
        aria-valuemin={0}
        aria-valuemax={Math.round(scaleMax)}
        aria-valuenow={Math.max(0, Math.round(free))}
        aria-valuetext={`${formatBinaryBytes(free)} free; reserve floor ${formatBinaryBytes(reserve)}; warns below ${formatBinaryBytes(warningFloor)}`}
        className="relative h-3 w-full min-w-0 overflow-hidden border border-line-strong bg-selected forced-colors:border"
      >
        <span
          className={`block h-full ${fillClass} forced-colors:bg-[Highlight]`}
          style={{ width: `${freePct}%` }}
        />
        <span
          aria-hidden="true"
          title={`Reserve floor: ${formatBinaryBytes(reserve)}`}
          className="pointer-events-none absolute inset-y-0 w-[2px] -translate-x-1/2 bg-fg"
          style={{ left: `${reservePct}%` }}
        />
        {warning > 0 && (
          <span
            aria-hidden="true"
            title={`Warning threshold: ${formatBinaryBytes(warningFloor)}`}
            className="pointer-events-none absolute inset-y-0 w-px -translate-x-1/2 bg-muted"
            style={{ left: `${warnPct}%` }}
          />
        )}
      </div>
      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-x-4 gap-y-1 font-mono text-2xs text-muted tabular-nums">
        <span>Reserve floor {formatBinaryBytes(reserve)}</span>
        <span>
          {warning > 0
            ? `Warning below ${formatBinaryBytes(warningFloor)} (+${formatBinaryBytes(warning)} band)`
            : 'No extra warning band'}
        </span>
      </div>
    </div>
  )
}

function CapacityOverview({ status }: { status: MediaStatus }) {
  const { root, capacity, jellyfin, delivery } = status
  const noticeText = capacity.external_copy_notice || DEFAULT_EXTERNAL_COPY_NOTICE
  const warnThreshold =
    capacity.reserve_bytes !== null && capacity.warning_bytes !== null
      ? capacity.reserve_bytes + capacity.warning_bytes
      : null
  const headroomValue =
    capacity.headroom_bytes === null
      ? 'Unavailable'
      : capacity.headroom_bytes >= 0
        ? `+${formatBinaryBytes(capacity.headroom_bytes)}`
        : `${formatBinaryBytes(Math.abs(capacity.headroom_bytes))} below reserve`
  const headroomToneClass =
    capacity.headroom_bytes === null
      ? 'text-muted'
      : capacity.headroom_bytes < 0
        ? 'text-danger'
        : capacity.state === 'warning'
          ? 'text-orange'
          : 'text-fg'

  const jellyfinLink = jellyfin.web_url_state === 'configured' && isSafeExternalHttpUrl(jellyfin.web_url)
    ? jellyfin.web_url
    : null

  return (
    <section
      aria-labelledby="media-capacity-heading"
      className="mt-3 border border-line-strong bg-canvas"
    >
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-line-strong bg-toolbar px-4 py-2.5">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h2 id="media-capacity-heading" className="m-0 font-mono text-sm font-semibold text-fg">
            Volume capacity &amp; status
          </h2>
          <StatusBadge tone={readinessTone(status.readiness)}>{readinessLabel(status.readiness)}</StatusBadge>
          {capacity.state !== status.readiness && (
            <StatusBadge tone={capacityTone(capacity.state)}>capacity {capacity.state}</StatusBadge>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-2xs text-muted tabular-nums">
          <span>
            Root:{' '}
            <strong className={`font-medium ${root.readiness === 'ready' ? 'text-fg' : 'text-danger'}`}>
              {root.readiness === 'ready' && root.layout_verified ? 'verified' : 'blocked'}
            </strong>
          </span>
          <span>
            Jellyfin:{' '}
            <StatusBadge tone={jellyfinStateTone(jellyfin.state)}>{jellyfinStateLabel(jellyfin.state)}</StatusBadge>
          </span>
          <span>
            Deliveries:{' '}
            <strong className={`font-medium ${delivery.pending_count > 0 ? 'text-orange' : 'text-fg'}`}>
              {delivery.pending_count === 0
                ? 'up to date'
                : `${delivery.pending_count} pending`}
            </strong>
            {delivery.pending_count > 0 && delivery.oldest_pending_at && (
              <> (<Ago iso={delivery.oldest_pending_at} />)</>
            )}
          </span>
        </div>
      </div>

      <div className="px-4 py-3.5">
        <dl className="m-0 grid grid-cols-[repeat(auto-fit,minmax(min(100%,11rem),1fr))] gap-3 font-mono wrap-anywhere">
          <div className="flex min-w-0 flex-col border-l-2 border-fg bg-stripe px-3 py-2">
            <dt className="order-last text-2xs/[1.4] text-muted">Free space</dt>
            <dd className="m-0 text-xl/[1.25] tabular-nums text-fg">
              {formatBinaryBytes(capacity.free_bytes)}
            </dd>
          </div>
          <div className="flex min-w-0 flex-col border-l-2 border-line-strong bg-stripe px-3 py-2">
            <dt className="order-last text-2xs/[1.4] text-muted">Reserve floor</dt>
            <dd className="m-0 text-xl/[1.25] tabular-nums text-fg">
              {formatBinaryBytes(capacity.reserve_bytes)}
            </dd>
          </div>
          <div className="flex min-w-0 flex-col border-l-2 border-line-strong bg-stripe px-3 py-2">
            <dt className="order-last text-2xs/[1.4] text-muted">Warning threshold</dt>
            <dd className="m-0 text-xl/[1.25] tabular-nums text-fg">
              {formatBinaryBytes(warnThreshold)}
              {capacity.warning_bytes !== null && (
                <span className="ml-1.5 text-2xs text-muted">(+{formatBinaryBytes(capacity.warning_bytes)})</span>
              )}
            </dd>
          </div>
          <div className="flex min-w-0 flex-col border-l-2 border-line-strong bg-stripe px-3 py-2">
            <dt className="order-last text-2xs/[1.4] text-muted">Headroom above reserve</dt>
            <dd className={`m-0 text-xl/[1.25] tabular-nums ${headroomToneClass}`}>{headroomValue}</dd>
          </div>
        </dl>

        <CapacityMeter capacity={capacity} />

        {root.readiness === 'blocked' && (
          <Note tone="danger" role="alert" label="importer blocked: media volume" className="mt-3! mb-0! max-w-none!">
            <p className="m-0 text-xs">
              {rootReasonLabel(root.reason)} The importer performs no discovery, staging, or publish moves until the
              configured volume and layout are verified.
            </p>
          </Note>
        )}

        {root.readiness === 'ready' && (capacity.state === 'blocked' || capacity.state === 'unknown') && (
          <Note tone="danger" role="alert" label="importer blocked: capacity reserve" className="mt-3! mb-0! max-w-none!">
            <p className="m-0 text-xs">
              {capacity.state === 'unknown'
                ? 'Media volume free space could not be measured. Importer moves are paused until capacity can be verified.'
                : `Free space (${formatBinaryBytes(capacity.free_bytes)}) is below the ${formatBinaryBytes(capacity.reserve_bytes)} reserve floor. The importer will not capture, place into review, or publish movies until space is freed.`}
            </p>
          </Note>
        )}

        {root.readiness === 'ready' && capacity.state === 'warning' && (
          <Note tone="warn" role="status" label="capacity warning" className="mt-3! mb-0! max-w-none!">
            <p className="m-0 text-xs">
              Free space ({formatBinaryBytes(capacity.free_bytes)}) is below the {formatBinaryBytes(warnThreshold)}{' '}
              warning threshold. Only {formatBinaryBytes(capacity.headroom_bytes)} remains above the{' '}
              {formatBinaryBytes(capacity.reserve_bytes)} reserve floor.
            </p>
          </Note>
        )}

        {!jellyfinLink && (
          <p className="mt-3 mb-0 font-mono text-2xs text-muted">
            Private Jellyfin link:{' '}
            {jellyfin.web_url_state === 'invalid'
              ? 'configured URL is invalid; fix NM_JELLYFIN_WEB_URL in private host config to enable direct launch.'
              : 'not configured; set NM_JELLYFIN_WEB_URL in private host config to link to your LAN/tailnet Jellyfin app.'}
          </p>
        )}
      </div>

      <div className="border-t border-line-soft bg-stripe px-4 py-2.5 font-mono text-xs text-fg">
        <strong className="font-medium">Disk limit notice:</strong> {noticeText}
      </div>
    </section>
  )
}

function CandidateDetailPane({
  candidateId,
  listItem,
  status,
  draftStore,
  onMutated,
}: {
  candidateId: string
  listItem: CandidateSummary | undefined
  status: MediaStatus | undefined
  draftStore: React.RefObject<Map<string, CandidateDraft>>
  onMutated: () => void
}) {
  const queryClient = useQueryClient()
  const formId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const titleInputRef = useRef<HTMLInputElement>(null)
  const yearInputRef = useRef<HTMLInputElement>(null)
  const conflictRef = useRef<HTMLDivElement>(null)
  const errorRef = useRef<HTMLDivElement>(null)
  const queuedRef = useRef<HTMLDivElement>(null)

  const detailQuery = useQuery({
    queryKey: ['media', 'candidate', candidateId],
    queryFn: ({ signal }) => fetchCandidateDetail(candidateId, signal),
    gcTime: 0,
    retry: false,
  })

  const detail = detailQuery.data ?? null

  const [draft, setDraft] = useState<CandidateDraft | null>(() => draftStore.current.get(candidateId) ?? null)
  const [submitting, setSubmitting] = useState(false)
  const [submitFailed, setSubmitFailed] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)
  const [conflict, setConflict] = useState<ConflictState | null>(null)
  const [queuedReceipt, setQueuedReceipt] = useState<ManualImportResponse | null>(null)

  // Reset transient per-candidate UI banners when switching selected candidate,
  // while preserving any in-memory unsaved draft for that candidate.
  useEffect(() => {
    setDraft(draftStore.current.get(candidateId) ?? null)
    setSubmitting(false)
    setSubmitFailed(false)
    setFormError(null)
    setConflict(null)
    setQueuedReceipt(null)
  }, [candidateId, draftStore])

  // Seed draft from loaded detail if no dirty draft exists in memory.
  useEffect(() => {
    if (!detail || detail.id !== candidateId) return
    const existing = draftStore.current.get(candidateId)
    if (!existing) {
      const initial = seedDraft(detail)
      draftStore.current.set(candidateId, initial)
      setDraft(initial)
      return
    }
    if (!existing.dirty && existing.baseVersion !== detail.version) {
      const refreshed = seedDraft(detail)
      draftStore.current.set(candidateId, refreshed)
      setDraft(refreshed)
    }
  }, [candidateId, detail, draftStore])

  const updateDraft = useCallback(
    (patch: Partial<Pick<CandidateDraft, 'title' | 'year'>>) => {
      setDraft((current) => {
        const base = current ?? (detail ? seedDraft(detail) : { title: '', year: '', baseVersion: 1, dirty: false })
        const next: CandidateDraft = { ...base, ...patch, dirty: true }
        draftStore.current.set(candidateId, next)
        return next
      })
      setFormError(null)
      setSubmitFailed(false)
    },
    [candidateId, detail, draftStore],
  )

  const resetDraftTo = useCallback(
    (target: CandidateDetail) => {
      const fresh = seedDraft(target)
      draftStore.current.set(candidateId, fresh)
      setDraft(fresh)
      setConflict(null)
      setFormError(null)
      setSubmitFailed(false)
      requestAnimationFrame(() => titleInputRef.current?.focus())
    },
    [candidateId, draftStore],
  )

  const submitImport = useCallback(
    async (versionOverride?: number) => {
      if (submitting || !detail) return
      const activeDraft = draft ?? seedDraft(detail)
      const trimmedTitle = activeDraft.title.trim()
      if (!trimmedTitle) {
        setFormError('Enter a movie title before queueing.')
        setSubmitFailed(true)
        titleInputRef.current?.focus()
        return
      }
      if (trimmedTitle.length > MAX_TITLE_CHARS) {
        setFormError(`Movie title must be at most ${MAX_TITLE_CHARS} characters.`)
        setSubmitFailed(true)
        titleInputRef.current?.focus()
        return
      }
      const parsedYear = parseDraftYear(activeDraft.year)
      if (!parsedYear.valid) {
        setFormError(parsedYear.message)
        setSubmitFailed(true)
        yearInputRef.current?.focus()
        return
      }

      const expectedVersion = versionOverride ?? activeDraft.baseVersion
      holdFocusForWrite(formRef.current)
      setSubmitting(true)
      setFormError(null)
      setSubmitFailed(false)

      try {
        const receipt = await queueCandidateImport(candidateId, {
          expected_version: expectedVersion,
          title: trimmedTitle,
          year: parsedYear.year,
        })
        draftStore.current.delete(candidateId)
        setConflict(null)
        setQueuedReceipt(receipt)
        setSubmitting(false)
        notice.success(`Queued “${receipt.proposed_title} (${receipt.proposed_year})” for import.`, {
          id: `media-queue-${candidateId}`,
        })
        void queryClient.invalidateQueries({ queryKey: ['media', 'candidate', candidateId] })
        onMutated()
        requestAnimationFrame(() => {
          if (queuedRef.current) focusLanding(queuedRef.current)
        })
      } catch (err) {
        setSubmitting(false)
        setSubmitFailed(true)
        // Always preserve the user's draft in memory on any error or conflict.
        const preserved: CandidateDraft = {
          ...activeDraft,
          title: activeDraft.title,
          year: activeDraft.year,
          dirty: true,
        }
        draftStore.current.set(candidateId, preserved)
        setDraft(preserved)

        if (err instanceof MediaApiError && err.status === 409) {
          const isStaleOrStateConflict =
            err.code === 'version_conflict' ||
            err.code === 'already_queued' ||
            err.code === 'invalid_state_transition' ||
            err.code === 'plan_already_exists' ||
            err.code === 'candidate_not_importable'

          if (isStaleOrStateConflict) {
            try {
              const latest = await fetchCandidateDetail(candidateId)
              queryClient.setQueryData(['media', 'candidate', candidateId], latest)
              onMutated()
              setConflict({ code: err.code, previousVersion: expectedVersion, latest })
              setFormError(null)
              requestAnimationFrame(() => {
                if (conflictRef.current) focusLanding(conflictRef.current)
              })
              return
            } catch {
              // Fall through to inline error if refresh itself failed; draft remains intact.
            }
          }
        }

        if (err instanceof UnknownWrite) {
          void queryClient.invalidateQueries({ queryKey: ['media', 'candidate', candidateId] })
          onMutated()
        }
        setFormError(mediaErrorMessage(err))
        requestAnimationFrame(() => {
          if (errorRef.current) focusLanding(errorRef.current)
        })
      }
    },
    [candidateId, detail, draft, draftStore, onMutated, queryClient, submitting],
  )

  const handleFormSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    void submitImport()
  }

  if (detailQuery.isLoading && !detail) {
    return (
      <article className="min-w-0 wrap-anywhere">
        <h2>{listItem ? candidateHeadline(listItem) : 'Candidate'}</h2>
        <p className="font-mono text-xs text-muted" role="status">
          Loading candidate details…
        </p>
      </article>
    )
  }

  if (detailQuery.isError && !detail) {
    const err = detailQuery.error
    const missing = err instanceof MediaApiError && err.status === 404
    return (
      <article className="min-w-0 wrap-anywhere">
        <h2>{missing ? 'Candidate not found' : 'Candidate unavailable'}</h2>
        <Note tone={missing ? 'neutral' : 'danger'} role="alert">
          <p className="m-0 text-xs">{mediaErrorMessage(err)}</p>
        </Note>
        {!missing && <Button onClick={() => void detailQuery.refetch()}>Retry</Button>}
      </article>
    )
  }

  if (!detail) return null

  const activeDraft = draft ?? seedDraft(detail)
  const trimmedTitle = activeDraft.title.trim()
  const previewYear = parseDraftYear(activeDraft.year)
  const targetPreview =
    trimmedTitle && previewYear.valid ? `Movies/${trimmedTitle} (${previewYear.year})/` : null
  const reasonText = reviewReasonLabel(detail.review_reason)
  const volumeBlocked =
    status?.root.readiness === 'blocked' ||
    status?.capacity.state === 'blocked' ||
    status?.capacity.state === 'unknown'

  return (
    <article className="media-detail min-w-0 wrap-anywhere">
      <header className="mb-4">
        <h2 className="m-0 mb-2 wrap-anywhere font-mono text-lg font-normal text-fg">
          {candidateHeadline(detail)}
        </h2>
        <div className="flex flex-wrap items-center gap-1.5 font-mono text-2xs text-muted tabular-nums">
          <StatusBadge tone={candidateStateTone(detail.state)}>{candidateStateLabel(detail.state)}</StatusBadge>
          <StatusBadge tone="neutral">{locationLabel(detail.location)}</StatusBadge>
          <span>v{detail.version}</span>
          <span>·</span>
          <span>
            {detail.file_count} {detail.file_count === 1 ? 'file' : 'files'} ({formatBinaryBytes(detail.total_bytes)})
          </span>
          <span>·</span>
          <span>
            updated <Ago iso={detail.updated_at} />
          </span>
        </div>
        {detail.display_name !== candidateHeadline(detail) && (
          <p className="mt-1.5 mb-0 font-mono text-xs text-muted wrap-anywhere">{detail.display_name}</p>
        )}
      </header>

      {queuedReceipt && (
        <div ref={queuedRef} tabIndex={-1} className="focus-visible:focus-indicator">
          <Note tone="tip" role="status" label="queued for import" className="my-3! max-w-none!">
            <p className="m-0 text-xs">
              Queued as <strong>{queuedReceipt.proposed_title} ({queuedReceipt.proposed_year})</strong> (v
              {queuedReceipt.version}). Files have not moved yet — the next reconciler pass will verify mount, reserve
              headroom, and fingerprints before publishing to{' '}
              <code className="wrap-anywhere">{queuedReceipt.target_relpath}</code>.
            </p>
          </Note>
        </div>
      )}

      {!queuedReceipt && detail.state === 'queued' && (
        <Note tone="neutral" role="status" label="queued for reconciler" className="my-3! max-w-none!">
          <p className="m-0 text-xs">
            Waiting for the next scheduled reconciler pass to verify capacity and move this item into the library
            {detail.proposed_target ? (
              <>
                {' '}
                at <code className="wrap-anywhere">{detail.proposed_target}</code>
              </>
            ) : null}
            .
          </p>
        </Note>
      )}

      {reasonText && detail.state !== 'queued' && detail.state !== 'imported' && (
        <Note
          tone={detail.state === 'conflict' || detail.state === 'blocked_space' || detail.state === 'failed' ? 'danger' : 'warn'}
          label={detail.state === 'conflict' ? 'conflict' : detail.state === 'blocked_space' ? 'blocked: space' : 'review reason'}
          className="my-3! max-w-none!"
        >
          <p className="m-0 text-xs">{reasonText}</p>
        </Note>
      )}

      {conflict && (
        <div ref={conflictRef} tabIndex={-1} className="focus-visible:focus-indicator">
          <Note tone="warn" role="alert" label="stale version conflict" className="my-3! max-w-none!">
            <p className="m-0 text-xs">
              This item updated from <strong>v{conflict.previousVersion}</strong> to{' '}
              <strong>v{conflict.latest.version}</strong> ({candidateStateLabel(conflict.latest.state)}) before your
              request was saved. Your draft (<strong>{activeDraft.title || 'untitled'}</strong>
              {activeDraft.year ? ` · ${activeDraft.year}` : ''}) is preserved.
            </p>
            <div className="mt-2.5 flex flex-wrap gap-2">
              {conflict.latest.can_manual_import ? (
                <>
                  <Button
                    className="primary"
                    busy={submitting}
                    onClick={() => void submitImport(conflict.latest.version)}
                  >
                    {submitting ? 'Queueing…' : `Queue my draft with v${conflict.latest.version}`}
                  </Button>
                  <Button className="ghost" disabled={submitting} onClick={() => resetDraftTo(conflict.latest)}>
                    Reset draft to v{conflict.latest.version}
                  </Button>
                </>
              ) : (
                <Button className="ghost" onClick={() => setConflict(null)}>
                  Dismiss notice
                </Button>
              )}
            </div>
          </Note>
        </div>
      )}

      {detail.can_manual_import ? (
        <section
          aria-labelledby={`manual-import-heading-${candidateId}`}
          className="mt-4 border-t border-line-soft pt-4"
        >
          <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
            <h3 id={`manual-import-heading-${candidateId}`} className="m-0 font-mono text-sm font-medium text-fg">
              Queue manual import
            </h3>
            {activeDraft.dirty && <span className="font-mono text-2xs text-orange">unsaved draft</span>}
          </div>

          <form ref={formRef} className="flex flex-col gap-3" onSubmit={handleFormSubmit} noValidate>
            <fieldset className="m-0 flex flex-col gap-3 border-0 p-0" disabled={submitting}>
              <div className="flex flex-col gap-1">
                <label htmlFor={`${formId}-title`} className="font-mono text-2xs text-muted">
                  Movie title
                </label>
                <Input
                  ref={titleInputRef}
                  id={`${formId}-title`}
                  name="title"
                  type="text"
                  autoComplete="off"
                  spellCheck={false}
                  maxLength={MAX_TITLE_CHARS}
                  required
                  placeholder="Exact movie title…"
                  className="w-full border! border-line-strong! bg-stripe!"
                  value={activeDraft.title}
                  onChange={(event) => updateDraft({ title: event.target.value })}
                />
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-[9rem_minmax(0,1fr)] sm:items-end">
                <div className="flex flex-col gap-1">
                  <label htmlFor={`${formId}-year`} className="font-mono text-2xs text-muted">
                    Release year
                  </label>
                  <Input
                    ref={yearInputRef}
                    id={`${formId}-year`}
                    name="year"
                    type="text"
                    inputMode="numeric"
                    autoComplete="off"
                    maxLength={4}
                    required
                    placeholder={`e.g. ${new Date().getFullYear()}`}
                    aria-describedby={`${formId}-year-hint`}
                    className="w-full border! border-line-strong! bg-stripe! tabular-nums"
                    value={activeDraft.year}
                    onChange={(event) => updateDraft({ year: event.target.value })}
                  />
                </div>
                <p id={`${formId}-year-hint`} className="m-0 pb-2 font-mono text-2xs text-muted">
                  Four-digit year ({MIN_MOVIE_YEAR}–{maxMovieYear()}).
                </p>
              </div>

              {targetPreview && (
                <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">
                  Target folder: <code className="text-fg">{targetPreview}</code>
                </p>
              )}

              {formError && (
                <div ref={errorRef} tabIndex={-1} className="focus-visible:focus-indicator">
                  <Note tone="danger" role="alert" className="my-0! max-w-none!">
                    <p className="m-0 text-xs">{formError}</p>
                  </Note>
                </div>
              )}

              <div className="flex flex-wrap items-center gap-2 pt-1">
                <Button
                  type="submit"
                  className="primary max-[700px]:min-h-target-coarse"
                  busy={submitting}
                  failed={submitFailed}
                >
                  {submitting ? 'Queueing…' : 'Queue import'}
                </Button>
                {activeDraft.dirty && (
                  <Button
                    className="ghost max-[700px]:min-h-target-coarse"
                    disabled={submitting}
                    onClick={() => resetDraftTo(detail)}
                  >
                    Reset
                  </Button>
                )}
              </div>

              {volumeBlocked && (
                <p className="m-0 font-mono text-2xs text-orange">
                  Media volume is currently blocked; queueing saves the plan now, and the reconciler will wait until
                  mount and reserve checks pass.
                </p>
              )}
            </fieldset>
          </form>
        </section>
      ) : (
        <section className="mt-4 border-t border-line-soft pt-3">
          <p className="m-0 font-mono text-xs text-muted">
            {detail.state === 'queued'
              ? 'Manual import is already queued for this item.'
              : detail.state === 'imported'
                ? 'This item has already been published to the Movies library.'
                : detail.state === 'review' && detail.location !== 'review'
                  ? 'Manual import becomes available after the reconciler places this item into the review folder.'
                  : 'Manual import is unavailable while this item is in its current state.'}
          </p>
        </section>
      )}

      <section aria-labelledby={`files-heading-${candidateId}`} className="mt-5 border-t border-line-soft pt-4">
        <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
          <h3 id={`files-heading-${candidateId}`} className="m-0 font-mono text-sm font-medium text-fg">
            Files ({detail.file_count})
          </h3>
          <span className="font-mono text-2xs text-muted tabular-nums">{formatBinaryBytes(detail.total_bytes)}</span>
        </div>
        {detail.files.length === 0 ? (
          <p className="m-0 font-mono text-xs text-muted">No files recorded.</p>
        ) : (
          <ul className="m-0 list-none border border-line-strong p-0">
            {detail.files.map((file, index) => (
              <li
                key={`${file.kind}-${file.name}-${index}`}
                className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 px-3 py-2 font-mono text-xs odd:bg-stripe"
              >
                <span className="inline-flex min-w-0 items-center gap-2 wrap-anywhere text-fg">
                  <StatusBadge tone="neutral">{file.kind}</StatusBadge>
                  <span>{file.name}</span>
                </span>
                <span className="shrink-0 text-2xs text-muted tabular-nums">
                  {formatBinaryBytes(file.size)} · {file.capture_phase}
                </span>
              </li>
            ))}
          </ul>
        )}
        {detail.files_truncated && (
          <p className="mt-1.5 mb-0 font-mono text-2xs text-muted">
            Showing first {detail.files.length} of {detail.file_count} files.
          </p>
        )}
      </section>

      <section aria-labelledby={`metadata-heading-${candidateId}`} className="mt-5 border-t border-line-soft pt-4">
        <h3 id={`metadata-heading-${candidateId}`} className="m-0 mb-2 font-mono text-sm font-medium text-fg">
          Metadata &amp; history
        </h3>
        <Facts
          className="my-2!"
          rows={[
            ['Parsed title', detail.parsed_title ?? <span className="text-muted">none</span>],
            ['Parsed year', detail.parsed_year !== null ? String(detail.parsed_year) : <span className="text-muted">none</span>],
            ['Proposed title', detail.proposed_title ?? <span className="text-muted">none</span>],
            ['Proposed year', detail.proposed_year !== null ? String(detail.proposed_year) : <span className="text-muted">none</span>],
            ['Library target', detail.proposed_target ? <code className="wrap-anywhere">{detail.proposed_target}</code> : null],
            ['Plan phase', detail.plan ? detail.plan.phase : null],
            ['First seen', <Time iso={detail.first_seen_at} />],
            ['Updated', <Time iso={detail.updated_at} />],
            ['Imported', detail.import_record ? <Time iso={detail.import_record.imported_at} /> : null],
          ]}
        />
      </section>

      {detail.deliveries.length > 0 && (
        <section aria-labelledby={`delivery-heading-${candidateId}`} className="mt-5 border-t border-line-soft pt-4">
          <h3 id={`delivery-heading-${candidateId}`} className="m-0 mb-2 font-mono text-sm font-medium text-fg">
            Post-import delivery
          </h3>
          <ul className="m-0 list-none border border-line-strong p-0">
            {detail.deliveries.map((item) => (
              <li
                key={item.kind}
                className="flex flex-col gap-1 px-3 py-2.5 font-mono text-xs odd:bg-stripe"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-medium text-fg">{outboxKindLabel(item.kind)}</span>
                  <StatusBadge tone={item.state === 'delivered' ? 'good' : 'warn'}>{item.state}</StatusBadge>
                </div>
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-2xs text-muted tabular-nums">
                  <span>
                    {item.attempts} {item.attempts === 1 ? 'attempt' : 'attempts'}
                  </span>
                  {item.delivered_at ? (
                    <span>
                      delivered <Time iso={item.delivered_at} />
                    </span>
                  ) : (
                    <span>
                      next retry <Time iso={item.next_attempt_at} />
                    </span>
                  )}
                </div>
                {item.last_error_code && (
                  <p className="m-0 text-2xs text-danger">{outboxErrorLabel(item.last_error_code)}</p>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
    </article>
  )
}

export function Component() {
  const queryClient = useQueryClient()
  const params = useUrlParams()
  const filter = useMemo(() => parseMediaFilter(params.get('filter')), [params])
  const activeStates = useMemo(() => statesForFilter(filter), [filter])
  const draftStoreRef = useRef<Map<string, CandidateDraft>>(new Map())

  const statusQuery = useQuery({
    queryKey: ['media', 'status'],
    queryFn: ({ signal }) => fetchMediaStatus(signal),
    refetchInterval: 30_000,
    retry: false,
  })

  const candidatesQuery = useInfiniteQuery({
    queryKey: ['media', 'candidates', filter],
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) =>
      fetchCandidates({ states: activeStates, limit: CANDIDATES_PAGE_SIZE, offset: pageParam, signal }),
    getNextPageParam: (lastPage) => (lastPage.has_more ? lastPage.offset + lastPage.items.length : undefined),
    retry: false,
  })

  const status = statusQuery.data
  const pages = candidatesQuery.data?.pages ?? []
  const items = useMemo(() => pages.flatMap((page) => page.items), [pages])
  const total = pages[0]?.total ?? 0
  const hasMore = pages.at(-1)?.has_more ?? false
  const isRefreshing = statusQuery.isFetching || candidatesQuery.isFetching
  const isPaused = statusQuery.isPaused || candidatesQuery.isPaused

  const refreshAll = useCallback(() => {
    void statusQuery.refetch({ cancelRefetch: false })
    void candidatesQuery.refetch({ cancelRefetch: false })
  }, [candidatesQuery, statusQuery])

  const handleCandidateMutated = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['media', 'status'] })
    void queryClient.invalidateQueries({ queryKey: ['media', 'candidates'] })
  }, [queryClient])

  const selectFilter = (next: MediaFilterKey) => {
    if (next === filter) return
    void setUrlParams({ filter: next === 'actionable' ? null : next, id: null }, { push: false })
  }

  // Initial fatal load failure (neither status nor list has data).
  if (statusQuery.isError && !status && candidatesQuery.isError && items.length === 0) {
    return (
      <PageState
        title="Media"
        role="alert"
        message="Cannot reach the media service. Check the connection and service status, then retry."
        action={<Button onClick={refreshAll}>Retry</Button>}
      />
    )
  }

  const jellyfinUrl =
    status?.jellyfin.web_url_state === 'configured' && isSafeExternalHttpUrl(status.jellyfin.web_url)
      ? status.jellyfin.web_url
      : null

  const headerDescription = status
    ? `Home movie library importer · ${readinessLabel(status.readiness)}`
    : statusQuery.isPaused
      ? 'Offline. Waiting for connection…'
      : 'Home movie library importer · loading status…'

  const headerActions = (
    <div className="flex flex-wrap items-center justify-end gap-2">
      {jellyfinUrl && (
        <a
          data-primitive=""
          data-ui="button"
          className={`${buttonStyle} button min-h-target-pointer min-w-target-pointer max-[700px]:min-h-target-coarse max-[700px]:min-w-target-coarse pointer-coarse:min-h-target-coarse pointer-coarse:min-w-target-coarse`}
          href={jellyfinUrl}
          target="_blank"
          rel="noopener noreferrer"
          aria-label="Open Jellyfin (opens external private app in a new tab)"
        >
          <Glyph name="open-page" />
          <span>Open Jellyfin</span>
          <span className="text-2xs text-muted max-[480px]:hidden">(private app)</span>
        </a>
      )}
      <Button
        className="primary px-3.5 max-[700px]:min-h-target-coarse"
        busy={isRefreshing}
        disabled={isPaused}
        onClick={refreshAll}
      >
        {isPaused ? 'Offline' : isRefreshing ? 'Checking…' : statusQuery.isError || candidatesQuery.isError ? 'Retry' : 'Refresh'}
      </Button>
    </div>
  )

  const listMoreState = candidatesQuery.isFetchingNextPage
    ? 'loading'
    : candidatesQuery.isFetchNextPageError
      ? mediaErrorMessage(candidatesQuery.error)
      : hasMore
        ? 'idle'
        : 'done'

  const emptyMessage =
    filter === 'actionable'
      ? 'No items waiting for review. Copy movies into incoming on the media volume; unmatched or ambiguous items appear here once placed in review.'
      : filter === 'review'
        ? 'No items currently waiting for manual title and year review.'
        : filter === 'queued'
          ? 'No manual imports queued. Queued items clear automatically on the next reconciler pass.'
          : filter === 'issues'
            ? 'No space-blocked or conflict items.'
            : 'No completed movie imports recorded yet.'

  return (
    <main className="media mx-auto box-border flex min-h-full w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3">
      <title>media · neenmachine</title>
      <PageHeader title="Media" description={headerDescription} action={headerActions} />

      {isPaused && (
        <p className="my-2 font-mono text-xs text-muted" role="status">
          {status ? 'Offline. Showing the last loaded status.' : 'Offline. Waiting for a connection.'}
        </p>
      )}
      {statusQuery.isError && (
        <Note tone="danger" role="alert" className="my-2! max-w-none!">
          <p className="m-0 text-xs">
            Could not refresh media status ({mediaErrorMessage(statusQuery.error)}).
            {status ? ' Showing the last loaded snapshot.' : ''}
          </p>
        </Note>
      )}

      {status ? (
        <CapacityOverview status={status} />
      ) : (
        <section
          aria-label="Loading volume capacity"
          className="mt-3 border border-line-strong bg-canvas"
        >
          <div className="bg-toolbar px-4 py-2.5 font-mono text-sm font-semibold">
            Volume capacity &amp; status
          </div>
          <div className="px-4 py-4">
            <p className="sr-only" role="status">
              loading media status…
            </p>
            <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,11rem),1fr))] gap-3" aria-hidden="true">
              {Array.from({ length: 4 }, (_, i) => (
                <div key={i} className="h-[58px] bg-stripe" />
              ))}
            </div>
          </div>
          <div className="border-t border-line-soft bg-stripe px-4 py-2.5 font-mono text-xs text-fg">
            <strong className="font-medium">Disk limit notice:</strong> {DEFAULT_EXTERNAL_COPY_NOTICE}
          </div>
        </section>
      )}

      <section aria-labelledby="media-queue-heading" className="mt-5 flex min-h-0 flex-1 flex-col">
        <div className="flex flex-wrap items-center justify-between gap-2 border border-line-strong border-b-0 bg-toolbar px-4 py-2">
          <h2 id="media-queue-heading" className="m-0 font-mono text-sm font-semibold text-fg">
            Review queue{' '}
            <span className="font-normal text-2xs text-muted tabular-nums">({total})</span>
          </h2>
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter candidates">
            {MEDIA_FILTERS.map((option) => {
              const count = status ? countForFilter(status.candidate_counts, option.key) : null
              return (
                <Button
                  key={option.key}
                  className="ghost aria-pressed:bg-selected aria-pressed:text-fg max-[700px]:min-h-target-coarse"
                  aria-pressed={filter === option.key}
                  onClick={() => selectFilter(option.key)}
                >
                  <span>{option.label}</span>
                  {count !== null && <span className="text-2xs tabular-nums">({count})</span>}
                </Button>
              )
            })}
          </div>
        </div>

        {candidatesQuery.isError && (
          <Note tone="danger" role="alert" className="my-2! max-w-none!">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="m-0 text-xs">
                Could not load candidates ({mediaErrorMessage(candidatesQuery.error)}).
              </p>
              <Button onClick={() => void candidatesQuery.refetch()}>Retry</Button>
            </div>
          </Note>
        )}

        <div className="min-h-0 flex-1 border border-line-strong bg-canvas [&>.list-detail]:min-h-[16rem] [&_.rows>.row]:min-h-[56px] [&_.rows>.row:nth-child(odd):not([data-current])]:bg-stripe [@media(hover:hover)_and_(pointer:fine)]:[&_.rows>.row:not([data-current]):hover]:bg-hover [&_.rows>.row]:grid-cols-[minmax(0,1fr)_auto] [&_.rows>.row>a[data-id]]:min-h-[56px] [&_.rows>.row>a[data-id]]:min-w-0 [&_.rows>.row>a[data-id]]:px-4">
          {candidatesQuery.isLoading && items.length === 0 ? (
            <div>
              <p className="sr-only" role="status">
                loading candidates…
              </p>
              <div
                className="[&>div:nth-child(odd)]:bg-stripe [&>div]:flex [&>div]:h-[56px] [&>div]:items-center [&>div]:px-4"
                aria-hidden="true"
              >
                {Array.from({ length: 4 }, (_, i) => (
                  <div key={i}>
                    <span className="h-2 w-40 bg-line-strong" />
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <ListDetail
              items={items}
              backLabel="Back to queue"
              href={() => null}
              title={(item) => {
                const headline = candidateHeadline(item)
                const shortReason = reviewReasonShort(item.review_reason)
                return (
                  <span className="flex min-w-0 flex-col gap-0.5 py-2 font-mono">
                    <span className="row-title min-w-0 font-semibold text-sm text-fg wrap-anywhere">
                      {headline}
                      {(item.proposed_year ?? item.parsed_year) !== null && (
                        <span className="ml-1.5 font-normal text-muted tabular-nums">
                          ({item.proposed_year ?? item.parsed_year})
                        </span>
                      )}
                    </span>
                    <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-2xs/[15px] text-muted wrap-anywhere">
                      {headline !== item.display_name && <span>{item.display_name}</span>}
                      {shortReason && item.state !== 'queued' && item.state !== 'imported' && (
                        <span>{shortReason}</span>
                      )}
                      {item.proposed_target && (item.state === 'queued' || item.state === 'imported') && (
                        <span>{item.proposed_target}</span>
                      )}
                      <span className="tabular-nums">
                        {item.file_count} {item.file_count === 1 ? 'file' : 'files'} ·{' '}
                        {formatBinaryBytes(item.total_bytes)}
                      </span>
                    </span>
                  </span>
                )
              }}
              meta={(item) => (
                <span className="flex shrink-0 flex-col items-end gap-1 py-2 font-mono text-2xs tabular-nums">
                  <StatusBadge tone={candidateStateTone(item.state)}>{candidateStateLabel(item.state)}</StatusBadge>
                  <span className="text-muted">
                    <Ago iso={item.updated_at} />
                  </span>
                </span>
              )}
              panel={(id, item) => (
                <CandidateDetailPane
                  candidateId={id}
                  listItem={item}
                  status={status}
                  draftStore={draftStoreRef}
                  onMutated={handleCandidateMutated}
                />
              )}
            >
              {items.length === 0 && !candidatesQuery.isError && (
                <p className="list-note m-0 px-4 py-6 font-mono text-xs text-muted">{emptyMessage}</p>
              )}
              <ListMore
                more={listMoreState}
                label="Load older"
                loading="Loading…"
                onLoad={() => void candidatesQuery.fetchNextPage()}
              >
                <span className="font-mono text-2xs text-muted tabular-nums">
                  {items.length} of {total}
                </span>
              </ListMore>
            </ListDetail>
          )}
        </div>
      </section>
    </main>
  )
}
