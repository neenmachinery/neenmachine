import { type FormEvent, useCallback, useEffect, useId, useMemo, useState } from 'react'
import { Button, Checkbox, Input, Note, focusStyle } from '../../ui'
import { setUrlParams } from '../../urlParams'
import { DocumentsApiError } from '../documentsApi'
import {
  MAX_TAX_EXPORT_DOCUMENTS,
  MAX_TAX_YEAR,
  MIN_TAX_YEAR,
  type TaxBucketKey,
  type TaxDocumentItem,
  type TaxYearSummary,
  defaultTaxYear,
  documentTitle,
  parseTaxYearParam,
  reasonLabel,
  validateTaxYearInput,
} from '../documentsTypes'
import { type TaxBucketView, type TaxExportState, useTaxReview } from './useTaxReview'

const BUCKETS: readonly { key: TaxBucketKey; title: string }[] = [
  { key: 'included', title: 'Included' },
  { key: 'needs_review', title: 'Needs review' },
  { key: 'unassigned', title: 'Unassigned' },
]

function needsReviewNotes(item: TaxDocumentItem): string[] {
  const notes: string[] = []
  if (item.category && item.category !== 'tax_receipt') notes.push('category is not tax receipt')
  if (!item.confirmations.category) notes.push('category unconfirmed')
  if (!item.confirmations.tax_year) notes.push('tax year unconfirmed')
  if (item.state === 'processing') notes.push('still processing')
  if (item.state === 'failed' && item.review_state !== 'reviewed') notes.push('OCR failed')
  return notes
}

function unassignedNotes(item: TaxDocumentItem): string[] {
  return item.confirmations.category ? ['no tax year assigned'] : ['no tax year assigned', 'category unconfirmed']
}

function gapDetails(item: TaxDocumentItem, bucket: TaxBucketKey): string[] {
  const base = bucket === 'needs_review' ? needsReviewNotes(item) : bucket === 'unassigned' ? unassignedNotes(item) : []
  return [...base, ...item.reasons.slice(0, 2).map(reasonLabel)]
}

function TaxBucketRow({
  item,
  bucket,
  onOpenDocument,
}: {
  item: TaxDocumentItem
  bucket: TaxBucketKey
  onOpenDocument: (id: string) => void
}) {
  const details = gapDetails(item, bucket)
  return (
    <li className="border-b border-line-soft last:border-b-0 odd:bg-stripe">
      <button
        type="button"
        data-primitive=""
        className={`${focusStyle} box-border flex min-h-target-pointer pointer-coarse:min-h-target-coarse w-full min-w-0 cursor-pointer flex-col items-start gap-1 border-0 bg-transparent px-3 py-2 text-left font-mono text-fg touch-manipulation [@media(hover:hover)_and_(pointer:fine)]:hover:bg-hover`}
        onClick={() => onOpenDocument(item.id)}
      >
        <span className="min-w-0 wrap-anywhere text-sm/[1.4] text-fg">{documentTitle(item)}</span>
        {details.length > 0 && (
          <span className="w-full min-w-0 wrap-anywhere text-2xs text-orange">{details.join(' · ')}</span>
        )}
      </button>
    </li>
  )
}

function TaxBucketSection({
  title,
  bucket,
  view,
  onLoadMore,
  onOpenDocument,
}: {
  title: string
  bucket: TaxBucketKey
  view: TaxBucketView
  onLoadMore: () => void
  onOpenDocument: (id: string) => void
}) {
  const { items, hasMore, loadingMore, loadMoreError } = view
  const headingId = `tax-section-${bucket.replace('_', '-')}`
  return (
    <section className="min-w-0" aria-labelledby={headingId}>
      <h2 id={headingId} className="m-0 mb-1.5 font-mono text-sm font-medium text-fg">
        {title}
      </h2>
      {items.length === 0 ? (
        <p className="m-0 font-mono text-xs text-muted">None.</p>
      ) : (
        <ul className="m-0 list-none border border-line-strong bg-canvas p-0">
          {items.map((item) => (
            <TaxBucketRow key={item.id} item={item} bucket={bucket} onOpenDocument={onOpenDocument} />
          ))}
        </ul>
      )}
      {(hasMore || loadMoreError) && (
        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1.5">
          {hasMore && (
            <Button className="ghost" busy={loadingMore} onClick={onLoadMore}>
              {loadingMore ? 'Loading more…' : 'Load more'}
            </Button>
          )}
          {loadMoreError && (
            <p className="m-0 font-mono text-2xs text-danger" role="alert">
              {loadMoreError}
            </p>
          )}
        </div>
      )}
    </section>
  )
}

