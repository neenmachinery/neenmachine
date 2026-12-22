import { type FormEvent, type RefObject, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { Ago } from '../../Time'
import { Button, Checkbox, Input, Note, StatGrid, StatusBadge, focusStyle } from '../../ui'
import { setUrlParams } from '../../urlParams'
import { DocumentsApiError, isNotReadyError } from '../documentsApi'
import {
  MAX_TAX_EXPORT_DOCUMENTS,
  MAX_TAX_YEAR,
  MIN_TAX_YEAR,
  TAX_FALLBACK_SCOPE_NOTICE,
  type TaxBucketKey,
  type TaxDocumentItem,
  type TaxYearSummary,
  categoryLabel,
  defaultTaxYear,
  documentTitle,
  mimeLabel,
  parseTaxYearParam,
  reasonLabel,
  stateLabel,
  stateTone,
  taxDownloadFilename,
  validateTaxYearInput,
} from '../documentsTypes'
import { type TaxBucketView, type TaxExportState, useTaxReview } from './useTaxReview'

const BUCKET_HEADING_SCROLL = 'scroll-mt-[84px] max-[700px]:scroll-mt-[132px] pointer-coarse:scroll-mt-[132px]'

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

function truncatedSummaryCopy(bucket: TaxBucketKey, shown: number, total: number): string {
  const shownText = shown.toLocaleString('en-US')
  const totalText = total.toLocaleString('en-US')
  if (bucket === 'included') {
    if (total > MAX_TAX_EXPORT_DOCUMENTS) {
      return `Showing ${shownText} of ${totalText} confirmed documents. Export is blocked while more than ${MAX_TAX_EXPORT_DOCUMENTS.toLocaleString('en-US')} confirmed documents are assigned to this year.`
    }
    return `Showing ${shownText} of ${totalText} confirmed documents. Export includes all ${totalText} confirmed documents assigned to this year.`
  }
  if (bucket === 'needs_review') {
    return `Showing ${shownText} of ${totalText} documents needing review for this year. Load more to inspect the remaining rows here.`
  }
  return `Showing ${shownText} of ${totalText} unassigned tax receipts and tax-receipt candidates. Load more to inspect the remaining rows here.`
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
        <div className="flex w-full min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
          <div className="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="min-w-0 wrap-anywhere text-sm/[1.4] text-fg">{documentTitle(item)}</span>
            <StatusBadge tone={stateTone(item.state)}>{stateLabel(item.state)}</StatusBadge>
          </div>
          <span className="shrink-0 text-2xs text-muted underline-offset-2">
            {bucket === 'included' ? 'Open' : 'Review'}
          </span>
        </div>

        <div className="flex w-full min-w-0 flex-wrap items-center gap-x-2.5 gap-y-0.5 text-2xs text-muted">
          <span>{categoryLabel(item.category)}</span>
          {item.tax_year !== null && <span className="tabular-nums">tax {item.tax_year}</span>}
          {item.issue_date && <span className="tabular-nums">issued {item.issue_date}</span>}
          <span>{mimeLabel(item.mime)}</span>
          <span>{item.source_kind}</span>
          <Ago iso={item.updated_at} />
        </div>

        {bucket === 'included' && item.entry_name && (
          <div className="w-full min-w-0 wrap-anywhere text-2xs text-muted">
            entry: <code className="wrap-anywhere">{item.entry_name}</code>
          </div>
        )}

        {details.length > 0 && (
          <div className="w-full min-w-0 wrap-anywhere text-2xs text-orange">
            {details.join(' · ')}
          </div>
        )}
      </button>
    </li>
  )
}

