import { useQuery } from '@tanstack/react-query'
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import {
  DocumentsApiError,
  getTaxSummary,
  isNotReadyError,
  parseTaxExportFrameError,
  taxExportUrl,
} from '../documentsApi'
import {
  MAX_TAX_EXPORT_DOCUMENTS,
  type TaxBucketKey,
  type TaxDocumentItem,
  type TaxYearCounts,
  type TaxYearSummary,
  taxDownloadFilename,
} from '../documentsTypes'

export type TaxExportState =
  | { status: 'idle' }
  | { status: 'started'; year: number; attempt: number; filename: string }
  | { status: 'error'; year: number; code: string; message: string; attempt: number }

export type TaxBucketView = {
  items: TaxDocumentItem[]
  totalCount: number
  hasMore: boolean
  loadingMore: boolean
  loadMoreError: string | null
}

type BucketPageState = {
  extraItems: TaxDocumentItem[]
  hasMoreOverride: boolean | null
  loading: boolean
  error: string | null
}

type AllBucketPages = Record<TaxBucketKey, BucketPageState>

type AckBinding = {
  summaryRef: TaxYearSummary
  dataUpdatedAt: number
  snapshotKey: string
}

const TAX_BUCKET_KEYS: readonly TaxBucketKey[] = ['included', 'needs_review', 'unassigned']

function emptyBucketPage(): BucketPageState {
  return { extraItems: [], hasMoreOverride: null, loading: false, error: null }
}

function emptyAllBucketPages(): AllBucketPages {
  return {
    included: emptyBucketPage(),
    needs_review: emptyBucketPage(),
    unassigned: emptyBucketPage(),
  }
}

function gapItemSignature(item: TaxDocumentItem): string {
  const conf = `${item.confirmations.category ? 1 : 0}${item.confirmations.tax_year ? 1 : 0}`
  return [
    `${item.id}@v${item.version}`,
    item.state,
    item.review_state,
    item.category ?? '',
    item.tax_year === null ? '' : String(item.tax_year),
    item.needs_review ? '1' : '0',
    conf,
    item.reasons.join(','),
  ].join(':')
}

export function buildTaxGapSnapshotKey(
  summary: TaxYearSummary,
  needsReviewItems: readonly TaxDocumentItem[] = summary.needs_review,
  unassignedItems: readonly TaxDocumentItem[] = summary.unassigned,
): string {
  const header = [
    String(summary.tax_year),
    String(summary.counts.needs_review),
    String(summary.counts.unassigned),
    summary.has_review_gaps ? '1' : '0',
    summary.export_requires_acknowledgement ? '1' : '0',
    summary.truncated.needs_review ? '1' : '0',
    summary.truncated.unassigned ? '1' : '0',
    summary.truncated.scan ? '1' : '0',
  ].join(':')
  const reviewSig = needsReviewItems.map(gapItemSignature).join('|')
  const unassignedSig = unassignedItems.map(gapItemSignature).join('|')
  return `${header}#r=${reviewSig}#u=${unassignedSig}`
}

export function mergeTaxBucketPage(
  existing: readonly TaxDocumentItem[],
  incoming: readonly TaxDocumentItem[],
): TaxDocumentItem[] {
  if (incoming.length === 0) return [...existing]
  const seen = new Set(existing.map((item) => item.id))
  const merged = [...existing]
  for (const item of incoming) {
    if (!seen.has(item.id)) {
      seen.add(item.id)
      merged.push(item)
    }
  }
  return merged
}

function countsEqual(a: TaxYearCounts, b: TaxYearCounts): boolean {
  return a.included === b.included && a.needs_review === b.needs_review && a.unassigned === b.unassigned
}

function exportLimitBlockReason(summary: TaxYearSummary): string | null {
  if (summary.truncated.scan) {
    return 'Export is blocked because the active vault exceeds the 5,000-document scan limit.'
  }
  if (summary.counts.included > MAX_TAX_EXPORT_DOCUMENTS) {
    const count = summary.counts.included.toLocaleString('en-US')
    const limit = MAX_TAX_EXPORT_DOCUMENTS.toLocaleString('en-US')
    return `Export is blocked because ${count} confirmed documents exceed the ${limit}-document ZIP archive limit.`
  }
  const total = summary.counts.included + summary.counts.needs_review + summary.counts.unassigned
  if (total === 0) {
    return `No documents assigned to ${summary.tax_year} to export.`
  }
  return null
}