function TaxExportPanel({
  summary,
  requiresAcknowledgement,
  acknowledged,
  canAcknowledge,
  onAcknowledgedChange,
  canExport,
  exportDisabledReason,
  exportState,
  onExport,
}: {
  summary: TaxYearSummary
  requiresAcknowledgement: boolean
  acknowledged: boolean
  canAcknowledge: boolean
  onAcknowledgedChange: (checked: boolean) => void
  canExport: boolean
  exportDisabledReason: string | null
  exportState: TaxExportState
  onExport: () => void
}) {
  const reasonId = useId()
  const { counts, tax_year: year } = summary
  const blocked = summary.truncated.scan || counts.included > MAX_TAX_EXPORT_DOCUMENTS
  const failed = exportState.status === 'error' && exportState.year === year

  return (
    <section className="flex min-w-0 flex-col gap-2.5" aria-label={`Export ${year}`}>
      {requiresAcknowledgement && (
        <Checkbox
          checked={acknowledged}
          disabled={!canAcknowledge}
          label={`Export only the confirmed documents (${counts.needs_review.toLocaleString('en-US')} ${counts.needs_review === 1 ? 'needs' : 'need'} review, ${counts.unassigned.toLocaleString('en-US')} unassigned)`}
          onCheckedChange={onAcknowledgedChange}
        />
      )}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <Button
          className="primary"
          disabled={!canExport}
          aria-describedby={exportDisabledReason ? reasonId : undefined}
          onClick={onExport}
        >
          {failed ? 'Retry export' : 'Export ZIP'}
        </Button>
        {exportDisabledReason && (
          <span id={reasonId} className="sr-only">
            {exportDisabledReason}
          </span>
        )}
        {failed && (
          <p className="m-0 min-w-0 font-mono text-xs text-danger wrap-anywhere" role="alert">
            {exportState.message}
          </p>
        )}
      </div>
      {blocked && (
        <Note tone="warn" label="export blocked" className="my-0!">
          <p className="m-0 text-xs">
            {summary.truncated.scan
              ? 'The vault has over 5,000 active documents, more than one export can scan.'
              : `${counts.included.toLocaleString('en-US')} documents are assigned to ${year}; one export holds at most ${MAX_TAX_EXPORT_DOCUMENTS.toLocaleString('en-US')}.`}
          </p>
        </Note>
      )}
    </section>
  )
}