function TaxBucketSection({
  headingRef,
  headingId,
  bucket,
  title,
  description,
  view,
  emptyText,
  onLoadMore,
  onOpenDocument,
}: {
  headingRef: RefObject<HTMLHeadingElement | null>
  headingId: string
  bucket: TaxBucketKey
  title: string
  description: string
  view: TaxBucketView
  emptyText: string
  onLoadMore: () => void
  onOpenDocument: (id: string) => void
}) {
  const { items, totalCount, hasMore, loadingMore, loadMoreError } = view
  const showPagination = hasMore || loadMoreError !== null
  const partiallyShown = items.length < totalCount

  return (
    <section className="min-w-0 border-t border-line-soft pt-5" aria-labelledby={headingId}>
      <div className="mb-1.5 flex flex-wrap items-baseline justify-between gap-2">
        <h2
          id={headingId}
          ref={headingRef}
          tabIndex={-1}
          className={`${focusStyle} ${BUCKET_HEADING_SCROLL} m-0 font-mono text-base font-medium text-fg`}
        >
          {title}{' '}
          <span className="font-normal text-muted tabular-nums">({totalCount.toLocaleString('en-US')})</span>
        </h2>
        {partiallyShown && (
          <span className="font-mono text-2xs text-muted tabular-nums">
            showing {items.length.toLocaleString('en-US')} of {totalCount.toLocaleString('en-US')}
          </span>
        )}
      </div>

      <p className="m-0 mb-3 max-w-reading font-mono text-xs text-muted wrap-anywhere">{description}</p>

      {items.length === 0 ? (
        <p className="m-0 border border-line-soft bg-stripe px-3 py-2.5 font-mono text-xs text-muted">{emptyText}</p>
      ) : (
        <ul className="m-0 list-none border border-line-strong bg-canvas p-0">
          {items.map((item) => (
            <TaxBucketRow key={item.id} item={item} bucket={bucket} onOpenDocument={onOpenDocument} />
          ))}
        </ul>
      )}

      {showPagination && (
        <div className="mt-2 flex flex-col gap-2 border border-line-soft bg-stripe px-3 py-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="m-0 font-mono text-2xs text-muted wrap-anywhere">
              {truncatedSummaryCopy(bucket, items.length, totalCount)}
            </p>
            {hasMore && (
              <Button className="ghost" busy={loadingMore} onClick={onLoadMore}>
                {loadingMore ? 'Loading more…' : 'Load more'}
              </Button>
            )}
          </div>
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

function TaxExportFeedback({
  year,
  exportState,
  canExport,
  refreshing,
  onExport,
  onRefresh,
}: {
  year: number
  exportState: TaxExportState
  canExport: boolean
  refreshing: boolean
  onExport: () => void
  onRefresh: () => void
}) {
  if (exportState.status === 'started' && exportState.year === year) {
    return (
      <Note tone="neutral" role="status" label="download started" className="mt-3 mb-0!">
        <p className="m-0 text-xs">
          Browser download requested for <code>{exportState.filename}</code> (no-store). If the stream is interrupted or
          fails mid-download, the browser discards any partial file and no archive is stored on the server—refresh the
          summary to check for changed or corrupted documents, then retry.
        </p>
        <div className="mt-2 flex flex-wrap gap-2">
          <Button className="ghost" busy={refreshing} onClick={onRefresh}>
            {refreshing ? 'Refreshing…' : 'Refresh summary'}
          </Button>
        </div>
      </Note>
    )
  }

  if (exportState.status === 'error' && exportState.year === year) {
    return (
      <Note tone="danger" role="alert" label="export failed" className="mt-3 mb-0!">
        <p className="m-0 text-xs">{exportState.message}</p>
        <p className="mt-1 mb-0 font-mono text-2xs text-muted">code: {exportState.code}</p>
        <div className="mt-2 flex flex-wrap gap-2">
          <Button disabled={!canExport} onClick={onExport}>
            Retry export
          </Button>
          <Button className="ghost" busy={refreshing} onClick={onRefresh}>
            {refreshing ? 'Refreshing…' : 'Refresh summary'}
          </Button>
        </div>
      </Note>
    )
  }

  return null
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
  refreshing,
  onExport,
  onRefresh,
}: {
  summary: TaxYearSummary
  requiresAcknowledgement: boolean
  acknowledged: boolean
  canAcknowledge: boolean
  onAcknowledgedChange: (checked: boolean) => void
  canExport: boolean
  exportDisabledReason: string | null
  exportState: TaxExportState
  refreshing: boolean
  onExport: () => void
  onRefresh: () => void
}) {
  const exportHelpId = useId()
  const { counts, tax_year: year } = summary
  const includedCount = counts.included
  const exceedsDocumentLimit = includedCount > MAX_TAX_EXPORT_DOCUMENTS
  const exportLabel =
    includedCount === 0
      ? 'Export ZIP (index.csv only)'
      : `Export ZIP (${includedCount.toLocaleString('en-US')} ${includedCount === 1 ? 'document' : 'documents'})`

  return (
    <section
      className="min-w-0 border border-line-strong bg-stripe px-4 py-3.5"
      aria-labelledby={`${exportHelpId}-heading`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <h2 id={`${exportHelpId}-heading`} className="m-0 font-mono text-sm font-medium text-fg">
            Export documents assigned to {year}
          </h2>
          <p className="mt-1 mb-0 max-w-reading font-mono text-xs text-muted wrap-anywhere">
            {includedCount > 0
              ? `Streams ${taxDownloadFilename(year)} directly to the browser with ${includedCount.toLocaleString('en-US')} unchanged original ${includedCount === 1 ? 'file' : 'files'} and index.csv (Cache-Control: no-store; never saved as an artifact).`
              : `No confirmed tax receipts are assigned to ${year} yet.`}
          </p>
        </div>

        <Button
          className="primary"
          disabled={!canExport}
          aria-describedby={exportDisabledReason ? exportHelpId : undefined}
          onClick={onExport}
        >
          {exportLabel}
        </Button>
      </div>

      {summary.truncated.scan && (
        <Note tone="warn" label="scan limit reached" className="mt-3 mb-0!">
          <p className="m-0 text-xs">
            More than 5,000 active vault documents were scanned. Export is blocked by the archive safety limit until the
            active vault is below 5,000 documents.
          </p>
        </Note>
      )}

      {exceedsDocumentLimit && (
        <Note tone="warn" label="export limit reached" className="mt-3 mb-0!">
          <p className="m-0 text-xs">
            {includedCount.toLocaleString('en-US')} confirmed documents are assigned to {year}, exceeding the{' '}
            {MAX_TAX_EXPORT_DOCUMENTS.toLocaleString('en-US')}-document ZIP archive safety limit. Export is blocked
            until at most {MAX_TAX_EXPORT_DOCUMENTS.toLocaleString('en-US')} confirmed documents are assigned to this
            year.
          </p>
        </Note>
      )}

      {requiresAcknowledgement && (
        <div className="mt-3 border-t border-line-soft pt-3">
          <p className="m-0 mb-2 max-w-reading font-mono text-xs text-orange wrap-anywhere">
            Review gaps exist for {year}: {counts.needs_review.toLocaleString('en-US')} needing review and{' '}
            {counts.unassigned.toLocaleString('en-US')} unassigned. Those documents are excluded from the ZIP until
            confirmed.
          </p>
          <Checkbox
            checked={acknowledged}
            disabled={!canAcknowledge}
            label={`I reviewed these gaps and want to export only the confirmed documents assigned to ${year}.`}
            onCheckedChange={onAcknowledgedChange}
          />
        </div>
      )}

      {exportDisabledReason && (
        <p id={exportHelpId} className="mt-2 mb-0 font-mono text-2xs text-muted">
          {exportDisabledReason}
        </p>
      )}

      <TaxExportFeedback
        year={year}
        exportState={exportState}
        canExport={canExport}
        refreshing={refreshing}
        onExport={onExport}
        onRefresh={onRefresh}
      />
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
  refreshing,
  onSubmit,
  onStep,
  onDraftChange,
  onRevertDraft,
  onRefresh,
}: {
  yearInputId: string
  yearDraft: string
  draftError: string | null
  urlYearRaw: string
  urlHasError: boolean
  activeYear: number | null
  refreshing: boolean
  onSubmit: (event: FormEvent) => void
  onStep: (delta: number) => void
  onDraftChange: (digits: string) => void
  onRevertDraft: () => void
  onRefresh: () => void
}) {
  const canStepPrev = activeYear !== null && activeYear > MIN_TAX_YEAR
  const canStepNext = activeYear !== null && activeYear < MAX_TAX_YEAR

  return (
    <div className="sticky top-0 z-[2] border-b border-line-soft bg-toolbar px-gutter py-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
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

        <Button className="ghost" busy={refreshing} disabled={activeYear === null} onClick={onRefresh}>
          {refreshing ? 'Refreshing…' : 'Refresh'}
        </Button>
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

function jumpToHeading(ref: RefObject<HTMLHeadingElement | null>) {
  const target = ref.current
  if (!target) return
  target.scrollIntoView({ block: 'start' })
  target.focus({ preventScroll: true })
}

function TaxSummaryContent({
  summary,
  review,
  includedRef,
  needsReviewRef,
  unassignedRef,
  onOpenDocument,
  onOpenVault,
  onUploadClick,
}: {
  summary: TaxYearSummary
  review: ReturnType<typeof useTaxReview>
  includedRef: RefObject<HTMLHeadingElement | null>
  needsReviewRef: RefObject<HTMLHeadingElement | null>
  unassignedRef: RefObject<HTMLHeadingElement | null>
  onOpenDocument: (id: string) => void
  onOpenVault: () => void
  onUploadClick: () => void
}) {
  const { buckets, taxQuery } = review
  const isYearEmpty = summary.counts.included + summary.counts.needs_review + summary.counts.unassigned === 0

  return (
    <>
      <StatGrid
        rows={[
          ['Included', summary.counts.included.toLocaleString('en-US')],
          ['Needs review', summary.counts.needs_review.toLocaleString('en-US')],
          ['Unassigned', summary.counts.unassigned.toLocaleString('en-US')],
        ]}
      />

      <nav aria-label="Jump to tax list section" className="flex flex-wrap items-center gap-1.5">
        <span className="font-mono text-2xs text-muted">Jump to:</span>
        <Button className="ghost" onClick={() => jumpToHeading(includedRef)}>
          Included ({summary.counts.included.toLocaleString('en-US')})
        </Button>
        <Button className="ghost" onClick={() => jumpToHeading(needsReviewRef)}>
          Needs review ({summary.counts.needs_review.toLocaleString('en-US')})
        </Button>
        <Button className="ghost" onClick={() => jumpToHeading(unassignedRef)}>
          Unassigned ({summary.counts.unassigned.toLocaleString('en-US')})
        </Button>
      </nav>

      <TaxExportPanel
        summary={summary}
        requiresAcknowledgement={review.requiresAcknowledgement}
        acknowledged={review.acknowledged}
        canAcknowledge={review.canAcknowledge}
        onAcknowledgedChange={review.setAcknowledged}
        canExport={review.canExport}
        exportDisabledReason={review.exportDisabledReason}
        exportState={review.exportState}
        refreshing={taxQuery.isFetching}
        onExport={review.startExport}
        onRefresh={review.refresh}
      />

      {isYearEmpty && (
        <Note tone="neutral" label={`no documents for ${summary.tax_year}`} className="my-0!">
          <p className="m-0 text-xs">
            No documents are assigned to {summary.tax_year} in the local vault yet, and there are no unassigned tax
            candidates. Upload tax receipts or open the vault to assign a tax year to an existing document.
          </p>
          <div className="mt-2.5 flex flex-wrap gap-2">
            <Button className="primary" onClick={onUploadClick}>
              Upload documents
            </Button>
            <Button className="ghost" onClick={onOpenVault}>
              Open Vault
            </Button>
          </div>
        </Note>
      )}

      <TaxBucketSection
        headingRef={includedRef}
        headingId="tax-section-included"
        bucket="included"
        title="Included"
        description={`Confirmed tax receipts assigned to ${summary.tax_year} that will be included in the streamed ZIP.`}
        view={buckets.included}
        emptyText={`No confirmed documents assigned to ${summary.tax_year}.`}
        onLoadMore={() => void review.loadMoreBucket('included')}
        onOpenDocument={onOpenDocument}
      />

      <TaxBucketSection
        headingRef={needsReviewRef}
        headingId="tax-section-needs-review"
        bucket="needs_review"
        title="Needs review"
        description={`Documents assigned to ${summary.tax_year} that still need review or field confirmation. Excluded from export until confirmed.`}
        view={buckets.needs_review}
        emptyText={`No documents assigned to ${summary.tax_year} need review.`}
        onLoadMore={() => void review.loadMoreBucket('needs_review')}
        onOpenDocument={onOpenDocument}
      />

      <TaxBucketSection
        headingRef={unassignedRef}
        headingId="tax-section-unassigned"
        bucket="unassigned"
        title="Unassigned"
        description="Tax receipts and tax-receipt candidates with no tax year assigned yet. Excluded from export until assigned and confirmed."
        view={buckets.unassigned}
        emptyText="No unassigned tax documents."
        onLoadMore={() => void review.loadMoreBucket('unassigned')}
        onOpenDocument={onOpenDocument}
      />
    </>
  )
}

function TaxQueryAlert({
  activeYear,
  error,
  refreshing,
  onRetry,
  onOpenVault,
}: {
  activeYear: number
  error: unknown
  refreshing: boolean
  onRetry: () => void
  onOpenVault: () => void
}) {
  return (
    <Note tone="danger" role="alert" label="tax summary unavailable" className="my-0!">
      <p className="m-0 text-xs">
        {error instanceof DocumentsApiError
          ? error.message
          : `Could not load documents assigned to ${activeYear}. Check service status and retry.`}
      </p>
      <div className="mt-2.5 flex flex-wrap gap-2">
        <Button busy={refreshing} onClick={onRetry}>
          {refreshing ? 'Retrying…' : 'Retry'}
        </Button>
        <Button className="ghost" onClick={onOpenVault}>
          Open Vault
        </Button>
      </div>
    </Note>
  )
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
  onOpenVault,
  onUploadClick,
  onVaultNotReady,
  onYearChange = defaultWriteTaxYear,
}: {
  params: URLSearchParams
  enabled: boolean
  onOpenDocument: (id: string) => void
  onOpenVault: () => void
  onUploadClick: () => void
  onVaultNotReady: (error: DocumentsApiError) => void
  onYearChange?: (year: number, push: boolean) => void
}) {
  const yearInputId = useId()
  const includedRef = useRef<HTMLHeadingElement>(null)
  const needsReviewRef = useRef<HTMLHeadingElement>(null)
  const unassignedRef = useRef<HTMLHeadingElement>(null)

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

  const showServiceError = activeYear !== null && taxQuery.isError && !isNotReadyError(taxQuery.error)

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
        refreshing={taxQuery.isFetching}
        onSubmit={handleYearSubmit}
        onStep={(delta) => activeYear !== null && selectYear(activeYear + delta, true)}
        onDraftChange={handleDraftChange}
        onRevertDraft={() => setYearDraft(urlYear.raw)}
        onRefresh={review.refresh}
      />

      <div className="flex min-w-0 flex-col gap-5 px-gutter py-4">
        <p className="m-0 max-w-reading font-mono text-xs text-muted wrap-anywhere">
          {summary?.scope_notice ?? TAX_FALLBACK_SCOPE_NOTICE}
        </p>

        {urlYear.error && (
          <Note tone="danger" role="alert" label="invalid tax year" className="my-0!">
            <p className="m-0 text-xs">{urlYear.error}</p>
            <div className="mt-2.5 flex flex-wrap gap-2">
              <Button className="primary" onClick={() => selectYear(fallbackYear, false)}>
                Use {fallbackYear}
              </Button>
              <Button className="ghost" onClick={() => selectYear(MIN_TAX_YEAR, false)}>
                Go to {MIN_TAX_YEAR}
              </Button>
              <Button className="ghost" onClick={() => selectYear(MAX_TAX_YEAR, false)}>
                Go to {MAX_TAX_YEAR}
              </Button>
            </div>
          </Note>
        )}

        {activeYear !== null && taxQuery.isLoading && !summary && (
          <p className="m-0 font-mono text-xs text-muted" role="status">
            Loading documents assigned to {activeYear}…
          </p>
        )}

        {showServiceError && (
          <TaxQueryAlert
            activeYear={activeYear}
            error={taxQuery.error}
            refreshing={taxQuery.isFetching}
            onRetry={review.refresh}
            onOpenVault={onOpenVault}
          />
        )}

        {summary && (
          <TaxSummaryContent
            summary={summary}
            review={review}
            includedRef={includedRef}
            needsReviewRef={needsReviewRef}
            unassignedRef={unassignedRef}
            onOpenDocument={onOpenDocument}
            onOpenVault={onOpenVault}
            onUploadClick={onUploadClick}
          />
        )}
      </div>
    </div>
  )
}