export function computeTaxExportBlockReason(args: {
  inputError: string | null
  isFetching: boolean
  isLoadingMore: boolean
  isError: boolean
  summary: TaxYearSummary | null
  requiresAcknowledgement: boolean
  acknowledged: boolean
}): string | null {
  if (args.inputError) return args.inputError
  if (args.isFetching) return 'Refreshing tax summary… Wait for the latest counts before exporting.'
  if (args.isLoadingMore) return 'Loading additional tax rows… Wait for the page to finish before exporting.'
  if (args.isError) return 'Tax summary could not be refreshed. Refresh the summary before exporting.'
  if (!args.summary) return 'Wait for the tax summary to load before exporting.'
  const limitReason = exportLimitBlockReason(args.summary)
  if (limitReason) return limitReason
  if (args.requiresAcknowledgement && !args.acknowledged) {
    return 'Acknowledge the review gaps above to enable export.'
  }
  return null
}

export type FrameLoadOutcome =
  | { kind: 'ignore' }
  | { kind: 'not_ready'; error: DocumentsApiError }
  | { kind: 'gaps_unacknowledged'; code: string; message: string }
  | { kind: 'error'; code: string; message: string }

function isVaultBlockedCode(code: string): boolean {
  return code === 'setup_required' || code === 'key_unavailable' || code === 'vault_corrupted'
}

function readFrameBodyText(frame: HTMLIFrameElement): { status: 'ignore' } | { status: 'interrupted' } | { status: 'body'; text: string } {
  try {
    const href = frame.contentWindow?.location?.href ?? ''
    if (href === 'about:blank') return { status: 'ignore' }
    return { status: 'body', text: frame.contentDocument?.body?.textContent ?? '' }
  } catch {
    return { status: 'interrupted' }
  }
}

export function classifyTaxExportFrameLoad(frame: HTMLIFrameElement): FrameLoadOutcome {
  const read = readFrameBodyText(frame)
  if (read.status === 'ignore') return { kind: 'ignore' }
  if (read.status === 'interrupted') {
    return {
      kind: 'error',
      code: 'download_interrupted',
      message:
        'The download connection was interrupted or could not reach the documents service. Check service status, refresh the summary, and retry.',
    }
  }
  const parsed = parseTaxExportFrameError(read.text)
  if (!parsed) {
    return {
      kind: 'error',
      code: 'export_failed',
      message:
        'The documents service returned an unexpected error while starting the export. Refresh the summary and retry.',
    }
  }
  if (isVaultBlockedCode(parsed.code)) {
    return { kind: 'not_ready', error: new DocumentsApiError(503, parsed.code, parsed.message, false) }
  }
  if (parsed.code === 'review_gaps_unacknowledged') {
    return { kind: 'gaps_unacknowledged', code: parsed.code, message: parsed.message }
  }
  return { kind: 'error', code: parsed.code, message: parsed.message }
}

function hasAnyBucketLoading(pages: AllBucketPages): boolean {
  return pages.included.loading || pages.needs_review.loading || pages.unassigned.loading
}

function isAcknowledgementActive(
  ackBinding: AckBinding | null,
  summary: TaxYearSummary | null,
  dataUpdatedAt: number,
  gapSnapshotKey: string | null,
  settledReady: boolean,
): boolean {
  if (!settledReady || !summary || !ackBinding || gapSnapshotKey === null) return false
  return (
    ackBinding.summaryRef === summary &&
    ackBinding.dataUpdatedAt === dataUpdatedAt &&
    ackBinding.snapshotKey === gapSnapshotKey
  )
}

function appendBucketSuccess(
  prev: AllBucketPages,
  bucket: TaxBucketKey,
  incoming: readonly TaxDocumentItem[],
  truncated: boolean,
): AllBucketPages {
  return {
    ...prev,
    [bucket]: {
      extraItems: mergeTaxBucketPage(prev[bucket].extraItems, incoming),
      hasMoreOverride: truncated && incoming.length > 0,
      loading: false,
      error: null,
    },
  }
}

function setBucketError(prev: AllBucketPages, bucket: TaxBucketKey, error: unknown): AllBucketPages {
  const message =
    error instanceof DocumentsApiError ? error.message : 'Could not load more documents for this section. Retry.'
  return { ...prev, [bucket]: { ...prev[bucket], loading: false, error: message } }
}