function TaxYearToolbar({
  yearInputId,
  yearDraft,
  draftError,
  urlYearRaw,
  urlHasError,
  activeYear,
  onSubmit,
  onStep,
  onDraftChange,
  onRevertDraft,
}: {
  yearInputId: string
  yearDraft: string
  draftError: string | null
  urlYearRaw: string
  urlHasError: boolean
  activeYear: number | null
  onSubmit: (event: FormEvent) => void
  onStep: (delta: number) => void
  onDraftChange: (digits: string) => void
  onRevertDraft: () => void
}) {
  const canStepPrev = activeYear !== null && activeYear > MIN_TAX_YEAR
  const canStepNext = activeYear !== null && activeYear < MAX_TAX_YEAR

  return (
    <div className="sticky top-0 z-[2] border-b border-line-soft bg-toolbar px-gutter py-2">
      <div className="flex flex-wrap items-center gap-2">
        <form className="flex flex-wrap items-center gap-1.5" onSubmit={onSubmit}>
          <label htmlFor={yearInputId} className="font-mono text-xs text-muted">
            Tax year
          </label>
          <Button
            className="ghost border border-line-strong"
            aria-label="Previous tax year"
            disabled={!canStepPrev}
            onClick={() => onStep(-1)}
          >
            Prev
          </Button>
          <Input
            id={yearInputId}
            name="tax_year"
            inputMode="numeric"
            autoComplete="off"
            spellCheck={false}
            maxLength={4}
            aria-label="Tax year"
            aria-invalid={draftError !== null || undefined}
            className="w-[5.5rem] border border-line-strong! bg-canvas! text-center tabular-nums"
            value={yearDraft}
            onKeyDown={(event) => {
              if (event.key === 'Escape' && !urlHasError && yearDraft !== urlYearRaw) {
                event.preventDefault()
                onRevertDraft()
              }
            }}
            onChange={(event) => onDraftChange(event.target.value.replace(/[^0-9]/g, '').slice(0, 4))}
          />
          <Button
            className="ghost border border-line-strong"
            aria-label="Next tax year"
            disabled={!canStepNext}
            onClick={() => onStep(1)}
          >
            Next
          </Button>
        </form>
      </div>

      {draftError && !urlHasError && (
        <p className="mt-1.5 mb-0 font-mono text-xs text-danger" role="alert">
          {draftError}
        </p>
      )}
    </div>
  )
}

function defaultWriteTaxYear(year: number, push: boolean) {
  void setUrlParams({ view: 'tax', year: String(year) }, { push })
}

function resolveInputError(draftCheck: { year: number | null; error: string | null }, activeYear: number | null): string | null {
  if (draftCheck.error !== null) return draftCheck.error
  if (draftCheck.year !== activeYear) return `Enter a valid 4-digit year (${MIN_TAX_YEAR}–${MAX_TAX_YEAR}).`
  return null
}

