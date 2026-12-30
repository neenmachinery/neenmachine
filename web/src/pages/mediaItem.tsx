import { useQuery, useQueryClient } from '@tanstack/react-query'
import { type FormEvent, type RefObject, useCallback, useEffect, useId, useRef, useState } from 'react'
import { UnknownWrite } from '../api'
import { holdFocusForWrite } from '../formWrite'
import { notice } from '../notice'
import { Time } from '../Time'
import { Button, Facts, focusLanding, Input, Note, StatusBadge } from '../ui'
import {
  type CandidateDetail,
  MAX_TITLE_CHARS,
  MIN_MOVIE_YEAR,
  type ManualImportResponse,
  MediaApiError,
  candidateHeadline,
  candidateStateLabel,
  fetchCandidateDetail,
  formatBinaryBytes,
  maxMovieYear,
  mediaErrorMessage,
  outboxErrorLabel,
  outboxKindLabel,
  parseDraftYear,
  queueCandidateImport,
  reviewReasonLabel,
} from './mediaApi'

export type CandidateDraft = {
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

export function MediaItemPane({
  candidateId,
  draftStore,
  onMutated,
}: {
  candidateId: string
  draftStore: RefObject<Map<string, CandidateDraft>>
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
        <p className="m-0 font-mono text-xs text-muted" role="status">
          Loading…
        </p>
      </article>
    )
  }

  if (detailQuery.isError && !detail) {
    const err = detailQuery.error
    const missing = err instanceof MediaApiError && err.status === 404
    return (
      <article className="min-w-0 wrap-anywhere">
        <Note tone={missing ? 'neutral' : 'danger'} role="alert">
          <p className="m-0 text-xs">{mediaErrorMessage(err)}</p>
        </Note>
        {!missing && <Button onClick={() => void detailQuery.refetch()}>Retry</Button>}
      </article>
    )
  }

  if (!detail) return null

  const activeDraft = draft ?? seedDraft(detail)
  const reasonText = reviewReasonLabel(detail.review_reason)
  return (
    <article className="media-detail min-w-0 wrap-anywhere">
      {detail.display_name !== candidateHeadline(detail) && (
        <p className="m-0 mb-2 font-mono text-xs text-muted wrap-anywhere">{detail.display_name}</p>
      )}

      {queuedReceipt && (
        <div ref={queuedRef} tabIndex={-1} className="focus-visible:focus-indicator">
          <Note tone="tip" role="status" label="queued for import" className="my-3! max-w-none!">
            <p className="m-0 text-xs">
              Queued as <strong>{queuedReceipt.proposed_title} ({queuedReceipt.proposed_year})</strong>.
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
              Import as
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
                  {submitting ? 'Importing…' : 'Import'}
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

      <details className="mt-5 border-t border-line-soft pt-3">
        <summary className="cursor-pointer font-mono text-sm text-fg focus-visible:focus-indicator">
          Metadata, plan and delivery
        </summary>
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

      {detail.deliveries.length > 0 && (
        <section aria-labelledby={`delivery-heading-${candidateId}`} className="mt-3">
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
      </details>
    </article>
  )
}