function buildBucketView(
  summary: TaxYearSummary | null,
  bucket: TaxBucketKey,
  pageState: BucketPageState,
): TaxBucketView {
  if (!summary) {
    return { items: [], totalCount: 0, hasMore: false, loadingMore: false, loadMoreError: null }
  }
  const items = mergeTaxBucketPage(summary[bucket], pageState.extraItems)
  const totalCount = summary.counts[bucket]
  const hasMore = pageState.hasMoreOverride ?? summary.truncated[bucket]
  return {
    items,
    totalCount,
    hasMore: hasMore && items.length < totalCount,
    loadingMore: pageState.loading,
    loadMoreError: pageState.error,
  }
}

export function useTaxReview({
  activeYear,
  enabled,
  inputError,
  onVaultNotReady,
}: {
  activeYear: number | null
  enabled: boolean
  inputError: string | null
  onVaultNotReady: (error: DocumentsApiError) => void
}) {
  const rawFrameId = useId()
  const exportFrameName = useMemo(() => `nm_tax_export_${rawFrameId.replace(/[^a-zA-Z0-9_-]/g, '_')}`, [rawFrameId])

  const exportFrameRef = useRef<HTMLIFrameElement>(null)
  const exportLinkRef = useRef<HTMLAnchorElement>(null)
  const exportPendingRef = useRef<{ year: number; attempt: number } | null>(null)
  const attemptCounterRef = useRef(0)
  const activeYearRef = useRef<number | null>(activeYear)
  activeYearRef.current = activeYear

  const bucketControllersRef = useRef<Partial<Record<TaxBucketKey, AbortController>>>({})
  const generationRef = useRef(0)

  const [ackBinding, setAckBinding] = useState<AckBinding | null>(null)
  const [exportState, setExportState] = useState<TaxExportState>({ status: 'idle' })
  const [bucketPages, setBucketPages] = useState<AllBucketPages>(() => emptyAllBucketPages())

  const abortAllBucketLoads = useCallback(() => {
    generationRef.current += 1
    for (const key of TAX_BUCKET_KEYS) {
      bucketControllersRef.current[key]?.abort()
      delete bucketControllersRef.current[key]
    }
  }, [])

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

  // Reset transient export, acknowledgement, and bucket paging on year change.
  useEffect(() => {
    abortAllBucketLoads()
    exportPendingRef.current = null
    setAckBinding(null)
    setExportState({ status: 'idle' })
    setBucketPages(emptyAllBucketPages())
  }, [activeYear, abortAllBucketLoads])

  // Invalidate acknowledgement and clear stale extra pages whenever a refresh/invalidation fetches.
  useEffect(() => {
    if (!taxQuery.isFetching) return
    abortAllBucketLoads()
    setAckBinding(null)
    setBucketPages(emptyAllBucketPages())
  }, [taxQuery.isFetching, abortAllBucketLoads])

  // Clear bucket paging when the settled summary snapshot changes (including cache replacement).
  useEffect(() => {
    abortAllBucketLoads()
    setBucketPages(emptyAllBucketPages())
  }, [taxQuery.data, taxQuery.dataUpdatedAt, abortAllBucketLoads])

  useEffect(() => abortAllBucketLoads, [abortAllBucketLoads])

  const summary = activeYear !== null && taxQuery.data?.tax_year === activeYear ? taxQuery.data : null
  const buckets = useMemo<Record<TaxBucketKey, TaxBucketView>>(
    () => ({
      included: buildBucketView(summary, 'included', bucketPages.included),
      needs_review: buildBucketView(summary, 'needs_review', bucketPages.needs_review),
      unassigned: buildBucketView(summary, 'unassigned', bucketPages.unassigned),
    }),
    [summary, bucketPages],
  )

  const isLoadingMore = hasAnyBucketLoading(bucketPages)
  const gapSnapshotKey = useMemo(
    () => (summary ? buildTaxGapSnapshotKey(summary, buckets.needs_review.items, buckets.unassigned.items) : null),
    [summary, buckets.needs_review.items, buckets.unassigned.items],
  )
  const requiresAcknowledgement = Boolean(
    summary?.export_requires_acknowledgement || summary?.has_review_gaps,
  )
  const settledSummaryReady = Boolean(summary) && !taxQuery.isFetching && !taxQuery.isError && !isLoadingMore
  const acknowledged = isAcknowledgementActive(
    ackBinding,
    summary,
    taxQuery.dataUpdatedAt,
    gapSnapshotKey,
    settledSummaryReady,
  )

  const setAcknowledged = useCallback(
    (checked: boolean) => {
      if (!checked || !settledSummaryReady || !summary || gapSnapshotKey === null) {
        setAckBinding(null)
        return
      }
      setAckBinding({
        summaryRef: summary,
        dataUpdatedAt: taxQuery.dataUpdatedAt,
        snapshotKey: gapSnapshotKey,
      })
    },
    [settledSummaryReady, summary, taxQuery.dataUpdatedAt, gapSnapshotKey],
  )

  const exportDisabledReason = computeTaxExportBlockReason({
    inputError,
    isFetching: taxQuery.isFetching,
    isLoadingMore,
    isError: taxQuery.isError,
    summary,
    requiresAcknowledgement,
    acknowledged,
  })
  const canExport = Boolean(summary && exportDisabledReason === null)
  const exportHref =
    summary !== null ? taxExportUrl(summary.tax_year, requiresAcknowledgement && acknowledged) : undefined

  const refresh = useCallback(() => {
    abortAllBucketLoads()
    setAckBinding(null)
    setBucketPages(emptyAllBucketPages())
    void taxQuery.refetch()
  }, [abortAllBucketLoads, taxQuery])

  const canLoadBucket = (bucket: TaxBucketKey): boolean => {
    const current = buckets[bucket]
    return Boolean(summary) && !taxQuery.isFetching && !taxQuery.isError && !current.loadingMore && current.hasMore
  }

  const loadMoreBucket = useCallback(
    async (bucket: TaxBucketKey) => {
      if (!canLoadBucket(bucket) || !summary) return
      if (bucket !== 'included') setAckBinding(null)
      const generation = generationRef.current
      const controller = new AbortController()
      bucketControllersRef.current[bucket]?.abort()
      bucketControllersRef.current[bucket] = controller

      setBucketPages((prev) => ({ ...prev, [bucket]: { ...prev[bucket], loading: true, error: null } }))
      try {
        const page = await getTaxSummary(summary.tax_year, {
          bucket,
          offset: buckets[bucket].items.length,
          limit: summary.limit,
          signal: controller.signal,
        })
        if (controller.signal.aborted || generationRef.current !== generation) return
        delete bucketControllersRef.current[bucket]
        if (!countsEqual(page.counts, summary.counts)) {
          refresh()
          return
        }
        setBucketPages((prev) => appendBucketSuccess(prev, bucket, page[bucket], page.truncated[bucket]))
      } catch (error) {
        if (controller.signal.aborted || generationRef.current !== generation) return
        delete bucketControllersRef.current[bucket]
        if (isNotReadyError(error)) onVaultNotReady(error)
        setBucketPages((prev) => setBucketError(prev, bucket, error))
      }
    },
    [buckets, summary, taxQuery.isFetching, taxQuery.isError, refresh, onVaultNotReady],
  )

  const startExport = useCallback(() => {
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
  }, [canExport, summary])

  const handleExportFrameLoad = useCallback(() => {
    const pending = exportPendingRef.current
    const frame = exportFrameRef.current
    if (!pending || !frame || pending.year !== activeYearRef.current) return
    const outcome = classifyTaxExportFrameLoad(frame)
    if (outcome.kind === 'ignore') return
    exportPendingRef.current = null
    if (outcome.kind === 'not_ready') {
      onVaultNotReady(outcome.error)
      setExportState({
        status: 'error',
        year: pending.year,
        code: outcome.error.code,
        message: outcome.error.message,
        attempt: pending.attempt,
      })
      return
    }
    if (outcome.kind === 'gaps_unacknowledged') {
      setAckBinding(null)
      refresh()
    }
    setExportState({
      status: 'error',
      year: pending.year,
      code: outcome.code,
      message: outcome.message,
      attempt: pending.attempt,
    })
  }, [onVaultNotReady, refresh])

  return {
    taxQuery,
    summary,
    buckets,
    isLoadingMore,
    requiresAcknowledgement,
    acknowledged,
    canAcknowledge: settledSummaryReady,
    setAcknowledged,
    canExport,
    exportDisabledReason,
    exportHref,
    exportState,
    exportFrameName,
    exportFrameRef,
    exportLinkRef,
    startExport,
    handleExportFrameLoad,
    refresh,
    loadMoreBucket,
  }
}