export function TaxView({
  params,
  enabled,
  onOpenDocument,
  onVaultNotReady,
  onYearChange = defaultWriteTaxYear,
}: {
  params: URLSearchParams
  enabled: boolean
  onOpenDocument: (id: string) => void
  onVaultNotReady: (error: DocumentsApiError) => void
  onYearChange?: (year: number, push: boolean) => void
}) {
  const yearInputId = useId()

  const fallbackYear = useMemo(() => defaultTaxYear(), [])
  const urlYear = useMemo(() => parseTaxYearParam(params), [params])
  const [yearDraft, setYearDraft] = useState(urlYear.raw)

  // Canonical URL always owns an explicit tax year; seed defaultTaxYear via replace if absent.
  useEffect(() => {
    if (!urlYear.explicit) onYearChange(fallbackYear, false)
  }, [urlYear.explicit, fallbackYear, onYearChange])

  // Sync draft input with URL changes (e.g. Back/Forward or boundary jump buttons).
  useEffect(() => {
    setYearDraft(urlYear.raw)
  }, [urlYear.raw])

  const draftCheck = useMemo(() => validateTaxYearInput(yearDraft), [yearDraft])
  const activeYear = urlYear.year
  const inputError = resolveInputError(draftCheck, activeYear)

  const review = useTaxReview({ activeYear, enabled, inputError, onVaultNotReady })
  const { taxQuery, summary } = review

  const selectYear = useCallback(
    (nextYear: number, push = true) => {
      const clamped = Math.min(MAX_TAX_YEAR, Math.max(MIN_TAX_YEAR, nextYear))
      setYearDraft(String(clamped))
      onYearChange(clamped, push)
    },
    [onYearChange],
  )

  const handleYearSubmit = (event: FormEvent) => {
    event.preventDefault()
    if (draftCheck.year !== null) selectYear(draftCheck.year, true)
  }

  const handleDraftChange = (digits: string) => {
    setYearDraft(digits)
    if (digits.length === 4) {
      const checked = validateTaxYearInput(digits)
      if (checked.year !== null) onYearChange(checked.year, false)
    }
  }

  const showServiceError = activeYear !== null && taxQuery.isError

  return (
    <div className="documents-tax min-h-0 flex-1 overflow-y-auto pb-[calc(var(--spacing-notice-action)+42px+env(safe-area-inset-bottom))]">
      {/* Hidden browser-navigation download target (never buffers ZIP in JS memory or object URLs). */}
      <iframe
        ref={review.exportFrameRef}
        name={review.exportFrameName}
        title="Tax export download frame"
        tabIndex={-1}
        aria-hidden="true"
        className="sr-only"
        onLoad={review.handleExportFrameLoad}
      />
      {review.exportHref && (
        <a
          ref={review.exportLinkRef}
          href={review.exportHref}
          target={review.exportFrameName}
          tabIndex={-1}
          aria-hidden="true"
          className="sr-only"
        >
          Export
        </a>
      )}

      <TaxYearToolbar
        yearInputId={yearInputId}
        yearDraft={yearDraft}
        draftError={draftCheck.error}
        urlYearRaw={urlYear.raw}
        urlHasError={urlYear.error !== null}
        activeYear={activeYear}
        onSubmit={handleYearSubmit}
        onStep={(delta) => activeYear !== null && selectYear(activeYear + delta, true)}
        onDraftChange={handleDraftChange}
        onRevertDraft={() => setYearDraft(urlYear.raw)}
      />

      <div className="flex min-w-0 flex-col gap-5 px-gutter py-4">
        {urlYear.error && (
          <Note tone="danger" role="alert" label="invalid tax year" className="my-0!">
            <p className="m-0 text-xs">{urlYear.error}</p>
            <div className="mt-2.5 flex flex-wrap gap-2">
              <Button className="primary" onClick={() => selectYear(fallbackYear, false)}>
                Use {fallbackYear}
              </Button>
            </div>
          </Note>
        )}

        {activeYear !== null && taxQuery.isLoading && !summary && (
          <div className="flex flex-col gap-2" role="status" aria-busy="true">
            <span className="sr-only">Loading {activeYear}</span>
            {[0, 1, 2].map((n) => (
              <span key={n} aria-hidden="true" className="block h-4 w-2/3 bg-stripe" />
            ))}
          </div>
        )}

        {showServiceError && (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5" role="alert">
            <p className="m-0 min-w-0 font-mono text-xs text-danger wrap-anywhere">
              {taxQuery.error instanceof DocumentsApiError ? taxQuery.error.message : `Could not load ${activeYear}.`}
            </p>
            <Button busy={taxQuery.isFetching} onClick={review.refresh}>
              Retry
            </Button>
          </div>
        )}

        {summary &&
          (summary.counts.included + summary.counts.needs_review + summary.counts.unassigned === 0 ? (
            <p className="m-0 font-mono text-sm text-muted">No documents for {summary.tax_year}.</p>
          ) : (
            <>
              <TaxExportPanel
                summary={summary}
                requiresAcknowledgement={review.requiresAcknowledgement}
                acknowledged={review.acknowledged}
                canAcknowledge={review.canAcknowledge}
                onAcknowledgedChange={review.setAcknowledged}
                canExport={review.canExport}
                exportDisabledReason={review.exportDisabledReason}
                exportState={review.exportState}
                onExport={review.startExport}
              />
              {BUCKETS.map(({ key, title }) => (
                <TaxBucketSection
                  key={key}
                  title={title}
                  bucket={key}
                  view={review.buckets[key]}
                  onLoadMore={() => void review.loadMoreBucket(key)}
                  onOpenDocument={onOpenDocument}
                />
              ))}
            </>
          ))}
      </div>
    </div>
  )
}
