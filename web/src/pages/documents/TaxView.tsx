import { useQuery } from '@tanstack/react-query'
import { type FormEvent, type RefObject, useEffect, useId, useMemo, useRef, useState } from 'react'
import { Ago } from '../../Time'
import { Button, Checkbox, Input, Note, StatGrid, StatusBadge, focusStyle } from '../../ui'
import { setUrlParams } from '../../urlParams'
import {
  DocumentsApiError,
  getTaxSummary,
  isNotReadyError,
  parseTaxExportFrameError,
  taxExportUrl,
} from '../documentsApi'
import {
  MAX_TAX_YEAR,
  MIN_TAX_YEAR,
  TAX_FALLBACK_SCOPE_NOTICE,
  type DocumentCategory,
  type ReviewFilter,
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

type TaxBucketKey = 'included' | 'needs_review' | 'unassigned'

type ExportState =
  | { status: 'idle' }
  | { status: 'started'; year: number; attempt: number; filename: string }
  | { status: 'error'; year: number; code: string; message: string; attempt: number }

function gapDetails(item: TaxDocumentItem, bucket: TaxBucketKey): string[] {
  const notes: string[] = []
  if (bucket === 'needs_review') {
    if (item.category && item.category !== 'tax_receipt') notes.push('category is not tax receipt')
    if (!item.confirmations.category) notes.push('category unconfirmed')
    if (!item.confirmations.tax_year) notes.push('tax year unconfirmed')
    if (item.state === 'processing') notes.push('still processing')
    if (item.state === 'failed' && item.review_state !== 'reviewed') notes.push('OCR failed')
  } else if (bucket === 'unassigned') {
    notes.push('no tax year assigned')
    if (!item.confirmations.category) notes.push('category unconfirmed')
  }
  for (const reason of item.reasons.slice(0, 2)) {
    notes.push(reasonLabel(reason))
  }
  return notes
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
  totalCount,
  items,
  truncated,
  emptyText,
  truncatedActionLabel,
  onTruncatedAction,
  onOpenDocument,
}: {
  headingRef: RefObject<HTMLHeadingElement | null>
  headingId: string
  bucket: TaxBucketKey
  title: string
  description: string
  totalCount: number
  items: TaxDocumentItem[]
  truncated: boolean
  emptyText: string
  truncatedActionLabel: string
  onTruncatedAction: () => void
  onOpenDocument: (id: string) => void
}) {
  return (
    <section className="min-w-0 border-t border-line-soft pt-5" aria-labelledby={headingId}>
      <div className="mb-1.5 flex flex-wrap items-baseline justify-between gap-2">
        <h2
          id={headingId}
          ref={headingRef}
          tabIndex={-1}
          className={`${focusStyle} m-0 font-mono text-base font-medium text-fg`}
        >
          {title}{' '}
          <span className="font-normal text-muted tabular-nums">({totalCount.toLocaleString('en-US')})</span>
        </h2>
        {truncated && (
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

      {truncated && (
        <div className="mt-2 flex flex-wrap items-center justify-between gap-2 border border-line-soft bg-stripe px-3 py-2">
          <p className="m-0 font-mono text-2xs text-muted">
            List is capped at {items.length.toLocaleString('en-US')} rows here.
            {bucket === 'included'
              ? ` Export includes all ${totalCount.toLocaleString('en-US')} confirmed documents assigned to this year (up to 1,000).`
              : ' Open the vault filter to inspect remaining documents.'}
          </p>
          <Button className="ghost" onClick={onTruncatedAction}>
            {truncatedActionLabel}
          </Button>
        </div>
      )}
    </section>
  )
}

function TaxExportPanel({
  summary,
  requiresAcknowledgement,
  acknowledged,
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
  onAcknowledgedChange: (checked: boolean) => void
  canExport: boolean
  exportDisabledReason: string | null
  exportState: ExportState
  refreshing: boolean
  onExport: () => void
  onRefresh: () => void
}) {
  const exportHelpId = useId()
  const { counts, tax_year: year } = summary
  const includedCount = counts.included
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

      {requiresAcknowledgement && (
        <div className="mt-3 border-t border-line-soft pt-3">
          <p className="m-0 mb-2 max-w-reading font-mono text-xs text-orange wrap-anywhere">
            Review gaps exist for {year}: {counts.needs_review.toLocaleString('en-US')} needing review and{' '}
            {counts.unassigned.toLocaleString('en-US')} unassigned. Those documents are excluded from the ZIP until
            confirmed.
          </p>
          <Checkbox
            checked={acknowledged}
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

      {exportState.status === 'started' && exportState.year === year && (
        <Note tone="neutral" role="status" label="download started" className="mt-3 mb-0!">
          <p className="m-0 text-xs">
            Browser download requested for <code>{exportState.filename}</code> (no-store). If the stream is interrupted
            or fails mid-download, the browser discards any partial file and no archive is stored on the server—refresh
            the summary to check for changed or corrupted documents, then retry.
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            <Button className="ghost" busy={refreshing} onClick={onRefresh}>
              {refreshing ? 'Refreshing…' : 'Refresh summary'}
            </Button>
          </div>
        </Note>
      )}

      {exportState.status === 'error' && exportState.year === year && (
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
      )}
    </section>
  )
}

export function TaxView({
  params,
  enabled,
  onOpenDocument,
  onOpenVault,
  onUploadClick,
  onVaultNotReady,
}: {
  params: URLSearchParams
  enabled: boolean
  onOpenDocument: (id: string) => void
  onOpenVault: (filter?: { category?: DocumentCategory | ''; review?: ReviewFilter | ''; taxYear?: string }) => void
  onUploadClick: () => void
  onVaultNotReady: (error: DocumentsApiError) => void
}) {
  const yearInputId = useId()
  const rawFrameId = useId()
  const exportFrameName = useMemo(() => `nm_tax_export_${rawFrameId.replace(/[^a-zA-Z0-9_-]/g, '_')}`, [rawFrameId])

  const includedRef = useRef<HTMLHeadingElement>(null)
  const needsReviewRef = useRef<HTMLHeadingElement>(null)
  const unassignedRef = useRef<HTMLHeadingElement>(null)
  const exportFrameRef = useRef<HTMLIFrameElement>(null)
  const exportLinkRef = useRef<HTMLAnchorElement>(null)
  const exportPendingRef = useRef<{ year: number; attempt: number } | null>(null)
  const attemptCounterRef = useRef(0)

  const fallbackYear = useMemo(() => defaultTaxYear(), [])
  const urlYear = useMemo(() => parseTaxYearParam(params), [params])
  const [yearDraft, setYearDraft] = useState(urlYear.raw)
  const [acknowledgedKey, setAcknowledgedKey] = useState<string | null>(null)
  const [exportState, setExportState] = useState<ExportState>({ status: 'idle' })

  // Sync draft input with URL changes (e.g. Back/Forward or boundary jump buttons).
  useEffect(() => {
    setYearDraft(urlYear.raw)
  }, [urlYear.raw])

  const draftCheck = useMemo(() => validateTaxYearInput(yearDraft), [yearDraft])
  const activeYear = urlYear.year
  const activeYearRef = useRef<number | null>(activeYear)
  activeYearRef.current = activeYear

  // Reset transient export feedback when changing calendar year.
  useEffect(() => {
    exportPendingRef.current = null
    setExportState({ status: 'idle' })
  }, [activeYear])

  const taxQuery = useQuery({
    queryKey: ['documents', 'tax', activeYear],
    queryFn: ({ signal }) => getTaxSummary(activeYear!, { signal }),
    enabled: enabled && activeYear !== null,
    gcTime: 0,
    retry: false,
  })

  useEffect(() => {
    if (taxQuery.error && isNotReadyError(taxQuery.error)) {
      onVaultNotReady(taxQuery.error)
    }
  }, [taxQuery.error, onVaultNotReady])

  const summary = activeYear !== null && taxQuery.data?.tax_year === activeYear ? taxQuery.data : null
  const gapSignature = summary
    ? `${summary.tax_year}:${summary.counts.needs_review}:${summary.counts.unassigned}`
    : null
  const requiresAcknowledgement = Boolean(summary && (summary.export_requires_acknowledgement || summary.has_review_gaps))
  const acknowledged = Boolean(gapSignature && acknowledgedKey === gapSignature)

  const totalCount = summary
    ? summary.counts.included + summary.counts.needs_review + summary.counts.unassigned
    : 0
  const isYearEmpty = Boolean(summary && totalCount === 0)
  const inputHasError = draftCheck.error !== null || draftCheck.year !== activeYear

  let exportDisabledReason: string | null = null
  if (inputHasError) {
    exportDisabledReason = draftCheck.error ?? `Enter a valid 4-digit year (${MIN_TAX_YEAR}–${MAX_TAX_YEAR}).`
  } else if (!summary) {
    exportDisabledReason = 'Wait for the tax summary to load before exporting.'
  } else if (summary.truncated.scan) {
    exportDisabledReason = 'Export is blocked because the active vault exceeds the 5,000-document scan limit.'
  } else if (isYearEmpty) {
    exportDisabledReason = `No documents assigned to ${summary.tax_year} to export.`
  } else if (requiresAcknowledgement && !acknowledged) {
    exportDisabledReason = 'Acknowledge the review gaps above to enable export.'
  }

  const canExport = Boolean(summary && exportDisabledReason === null)
  const exportHref =
    summary !== null ? taxExportUrl(summary.tax_year, requiresAcknowledgement && acknowledged) : undefined

  const selectYear = (nextYear: number, push = true) => {
    const clamped = Math.min(MAX_TAX_YEAR, Math.max(MIN_TAX_YEAR, nextYear))
    setYearDraft(String(clamped))
    void setUrlParams({ view: 'tax', year: String(clamped) }, { push })
  }

  const handleYearSubmit = (event: FormEvent) => {
    event.preventDefault()
    if (draftCheck.year !== null) {
      selectYear(draftCheck.year, true)
    }
  }

  const jumpToSection = (ref: RefObject<HTMLHeadingElement | null>) => {
    const target = ref.current
    if (!target) return
    target.scrollIntoView({ block: 'start' })
    target.focus({ preventScroll: true })
  }

  const handleExport = () => {
    if (!canExport || !summary) return
    const attempt = ++attemptCounterRef.current
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      exportPendingRef.current = null
      setExportState({
        status: 'error',
        year: summary.tax_year,
        code: 'network_offline',
        message: 'Browser is offline. Reconnect to the tailnet and retry the export.',
        attempt,
      })
      return
    }
    exportPendingRef.current = { year: summary.tax_year, attempt }
    setExportState({
      status: 'started',
      year: summary.tax_year,
      attempt,
      filename: taxDownloadFilename(summary.tax_year),
    })
    exportLinkRef.current?.click()
  }

  const handleExportFrameLoad = () => {
    const pending = exportPendingRef.current
    const frame = exportFrameRef.current
    if (!pending || !frame || pending.year !== activeYearRef.current) return

    let bodyText = ''
    try {
      const href = frame.contentWindow?.location?.href ?? ''
      if (href === 'about:blank') return
      bodyText = frame.contentDocument?.body?.textContent ?? ''
    } catch {
      // Cross-origin browser error document (e.g. connection reset or refused).
      exportPendingRef.current = null
      setExportState({
        status: 'error',
        year: pending.year,
        code: 'download_interrupted',
        message:
          'The download connection was interrupted or could not reach the documents service. Check service status, refresh the summary, and retry.',
        attempt: pending.attempt,
      })
      return
    }

    exportPendingRef.current = null
    const parsed = parseTaxExportFrameError(bodyText)
    if (parsed) {
      if (
        parsed.code === 'setup_required' ||
        parsed.code === 'key_unavailable' ||
        parsed.code === 'vault_corrupted'
      ) {
        onVaultNotReady(new DocumentsApiError(503, parsed.code, parsed.message, false))
      } else if (parsed.code === 'review_gaps_unacknowledged') {
        setAcknowledgedKey(null)
        void taxQuery.refetch()
      }
      setExportState({
        status: 'error',
        year: pending.year,
        code: parsed.code,
        message: parsed.message,
        attempt: pending.attempt,
      })
      return
    }

    setExportState({
      status: 'error',
      year: pending.year,
      code: 'export_failed',
      message:
        'The documents service returned an unexpected error while starting the export. Refresh the summary and retry.',
      attempt: pending.attempt,
    })
  }

  const canStepPrev = activeYear !== null && activeYear > MIN_TAX_YEAR
  const canStepNext = activeYear !== null && activeYear < MAX_TAX_YEAR

  return (
    <div className="documents-tax min-h-0 flex-1 overflow-y-auto pb-[calc(var(--spacing-notice-action)+42px+env(safe-area-inset-bottom))]">
      {/* Hidden browser-navigation download target (never buffers ZIP in JS memory or object URLs). */}
      <iframe
        ref={exportFrameRef}
        name={exportFrameName}
        title="Tax export download frame"
        tabIndex={-1}
        aria-hidden="true"
        className="sr-only"
        onLoad={handleExportFrameLoad}
      />
      {exportHref && (
        <a
          ref={exportLinkRef}
          href={exportHref}
          target={exportFrameName}
          tabIndex={-1}
          aria-hidden="true"
          className="sr-only"
        >
          Export
        </a>
      )}

      {/* Sticky year-selector toolbar */}
      <div className="sticky top-0 z-[2] border-b border-line-soft bg-toolbar px-gutter py-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <form className="flex flex-wrap items-center gap-1.5" onSubmit={handleYearSubmit}>
            <label htmlFor={yearInputId} className="font-mono text-xs text-muted">
              Tax year
            </label>
            <Button
              className="ghost border border-line-strong"
              aria-label="Previous tax year"
              disabled={!canStepPrev}
              onClick={() => activeYear !== null && selectYear(activeYear - 1, true)}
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
              aria-invalid={draftCheck.error !== null || undefined}
              className="w-[5.5rem] border border-line-strong! bg-canvas! text-center tabular-nums"
              value={yearDraft}
              onKeyDown={(event) => {
                if (event.key === 'Escape' && urlYear.error === null && yearDraft !== urlYear.raw) {
                  event.preventDefault()
                  setYearDraft(urlYear.raw)
                }
              }}
              onChange={(event) => {
                const digits = event.target.value.replace(/[^0-9]/g, '').slice(0, 4)
                setYearDraft(digits)
                if (digits.length === 4) {
                  const checked = validateTaxYearInput(digits)
                  if (checked.year !== null) {
                    void setUrlParams({ view: 'tax', year: digits }, { push: false })
                  }
                }
              }}
            />
            <Button
              className="ghost border border-line-strong"
              aria-label="Next tax year"
              disabled={!canStepNext}
              onClick={() => activeYear !== null && selectYear(activeYear + 1, true)}
            >
              Next
            </Button>
          </form>

          <Button
            className="ghost"
            busy={taxQuery.isFetching}
            disabled={activeYear === null}
            onClick={() => void taxQuery.refetch()}
          >
            {taxQuery.isFetching ? 'Refreshing…' : 'Refresh'}
          </Button>
        </div>

        {draftCheck.error && urlYear.error === null && (
          <p className="mt-1.5 mb-0 font-mono text-xs text-danger" role="alert">
            {draftCheck.error}
          </p>
        )}
      </div>

      <div className="flex min-w-0 flex-col gap-5 px-gutter py-4">
        {/* Non-completeness scope notice */}
        <p className="m-0 max-w-reading font-mono text-xs text-muted wrap-anywhere">
          {summary?.scope_notice ?? TAX_FALLBACK_SCOPE_NOTICE}
        </p>

        {/* Invalid URL year boundary state */}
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

        {/* Loading state */}
        {activeYear !== null && taxQuery.isLoading && !summary && (
          <p className="m-0 font-mono text-xs text-muted" role="status">
            Loading documents assigned to {activeYear}…
          </p>
        )}

        {/* Service failure state */}
        {activeYear !== null && taxQuery.isError && !isNotReadyError(taxQuery.error) && (
          <Note tone="danger" role="alert" label="tax summary unavailable" className="my-0!">
            <p className="m-0 text-xs">
              {taxQuery.error instanceof DocumentsApiError
                ? taxQuery.error.message
                : `Could not load documents assigned to ${activeYear}. Check service status and retry.`}
            </p>
            <div className="mt-2.5 flex flex-wrap gap-2">
              <Button busy={taxQuery.isFetching} onClick={() => void taxQuery.refetch()}>
                {taxQuery.isFetching ? 'Retrying…' : 'Retry'}
              </Button>
              <Button className="ghost" onClick={() => onOpenVault()}>
                Open Vault
              </Button>
            </div>
          </Note>
        )}

        {/* Loaded annual summary */}
        {summary && (
          <>
            <StatGrid
              rows={[
                ['Included', summary.counts.included.toLocaleString('en-US')],
                ['Needs review', summary.counts.needs_review.toLocaleString('en-US')],
                ['Unassigned', summary.counts.unassigned.toLocaleString('en-US')],
              ]}
            />

            {/* Quick section navigation for long lists */}
            <nav aria-label="Jump to tax list section" className="flex flex-wrap items-center gap-1.5">
              <span className="font-mono text-2xs text-muted">Jump to:</span>
              <Button className="ghost" onClick={() => jumpToSection(includedRef)}>
                Included ({summary.counts.included.toLocaleString('en-US')})
              </Button>
              <Button className="ghost" onClick={() => jumpToSection(needsReviewRef)}>
                Needs review ({summary.counts.needs_review.toLocaleString('en-US')})
              </Button>
              <Button className="ghost" onClick={() => jumpToSection(unassignedRef)}>
                Unassigned ({summary.counts.unassigned.toLocaleString('en-US')})
              </Button>
            </nav>

            <TaxExportPanel
              summary={summary}
              requiresAcknowledgement={requiresAcknowledgement}
              acknowledged={acknowledged}
              onAcknowledgedChange={(checked) => setAcknowledgedKey(checked ? gapSignature : null)}
              canExport={canExport}
              exportDisabledReason={exportDisabledReason}
              exportState={exportState}
              refreshing={taxQuery.isFetching}
              onExport={handleExport}
              onRefresh={() => void taxQuery.refetch()}
            />

            {isYearEmpty && (
              <Note tone="neutral" label={`no documents for ${summary.tax_year}`} className="my-0!">
                <p className="m-0 text-xs">
                  No documents are assigned to {summary.tax_year} in the local vault yet, and there are no unassigned
                  tax candidates. Upload tax receipts or open the vault to assign a tax year to an existing document.
                </p>
                <div className="mt-2.5 flex flex-wrap gap-2">
                  <Button className="primary" onClick={onUploadClick}>
                    Upload documents
                  </Button>
                  <Button className="ghost" onClick={() => onOpenVault()}>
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
              totalCount={summary.counts.included}
              items={summary.included}
              truncated={summary.truncated.included}
              emptyText={`No confirmed documents assigned to ${summary.tax_year}.`}
              truncatedActionLabel="View in Vault"
              onTruncatedAction={() =>
                onOpenVault({ category: 'tax_receipt', taxYear: String(summary.tax_year) })
              }
              onOpenDocument={onOpenDocument}
            />

            <TaxBucketSection
              headingRef={needsReviewRef}
              headingId="tax-section-needs-review"
              bucket="needs_review"
              title="Needs review"
              description={`Documents assigned to ${summary.tax_year} that still need review or field confirmation. Excluded from export until confirmed.`}
              totalCount={summary.counts.needs_review}
              items={summary.needs_review}
              truncated={summary.truncated.needs_review}
              emptyText={`No documents assigned to ${summary.tax_year} need review.`}
              truncatedActionLabel="Review in Vault"
              onTruncatedAction={() =>
                onOpenVault({ review: 'needs_review', taxYear: String(summary.tax_year) })
              }
              onOpenDocument={onOpenDocument}
            />

            <TaxBucketSection
              headingRef={unassignedRef}
              headingId="tax-section-unassigned"
              bucket="unassigned"
              title="Unassigned"
              description="Tax receipts and tax-receipt candidates with no tax year assigned yet. Excluded from export until assigned and confirmed."
              totalCount={summary.counts.unassigned}
              items={summary.unassigned}
              truncated={summary.truncated.unassigned}
              emptyText="No unassigned tax documents."
              truncatedActionLabel="Open tax receipts in Vault"
              onTruncatedAction={() => onOpenVault({ category: 'tax_receipt' })}
              onOpenDocument={onOpenDocument}
            />
          </>
        )}
      </div>
    </div>
  )
}
